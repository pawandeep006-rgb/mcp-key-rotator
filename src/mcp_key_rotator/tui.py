"""Read-only key dashboard and a small, secret-free guided setup wizard.

The public entry points intentionally have no configuration-file side effects.  The
caller can persist the dictionary returned by :func:`run_setup_wizard` using its
normal setup flow.  Neither UI accepts or displays credential values.
"""

from __future__ import annotations

import os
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
    Input,
    Label,
    Select,
    Static,
)

from .models import KeyView
from .quota import format_time
from .registry import KeyRegistry

SetupChoices = dict[str, Any]

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Values are part of the wizard's small public result contract; labels are presentation.
PROVIDER_CHOICES = (
    ("GitHub", "github"),
    ("OpenRouter", "openrouter"),
    ("Tavily", "tavily"),
    ("Brave Search", "brave-search"),
    ("Exa", "exa"),
    ("Generic MCP server", "generic"),
)
CLIENT_CHOICES = (
    ("OpenCode", "opencode"),
    ("Claude Code", "claude-code"),
    ("Claude Desktop", "claude-desktop"),
    ("Codex CLI", "codex"),
    ("Cursor", "cursor"),
    ("Gemini CLI", "gemini"),
)
_PROVIDER_DEFAULTS = {
    "github": ("GITHUB_PERSONAL_ACCESS_TOKEN", ("GITHUB_TOKEN",)),
    "openrouter": ("OPENROUTER_API_KEY", ("OPENROUTER_API_KEY",)),
    "tavily": ("TAVILY_API_KEY", ("TAVILY_API_KEY",)),
    "brave-search": ("BRAVE_API_KEY", ("BRAVE_API_KEY",)),
    "exa": ("EXA_API_KEY", ("EXA_API_KEY",)),
    "generic": ("API_KEY", ("API_KEY_1",)),
}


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
    """Three-step setup collecting choices and variable names, never secrets."""

    TITLE = "MCP Key Rotator Setup"
    SUB_TITLE = "Guided setup - no credential values required"
    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("alt+left", "back", "Back", show=False),
        Binding("q", "cancel", "Cancel"),
    ]
    CSS = """
    #wizard {
        width: 100%;
        max-width: 90;
        height: 1fr;
        padding: 0 2;
    }
    #steps {
        height: 1fr;
    }
    #progress {
        height: auto;
        padding: 1 0;
        text-style: bold;
    }
    .step {
        height: auto;
    }
    .step Label {
        padding-top: 1;
    }
    .step Input, .step Select {
        margin-bottom: 1;
    }
    #error {
        height: auto;
        min-height: 1;
        padding-top: 1;
        text-style: bold;
    }
    #review-text {
        height: auto;
        padding: 1 0;
    }
    #privacy {
        height: auto;
        padding-top: 1;
    }
    #controls {
        height: auto;
        padding: 1 0;
    }
    #controls Button {
        margin-right: 1;
    }
    """

    def __init__(self):
        super().__init__()
        self.step = 1

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="wizard"):
            with VerticalScroll(id="steps"):
                yield Static("Step 1 of 3: Provider and clients", id="progress")
                with Vertical(id="step-1", classes="step"):
                    yield Label("Choose a provider")
                    yield Select(
                        PROVIDER_CHOICES,
                        value="github",
                        allow_blank=False,
                        id="provider",
                    )
                    yield Label("Choose one or more MCP clients")
                    for label, value in CLIENT_CHOICES:
                        yield Checkbox(label, id=f"client-{value}")
                with Vertical(id="step-2", classes="step"):
                    yield Label("Environment variable expected by the upstream MCP server")
                    yield Input(value="GITHUB_PERSONAL_ACCESS_TOKEN", id="credential-env")
                    yield Label("Credential source variable names (comma separated)")
                    yield Input(value="GITHUB_KEY_1, GITHUB_KEY_2", id="key-envs")
                    yield Checkbox(
                        "Use the operating system keyring when saving credentials",
                        id="use-keyring",
                    )
                    yield Static(
                        "Only variable names are collected. Never paste credential values here.",
                        id="privacy",
                    )
                with Vertical(id="step-3", classes="step"):
                    yield Static(id="review-text", markup=False)
            yield Static("", id="error", markup=False)
            with Horizontal(id="controls"):
                yield Button("Back", id="back", disabled=True)
                yield Button("Next", id="next", variant="primary")
                yield Button("Finish", id="finish", variant="success")
                yield Button("Cancel", id="cancel")
        yield Footer()

    def on_mount(self) -> None:
        self._show_step(1)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "provider":
            return
        defaults = _PROVIDER_DEFAULTS.get(str(event.value))
        if defaults is not None:
            from .setup import discover_key_variables

            credential, keys = defaults
            detected = discover_key_variables(str(event.value), os.environ)
            self.query_one("#credential-env", Input).value = credential
            self.query_one("#key-envs", Input).value = ", ".join(detected or keys)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "next":
            self.action_next()
        elif button_id == "back":
            self.action_back()
        elif button_id == "finish":
            self._finish()
        elif button_id == "cancel":
            self.action_cancel()

    @property
    def selected_clients(self) -> list[str]:
        return [
            value
            for _, value in CLIENT_CHOICES
            if self.query_one(f"#client-{value}", Checkbox).value
        ]

    def _environment_choices(self) -> dict[str, Any]:
        credential = self.query_one("#credential-env", Input).value.strip()
        if not _ENV_NAME.fullmatch(credential):
            raise ValueError(
                "Enter a valid upstream environment variable name using letters, digits, "
                "and underscores; do not start with a digit."
            )
        keys = parse_env_names(self.query_one("#key-envs", Input).value)
        return {"credential": credential, "keys": keys}

    def _choices(self) -> SetupChoices:
        """Build the JSON-serializable result consumed by the external setup flow."""

        return {
            "provider": str(self.query_one("#provider", Select).value),
            "clients": self.selected_clients,
            "env_vars": self._environment_choices(),
            "use_keyring": self.query_one("#use-keyring", Checkbox).value,
        }

    def _set_error(self, message: str = "") -> None:
        self.query_one("#error", Static).update(message)

    def _show_step(self, step: int) -> None:
        self.step = step
        for number in (1, 2, 3):
            self.query_one(f"#step-{number}").display = number == step
        titles = {
            1: "Provider and clients",
            2: "Environment variables and storage",
            3: "Review and finish",
        }
        self.query_one("#progress", Static).update(f"Step {step} of 3: {titles[step]}")
        self.query_one("#back", Button).disabled = step == 1
        self.query_one("#next", Button).display = step < 3
        self.query_one("#finish", Button).display = step == 3
        self._set_error()
        if step == 1:
            self.query_one("#provider", Select).focus()
        elif step == 2:
            self.query_one("#credential-env", Input).focus()
        else:
            choices = self._choices()
            provider_labels = dict((value, label) for label, value in PROVIDER_CHOICES)
            client_labels = dict((value, label) for label, value in CLIENT_CHOICES)
            clients = ", ".join(client_labels[item] for item in choices["clients"])
            review = (
                f"Provider: {provider_labels[choices['provider']]}\n"
                f"Clients: {clients}\n"
                f"Upstream variable: {choices['env_vars']['credential']}\n"
                f"Credential source variables: {', '.join(choices['env_vars']['keys'])}\n"
                f"Use OS keyring: {'yes' if choices['use_keyring'] else 'no'}\n\n"
                "Finish to return these choices. Credential values are not collected."
            )
            self.query_one("#review-text", Static).update(review)
            self.query_one("#finish", Button).focus()

    def action_next(self) -> None:
        if self.step == 1 and not self.selected_clients:
            self._set_error("Choose at least one MCP client to continue.")
            self.query_one(f"#client-{CLIENT_CHOICES[0][1]}", Checkbox).focus()
            return
        if self.step == 2:
            try:
                self._environment_choices()
            except ValueError as exc:
                self._set_error(str(exc))
                return
        if self.step < 3:
            self._show_step(self.step + 1)

    def action_back(self) -> None:
        if self.step > 1:
            self._show_step(self.step - 1)

    def action_cancel(self) -> None:
        self.exit(None)

    def _finish(self) -> None:
        try:
            choices = self._choices()
        except ValueError as exc:
            self._set_error(str(exc))
            return
        if not choices["clients"]:
            self._show_step(1)
            self._set_error("Choose at least one MCP client to continue.")
            return
        self.exit(choices)


def run_dashboard(registry: KeyRegistry) -> None:
    """Run the read-only dashboard until the user quits."""

    DashboardApp(registry).run()


def run_setup_wizard() -> SetupChoices | None:
    """Run setup and return choices, or ``None`` when the user cancels.

    The result has ``provider`` (str), ``clients`` (list[str]), ``env_vars``
    (``{"credential": str, "keys": list[str]}``), and ``use_keyring`` (bool).
    It contains no credential values and can be serialized directly as JSON.
    """

    return SetupWizardApp().run()
