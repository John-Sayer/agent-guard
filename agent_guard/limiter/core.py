"""Sliding-window request limiter.

The algorithm is the one used by the original single-file limiter: remember
the timestamps of admitted requests in the last 60 seconds, admit while the
window has room, and count admitted requests per calendar day.  The clock and
the day function are injectable so the behaviour can be tested without
sleeping.

``daily=None`` means "no daily cap".  ``daily=0`` means "block everything",
which is also what the original implementation did.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import threading
import time
from pathlib import Path
from typing import Callable

WINDOW_SECONDS = 60.0
WINDOW_SLACK = 0.05
MAX_TRACKED_ENTRIES = 512


@dataclass(frozen=True)
class Decision:
    """Result of one admission attempt.

    ``retry_after`` is only meaningful when ``allowed`` is false and is the
    number of seconds until the oldest request leaves the window.
    """

    allowed: bool
    reason: str = ""
    retry_after: float = 0.0


class SlidingWindowLimiter:
    """Thread-safe request counter with an optional JSON state file."""

    def __init__(
        self,
        state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
        today: Callable[[], str] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._clock = clock
        self._today = today or (lambda: time.strftime("%Y-%m-%d"))
        self._state_path = Path(state_path) if state_path else None
        self._state: dict = {
            "date": self._today(),
            "windows": {},
            "daily": {},
        }
        self._load()

    # -- state ---------------------------------------------------------

    @property
    def state(self) -> dict:
        """Return a deep copy so callers cannot mutate internal state."""
        with self._lock:
            return json.loads(json.dumps(self._state))

    def _load(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return
        if not isinstance(data, dict):
            return
        windows = data.get("windows")
        daily = data.get("daily")
        if isinstance(windows, dict) and isinstance(daily, dict):
            self._state.update(
                {
                    "date": str(data.get("date", "")),
                    "windows": windows,
                    "daily": daily,
                }
            )
        self._roll_day_locked()

    def _save_locked(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
            temp.write_text(
                json.dumps(self._state, ensure_ascii=False), encoding="utf-8"
            )
            temp.replace(self._state_path)
        except OSError:
            # A read-only state directory must not take the proxy down; the
            # in-memory counters still work for this process.
            pass

    def _roll_day_locked(self) -> None:
        current = self._today()
        if self._state.get("date") != current:
            self._state = {"date": current, "windows": {}, "daily": {}}

    # -- admission -----------------------------------------------------

    def acquire(
        self,
        provider: str,
        rpm: int | None = None,
        daily: int | None = None,
    ) -> Decision:
        """Try to reserve one request slot for ``provider``.

        A successful call counts the request immediately, before the upstream
        request is made.  That matches the original limiter and keeps the
        counter monotonic when the upstream call later fails.
        """
        with self._lock:
            now = self._clock()
            self._roll_day_locked()

            used_today = int(self._state["daily"].get(provider, 0))
            if daily is not None and used_today >= daily:
                return Decision(
                    False, f"{provider} 已达本机每日上限 {daily} 次"
                )

            if rpm is not None:
                if rpm <= 0:
                    return Decision(
                        False,
                        f"{provider} 每分钟上限 {rpm} 次，请稍后",
                    )
                window = [
                    float(stamp)
                    for stamp in self._state["windows"].get(provider, [])
                    if now - float(stamp) < WINDOW_SECONDS
                ]
                if len(window) >= rpm:
                    wait = WINDOW_SECONDS - (now - window[0]) + WINDOW_SLACK
                    return Decision(
                        False,
                        f"{provider} 每分钟上限 {rpm} 次，请稍后",
                        max(0.0, wait),
                    )
                window.append(now)
                self._state["windows"][provider] = window[-MAX_TRACKED_ENTRIES:]

            self._state["daily"][provider] = used_today + 1
            self._save_locked()
            return Decision(True)
