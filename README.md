# ARR Orchestrator

ARR Orchestrator coordinates release search and download submission across Prowlarr and built-in ARR Connectors.
One administrator account protects the web interface and REST API.

This repository builds one non-root container image (`Dockerfile`) for integration into an external `docker-compose.yml`.
Run the container on a shared internal Docker network alongside Prowlarr, Sonarr, Radarr, Lidarr, and Whisparr containers.
This repository does not ship a standalone Compose file.

## Build the container image

Build the image from the repository root:

```sh
docker build -t arr-orchestrator:latest .
```

The image runs as the non-root `arr-orchestrator` user with one Uvicorn worker (`--workers 1 --proxy-headers`).
It sets `ARR_DATABASE_PATH=/data/arr-orchestrator.db` and `ARR_ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16` by default.
It declares `/data` as a persistent volume and checks liveness against `GET /healthz`.

## Integrate into an external `docker-compose.yml`

Add `arr-orchestrator` to your existing Compose file on the shared Docker network:

```yaml
services:
  arr-orchestrator:
    image: arr-orchestrator:latest
    build:
      context: /opt/arr-orchestrator
      dockerfile: Dockerfile
    restart: unless-stopped
    security_opt:
      - no-new-privileges:true
    networks:
      - arr_internal
    environment:
      ARR_DATABASE_PATH: /data/arr-orchestrator.db
      ARR_MASTER_KEY_FILE: /run/secrets/arr_master_key
      ARR_INITIAL_ADMIN_PASSWORD_FILE: /run/secrets/arr_initial_admin_password
      ARR_ALLOWED_HOSTS: prowlarr,sonarr,radarr,lidarr,whisparr3
      ARR_ALLOWED_NETWORKS: 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16
      FORWARDED_ALLOW_IPS: 172.20.0.0/16
    volumes:
      - arr_orchestrator_data:/data
    secrets:
      - arr_master_key
      - arr_initial_admin_password

volumes:
  arr_orchestrator_data:

secrets:
  arr_master_key:
    file: /etc/arr-orchestrator/master-key.b64
  arr_initial_admin_password:
    file: /etc/arr-orchestrator/initial-admin-password

networks:
  arr_internal:
    external: true
```

Match `ARR_ALLOWED_HOSTS` to the exact service hostnames in your Compose stack, such as `prowlarr,sonarr,radarr,lidarr,whisparr` or `whisparr3`.
Set `FORWARDED_ALLOW_IPS` to the IP address or subnet of your reverse proxy container.
Set `ARR_ALLOW_INSECURE_HTTP: "true"` only when you access the web interface over plain HTTP on a trusted private LAN without an HTTPS reverse proxy.
Start the container from your external Compose directory:

```sh
docker compose up -d --build arr-orchestrator
```

In the web interface, register Prowlarr and sibling ARR containers with their internal service hostnames:

- `http://prowlarr:9696`
- `http://sonarr:8989`
- `http://radarr:7878`
- `http://lidarr:8686`
- `http://whisparr3:6969`

Read `docs/03. production-deployment.md` for complete secret creation, reverse proxy configuration, backup, and recovery steps.

## Maintenance commands

Run these commands from your external Compose stack directory.

Create an online SQLite backup while the container runs:

```sh
docker compose exec -T arr-orchestrator /app/.venv/bin/python -m app.backup \
  --database /data/arr-orchestrator.db \
  --backup-dir /data/backups \
  --retain 7
```

Stop the container before rotating the master key:

```sh
docker compose stop arr-orchestrator
docker compose run --rm \
  -v /etc/arr-orchestrator/master-key-new.b64:/run/secrets/arr_master_key_new:ro \
  arr-orchestrator \
  /app/.venv/bin/python -m app.rotate_key \
  --database /data/arr-orchestrator.db \
  --old-key-file /run/secrets/arr_master_key \
  --new-key-file /run/secrets/arr_master_key_new \
  --backup-dir /data/backups
```

Stop the container before resetting the administrator password:

```sh
docker compose stop arr-orchestrator
docker compose run --rm arr-orchestrator \
  /app/.venv/bin/python -m app.reset_password \
  --database /data/arr-orchestrator.db
docker compose start arr-orchestrator
```
