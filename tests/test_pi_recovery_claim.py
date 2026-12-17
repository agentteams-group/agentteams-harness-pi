"""Native Task recovery claim tests for the Pi bridge (2026-12-07).

The Controller fences a Worker's task begin/submit on the execution owner:
an unclaimed dispatched Task has no process_id and begin fails with HTTP 409
"task execution changed". QwenPaw/DSH claim the execution before beginning;
this bridge now claims the assigned Task before prompting the model and
sweeps recoverable Tasks at startup.

These tests use a fake Recovery object (no Controller/network): they pin the
notification-to-claim gate, idempotency within a process, generation fencing
for a replacement process, and the claim-before-prompt ordering in
execute_turn.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pi_matrix_bridge as bridge_mod  # noqa: E402

TASK_ID = "exec-0123456789abcdef0123456789abcdef"


def assignment_event(task_id: str = TASK_ID) -> dict:
    return {
        "room_id": "!task-room:hs.example",
        "event_id": "$assign-event",
        "sender": "@lead:hs.example",
        "body": "You have been assigned a task.",
        "kind": "text",
        "_task_protocol_meta": {
            "teamharness_coordination": {
                "id": "0" * 32,
                "kind": "task_assigned",
                "task_id": task_id,
                "main_task_id": "task-main",
                "project_id": "",
                "delivery_id": "notify-1",
                "submission_id": "",
            },
            "otel_carrier": {},
        },
    }


def task_entry(task_id: str = TASK_ID, *, process_id: str = "", generation: int = 0) -> dict:
    return {
        "team_id": "pi-squad",
        "etag": "etag-1",
        "task": {
            "task_id": task_id,
            "status": "assigned",
            "team_id": "pi-squad",
            "room_id": "!task-room:hs.example",
            "execution": {
                "generation": generation,
                "state": "released" if generation else "active",
                "process_id": process_id,
                "instance_id": "inst-1" if process_id else "",
                "runtime": "pi",
            },
        },
    }


class FakeRecovery:
    """Duck-typed task_recovery.Recovery: discover/claim only."""

    def __init__(self, tasks=None, *, process="proc-new", claim_error=None, discover_error=None):
        self.process = process
        self.tasks = tasks or []
        self.claim_error = claim_error
        self.discover_error = discover_error
        self.discover_calls = 0
        self.claim_calls: list[str] = []

    def discover(self, include_waiting=False):
        del include_waiting
        self.discover_calls += 1
        if self.discover_error is not None:
            raise self.discover_error
        return {"instance_id": "inst-1", "tasks": json.loads(json.dumps(self.tasks))}

    def claim(self, snapshot, entry):
        task_id = entry["task"]["task_id"]
        self.claim_calls.append(task_id)
        if self.claim_error is not None:
            raise self.claim_error
        task = json.loads(json.dumps(entry["task"]))
        execution = task.setdefault("execution", {})
        if execution.get("process_id") != self.process:
            # Controller recovery fence: a replacement process retires the old
            # run and bumps the generation; same-process claims are idempotent.
            execution["generation"] = int(execution.get("generation") or 0) + 1
        execution.update(state="active", process_id=self.process,
                         instance_id=snapshot["instance_id"], runtime="pi")
        return {"task": task, "execution": execution}


class CoordinationTaskIdTests(unittest.TestCase):
    def test_only_a_verified_assignment_yields_a_task_id(self) -> None:
        self.assertEqual(bridge_mod.coordination_task_id(assignment_event()), TASK_ID)
        submitted = assignment_event()
        submitted["_task_protocol_meta"]["teamharness_coordination"]["kind"] = "task_submitted"
        self.assertEqual(bridge_mod.coordination_task_id(submitted), "")
        self.assertEqual(bridge_mod.coordination_task_id({"body": "chat"}), "")
        malformed = assignment_event()
        malformed["_task_protocol_meta"]["teamharness_coordination"]["task_id"] = "../escape"
        self.assertEqual(bridge_mod.coordination_task_id(malformed), "")


class TaskRecoveryClaimerTests(unittest.TestCase):
    def test_claim_event_claims_assigned_task_once(self) -> None:
        recovery = FakeRecovery([task_entry()])
        claimer = bridge_mod.TaskRecoveryClaimer(recovery)
        claimed = claimer.claim_event(assignment_event())
        self.assertEqual(claimed["task_id"], TASK_ID)
        self.assertEqual(recovery.claim_calls, [TASK_ID])
        # Same bridge process: the second notification for the same Task must
        # not hit the Controller again (idempotent local cache).
        self.assertIsNone(claimer.claim_event(assignment_event()))
        self.assertEqual(recovery.claim_calls, [TASK_ID])
        self.assertEqual(recovery.discover_calls, 1)

    def test_non_assignment_events_are_never_claimed(self) -> None:
        recovery = FakeRecovery([task_entry()])
        claimer = bridge_mod.TaskRecoveryClaimer(recovery)
        self.assertIsNone(claimer.claim_event({"body": "ordinary chat"}))
        self.assertIsNone(claimer.claim({"not-a-known-task"}))
        self.assertEqual(recovery.claim_calls, [])

    def test_unknown_or_unrecoverable_task_is_skipped(self) -> None:
        recovery = FakeRecovery([])
        claimer = bridge_mod.TaskRecoveryClaimer(recovery)
        self.assertIsNone(claimer.claim(TASK_ID))
        self.assertEqual(recovery.claim_calls, [])

    def test_claim_conflict_does_not_block_the_turn_and_retries_next_turn(self) -> None:
        recovery = FakeRecovery([task_entry()], claim_error=RuntimeError("conflict"))
        claimer = bridge_mod.TaskRecoveryClaimer(recovery)
        self.assertIsNone(claimer.claim_event(assignment_event()))
        self.assertEqual(recovery.claim_calls, [TASK_ID])  # attempted, not cached
        recovery.claim_error = None
        self.assertEqual(claimer.claim_event(assignment_event())["task_id"], TASK_ID)
        self.assertEqual(recovery.claim_calls, [TASK_ID, TASK_ID])

    def test_claim_recoverable_sweeps_once_with_one_snapshot(self) -> None:
        other = "exec-" + "f" * 32
        recovery = FakeRecovery([task_entry(), task_entry(other)])
        claimer = bridge_mod.TaskRecoveryClaimer(recovery)
        self.assertEqual(claimer.claim_recoverable(), [TASK_ID, other])
        self.assertEqual(recovery.discover_calls, 1)
        self.assertEqual(recovery.claim_calls, [TASK_ID, other])
        self.assertEqual(claimer.claim_recoverable(), [])  # cached, no new calls
        self.assertEqual(recovery.claim_calls, [TASK_ID, other])

    def test_replacement_process_generation_is_bumped_by_claim(self) -> None:
        # Previous boot owned generation 2; this bridge instance is a new
        # process identity, so the Controller-issued claim returns generation 3
        # for the new owner (the recovery fence QwenPaw/DSH rely on).
        recovery = FakeRecovery([task_entry(process_id="proc-old", generation=2)], process="proc-new")
        claimed = bridge_mod.TaskRecoveryClaimer(recovery).claim(TASK_ID)
        self.assertEqual(claimed["execution"]["process_id"], "proc-new")
        self.assertEqual(claimed["execution"]["generation"], 3)
        # A fresh claimer (new process) may claim again; a same-process one is
        # cached. Generation fencing remains Controller-authoritative.
        self.assertEqual(claimed["execution"]["state"], "active")

    def test_unavailable_recovery_integration_is_a_noop(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTTEAMS_CONTROLLER_URL": "",
                                          "AGENTTEAMS_PROCESS_ID": ""}, clear=False):
            claimer = bridge_mod.TaskRecoveryClaimer()
            self.assertIsNone(claimer.claim_event(assignment_event()))
            self.assertEqual(claimer.claim_recoverable(), [])

    def test_scan_failure_is_logged_not_raised(self) -> None:
        recovery = FakeRecovery(discover_error=RuntimeError("controller down"))
        claimer = bridge_mod.TaskRecoveryClaimer(recovery)
        self.assertEqual(claimer.claim_recoverable(), [])


class FakeProc:
    settled_generation = 7

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def prompt(self, text, timeout=60):
        self.events.append("prompt:" + text)
        return {"disposition": "started"}

    def wait_settled(self, timeout, after_generation=0):
        return {"aborted": False}

    def get_last_assistant_text(self, timeout=30):
        return "turn final"


class FakePool:
    def __init__(self, entry) -> None:
        self.entry = entry

    def acquire(self, room_id, label):
        return self.entry


class FakeClaimer:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.events_seen: list[dict] = []

    def claim_event(self, event):
        self.events.append("claim")
        self.events_seen.append(event)
        return None


class ExecuteTurnClaimOrderingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pi-claim-turn-")
        self.workspace = Path(self.tmp) / "workspace"
        self.workspace.mkdir()
        self.events: list[str] = []
        self.entry = bridge_mod.RoomProcess("!task-room:hs.example", "sid", FakeProc(self.events))
        self.entry.proc.settled_generation = 7

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_claim_runs_before_prompt_in_execute_turn(self) -> None:
        claimer = FakeClaimer(self.events)
        answer = bridge_mod.execute_turn(
            FakePool(self.entry), None, assignment_event(), "team",
            self.workspace, 1024, claimer=claimer)
        self.assertEqual(answer, "turn final")
        self.assertEqual([item.split(":", 1)[0] for item in self.events], ["claim", "prompt"])
        self.assertEqual(claimer.events_seen[0]["event_id"], "$assign-event")

    def test_no_claimer_keeps_legacy_turn_shape(self) -> None:
        answer = bridge_mod.execute_turn(
            FakePool(self.entry), None, assignment_event(), "team",
            self.workspace, 1024)
        self.assertEqual(answer, "turn final")
        self.assertEqual([item.split(":", 1)[0] for item in self.events], ["prompt"])


if __name__ == "__main__":
    unittest.main()
