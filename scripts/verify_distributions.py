"""Verify the exact wheel and source archive intended for a tagged release."""

from __future__ import annotations

import tomllib
from pathlib import Path


def verify_distributions(directory: Path, version: str) -> None:
    expected = {
        f"mcp_key_rotator-{version}-py3-none-any.whl",
        f"mcp_key_rotator-{version}.tar.gz",
    }
    actual = {path.name for path in directory.iterdir()}
    if actual != expected or any(not (directory / name).is_file() for name in expected):
        raise ValueError(
            "dist must contain exactly the expected versioned wheel and source archive; "
            f"found {sorted(actual)}"
        )


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    with (root / "pyproject.toml").open("rb") as handle:
        version = tomllib.load(handle)["project"]["version"]
    try:
        verify_distributions(root / "dist", version)
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
