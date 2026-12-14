# Run: .venv/bin/python scripts/services/check_lifecycle.py
# Check: start issued while stop is pending must leave the service running.
import asyncio, sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[1]))
from services import Service, ServiceState
async def main():
    s = Service("t", {"enabled": True, "binary": "sleep", "args": ["600"]})
    s._build_command = lambda: ["sleep", "600"]
    await s.start(); assert s.state == ServiceState.RUNNING
    a = asyncio.create_task(s.stop()); await asyncio.sleep(0)
    b = asyncio.create_task(s.start()); await asyncio.gather(a, b)
    print("state after stop+start:", s.state); assert s.state == ServiceState.RUNNING
    await s.stop()
asyncio.run(main())
