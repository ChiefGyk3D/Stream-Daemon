"""Unit tests for Podman Compose, Dockerfile, and rootless Quadlet readiness."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

try:
    import yaml
except ImportError:  # pragma: no cover - CI requirements.txt omits PyYAML
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKER_DIR = REPO_ROOT / "Docker"
COMPOSE_FILE = DOCKER_DIR / "docker-compose.example.yml"
DOCKERFILE = DOCKER_DIR / "Dockerfile"
QUADLET_FILE = DOCKER_DIR / "stream-daemon.container"


def _strip_yaml_comment(line: str) -> str:
    """Remove an unquoted inline YAML comment."""
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#"
            and not in_single
            and not in_double
            and (idx == 0 or line[idx - 1].isspace())
        ):
            return line[:idx].rstrip()
    return line.rstrip()


def _parse_yaml_scalar(raw: str) -> Any:
    """Parse a simple YAML scalar or flow list without PyYAML."""
    val = raw.strip()
    if val.startswith("[") and val.endswith("]"):
        return ast.literal_eval(val)
    if (val.startswith('"') and val.endswith('"')) or (
        val.startswith("'") and val.endswith("'")
    ):
        return val[1:-1]
    if val.isdigit():
        return int(val)
    return val


def _parse_compose_fallback(text: str) -> dict[str, Any]:
    """Minimal indentation-based YAML subset parser for CI environments without PyYAML."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if ":" not in stripped:
            continue
        key, _, rest = stripped.partition(":")
        key = key.strip()
        rest = rest.strip()
        if not rest:
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _parse_yaml_scalar(rest)
    return root


def _load_compose() -> dict[str, Any]:
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    if yaml is not None:
        data = yaml.safe_load(text)
    else:  # pragma: no cover - exercised when PyYAML is absent
        data = _parse_compose_fallback(text)
    assert isinstance(data, dict)
    return data


def _parse_quadlet(text: str) -> dict[str, list[tuple[str, str]]]:
    """Parse a Quadlet unit into section -> list of (key, value) pairs."""
    sections: dict[str, list[tuple[str, str]]] = {}
    current: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            sections.setdefault(current, [])
            continue
        if current is not None and "=" in line:
            key, _, value = line.partition("=")
            sections[current].append((key.strip(), value.strip()))
    return sections


def test_compose_parses_with_yaml_safe_load() -> None:
    """docker-compose.example.yml parses cleanly with yaml.safe_load."""
    yaml_mod = pytest.importorskip("yaml")
    data = yaml_mod.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "services" in data
    assert "stream-daemon" in data["services"]


def test_compose_has_no_obsolete_version_or_container_name() -> None:
    """Compose example omits obsolete top-level version and hardcoded container_name."""
    data = _load_compose()
    assert "version" not in data
    service = data["services"]["stream-daemon"]
    assert "container_name" not in service


def test_compose_drops_etc_timezone_and_sets_tz_and_health_port() -> None:
    """Compose example drops /etc/timezone bind mount and sets TZ and HEALTH_PORT."""
    data = _load_compose()
    service = data["services"]["stream-daemon"]

    volumes = service.get("volumes") or []
    for entry in volumes:
        assert "/etc/timezone" not in str(entry)

    env = service["environment"]
    assert env["TZ"] == "UTC"
    assert str(env["HEALTH_PORT"]) == "8080"


def test_compose_omits_active_logging_and_documents_variants() -> None:
    """Compose example omits an active logging block and documents both variants."""
    data = _load_compose()
    service = data["services"]["stream-daemon"]
    assert "logging" not in service

    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert '#   driver: "journald"' in text
    assert '#   driver: "json-file"' in text


def test_compose_defines_healthz_healthcheck() -> None:
    """Compose example enables a real /healthz healthcheck matching Dockerfile."""
    data = _load_compose()
    service = data["services"]["stream-daemon"]
    healthcheck = service["healthcheck"]
    test_cmd = healthcheck["test"]
    joined = " ".join(test_cmd) if isinstance(test_cmd, list) else str(test_cmd)
    assert "/healthz" in joined
    assert "127.0.0.1" in joined
    assert "urllib.request" in joined


def test_compose_documents_rootless_userns_mode() -> None:
    """Compose example documents keep-id userns_mode for rootless Podman writable mounts."""
    text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert 'userns_mode: "keep-id:uid=1000,gid=1000"' in text


def test_dockerfile_sets_pythonunbuffered() -> None:
    """Dockerfile sets ENV PYTHONUNBUFFERED=1 for immediate log flushing."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^\s*ENV\s+PYTHONUNBUFFERED=1\s*$", text, re.MULTILINE)


def test_quadlet_unit_structure_and_hardening() -> None:
    """Rootless Quadlet file defines required sections, networking, security, and health."""
    assert QUADLET_FILE.is_file(), f"Missing Quadlet file: {QUADLET_FILE}"
    sections = _parse_quadlet(QUADLET_FILE.read_text(encoding="utf-8"))

    for required_section in ("Unit", "Container", "Service", "Install"):
        assert required_section in sections, f"Missing [{required_section}] section"

    unit_pairs = sections["Unit"]
    assert ("After", "network-online.target") in unit_pairs
    assert ("Wants", "network-online.target") in unit_pairs
    assert any(k == "Description" and v for k, v in unit_pairs)

    container_pairs = sections["Container"]
    assert ("Image", "ghcr.io/chiefgyk3d/stream-daemon:latest") in container_pairs
    assert ("ContainerName", "stream-daemon") in container_pairs
    assert ("UserNS", "keep-id:uid=1000,gid=1000") in container_pairs
    assert (
        "EnvironmentFile",
        "%h/.config/stream-daemon/stream-daemon.env",
    ) in container_pairs
    assert ("Environment", "TZ=UTC") in container_pairs
    assert ("Environment", "HEALTH_PORT=8080") in container_pairs
    assert ("LogDriver", "journald") in container_pairs
    assert ("NoNewPrivileges", "true") in container_pairs
    assert ("DropCapability", "ALL") in container_pairs
    assert ("HealthInterval", "60s") in container_pairs
    assert ("HealthTimeout", "5s") in container_pairs
    assert ("HealthStartPeriod", "30s") in container_pairs
    assert ("HealthRetries", "3") in container_pairs
    assert ("HealthOnFailure", "kill") in container_pairs

    health_cmds = [v for k, v in container_pairs if k == "HealthCmd"]
    assert len(health_cmds) == 1
    assert "urllib.request" in health_cmds[0]
    assert "HEALTH_PORT" in health_cmds[0]
    assert "127.0.0.1" in health_cmds[0]
    assert "/healthz" in health_cmds[0]

    service_pairs = sections["Service"]
    assert ("Restart", "on-failure") in service_pairs
    assert ("RestartSec", "10") in service_pairs
    assert ("TimeoutStartSec", "300") in service_pairs

    install_pairs = sections["Install"]
    assert ("WantedBy", "default.target") in install_pairs
