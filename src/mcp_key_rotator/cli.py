"""Command-line management, diagnostics, health checks, and proxy entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from typing import Any

from .adapters import get_adapter
from .config import load_config
from .errors import RotatorError
from .models import AppConfig, KeyStatus, SelectedKey
from .proxy import StdioProxy
from .quota import format_time
from .registry import KeyRegistry
from .security import SecretRedactor


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-key-rotator",
        description="Session-pinned API-key rotation for stdio MCP servers",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=os.environ.get("MKR_CONFIG", "mcp-key-rotator.yaml"),
        help="YAML configuration path (default: %(default)s)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("validate", help="validate configuration and credential availability")
    status = commands.add_parser("status", help="show redacted key health and usage")
    status.add_argument("--provider")
    status.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    select = commands.add_parser("select", help="select and display a key name (never its value)")
    select.add_argument("provider")
    run = commands.add_parser("run", help="run a provider's stdio MCP server through the proxy")
    run.add_argument("provider")
    reset = commands.add_parser("reset", help="reactivate one key or all keys for a provider")
    reset.add_argument("provider")
    reset.add_argument("key", nargs="?")
    mark = commands.add_parser("mark", help="manually set a key's status")
    mark.add_argument("provider")
    mark.add_argument("key")
    mark.add_argument("status", choices=[status.value for status in KeyStatus])
    check = commands.add_parser("check", help="query provider quota APIs once, on demand")
    check.add_argument("provider")
    check.add_argument("--key", help="check only this configured key name")
    return parser


def _view(provider: str, views: list[Any]) -> dict[str, Any]:
    return {
        "provider": provider,
        "total": len(views),
        "eligible": sum(item.eligible for item in views),
        "exhausted": sum(item.status == KeyStatus.EXHAUSTED for item in views),
        "keys": [
            {
                "name": item.name,
                "status": item.status.value,
                "eligible": item.eligible,
                "selected_count": item.selected_count,
                "success_count": item.success_count,
                "failure_count": item.failure_count,
                "last_selected_at": format_time(item.last_selected_at),
                "last_success_at": format_time(item.last_success_at),
                "last_error_at": format_time(item.last_error_at),
                "cooldown_until": format_time(item.cooldown_until),
                "quota_reset_at": format_time(item.reset_at),
                "reason": item.reason,
            }
            for item in views
        ],
    }


def _status(registry: KeyRegistry, config: AppConfig, provider: str | None, as_json: bool) -> None:
    names = [provider] if provider else list(config.providers)
    reports = [_view(name, registry.views(name)) for name in names]
    if as_json:
        print(json.dumps({"providers": reports}, indent=2))
        return
    for report in reports:
        print(
            f"{report['provider']}: {report['eligible']}/{report['total']} eligible, "
            f"{report['exhausted']} exhausted"
        )
        print("  KEY  STATUS  ELIGIBLE  SELECTED  SUCCESSES  LAST SUCCESS  QUOTA RESET")
        for key in report["keys"]:
            print(
                f"  {key['name']}  {key['status']}  {str(key['eligible']).lower()}  "
                f"{key['selected_count']}  {key['success_count']}  "
                f"{key['last_success_at'] or '-'}  {key['quota_reset_at'] or '-'}"
            )


def _check(registry: KeyRegistry, provider_name: str, key_name: str | None) -> int:
    provider = registry.provider(provider_name)
    adapter = get_adapter(provider)
    keys = [key for key in provider.keys if key_name is None or key.name == key_name]
    if not keys:
        from .errors import UnknownKeyError

        raise UnknownKeyError(
            f"key '{key_name}' is not configured for provider '{provider_name}'"
        )
    if not adapter.supports_quota_check:
        print(
            f"{provider_name}: quota check unsupported by the '{adapter.name}' adapter; "
            "keys were not checked (use error patterns or manual status)"
        )
        return 0
    for key in keys:
        selected = SelectedKey(provider_name, key, "on-demand-health-check")
        classification = adapter.check_quota(key.value)
        if classification is None:
            print(f"{provider_name}/{key.name}: no exhaustion detected")
            continue
        registry.observe(selected, classification)
        print(f"{provider_name}/{key.name}: {classification.kind.value}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    redactor = SecretRedactor(())
    try:
        config = load_config(args.config)
        redactor = SecretRedactor(
            key.value for provider in config.providers.values() for key in provider.keys
        )
        if args.command == "validate":
            for provider in config.providers.values():
                get_adapter(provider)
            total = sum(len(provider.keys) for provider in config.providers.values())
            print(f"configuration valid: {len(config.providers)} provider(s), {total} key(s)")
            return 0
        registry = KeyRegistry(config)
        if args.command == "status":
            _status(registry, config, args.provider, args.json)
            return 0
        if args.command == "select":
            selected = registry.start_session(args.provider)
            print(f"{selected.provider} {selected.name} {selected.session_id}")
            return 0
        if args.command == "reset":
            print(f"reactivated {registry.reset(args.provider, args.key)} key(s)")
            return 0
        if args.command == "mark":
            status = KeyStatus(args.status)
            if status == KeyStatus.ACTIVE:
                registry.reset(args.provider, args.key)
            else:
                registry.mark(args.provider, args.key, status)
            print(f"{args.provider}/{args.key}: {status.value}")
            return 0
        if args.command == "check":
            return _check(registry, args.provider, args.key)
        if args.command == "run":
            return asyncio.run(StdioProxy(args.provider, registry).run())
        raise AssertionError("unhandled command")
    except (RotatorError, OSError) as exc:
        print(f"error: {redactor.redact(exc)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
