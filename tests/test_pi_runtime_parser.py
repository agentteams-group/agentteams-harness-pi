"""Unit tests for the runtime.yaml section parser (controller shape).

The controller-generated runtime.yaml is a sigs.k8s.io/yaml document whose
top-level section lines carry a colon (member:, team:, desired:); the
parser must match that shape (first-real-E2E catch: the no-colon match
silently returned no rooms, pi_matrix_bridge.py runtime_section).
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from pi_matrix_bridge import (  # noqa: E402
    runtime_agent_user_ids,
    runtime_matrix_context,
    runtime_section,
)

CONTROLLER_SHAPE = """apiVersion: agentteams.io/v1beta1
kind: MemberRuntimeConfig
metadata:
  generation: 7
team:
  name: pi-e2e-team
  teamRoomId: "!team-room:hs.local"
  members:
    - matrixUserId: "@lead:hs.local"
      role: team_leader
    - matrixUserId: "@pi-worker:hs.local"
      role: worker
    - matrixUserId: "@human:hs.local"
      role: human
member:
  runtimeName: pi-worker
  role: worker
  matrixUserId: "@pi-worker:hs.local"
  personalRoomId: "!personal-room:hs.local"
desired:
  model:
    gatewayUrl: "http://127.0.0.1:8901/v1"
    model: "e2e-model"
    wire: "openai-completions"
storage:
  memberPrefix: agents/pi-worker
"""


class TestRuntimeSectionParser(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pi-runtime-test-")
        self.path = Path(self._tmp.name) / "runtime.yaml"
        self.path.write_text(CONTROLLER_SHAPE, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_team_section_reads_colon_form(self) -> None:
        team = runtime_section(self.path, "team")
        self.assertEqual(team["teamRoomId"], "!team-room:hs.local")
        self.assertEqual(team["name"], "pi-e2e-team")

    def test_member_section_reads_colon_form(self) -> None:
        member = runtime_section(self.path, "member")
        self.assertEqual(member["matrixUserId"], "@pi-worker:hs.local")
        self.assertEqual(member["personalRoomId"], "!personal-room:hs.local")

    def test_sections_do_not_leak_into_each_other(self) -> None:
        member = runtime_section(self.path, "member")
        self.assertNotIn("teamRoomId", member)
        team = runtime_section(self.path, "team")
        self.assertNotIn("matrixUserId", team)

    def test_matrix_context_returns_both_room_types(self) -> None:
        own, rooms = runtime_matrix_context(self.path, "pi-worker", "hs.local")
        self.assertEqual(own, "@pi-worker:hs.local")
        self.assertEqual(rooms, {
            "!personal-room:hs.local": "personal",
            "!team-room:hs.local": "team",
        })

    def test_agent_user_ids_filters_by_role(self) -> None:
        agents = runtime_agent_user_ids(self.path)
        self.assertEqual(agents, {"@lead:hs.local", "@pi-worker:hs.local"})


if __name__ == "__main__":
    unittest.main()
