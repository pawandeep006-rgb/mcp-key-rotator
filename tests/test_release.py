from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.verify_distributions import verify_distributions


class DistributionGuardTests(unittest.TestCase):
    version = "0.3.0"
    wheel = f"mcp_key_rotator-{version}-py3-none-any.whl"
    sdist = f"mcp_key_rotator-{version}.tar.gz"

    def test_accepts_exact_versioned_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / self.wheel).touch()
            (root / self.sdist).touch()
            verify_distributions(root, self.version)

    def test_rejects_incomplete_wrong_extra_and_non_file_entries(self) -> None:
        cases = {
            "duplicate wheels": {self.wheel: "file", "other-0.2.0-py3-none-any.whl": "file"},
            "wrong package": {self.wheel: "file", "other-0.2.0.tar.gz": "file"},
            "wrong version": {self.wheel: "file", "mcp_key_rotator-0.1.0.tar.gz": "file"},
            "extra file": {self.wheel: "file", self.sdist: "file", "extra.whl": "file"},
            "directory": {self.wheel: "file", self.sdist: "directory"},
        }
        for name, entries in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                for filename, kind in entries.items():
                    if kind == "directory":
                        (root / filename).mkdir()
                    else:
                        (root / filename).touch()
                with self.assertRaises(ValueError):
                    verify_distributions(root, self.version)


if __name__ == "__main__":
    unittest.main()
