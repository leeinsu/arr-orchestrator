from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE_PATH = REPO_ROOT / "Dockerfile"
DOCKERIGNORE_PATH = REPO_ROOT / ".dockerignore"
COMPOSE_PATH = REPO_ROOT / "compose.yaml"
GITIGNORE_PATH = REPO_ROOT / ".gitignore"


def _parse_dockerfile(text: str) -> list[tuple[str, str]]:
    instructions: list[tuple[str, str]] = []
    buffer = ""
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or (not buffer and stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1].rstrip() + " "
            continue
        line = (buffer + stripped).strip()
        buffer = ""
        parts = line.split(None, 1)
        keyword = parts[0].upper()
        argument = parts[1] if len(parts) > 1 else ""
        instructions.append((keyword, argument))
    if buffer.strip():
        parts = buffer.strip().split(None, 1)
        instructions.append((parts[0].upper(), parts[1] if len(parts) > 1 else ""))
    return instructions


def _ignore_patterns(path: Path) -> set[str]:
    patterns: set[str] = set()
    for raw_line in path.read_text().splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        patterns.add(stripped)
    return patterns


def _parse_simple_yaml(text: str) -> dict[str, object]:
    """Parse indentation-based YAML mappings and lists used by compose.yaml."""
    lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        lines.append((indent, stripped))

    def _strip_quotes(value: str) -> str:
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            return value[1:-1]
        return value

    def _parse_block(index: int, min_indent: int) -> tuple[object, int]:
        if index >= len(lines):
            return {}, index
        indent, first = lines[index]
        if first.startswith("- "):
            items: list[object] = []
            while index < len(lines) and lines[index][0] == indent and lines[index][1].startswith("- "):
                item_text = lines[index][1][2:].strip()
                items.append(_strip_quotes(item_text))
                index += 1
            return items, index

        mapping: dict[str, object] = {}
        while index < len(lines) and lines[index][0] >= min_indent:
            cur_indent, content = lines[index]
            if cur_indent != indent or content.startswith("- "):
                break
            key, sep, rest = content.partition(":")
            assert sep == ":", f"Expected key: value in compose.yaml, got: {content}"
            key = key.strip()
            value_text = rest.strip()
            index += 1
            if value_text:
                if value_text.startswith("[") and value_text.endswith("]"):
                    inner = value_text[1:-1].strip()
                    mapping[key] = (
                        [_strip_quotes(item.strip()) for item in inner.split(",")]
                        if inner
                        else []
                    )
                else:
                    mapping[key] = _strip_quotes(value_text)
            elif index < len(lines) and lines[index][0] > cur_indent:
                child, index = _parse_block(index, lines[index][0])
                mapping[key] = child
            else:
                mapping[key] = None
        return mapping, index

    parsed, _ = _parse_block(0, 0)
    assert isinstance(parsed, dict)
    return parsed


def test_dockerfile_multistage_build_and_security_invariants() -> None:
    assert DOCKERFILE_PATH.is_file()
    instructions = _parse_dockerfile(DOCKERFILE_PATH.read_text())

    from_stages = [arg for keyword, arg in instructions if keyword == "FROM"]
    assert len(from_stages) == 2
    assert from_stages[0].startswith("node:22-slim")
    assert from_stages[1] == "python:3.13-slim-trixie"

    second_stage_idx = [
        idx for idx, (keyword, _) in enumerate(instructions) if keyword == "FROM"
    ][1]
    stage1 = instructions[:second_stage_idx]
    stage2 = instructions[second_stage_idx:]

    stage1_text = "\n".join(f"{k} {v}" for k, v in stage1)
    assert "package.json" in stage1_text
    assert "package-lock.json" in stage1_text
    assert "npm ci" in stage1_text
    assert "npm run build" in stage1_text

    stage2_text = "\n".join(f"{k} {v}" for k, v in stage2)
    assert "uv" in stage2_text
    assert "pyproject.toml" in stage2_text
    assert "uv.lock" in stage2_text
    assert "uv sync --frozen --no-dev" in stage2_text
    assert "COPY app" in stage2_text
    assert "COPY migrations" in stage2_text
    assert "web/dist" in stage2_text
    assert "/data" in stage2_text
    assert "chown -R arr-orchestrator:arr-orchestrator /data" in stage2_text
    assert "chown -R arr-orchestrator:arr-orchestrator /app" not in stage2_text

    users = [arg for keyword, arg in stage2 if keyword == "USER"]
    assert users, "Dockerfile must switch to a non-root USER."
    assert users[-1] == "arr-orchestrator"
    assert users[-1] not in {"root", "0"}

    exposes = [arg for keyword, arg in stage2 if keyword == "EXPOSE"]
    assert "8000" in exposes

    healthchecks = [arg for keyword, arg in stage2 if keyword == "HEALTHCHECK"]
    assert len(healthchecks) == 1
    healthcheck_arg = healthchecks[0]
    assert "/app/.venv/bin/python" in healthcheck_arg
    assert '"-c"' in healthcheck_arg or " -c " in healthcheck_arg
    assert "urllib.request.urlopen" in healthcheck_arg
    assert "http://127.0.0.1:8000/healthz" in healthcheck_arg
    assert "timeout=3" in healthcheck_arg

    cmds = [arg for keyword, arg in stage2 if keyword == "CMD"]
    assert len(cmds) == 1
    cmd_args = json.loads(cmds[0])
    assert cmd_args == [
        "/app/.venv/bin/uvicorn",
        "app.main:create_app",
        "--factory",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--workers",
        "1",
        "--proxy-headers",
    ]


