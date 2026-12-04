"""Tests for budget thresholds and repeated-failure detection."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agent_guard.guard.limits import (
    DEFAULTS,
    EventTail,
    FailureTracker,
    evaluate_budget,
)

LIMITS = dict(DEFAULTS)


def command_item(
    command: str = "pytest -q",
    exit_code: int = 1,
    output: str = "src/a.py(3): error CS1002: ; expected",
) -> dict:
    return {
        "type": "command_execution",
        "command": command,
        "exit_code": exit_code,
        "aggregated_output": output,
    }


class BudgetTests(unittest.TestCase):
    def test_under_all_budgets_returns_none(self) -> None:
        self.assertIsNone(evaluate_budget(0, 0, 0.0, 0.0, LIMITS))

    def test_run_command_budget_is_inclusive(self) -> None:
        limit = LIMITS["max_commands"]
        self.assertIsNone(evaluate_budget(limit - 1, limit - 1, 0, 0, LIMITS))
        self.assertEqual(
            evaluate_budget(limit, limit, 0, 0, LIMITS), "run_command_budget"
        )

    def test_task_command_budget(self) -> None:
        limit = LIMITS["task_max_commands"]
        self.assertEqual(
            evaluate_budget(0, limit, 0, 0, LIMITS), "task_command_budget"
        )

    def test_run_time_budget(self) -> None:
        seconds = LIMITS["max_minutes"] * 60
        self.assertEqual(
            evaluate_budget(0, 0, seconds, seconds, LIMITS), "run_time_budget"
        )

    def test_task_time_budget(self) -> None:
        seconds = LIMITS["task_max_minutes"] * 60
        self.assertEqual(
            evaluate_budget(0, 0, 0, seconds, LIMITS), "task_time_budget"
        )

    def test_priority_matches_original_order(self) -> None:
        over = {key: 1 for key in LIMITS}
        self.assertEqual(
            evaluate_budget(999, 999, 99999, 99999, over),
            "run_command_budget",
        )


class FailureTrackerTests(unittest.TestCase):
    def test_repeated_same_failure_stops_at_threshold(self) -> None:
        tracker = FailureTracker({}, threshold=3)
        self.assertFalse(tracker.observe(command_item(), "fingerprint-a"))
        self.assertFalse(tracker.observe(command_item(), "fingerprint-a"))
        self.assertTrue(tracker.observe(command_item(), "fingerprint-a"))

    def test_success_clears_previous_failures(self) -> None:
        tracker = FailureTracker({}, threshold=2)
        self.assertFalse(tracker.observe(command_item(), "fp"))
        self.assertFalse(tracker.observe(command_item(exit_code=0), None))
        self.assertFalse(tracker.observe(command_item(), "fp"))
        self.assertTrue(tracker.observe(command_item(), "fp"))

    def test_changed_workspace_is_a_different_failure(self) -> None:
        tracker = FailureTracker({}, threshold=2)
        self.assertFalse(tracker.observe(command_item(), "fp-1"))
        self.assertFalse(tracker.observe(command_item(), "fp-2"))
        self.assertTrue(tracker.observe(command_item(), "fp-1"))

    def test_missing_fingerprint_never_stops(self) -> None:
        tracker = FailureTracker({}, threshold=1)
        self.assertFalse(tracker.observe(command_item(), None))

    def test_non_diagnostic_output_never_stops(self) -> None:
        tracker = FailureTracker({}, threshold=1)
        event = command_item(output="network timeout, retrying")
        self.assertFalse(tracker.observe(event, "fp"))

    def test_duration_noise_does_not_split_the_key(self) -> None:
        tracker = FailureTracker({}, threshold=2)
        first = command_item(output="error CS1002 took 120 ms")
        second = command_item(output="error CS1002 took 130 ms")
        self.assertFalse(tracker.observe(first, "fp"))
        self.assertTrue(tracker.observe(second, "fp"))

    def test_tracker_state_can_be_reloaded(self) -> None:
        first = FailureTracker({}, threshold=2)
        first.observe(command_item(), "fp")
        second = FailureTracker(first.failures, threshold=2)
        self.assertTrue(second.observe(command_item(), "fp"))


class EventTailTests(unittest.TestCase):
    def test_partial_lines_are_kept_until_complete(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "events.jsonl"
            path.write_bytes(b'{"a": 1}\n{"b": ')
            tail = EventTail()
            self.assertEqual(tail.read(path), [{"a": 1}])

            with path.open("ab") as stream:
                stream.write(b'2}\n')
            self.assertEqual(tail.read(path), [{"b": 2}])

    def test_invalid_json_lines_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "events.jsonl"
            path.write_text("not json\n{\"ok\": true}\n", encoding="utf-8")
            self.assertEqual(EventTail().read(path), [{"ok": True}])


if __name__ == "__main__":
    unittest.main()
