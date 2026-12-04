"""Read-only key dashboard and a small, secret-free guided setup wizard.

The public entry points intentionally have no configuration-file side effects.  The
caller can persist the dictionary returned by :func:`run_setup_wizard` using its
normal setup flow.  Neither UI accepts or displays credential values.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Header,
    Label,
    Static,
)

from .client_catalog import load_client_catalog
from .models import KeyView
from .quota import format_time
from .registry import KeyRegistry

SetupChoices = dict[str, Any]

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

CLIENT_CHOICES = tuple(
    (spec.name, client) for client, spec in load_client_catalog().items()
)


def _timestamp(value: datetime | None) -> str:
    """Format a timestamp consistently with the CLI, with a visible empty value."""

    return format_time(value) or "-"


def dashboard_rows(views: Iterable[KeyView]) -> list[tuple[str, ...]]:
    """Convert safe domain views to table cells without touching key configuration."""

    rows = []
    for view in views:
        status = getattr(view.status, "value", str(view.status))
        rows.append(
            (
                view.provider,
                view.name,
                status,
                "yes" if view.eligible else "no",
                str(view.selected_count),
                str(view.success_count),
                str(view.failure_count),
                _timestamp(view.last_success_at),
                _timestamp(view.cooldown_until),
                _timestamp(view.reset_at),
                view.reason or "-",
            )
        )
    return rows


def parse_env_names(value: str) -> list[str]:
    """Parse comma/whitespace separated variable names, rejecting unsafe input."""

    names = [item for item in re.split(r"[\s,]+", value.strip()) if item]
    if not names:
        raise ValueError("Enter at least one credential source variable name.")
    for name in names:
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(
                f"'{name}' is not a valid environment variable name; use letters, "
                "digits, and underscores, and do not start with a digit."
            )
    if len(set(names)) != len(names):
        raise ValueError("Credential source variable names must be unique.")
    return names


class DashboardApp(App[None]):
    """A read-only, keyboard-navigable view of provider key state."""

    TITLE = "MCP Key Rotator"
    SUB_TITLE = "Key health - credentials are never shown"
    BINDINGS = [
        Binding("r", "refresh", "Refresh"),
        Binding("q", "quit", "Quit"),
    ]
    CSS = """
    #summary {
        height: auto;
        padding: 1 2 0 2;
    }
    #state {
        height: auto;
        padding: 0 2 1 2;
    }
    #keys {
        height: 1fr;
        margin: 0 1;
    }
    """

    def __init__(self, registry: KeyRegistry):
        super().__init__()
        self.registry = registry

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Provider key health", id="summary")
        yield Static(
            "Read-only status. Use arrow keys to inspect rows; press r to refresh.",
            id="state",
        )
        table: DataTable[str] = DataTable(id="keys", cursor_type="row", zebra_stripes=True)
        table.tooltip = "Key names and usage only; credential values are never displayed."
        yield table
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#keys", DataTable)
        table.add_columns(
            "Provider",
            "Key",
            "Health",
            "Eligible",
            "Selected",
            "Successes",
            "Failures",
            "Last success (UTC)",
            "Cooldown until (UTC)",
            "Quota reset (UTC)",
            "Reason",
        )
        self.action_refresh()
        table.focus()

    def action_refresh(self) -> None:
        """Reload state on demand; no provider network checks are performed."""

        provider_names = list(self.registry.config.providers)
        views: list[KeyView] = []
        try:
            for provider_name in provider_names:
                views.extend(self.registry.views(provider_name))
        except Exception:
            # Registry errors are deliberately not rendered: a custom store's exception
            # could contain sensitive configuration. The CLI remains the diagnostic path.
            self.query_one("#state", Static).update(
                "Could not read key state. Press r to retry; no credentials were displayed."
            )
            return

        table = self.query_one("#keys", DataTable)
        table.clear(columns=False)
        for row in dashboard_rows(views):
            table.add_row(*row)

        eligible = sum(view.eligible for view in views)
        self.query_one("#summary", Static).update(
            f"{len(provider_names)} provider(s) | {len(views)} key(s) | "
            f"{eligible} eligible | read-only"
        )
        if not provider_names:
            state = "No providers are configured. Run the guided setup from the CLI."
        elif not views:
            state = "The configured providers have no keys to display."
        else:
            state = "Read-only status. Use arrow keys to inspect rows; press r to refresh."
        self.query_one("#state", Static).update(state)


class SetupWizardApp(App[SetupChoices | None]):
    """Select MCP clients without collecting providers or credential values."""

    TITLE = "MCP Key Rotator Setup"
    SUB_TITLE = "Discover configured MCP servers - no credential values required"
    BINDINGS = [Binding("escape", "cancel", "Cancel"), Binding("q", "cancel", "Cancel")]
    CSS = """
    #wizard { width: 100%; max-width: 90; height: 1fr; padding: 1 2; }
    #clients { height: 1fr; }
    #privacy, #error { height: auto; padding-top: 1; }
    #controls { height: auto; padding-top: 1; }
    #controls Button { margin-right: 1; }
    """

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="wizard"):
            yield Label("Which MCP clients should mkr inspect?")
            with VerticalScroll(id="clients"):
                for label, value in CLIENT_CHOICES:
                    yield Checkbox(label, id=f"client-{value}")
            yield Static(
                "Only configured server names and credential variable names are used. "
                "Secret values are never displayed.",
                id="privacy",
            )
            yield Static("", id="error", markup=False)
            with Horizontal(id="controls"):
                yield Button("Inspect clients", id="finish", variant="primary")
                yield Button("Cancel", id="cancel")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(f"#client-{CLIENT_CHOICES[0][1]}", Checkbox).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "finish":
            self._finish()
        elif event.button.id == "cancel":
            self.exit(None)

    @property
    def selected_clients(self) -> list[str]:
        return [
            value
            for _, value in CLIENT_CHOICES
            if self.query_one(f"#client-{value}", Checkbox).value
        ]

    def _finish(self) -> None:
        if not self.selected_clients:
            self.query_one("#error", Static).update("Choose at least one MCP client to continue.")
            return
        self.exit({"clients": self.selected_clients})


def run_dashboard(registry: KeyRegistry) -> None:
    """Run the read-only dashboard until the user quits."""

    DashboardApp(registry).run()


def run_setup_wizard() -> SetupChoices | None:
    """Return selected client IDs, or ``None`` when the user cancels."""

    return SetupWizardApp().run()