def test_dockerignore_excludes_secrets_caches_and_build_artifacts() -> None:
    assert DOCKERIGNORE_PATH.is_file()
    patterns = _ignore_patterns(DOCKERIGNORE_PATH)

    required = {
        ".git",
        ".env",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "web/dist",
        "web/tsconfig.tsbuildinfo",
        ".pytest_cache",
        ".ruff_cache",
        ".audit",
        ".omo",
        ".playwright-mcp",
        "*.db",
        "*.db-shm",
        "*.db-wal",
        "*.sqlite*",
        "tests",
        "__pycache__",
    }
    missing = required - patterns
    assert not missing, f"Missing .dockerignore entries: {sorted(missing)}"

    # Ensure build inputs are not accidentally excluded.
    for required_input in (
        "Dockerfile",
        "pyproject.toml",
        "uv.lock",
        "package.json",
        "package-lock.json",
        "app",
        "migrations",
        "web",
    ):
        assert required_input not in patterns


def test_compose_yaml_security_and_persistence_invariants() -> None:
    assert COMPOSE_PATH.is_file()
    compose = _parse_simple_yaml(COMPOSE_PATH.read_text())

    services = compose.get("services")
    assert isinstance(services, dict)
    assert list(services.keys()) == ["arr-orchestrator"]

    service = services["arr-orchestrator"]
    assert isinstance(service, dict)

    build = service.get("build")
    assert isinstance(build, dict)
    assert build.get("dockerfile") == "Dockerfile"

    assert service.get("restart") == "unless-stopped"

    ports = service.get("ports")
    assert isinstance(ports, list)
    assert ports == ["127.0.0.1:8000:8000"]
    for port_mapping in ports:
        assert isinstance(port_mapping, str)
        assert port_mapping.startswith("127.0.0.1:")

    security_opt = service.get("security_opt")
    assert isinstance(security_opt, list)
    assert "no-new-privileges:true" in security_opt

    volumes = service.get("volumes")
    assert isinstance(volumes, list)
    assert "arr_orchestrator_data:/data" in volumes

    top_volumes = compose.get("volumes")
    assert isinstance(top_volumes, dict)
    assert "arr_orchestrator_data" in top_volumes

    service_secrets = service.get("secrets")
    assert isinstance(service_secrets, list)
    assert "arr_master_key" in service_secrets
    assert "arr_initial_admin_password" in service_secrets

    top_secrets = compose.get("secrets")
    assert isinstance(top_secrets, dict)
    assert "arr_master_key" in top_secrets
    assert "arr_initial_admin_password" in top_secrets
    for secret_name in ("arr_master_key", "arr_initial_admin_password"):
        secret_cfg = top_secrets[secret_name]
        assert isinstance(secret_cfg, dict)
        secret_file = str(secret_cfg.get("file", ""))
        assert secret_file and not re.search(r"(^|/)\.env$", secret_file)

    environment = service.get("environment")
    assert isinstance(environment, dict)
    assert environment.get("ARR_DATABASE_PATH") == "/data/arr-orchestrator.db"
    assert environment.get("ARR_MASTER_KEY_FILE") == "/run/secrets/arr_master_key"
    assert (
        environment.get("ARR_INITIAL_ADMIN_PASSWORD_FILE")
        == "/run/secrets/arr_initial_admin_password"
    )
    assert (
        environment.get("ARR_ALLOWED_NETWORKS")
        == "${ARR_ALLOWED_NETWORKS:-10.0.0.0/8,172.16.0.0/12,192.168.0.0/16}"
    )
    assert "ARR_INITIAL_ADMIN_PASSWORD" not in environment


def test_gitignore_ignores_tool_caches_and_keeps_packaging_files_tracked() -> None:
    assert GITIGNORE_PATH.is_file()
    patterns = _ignore_patterns(GITIGNORE_PATH)

    for required in (
        ".env",
        ".env.*",
        ".ruff_cache/",
        "web/tsconfig.tsbuildinfo",
        ".playwright-mcp/",
        ".audit/",
        ".omo/",
    ):
        assert required in patterns

    for tracked in ("Dockerfile", ".dockerignore", "compose.yaml"):
        assert tracked not in patterns
