"""
Service lifecycle management for local inference processes.

Every host server (llama-server, whisper-server, mlx_audio.server,
laya-serve) is the same binary + args + env wrapper: the Service class.

Services are launched as independent processes (not children of the gateway).
The ServiceRegistry owns the collection and runs the background health loop.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import os
import signal
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("llm-gateway")


class ServiceState(str, enum.Enum):
    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    UNHEALTHY = "unhealthy"
    STOPPING = "stopping"
    FAILED = "failed"
    DISABLED = "disabled"


@dataclass
class ServiceStatus:
    """Snapshot of a service's current status."""
    name: str
    state: ServiceState
    description: str = ""
    model: str = ""
    pid: Optional[int] = None
    port: Optional[int] = None
    health_url: Optional[str] = None
    uptime_sec: Optional[float] = None
    restart_count: int = 0
    last_error: Optional[str] = None
    expected_memory_gb: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "state": self.state.value,
            "description": self.description,
            "model": self.model,
            "pid": self.pid,
            "port": self.port,
            "health_url": self.health_url,
            "uptime_sec": round(self.uptime_sec, 1) if self.uptime_sec else None,
            "restart_count": self.restart_count,
            "last_error": self.last_error,
            "expected_memory_gb": self.expected_memory_gb,
        }


class Service:
    """
    A managed host server: `binary` + `args` (flag: value) + `extra_args`,
    with `environment` merged into os.environ. The config `type:` is a label.
    """

    def __init__(self, name: str, svc_config: dict) -> None:
        self.name = name
        self.svc_config = svc_config
        self.description = svc_config.get("description", name)
        self.model: str = svc_config.get("model", "")
        self.health_url: Optional[str] = svc_config.get("health_check_url")
        self.expected_memory_gb: float = svc_config.get("expected_memory_gb", 0.0)
        self.mutex_group: Optional[str] = svc_config.get("mutex_group")

        self._process: Optional[subprocess.Popen] = None
        self._pid: Optional[int] = None
        self._started_at: Optional[float] = None
        self._restart_count: int = 0
        self._next_restart_at: float = 0.0
        self._last_error: Optional[str] = None
        self._state: ServiceState = ServiceState.STOPPED
        # Serializes start/stop: the API fires them as background tasks, and a
        # start that ran while a stop was pending saw the live pid, returned
        # "already running", then the stop killed the process.
        self._lock = asyncio.Lock()

        if not svc_config.get("enabled", False):
            self._state = ServiceState.DISABLED

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def state(self) -> ServiceState:
        return self._state

    @property
    def enabled(self) -> bool:
        return self._state != ServiceState.DISABLED

    @property
    def port(self) -> Optional[int]:
        """Extract port from config (top-level or in args)."""
        p = self.svc_config.get("port")
        if p is not None:
            return int(p)
        args = self.svc_config.get("args", {})
        if isinstance(args, dict):
            p = args.get("--port")
            if p is not None:
                return int(p)
        # Servers configured via env vars (laya-serve: LAYA_PORT) have no
        # --port arg; the health-check URL still names the port.
        url = self.svc_config.get("health_check_url")
        if url:
            from urllib.parse import urlparse
            try:
                return urlparse(url).port
            except ValueError:
                return None
        return None

    def _build_command(self) -> list[str]:
        """Return the command list to start the service process."""
        cmd = [os.path.expanduser(self.svc_config.get("binary", ""))]
        args = self.svc_config.get("args", {})
        if isinstance(args, dict):
            for flag, value in args.items():
                if value is not None and str(value).strip():
                    cmd += [str(flag), str(value)]
        extra = self.svc_config.get("extra_args", [])
        if isinstance(extra, list):
            cmd.extend(str(a) for a in extra if a)
        return cmd

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> bool:
        async with self._lock:
            return await self._start()

    async def stop(self) -> bool:
        async with self._lock:
            return await self._stop()

    async def _start(self) -> bool:
        """
        Start the service process. Returns True if started successfully.
        Idempotent: returns True immediately if already running.
        """
        if self._state == ServiceState.DISABLED:
            log.debug(f"  [{self.name}] Disabled — skipping start")
            return False

        # Any live process (RUNNING or UNHEALTHY) counts: a second launch
        # would fail to bind the port and orphan the tracked pid.
        if self._is_process_alive():
            log.debug(f"  [{self.name}] Already running (pid {self._pid})")
            return True

        self._state = ServiceState.STARTING
        log.info(f"  [{self.name}] Starting...")

        try:
            cmd = self._build_command()
            binary = cmd[0]

            # Verify binary exists
            if not shutil.which(binary):
                raise FileNotFoundError(f"Binary not found: {binary}")

            env = {**os.environ, **self.svc_config.get("environment", {})}
            work_dir = self.svc_config.get("working_dir")

            # Per-service log file (under LLM gateway data_dir/logs)
            from data_dir import log_dir as _gateway_log_dir

            svc_log_dir = _gateway_log_dir()
            svc_log_dir.mkdir(parents=True, exist_ok=True)
            log_path = svc_log_dir / f"{self.name}.log"
            # Open, hand FD to subprocess, then close our copy — the child has
            # already dup'd the FD so writes still land in the file.
            with open(log_path, "ab", buffering=0) as log_file:
                self._process = subprocess.Popen(
                    cmd,
                    stdout=log_file,
                    stderr=log_file,
                    start_new_session=True,    # detach from our process group
                    env=env,
                    cwd=work_dir,
                )
            self._pid = self._process.pid
            self._started_at = time.time()

            # Give it a moment to crash or bind its port
            await asyncio.sleep(2)

            if not self._is_process_alive():
                exit_code = self._process.poll()
                raise RuntimeError(
                    f"Process exited immediately (exit code {exit_code})"
                )

            self._state = ServiceState.RUNNING
            log.info(f"  [{self.name}] Started (pid {self._pid})")
            return True

        except Exception as e:
            self._state = ServiceState.FAILED
            self._last_error = str(e)
            log.error(f"  [{self.name}] Failed to start: {e}")
            return False

    async def _stop(self) -> bool:
        """Stop the service process gracefully. Returns True if stopped."""
        if self._state in (ServiceState.STOPPED, ServiceState.DISABLED):
            return True

        self._state = ServiceState.STOPPING
        log.info(f"  [{self.name}] Stopping (pid {self._pid})...")

        try:
            if self._pid is not None and self._is_process_alive():
                # SIGTERM for graceful shutdown
                os.kill(self._pid, signal.SIGTERM)

                # Wait up to 10 seconds for graceful exit
                for _ in range(20):
                    if not self._is_process_alive():
                        break
                    await asyncio.sleep(0.5)
                else:
                    # Force kill if still alive
                    log.warning(f"  [{self.name}] SIGTERM timeout — sending SIGKILL")
                    os.kill(self._pid, signal.SIGKILL)
                    await asyncio.sleep(0.5)

            self._state = ServiceState.STOPPED
            self._process = None
            self._pid = None
            self._started_at = None
            log.info(f"  [{self.name}] Stopped")
            return True

        except ProcessLookupError:
            # Process already gone
            self._state = ServiceState.STOPPED
            self._process = None
            self._pid = None
            return True
        except Exception as e:
            self._last_error = str(e)
            log.error(f"  [{self.name}] Error stopping: {e}")
            return False

    async def restart(self) -> bool:
        """Stop then start the service. Returns True if restarted."""
        await self.stop()
        await asyncio.sleep(1)
        self._restart_count += 1
        return await self.start()

    # ── Health ────────────────────────────────────────────────────────────────

    async def health_check(self) -> bool:
        """
        Return True if the service is healthy.
        Default: HTTP GET to health_check_url, expect 200.
        Falls back to process-alive check if no URL configured.
        """
        if not self._is_process_alive():
            return False

        if not self.health_url:
            return self._is_process_alive()

        loop = asyncio.get_event_loop()
        try:
            code = await loop.run_in_executor(None, self._http_get_status, self.health_url)
            return 200 <= code < 400
        except Exception:
            return False

    @staticmethod
    def _http_get_status(url: str, timeout: int = 5) -> int:
        """Synchronous HTTP GET — returns status code or raises."""
        req = urllib.request.Request(url, method="GET")
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.status

    # ── Status ────────────────────────────────────────────────────────────────

    def status(self) -> ServiceStatus:
        """Return a snapshot of the service's current state."""
        uptime = None
        if self._started_at and self._state == ServiceState.RUNNING:
            uptime = time.time() - self._started_at

        return ServiceStatus(
            name=self.name,
            state=self._state,
            description=self.description,
            model=self.model,
            pid=self._pid,
            port=self.port,
            health_url=self.health_url,
            uptime_sec=uptime,
            restart_count=self._restart_count,
            last_error=self._last_error,
            expected_memory_gb=self.expected_memory_gb,
        )

    # ── Internal ──────────────────────────────────────────────────────────────

    def _is_process_alive(self) -> bool:
        """Check if the managed process is still running."""
        if self._process is None:
            return False
        return self._process.poll() is None


