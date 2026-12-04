"""Guided, interactive, and automation-friendly command-line interface."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .adapters import get_adapter
from .agent_discovery import scan_agents
from .client_catalog import catalog_client
from .clients import CLIENT_NAMES, detect_clients, generic_config, remove_client
from .config import default_config_path, load_config
from .credentials import delete_keyring_secret
from .diagnostics import doctor_report
from .errors import RotatorError
from .installation import run_package_command
from .models import AppConfig, KeyStatus, SelectedKey
from .proxy import StdioProxy
from .quota import format_time
from .registry import KeyRegistry
from .security import SecretRedactor
from .setup import SetupRequest, add_key_reference, run_setup

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mkr",
        description="Simple, session-pinned API-key rotation for MCP servers",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=default_config_path(),
        help="configuration path (default: platform-specific user configuration)",
    )
    commands = parser.add_subparsers(dest="command")

    setup = commands.add_parser("setup", help="detect, preview, and apply guided setup")
    setup.add_argument("--provider")
    setup.add_argument("--client", action="append", choices=CLIENT_NAMES)
    setup.add_argument("--key-env", action="append", help="credential environment variable name")
    setup.add_argument("--keyring", action="append", help="OS credential-vault reference")
    setup.add_argument("--credential-env", help="variable expected by the upstream server")
    setup.add_argument("--credential-header", help="HTTP header used for the rotated credential")
    setup.add_argument("--credential-scheme", help="HTTP credential scheme, such as Bearer")
    setup.add_argument("--server-command", help="upstream executable; no shell is invoked")
    setup.add_argument("--server-arg", action="append", help="repeatable upstream argument")
    setup.add_argument("--server-url", help="upstream MCP HTTP(S) URL")
    setup.add_argument("--transport", choices=["stdio", "streamable-http", "http-sse"])
    setup.add_argument("--strategy", choices=["round_robin", "random"], default="round_robin")
    setup.add_argument(
        "--agent", action="store_true", help="noninteractive, structured AI-agent mode"
    )
    setup.add_argument("--apply", action="store_true", help="apply the preview with backups")
    setup.add_argument("--json", action="store_true", help="emit a credential-free JSON report")

    doctor = commands.add_parser("doctor", help="run offline diagnostics and repair checks")
    doctor.add_argument("--json", action="store_true")

    status = commands.add_parser("status", help="show redacted key health and usage")
    status.add_argument("--provider")
    status.add_argument("--json", action="store_true")

    keys = commands.add_parser("keys", help="list, add, reset, disable, or reclassify keys")
    key_commands = keys.add_subparsers(dest="key_command", required=True)
    key_list = key_commands.add_parser("list")
    key_list.add_argument("provider", nargs="?")
    key_list.add_argument("--json", action="store_true")
    key_reset = key_commands.add_parser("reset")
    key_reset.add_argument("provider")
    key_reset.add_argument("key", nargs="?")
    for name in ("disable", "enable"):
        operation = key_commands.add_parser(name)
        operation.add_argument("provider")
        operation.add_argument("key")
    key_mark = key_commands.add_parser("mark")
    key_mark.add_argument("provider")
    key_mark.add_argument("key")
    key_mark.add_argument("status", choices=[item.value for item in KeyStatus])
    key_add = key_commands.add_parser("add")
    key_add.add_argument("provider")
    key_add.add_argument(
        "value",
        nargs="?",
        help="credential value to store in the OS vault; omit for safer hidden input",
    )
    key_add.add_argument("--name")
    source = key_add.add_mutually_exclusive_group()
    source.add_argument("--env", help="existing environment variable name")
    source.add_argument("--keyring", help="vault reference; prompts for a hidden secret")

    clients = commands.add_parser("clients", help="detect, add, or remove client integrations")
    client_commands = clients.add_subparsers(dest="client_command", required=True)
    detect = client_commands.add_parser("detect")
    detect.add_argument("--json", action="store_true")
    add = client_commands.add_parser("add")
    add.add_argument("provider")
    add.add_argument("--client", action="append", choices=CLIENT_NAMES, required=True)
    add.add_argument("--apply", action="store_true")
    add.add_argument("--json", action="store_true")
    remove = client_commands.add_parser("remove")
    remove.add_argument("client", choices=CLIENT_NAMES)
    remove.add_argument("--name", required=True, help="managed MCP server entry name")
    remove.add_argument("--dry-run", action="store_true")
    generic = client_commands.add_parser("generic")
    generic.add_argument("provider")

    config = commands.add_parser("config", help="show, locate, or validate configuration")
    config_commands = config.add_subparsers(dest="config_command", required=True)
    config_commands.add_parser("path")
    config_commands.add_parser("show")
    config_commands.add_parser("validate")

    check = commands.add_parser("check", help="explicit read-only provider quota check")
    check.add_argument("provider")
    check.add_argument("--key")

    run = commands.add_parser("run", help="run one pinned-key MCP stdio connector")
    run.add_argument("provider")
    serve = commands.add_parser("serve", help="advanced authenticated loopback HTTP endpoint")
    serve.add_argument("provider")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--path", default="/mcp")
    serve.add_argument("--auth-env", default="MKR_HTTP_TOKEN")

    update = commands.add_parser(
        "update", aliases=["upgrade"], help="update mkr with its original package manager"
    )
    update.set_defaults(command="update")

    uninstall = commands.add_parser("uninstall", help="remove managed entries and the mkr package")
    uninstall.add_argument("--yes", action="store_true", help="confirm removal without prompting")
    uninstall.add_argument(
        "--data", action="store_true", help="also remove config and SQLite state"
    )
    uninstall.add_argument(
        "--credentials", action="store_true", help="also remove managed vault entries"
    )
    uninstall.add_argument(
        "--keep-package",
        action="store_true",
        help="remove managed entries and optional data without uninstalling mkr",
    )

    # Hidden v0.1 aliases keep existing scripts working while the main help stays small.
    commands.add_parser("validate", help=argparse.SUPPRESS)
    select = commands.add_parser("select", help=argparse.SUPPRESS)
    select.add_argument("provider")
    reset = commands.add_parser("reset", help=argparse.SUPPRESS)
    reset.add_argument("provider")
    reset.add_argument("key", nargs="?")
    mark = commands.add_parser("mark", help=argparse.SUPPRESS)
    mark.add_argument("provider")
    mark.add_argument("key")
    mark.add_argument("status", choices=[item.value for item in KeyStatus])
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

        raise UnknownKeyError(f"key '{key_name}' is not configured for provider '{provider_name}'")
    if not adapter.supports_quota_check:
        print(
            f"{provider_name}: quota check unsupported by the '{adapter.name}' adapter; "
            "keys were not checked"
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


def _print_setup(report: Any, as_json: bool) -> None:
    data = report.as_dict()
    if as_json:
        print(json.dumps(data, indent=2))
        return
    print(f"Setup outcome: {report.outcome}")
    if report.provider:
        print(f"Provider: {report.provider}")
    print(f"Configuration: {report.config_path}")
    for warning in report.warnings:
        print(f"Warning: {warning}")
    for missing in report.missing:
        print(f"Needed: {missing['message']}")
    for item in report.clients:
        print(f"{item['client']}: {item['action']} {item['server_name']} at {item['path']}")
        if item.get("diff"):
            print(item["diff"], end="")
    for backup in report.backups:
        print(f"Backup: {backup}")
    if report.outcome == "dry_run":
        print("No files changed. Re-run with --apply to apply this plan.")


def _request_from_args(args: argparse.Namespace) -> SetupRequest:
    return SetupRequest(
        provider=args.provider,
        clients=tuple(args.client or ()),
        key_envs=tuple(args.key_env or ()),
        keyring_refs=tuple(args.keyring or ()),
        credential_env=args.credential_env,
        credential_header=args.credential_header,
        credential_scheme=args.credential_scheme,
        server_command=args.server_command,
        server_args=tuple(args.server_arg or ()),
        server_url=args.server_url,
        transport=args.transport,
        strategy=args.strategy,
        apply=args.apply,
        config_path=args.config,
    )


def _guided_setup(path: Path) -> int:
    from .tui import run_setup_wizard

    choices = run_setup_wizard()
    if choices is None:
        print("Setup cancelled; no files changed.")
        return 0
    scans = scan_agents(tuple(choices["clients"]))
    discoveries = []
    for scan in scans:
        name = catalog_client(scan.client).name
        if not scan.installed:
            print(f"{name}: not installed or no user MCP configuration found; skipped.")
            continue
        print(f"{name}: inspected {len(scan.paths)} possible user configuration path(s).")
        discoveries.extend(scan.servers)
        for issue in scan.issues:
            print(f"  Warning: {issue}")

    if not discoveries:
        print("No enabled MCP servers with detectable credential requirements were found.")
        print("No files changed.")
        return 0

    print("\nDiscovered MCP servers that use credentials:")
    for server in discoveries:
        print(f"- {catalog_client(server.client).name} / {server.name}")
        if server.credential_env:
            print(f"  Credential variable: {server.credential_env}")
        if server.issue:
            print(f"  Manual review needed: {server.issue}")

    print(
        "\nRun the commands below yourself after setting the example *_1 and *_2 variables "
        "in your shell. Manual execution keeps credential values out of this setup session; "
        "mkr stores only external key references and never copies existing MCP secret values."
    )
    for server in discoveries:
        command = server.manual_command(path)
        if command:
            print(f"\n# {catalog_client(server.client).name} / {server.name}\n{command}")
    print("\nReview each upstream command before running it. No files were changed by discovery.")
    return 0


def _redacted_config(value: Any, context: str = "") -> Any:
    if context in {"env", "headers"} and isinstance(value, dict):
        return {key: "<redacted>" for key in value}
    if context == "value" or (
        context == "env" and (not isinstance(value, str) or not _ENV_NAME.fullmatch(value))
    ):
        return "<redacted>"
    if context == "args" and isinstance(value, list):
        return ["<redacted>" for _ in value]
    if context == "url":
        return "<redacted>"
    if isinstance(value, dict):
        return {key: _redacted_config(item, key) for key, item in value.items()}
    if isinstance(value, list):
        return [_redacted_config(item, context) for item in value]
    return value


def _serve(provider: str, registry: KeyRegistry, args: argparse.Namespace) -> int:
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        raise RotatorError("HTTP listeners are loopback-only; use 127.0.0.1, ::1, or localhost")
    if not 1 <= args.port <= 65535:
        raise RotatorError("port must be from 1 to 65535")
    token = os.environ.get(args.auth_env)
    if not token:
        raise RotatorError(f"set {args.auth_env} before starting the authenticated HTTP listener")
    server = registry.provider(provider).server
    if server is None or server.url is None:
        raise RotatorError(f"provider '{provider}' has no upstream HTTP URL")
    if server.transport != "streamable-http":
        raise RotatorError(
            "mkr serve requires a streamable-http upstream; use 'mkr run' for http-sse"
        )
    from .http_proxy import create_http_proxy_app

    app = create_http_proxy_app(
        provider,
        registry,
        server.url,
        path=args.path,
        auth_token=token,
        credential_header=server.credential_header,
        credential_scheme=server.credential_scheme,
    )
    import uvicorn

    configuration = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        access_log=False,
        log_level="warning",
    )
    asyncio.run(uvicorn.Server(configuration).serve())
    return 0


def _run(provider: str, registry: KeyRegistry) -> int:
    configured = registry.provider(provider).server
    if configured is not None and configured.transport != "stdio":
        from .http_stdio import StdioHTTPProxy

        return asyncio.run(StdioHTTPProxy(provider, registry, configured).run())
    return asyncio.run(StdioProxy(provider, registry).run())


def _uninstall(args: argparse.Namespace) -> int:
    if not args.yes:
        if not sys.stdin.isatty():
            raise RotatorError("uninstall requires --yes when input is not interactive")
        response = input(
            "Remove mkr and its managed client entries? "
            "Configuration, state, and credentials are kept unless requested. [y/N] "
        )
        if response.strip().lower() not in {"y", "yes"}:
            print("Uninstall cancelled; no files changed.")
            return 0
    names: set[str] = set()
    references: list[str] = []
    try:
        raw = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        providers = raw.get("providers", {}) if isinstance(raw, dict) else {}
        for provider, value in providers.items():
            names.add(f"rotated-{provider}")
            if args.credentials and isinstance(value, dict):
                for key in value.get("keys", []):
                    if isinstance(key, dict) and isinstance(key.get("keyring"), str):
                        references.append(key["keyring"])
    except FileNotFoundError:
        pass
    for client in CLIENT_NAMES:
        for name in sorted(names):
            result = remove_client(client, name, dry_run=False)
            if result.changed:
                print(f"removed {client}/{name}; backup: {result.backup_path}")
    for reference in references:
        delete_keyring_secret(reference)
    if args.data:
        state = (
            Path(os.environ["MKR_STATE_PATH"]).expanduser()
            if os.environ.get("MKR_STATE_PATH")
            else None
        )
        if state is None:
            from .config import default_state_path

            state = default_state_path()
        for path in (Path(f"{state}-wal"), Path(f"{state}-shm"), state, args.config):
            path.unlink(missing_ok=True)
        print("removed managed configuration and state files")
    print("client entries removed")
    if not args.keep_package:
        run_package_command("uninstall")
    else:
        print("package files were kept")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    redactor = SecretRedactor(())
    agent_json = bool(getattr(args, "agent", False) or getattr(args, "json", False))
    try:
        if args.command is None:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                parser.print_help()
                return 0
            if not args.config.exists():
                return _guided_setup(args.config)
            config = load_config(args.config)
            from .tui import run_dashboard

            run_dashboard(KeyRegistry(config))
            return 0
        if args.command == "setup":
            if (
                not args.agent
                and sys.stdin.isatty()
                and sys.stdout.isatty()
                and not any(
                    (
                        args.provider,
                        args.key_env,
                        args.keyring,
                        args.server_command,
                        args.server_url,
                    )
                )
            ):
                return _guided_setup(args.config)
            report, _ = run_setup(_request_from_args(args))
            _print_setup(report, agent_json)
            return 3 if report.outcome == "needs_input" else 0
        if args.command == "doctor":
            report, code = doctor_report(args.config)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                for item in report["checks"]:
                    print(f"{'OK' if item['ok'] else 'FAIL'} {item['name']}: {item['message']}")
                    if item.get("repair"):
                        print(f"  Repair: {item['repair']}")
            return code
        if args.command == "clients":
            if args.client_command == "detect":
                statuses = detect_clients()
                data = [
                    {
                        "client": item.client,
                        "path": str(item.path),
                        "exists": item.exists,
                        "configured": item.configured,
                        "valid": item.valid,
                        "error": item.error,
                    }
                    for item in statuses
                ]
                if args.json:
                    print(json.dumps({"clients": data}, indent=2))
                else:
                    for item in data:
                        state = "found" if item["exists"] else "not found"
                        print(f"{item['client']}: {item['path']} ({state})")
                return 0
            if args.client_command == "remove":
                result = remove_client(args.client, args.name, dry_run=args.dry_run)
                print(
                    json.dumps(
                        {
                            "client": result.client,
                            "action": result.action,
                            "changed": result.changed,
                        }
                    )
                )
                return 0
            if args.client_command == "generic":
                data = generic_config(
                    f"rotated-{args.provider}",
                    command="mkr",
                    args=["--config", str(args.config.resolve()), "run", args.provider],
                )
                print(json.dumps(data, indent=2))
                return 0
            config = load_config(args.config)
            raw = yaml.safe_load(args.config.read_text(encoding="utf-8"))
            provider = raw["providers"][args.provider]
            request = SetupRequest(
                provider=args.provider,
                clients=tuple(args.client),
                key_envs=tuple(key["env"] for key in provider["keys"] if "env" in key),
                keyring_refs=tuple(key["keyring"] for key in provider["keys"] if "keyring" in key),
                apply=args.apply,
                config_path=args.config,
            )
            report, _ = run_setup(request)
            _print_setup(report, args.json)
            return 3 if report.outcome == "needs_input" else 0
        if args.command == "config":
            if args.config_command == "path":
                print(args.config.resolve())
                return 0
            if args.config_command == "show":
                raw = yaml.safe_load(args.config.read_text(encoding="utf-8"))
                print(yaml.safe_dump(_redacted_config(raw), sort_keys=False), end="")
                return 0
            args.command = "validate"
        if args.command == "update":
            run_package_command("update")
            return 0
        if args.command == "uninstall":
            return _uninstall(args)

        config = load_config(args.config)
        secrets = [
            key.value for provider in config.providers.values() for key in provider.keys
        ]
        if getattr(args, "value", None):
            secrets.append(args.value)
        redactor = SecretRedactor(secrets)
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
        if args.command == "keys":
            if args.key_command == "list":
                _status(registry, config, args.provider, args.json)
            elif args.key_command == "add":
                if args.value is not None and (args.env or args.keyring):
                    raise RotatorError(
                        "a credential value cannot be combined with --env or --keyring"
                    )
                secret = args.value
                if not args.env and secret is None:
                    secret = getpass.getpass("Credential value (hidden input): ")
                backup = add_key_reference(
                    args.config,
                    args.provider,
                    source="env" if args.env else "keyring",
                    reference=args.env or args.keyring,
                    name=args.name,
                    environ=os.environ,
                    keyring_value=secret,
                )
                print(f"added key for provider '{args.provider}'; backup: {backup}")
            elif args.key_command == "reset":
                print(f"reactivated {registry.reset(args.provider, args.key)} key(s)")
            else:
                status = {
                    "disable": KeyStatus.DISABLED,
                    "enable": KeyStatus.ACTIVE,
                }.get(args.key_command, KeyStatus(getattr(args, "status", "active")))
                if status == KeyStatus.ACTIVE:
                    registry.reset(args.provider, args.key)
                else:
                    registry.mark(args.provider, args.key, status)
                print(f"{args.provider}/{args.key}: {status.value}")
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
            return _run(args.provider, registry)
        if args.command == "serve":
            return _serve(args.provider, registry, args)
        raise AssertionError("unhandled command")
    except (RotatorError, OSError, ValueError) as exc:
        message = redactor.redact(exc)
        if agent_json:
            print(json.dumps({"outcome": "error", "error": {"message": message}}, indent=2))
        else:
            print(f"error: {message}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
