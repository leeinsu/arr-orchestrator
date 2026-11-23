from __future__ import annotations

import json
import shlex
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


def _parse_key_values(instructions: list[tuple[str, str]], keyword: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for inst_keyword, argument in instructions:
        if inst_keyword != keyword:
            continue
        tokens = shlex.split(argument)
        if len(tokens) == 2 and "=" not in tokens[0]:
            values[tokens[0]] = tokens[1]
            continue
        for token in tokens:
            key, sep, value = token.partition("=")
            assert sep == "=", f"Expected key=value in {keyword} instruction, got: {token}"
            values[key] = value
    return values


def _ignore_patterns(path: Path) -> set[str]:
    patterns: set[str] = set()
    for raw_line in path.read_text().splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        patterns.add(stripped)
    return patterns


def test_standalone_compose_yaml_is_not_shipped() -> None:
    assert not COMPOSE_PATH.exists(), (
        "Repository builds a single container image and must not ship compose.yaml."
    )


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

    labels = _parse_key_values(stage2, "LABEL")
    assert labels.get("org.opencontainers.image.title")
    assert labels.get("org.opencontainers.image.description")

    env_vars = _parse_key_values(stage2, "ENV")
    assert env_vars.get("ARR_DATABASE_PATH") == "/data/arr-orchestrator.db"
    assert (
        env_vars.get("ARR_ALLOWED_NETWORKS")
        == "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
    )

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

    volumes = [json.loads(arg) for keyword, arg in stage2 if keyword == "VOLUME"]
    assert ["/data"] in volumes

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

    for tracked in ("Dockerfile", ".dockerignore"):
        assert tracked not in patterns
