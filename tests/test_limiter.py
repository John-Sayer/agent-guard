"""Tests for the sliding-window limiter (no network, no real sleeping)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from agent_guard.limiter.core import Decision, SlidingWindowLimiter
from agent_guard.limiter.server import LimiterHandler, load_config


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeDay:
    def __init__(self, value: str = "2026-01-01") -> None:
        self.value = value

    def __call__(self) -> str:
        return self.value


class LimiterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_path = Path(self.temp.name) / "state.json"
        self.clock = FakeClock()
        self.day = FakeDay()

    def limiter(self) -> SlidingWindowLimiter:
        return SlidingWindowLimiter(
            self.state_path, clock=self.clock, today=self.day
        )

    def test_rpm_admits_burst_then_reports_wait(self) -> None:
        limiter = self.limiter()
        decisions = [limiter.acquire("alpha", rpm=3) for _ in range(3)]
        self.assertTrue(all(item.allowed for item in decisions))

        blocked = limiter.acquire("alpha", rpm=3)
        self.assertIsInstance(blocked, Decision)
        self.assertFalse(blocked.allowed)
        self.assertAlmostEqual(blocked.retry_after, 60.05, places=2)
        self.assertIn("3", blocked.reason)

    def test_window_slides_after_a_minute(self) -> None:
        limiter = self.limiter()
        for _ in range(2):
            self.assertTrue(limiter.acquire("alpha", rpm=2).allowed)

        self.clock.advance(30)
        blocked = limiter.acquire("alpha", rpm=2)
        self.assertFalse(blocked.allowed)
        self.assertAlmostEqual(blocked.retry_after, 30.05, places=2)

        self.clock.advance(30.1)
        self.assertTrue(limiter.acquire("alpha", rpm=2).allowed)

    def test_daily_cap_blocks_without_wait(self) -> None:
        limiter = self.limiter()
        self.assertTrue(limiter.acquire("alpha", daily=2).allowed)
        self.assertTrue(limiter.acquire("alpha", daily=2).allowed)

        blocked = limiter.acquire("alpha", daily=2)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.retry_after, 0.0)
        self.assertIn("每日上限", blocked.reason)

    def test_zero_daily_blocks_everything(self) -> None:
        limiter = self.limiter()
        self.assertFalse(limiter.acquire("alpha", daily=0).allowed)

    def test_zero_rpm_blocks_without_index_error(self) -> None:
        limiter = self.limiter()
        blocked = limiter.acquire("alpha", rpm=0)
        self.assertFalse(blocked.allowed)
        self.assertEqual(blocked.retry_after, 0.0)

    def test_providers_have_independent_windows(self) -> None:
        limiter = self.limiter()
        self.assertTrue(limiter.acquire("alpha", rpm=1).allowed)
        self.assertFalse(limiter.acquire("alpha", rpm=1).allowed)
        self.assertTrue(limiter.acquire("beta", rpm=1).allowed)

    def test_new_day_resets_the_daily_counter(self) -> None:
        limiter = self.limiter()
        self.assertTrue(limiter.acquire("alpha", daily=1).allowed)
        self.assertFalse(limiter.acquire("alpha", daily=1).allowed)

        self.day.value = "2026-01-02"
        self.assertTrue(limiter.acquire("alpha", daily=1).allowed)

    def test_state_is_persisted_between_instances(self) -> None:
        first = self.limiter()
        self.assertTrue(first.acquire("alpha", daily=3).allowed)
        self.assertTrue(first.acquire("alpha", daily=3).allowed)

        second = self.limiter()
        self.assertTrue(second.acquire("alpha", daily=3).allowed)
        self.assertFalse(second.acquire("alpha", daily=3).allowed)

    def test_corrupt_state_starts_fresh(self) -> None:
        self.state_path.write_text("{not json", encoding="utf-8")
        limiter = self.limiter()
        self.assertTrue(limiter.acquire("alpha", daily=1).allowed)

    def test_state_file_contains_no_request_content(self) -> None:
        limiter = self.limiter()
        limiter.acquire("alpha", rpm=1, daily=1)
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"date", "windows", "daily"})
        self.assertEqual(data["daily"], {"alpha": 1})


class RoutingTests(unittest.TestCase):
    def test_provider_root_maps_to_models(self) -> None:
        for rest in ("", "/", "/v1"):
            self.assertEqual(
                LimiterHandler._upstream_path("/v1", rest, ""), "/v1/models"
            )

    def test_client_v1_prefix_is_stripped(self) -> None:
        self.assertEqual(
            LimiterHandler._upstream_path(
                "/v1", "/v1/chat/completions", "stream=true"
            ),
            "/v1/chat/completions?stream=true",
        )

    def test_custom_path_is_preserved(self) -> None:
        self.assertEqual(
            LimiterHandler._upstream_path("/api", "/custom", ""),
            "/api/custom",
        )

    def test_example_config_is_valid(self) -> None:
        root = Path(__file__).resolve().parents[1]
        config = load_config(root / "config.example.json")
        self.assertIn("provider-a", config["providers"])
        self.assertEqual(config["host"], "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