class ServiceRegistry:
    """
    Holds all managed services and runs the background health monitor.
    """

    def __init__(self, health_config: dict) -> None:
        self._services: dict[str, Service] = {}
        self._health_config = health_config
        self._monitor_task: Optional[asyncio.Task] = None

    @property
    def services(self) -> dict[str, Service]:
        return dict(self._services)

    def register(self, service: Service) -> None:
        self._services[service.name] = service
        log.debug(f"  Registered service: {service.name}")

    def get(self, name: str) -> Optional[Service]:
        return self._services.get(name)

    def siblings_in_group(self, name: str) -> list[Service]:
        """Return other services sharing this service's mutex_group."""
        svc = self._services.get(name)
        if svc is None or not svc.mutex_group:
            return []
        return [
            s for s in self._services.values()
            if s.name != name and s.mutex_group == svc.mutex_group
        ]

    async def start_with_mutex(self, name: str) -> bool:
        """
        Start a service, first stopping any active siblings in its mutex group.
        Returns False if the service is unknown or disabled.
        """
        svc = self._services.get(name)
        if svc is None or not svc.enabled:
            return False
        for sib in self.siblings_in_group(name):
            if sib.state in (ServiceState.RUNNING, ServiceState.STARTING, ServiceState.UNHEALTHY):
                log.info(
                    f"  [mutex:{svc.mutex_group}] Stopping {sib.name} before starting {name}"
                )
                await sib.stop()
        return await svc.start()

    async def start_all(self) -> None:
        """Start all enabled services, respecting mutex_group (first-wins)."""
        started_groups: set[str] = set()
        for svc in self._services.values():
            if not (svc.enabled and svc.svc_config.get("auto_start", True)):
                continue
            if svc.mutex_group and svc.mutex_group in started_groups:
                log.info(
                    f"  [{svc.name}] Skipping auto-start — mutex group "
                    f"'{svc.mutex_group}' already has a running member"
                )
                continue
            ok = await svc.start()
            if ok and svc.mutex_group:
                started_groups.add(svc.mutex_group)

    async def stop_all(self) -> None:
        """Stop all running services (reverse order)."""
        for svc in reversed(list(self._services.values())):
            if svc.state not in (ServiceState.STOPPED, ServiceState.DISABLED):
                await svc.stop()

    def start_health_monitor(self) -> None:
        """Start the background health check loop."""
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(self._health_loop())
            log.info("  Health monitor started")

    def stop_health_monitor(self) -> None:
        """Cancel the background health check loop."""
        if self._monitor_task and not self._monitor_task.done():
            self._monitor_task.cancel()
            log.info("  Health monitor stopped")

    async def _health_loop(self) -> None:
        """Periodically health-check all running services."""
        interval = self._health_config.get("interval_sec", 15)
        max_restarts = self._health_config.get("max_restart_attempts", 5)
        delay = self._health_config.get("restart_delay_sec", 5)
        backoff = self._health_config.get("restart_backoff_multiplier", 1.5)

        while True:
            try:
                await asyncio.sleep(interval)
                now = time.time()

                for svc in self._services.values():
                    # FAILED after an auto-restart stays in the loop until the
                    # attempt budget is spent; a FAILED manual start does not.
                    retrying = (
                        svc.state == ServiceState.FAILED
                        and svc._restart_count > 0
                        and (max_restarts == 0 or svc._restart_count < max_restarts)
                    )
                    if svc.state not in (ServiceState.RUNNING, ServiceState.UNHEALTHY) and not retrying:
                        continue

                    healthy = await svc.health_check()

                    # Per-service startup grace: a process that loads or
                    # downloads weights before binding its port (laya-serve
                    # preloads) isn't failed until the window has passed.
                    grace = float(svc.svc_config.get("startup_grace_sec", 0) or 0)
                    if (
                        not healthy
                        and svc.state == ServiceState.RUNNING
                        and svc._started_at
                        and now - svc._started_at < grace
                    ):
                        continue

                    if healthy:
                        if svc.state == ServiceState.UNHEALTHY:
                            svc._state = ServiceState.RUNNING
                            log.info(f"  [{svc.name}] Recovered — now healthy")
                        # Stable for 10 min → a later blip gets a fresh budget.
                        if svc._restart_count and svc._started_at and now - svc._started_at > 600:
                            svc._restart_count = 0
                    elif svc.state == ServiceState.RUNNING:
                        svc._state = ServiceState.UNHEALTHY
                        svc._next_restart_at = now + delay
                        log.warning(f"  [{svc.name}] Health check failed — UNHEALTHY")
                    elif max_restarts and svc._restart_count >= max_restarts:
                        svc._state = ServiceState.FAILED
                        log.error(
                            f"  [{svc.name}] Max restart attempts "
                            f"({max_restarts}) exceeded — FAILED"
                        )
                    elif now >= svc._next_restart_at:
                        # Backoff is a per-service deadline, not a sleep, so
                        # one sick service doesn't stall checks on the rest.
                        log.warning(
                            f"  [{svc.name}] Restarting "
                            f"(attempt {svc._restart_count + 1})..."
                        )
                        await svc.restart()
                        svc._next_restart_at = time.time() + delay * (backoff ** svc._restart_count)

            except asyncio.CancelledError:
                break
            except Exception as e:
                log.error(f"  Health monitor error: {e}")
                await asyncio.sleep(interval)

    def all_status(self) -> list[dict]:
        """Return status dicts for all registered services."""
        return [svc.status().to_dict() for svc in self._services.values()]
