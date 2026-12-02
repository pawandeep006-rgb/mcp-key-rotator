# Release process

Releases are explicit maintainer decisions; ordinary pushes never publish to PyPI.

1. Update `pyproject.toml`, `mcp_key_rotator.__version__`, `CHANGELOG.md`, compatibility notes,
   and provider documentation together.
2. Run `ruff check .`, `python -m unittest discover -v`, and `python -m build`. Review the full
   diff and secret-scan results. Do not use live credentials or paid provider calls for normal
   verification.
3. Push `main` and require green CI: all supported OS/Python tests, exact-wheel installation,
   package/Docker execution, dependency audit, and secret scan.
4. Create and push an annotated tag whose name is exactly `v` plus the package version:

   ```bash
   git tag -a v0.2.0 -m "MCP Key Rotator v0.2.0"
   git push origin v0.2.0
   ```

5. The tag workflow verifies the version, reruns tests, builds the wheel and source distribution,
   generates a CycloneDX SBOM, creates build-provenance attestations, creates the GitHub Release,
   and publishes only the wheel/source distribution to PyPI with Trusted Publishing.
6. Verify the GitHub Release assets/attestations and install the public release in a clean tool
   environment with `uv tool install mcp-key-rotator==VERSION`, followed by `mkr --version` and
   offline `mkr doctor --json`. Close roadmap issues only after their acceptance evidence is
   available.

## PyPI Trusted Publisher

Configure the PyPI project/trusted publisher for repository
`pawandeep006-rgb/mcp-key-rotator`, workflow `.github/workflows/release.yml`, and the `pypi`
GitHub environment if that environment is required by the publisher policy. Protect the `pypi`
environment and release tags according to repository policy. No PyPI password or long-lived API
token belongs in GitHub secrets or workflow files.

If publication fails after the GitHub Release is created, do not retag an already-published
version. Fix the workflow or publisher configuration and rerun the same tag job only when the
missing/failed step is safely retryable; PyPI files are immutable. A version with partially
published artifacts requires a new patch version.

## Historical MVP

Tag `v0.1.0` identifies the preserved stdio-only MVP at commit
`2d2174b4209680fe28d332f61b5d650fd81289af`. It is intentionally separate from configuration v2
and is not republished as v0.2.0.
