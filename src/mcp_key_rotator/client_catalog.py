"""Load MCP client locations from the packaged cross-platform catalog."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from .errors import ConfigError


@dataclass(frozen=True)
class CatalogClient:
    id: str
    name: str
    executables: tuple[str, ...]
    format: str
    servers_key: str
    paths: Mapping[str, tuple[str, ...]]
    source: str
    home_env: str | None = None
    config_env: str | None = None


@lru_cache(maxsize=1)
def load_client_catalog() -> dict[str, CatalogClient]:
    resource = files("mcp_key_rotator").joinpath("mcp_clients.json")
    try:
        document = json.loads(resource.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError("the packaged MCP client catalog is unavailable or invalid") from exc
    if document.get("version") != 1 or not isinstance(document.get("clients"), list):
        raise ConfigError("the packaged MCP client catalog has an unsupported schema")
    result = {}
    for item in document["clients"]:
        paths = {
            platform: tuple(locations)
            for platform, locations in item["paths"].items()
            if platform in {"windows", "macos", "linux"}
        }
        client = CatalogClient(
            id=item["id"],
            name=item["name"],
            executables=tuple(item["executables"]),
            format=item["format"],
            servers_key=item["servers_key"],
            paths=paths,
            source=item["source"],
            home_env=item.get("home_env"),
            config_env=item.get("config_env"),
        )
        result[client.id] = client
    return result


def catalog_client(client: str) -> CatalogClient:
    try:
        return load_client_catalog()[client]
    except KeyError as exc:
        raise ConfigError(f"no MCP client catalog entry exists for {client!r}") from exc


def platform_name(platform: str | None = None) -> str:
    value = sys.platform if platform is None else platform
    if value.startswith("win"):
        return "windows"
    if value == "darwin":
        return "macos"
    return "linux"


def _absolute(path: str | Path) -> Path:
    return Path(path).expanduser().resolve(strict=False)


def catalog_paths(
    client: str,
    *,
    root: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[Path, ...]:
    spec = catalog_client(client)
    environ = os.environ if environ is None else environ
    explicit_root = root is not None
    home = _absolute(Path.home() if root is None else root)
    if not explicit_root and spec.config_env and environ.get(spec.config_env):
        return (_absolute(environ[spec.config_env]),)
    if not explicit_root and spec.home_env and environ.get(spec.home_env):
        base = _absolute(environ[spec.home_env])
        primary = Path(spec.paths[platform_name(platform)][0])
        return (base / primary.name,)

    locations = []
    for location in spec.paths[platform_name(platform)]:
        if location.startswith("~/"):
            path = home / location[2:]
        elif location.startswith("%APPDATA%/"):
            if not explicit_root and environ.get("APPDATA"):
                base = _absolute(environ["APPDATA"])
            else:
                base = home / "AppData" / "Roaming"
            path = base / location[len("%APPDATA%/") :]
        elif location.startswith("$XDG_CONFIG_HOME/"):
            if not explicit_root and environ.get("XDG_CONFIG_HOME"):
                base = _absolute(environ["XDG_CONFIG_HOME"])
            else:
                base = home / ".config"
            path = base / location[len("$XDG_CONFIG_HOME/") :]
        else:
            raise ConfigError(f"unsupported path variable in MCP client catalog: {location}")
        locations.append(path)
    return tuple(locations)


def catalog_config_path(
    client: str,
    *,
    root: str | Path | None = None,
    platform: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    paths = catalog_paths(client, root=root, platform=platform, environ=environ)
    return next((path for path in paths if path.exists()), paths[0])
