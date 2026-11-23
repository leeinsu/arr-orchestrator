# ARR Orchestrator

ARR Orchestrator coordinates release search and download submission across Prowlarr and built-in ARR Connectors.
One administrator account protects the web interface and REST API.

## Docker Compose deployment

The repository provides `Dockerfile`, `.dockerignore`, and `compose.yaml` for Debian 13.
`compose.yaml` builds one non-root container, binds `127.0.0.1:8000:8000` behind an HTTPS reverse proxy, and persists SQLite data in the `arr_orchestrator_data` volume at `/data`.

Create a Base64-encoded 32-byte master key file and an initial administrator password file outside the repository.
Mount those files through the `arr_master_key` and `arr_initial_admin_password` Docker Secrets in `compose.yaml`.
Set `ARR_ALLOWED_NETWORKS` to the internal CIDR ranges for Prowlarr and your ARR instances.

```sh
docker compose up -d --build
curl -fsS http://127.0.0.1:8000/healthz
```

`GET /healthz` returns unauthenticated liveness status for container and reverse proxy probes.
See `docs/03. production-deployment.md` for full Docker Compose and systemd deployment steps.

## Local operation

Create a Base64-encoded 32-byte master key file outside the repository.
Set `ARR_MASTER_KEY_FILE` to that file path.
Set `ARR_ALLOWED_NETWORKS` to the internal CIDR ranges for ARR and Prowlarr.
Add `127.0.0.0/8` only when local ARR services need loopback access.
Set `ARR_INITIAL_ADMIN_PASSWORD_FILE` (or `ARR_INITIAL_ADMIN_PASSWORD`) before the first startup.
Delete the bootstrap password file after the administrator account exists.

Build the web interface before starting the server.
The session cookie requires HTTPS from a trusted reverse proxy.

```sh
npm run build
uv run uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --workers 1
```

## Maintenance commands

Run online SQLite backups with `python -m app.backup`:

```sh
uv run python -m app.backup --help
```

Stop the application before running offline key rotation or password reset:

```sh
uv run python -m app.rotate_key --help
uv run python -m app.reset_password --database arr-orchestrator.db
```
