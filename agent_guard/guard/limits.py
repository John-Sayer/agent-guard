"""Budget rules and failure tracking for the run supervisor.

Everything in this module is pure logic: no processes, no Windows APIs.  That
keeps the stop conditions easy to test on any platform.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

DEFAULTS = {
    "max_commands": 400,
    "task_max_commands": 800,
    "max_minutes": 60,
    "task_max_minutes": 120,
    "repeat_failures": 3,
}

DIAGNOSTIC_RE = re.compile(
    r"error\s+(CS|MSB|NETSDK)\d+|ParserError|"
    r"not recognized|CommandNotFoundException|"
    r"无法将.+识别|无法绑定参数|找不到.+路径",
    re.IGNORECASE,
)
DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|秒|seconds)\b")


def evaluate_budget(
    run_commands: int,
    task_commands: int,
    run_seconds: float,
    task_seconds: float,
    limits: dict,
) -> str | None:
    """Return the first exceeded budget, or None.

    Order matches the original supervisor: per-run commands, per-task
    commands, per-run time, per-task time.  Limits are inclusive: reaching a
    limit stops the run.
    """
    if run_commands >= limits["max_commands"]:
        return "run_command_budget"
    if task_commands >= limits["task_max_commands"]:
        return "task_command_budget"
    if run_seconds >= limits["max_minutes"] * 60:
        return "run_time_budget"
    if task_seconds >= limits["task_max_minutes"] * 60:
        return "task_time_budget"
    return None


class FailureTracker:
    """Detect the same command failing with the same diagnostics.

    A failure only counts when the command fails, the workspace fingerprint is
    unchanged, and the output contains a recognised compiler/shell diagnostic.
    That avoids stopping on ordinary polling, file reads, or transient errors.
    """

    def __init__(self, state: dict, threshold: int) -> None:
        self.failures = dict(state) if isinstance(state, dict) else {}
        self.threshold = threshold

    def observe(self, item: dict, fingerprint: str | None) -> bool:
        """Return True when this observation reaches the stop threshold."""
        command = item.get("command") or ""
        command_key = hashlib.sha256(command.encode()).hexdigest()
        if item.get("exit_code") in (0, None):
            self.failures = {
                key: value
                for key, value in self.failures.items()
                if value["command"] != command_key
            }
            return False

        output = item.get("aggregated_output") or ""
        diagnostics = [
            line.strip()
            for line in output.splitlines()
            if DIAGNOSTIC_RE.search(line)
        ]
        if not diagnostics or fingerprint is None:
            return False

        normalized = DURATION_RE.sub("<耗时>", "\n".join(diagnostics[:4]))
        key = hashlib.sha256(
            (command_key + fingerprint + normalized).encode("utf-8")
        ).hexdigest()
        count = self.failures.get(key, {}).get("count", 0) + 1
        self.failures[key] = {"command": command_key, "count": count}
        self.failures = dict(list(self.failures.items())[-64:])
        return count >= self.threshold


class EventTail:
    """Read a JSONL event file incrementally, keeping partial lines."""

    def __init__(self) -> None:
        self.offset = 0
        self.pending = b""

    def read(self, path: Path) -> list[dict]:
        """Return only complete events appended since the previous read."""
        if not path.exists():
            return []
        with path.open("rb") as stream:
            stream.seek(self.offset)
            chunk = stream.read()
            self.offset = stream.tell()
        lines = (self.pending + chunk).split(b"\n")
        self.pending = lines.pop()
        events = []
        for line in lines:
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except (ValueError, UnicodeError):
                continue
        return events
