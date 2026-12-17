"""Unit tests for the desired.pi runtime-limit parser.

The bridge applies a controller-written runtime-config value over the
environment defaults at start; these tests pin the nested-section read so the
surface and the image keep the same contract.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pi_matrix_bridge as bridge_mod  # noqa: E402


class RuntimeLimitsParserTest(unittest.TestCase):
    def _runtime(self, text: str) -> Path:
        root = Path(tempfile.mkdtemp())
        path = root / "runtime.yaml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_reads_desired_pi_scalars(self) -> None:
        path = self._runtime(
            "desired:\n"
            "  model:\n"
            "    model: qwen3.6-27b-fp8\n"
            "  pi:\n"
            "    maxRoomProcesses: 8\n"
            "    idleReapMinutes: 15\n"
            "    turnTimeoutSeconds: 600\n"
            "    mirrorIntervalSeconds: 30\n"
            "member:\n"
            "  role: worker\n"
        )
        self.assertEqual(
            bridge_mod.runtime_desired_pi_limits(path),
            {
                "maxRoomProcesses": 8,
                "idleReapMinutes": 15,
                "turnTimeoutSeconds": 600,
                "mirrorIntervalSeconds": 30,
            },
        )

    def test_missing_section_is_empty(self) -> None:
        path = self._runtime("desired:\n  model:\n    model: qwen\n")
        self.assertEqual(bridge_mod.runtime_desired_pi_limits(path), {})

    def test_non_integer_values_are_ignored(self) -> None:
        path = self._runtime(
            "desired:\n  pi:\n    maxRoomProcesses: many\n    idleReapMinutes: 15\n"
        )
        self.assertEqual(bridge_mod.runtime_desired_pi_limits(path), {"idleReapMinutes": 15})

    def test_unreadable_file_is_empty(self) -> None:
        self.assertEqual(bridge_mod.runtime_desired_pi_limits(Path("/nonexistent/runtime.yaml")), {})


if __name__ == "__main__":
    unittest.main()
