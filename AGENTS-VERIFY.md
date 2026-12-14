# Verify (needs a person)
- Log in to Hermes v1.0.3 at :9443 (tailnet) and run one chat; if fine, `docker rm hermes-dashboard-old hermes-dashboard-pre-update`, push `~/src/hermes-agent` branch `test-setup`, then `docker image prune -a && docker builder prune`. — e17480c
- Open Open WebUI 0.14 at :8443, send a chat and a voice message; controls moved into the model menu. — e17480c
