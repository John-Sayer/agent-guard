"""Tests for usage parsing, cost estimation, and the CSV ledger."""

from __future__ import annotations

import csv
import json
from pathlib import Path
import tempfile
import unittest

from agent_guard.cost.report import (
    DEFAULT_RATES,
    Usage,
    append_ledger,
    collect_runs,
    estimate,
    last_usage,
    load_rates,
    parse_usage_line,
)


class UsageParsingTests(unittest.TestCase):
    def test_flat_usage_line(self) -> None:
        line = json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "output_tokens": 200,
                },
            }
        )
        usage = parse_usage_line(line)
        self.assertEqual(usage, Usage(1000, 400, 200))

    def test_nested_usage_mapping(self) -> None:
        usage = parse_usage_line(
            '{"msg": {"usage": {"input_tokens": 10, "output_tokens": 2}}}'
        )
        self.assertEqual(usage, Usage(10, 0, 2))

    def test_alternate_cache_field_name(self) -> None:
        usage = parse_usage_line(
            '{"usage": {"input_tokens": 10, "cache_read_input_tokens": 7,'
            ' "output_tokens": 2}}'
        )
        self.assertEqual(usage, Usage(10, 7, 2))

    def test_regex_fallback_for_truncated_wrapper(self) -> None:
        line = (
            "prefix \"usage\": {\"input_tokens\": 5,"
            " \"cached_input_tokens\": 1, \"output_tokens\": 2}"
        )
        self.assertEqual(parse_usage_line(line), Usage(5, 1, 2))

    def test_non_usage_lines_return_none(self) -> None:
        self.assertIsNone(parse_usage_line(""))
        self.assertIsNone(parse_usage_line('{"type": "turn.started"}'))
        self.assertIsNone(parse_usage_line("plain text"))

    def test_cached_never_exceeds_input_in_miss_count(self) -> None:
        self.assertEqual(Usage(10, 99, 0).miss_tokens, 0)
        self.assertEqual(Usage(10, 4, 0).miss_tokens, 6)

    def test_last_usage_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "events.jsonl"
            path.write_text(
                "\n".join(
                    [
                        '{"usage": {"input_tokens": 1, "output_tokens": 1}}',
                        '{"usage": {"input_tokens": 9, "output_tokens": 3}}',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(last_usage(path), Usage(9, 0, 3))


class CostTests(unittest.TestCase):
    def test_estimate_with_example_rates(self) -> None:
        usage = Usage(1_000_000, 250_000, 500_000)
        by_phase = {item.phase: item for item in estimate(usage, DEFAULT_RATES)}

        self.assertAlmostEqual(by_phase["off_peak"].cost, 2.755, places=6)
        self.assertAlmostEqual(by_phase["off_peak"].no_cache_cost, 3.0, places=6)
        self.assertAlmostEqual(
            by_phase["peak"].cost, 2.755 * 2, places=6
        )

    def test_zero_tokens_gives_zero_cost_and_zero_savings(self) -> None:
        item = estimate(Usage(), DEFAULT_RATES)[0]
        self.assertEqual(item.cost, 0.0)
        self.assertEqual(item.saved_percent, 0.0)

    def test_rates_file_ignores_comment_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rates.json"
            path.write_text(
                json.dumps(
                    {
                        "_comment": "replace with your bill",
                        "custom": {"hit": 1, "miss": 2, "out": 3},
                    }
                ),
                encoding="utf-8",
            )
            rates = load_rates(path)
            self.assertEqual(list(rates), ["custom"])

    def test_bad_rates_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rates.json"
            path.write_text('{"peak": {"hit": 1}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_rates(path)


class CollectAndLedgerTests(unittest.TestCase):
    def make_runs(self, root: Path) -> None:
        first = root / "run-a"
        first.mkdir()
        (first / "events.jsonl").write_text(
            "\n".join(
                [
                    '{"type": "turn.started"}',
                    '{"type": "turn.completed", "usage":'
                    ' {"input_tokens": 1000, "cached_input_tokens": 400,'
                    ' "output_tokens": 200}}',
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        second = root / "run-b"
        second.mkdir()
        (second / "events.jsonl").write_text(
            'garbage "usage": {"input_tokens": 2000,'
            ' "cached_input_tokens": 1000, "output_tokens": 500}\n',
            encoding="utf-8",
        )
        skipped = root / "run-c"
        skipped.mkdir()
        (skipped / "events.jsonl").write_text(
            '{"type": "turn.started"}\n', encoding="utf-8"
        )

    def test_collect_runs_aggregates_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "runs"
            root.mkdir()
            self.make_runs(root)
            rows, skipped = collect_runs(root)
            self.assertEqual([row.name for row in rows], ["run-a", "run-b"])
            self.assertEqual(skipped, 1)
            self.assertEqual(rows[0].usage, Usage(1000, 400, 200))
            self.assertEqual(rows[1].usage, Usage(2000, 1000, 500))

    def test_ledger_is_deduplicated_by_run_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "runs"
            root.mkdir()
            self.make_runs(root)
            rows, _ = collect_runs(root)
            ledger = Path(temp) / "ledger.csv"

            self.assertEqual(append_ledger(ledger, rows, DEFAULT_RATES), 2)
            self.assertEqual(append_ledger(ledger, rows, DEFAULT_RATES), 0)

            with ledger.open(encoding="utf-8", newline="") as stream:
                records = list(csv.DictReader(stream))
            self.assertEqual(len(records), 2)
            self.assertEqual(
                [record["run"] for record in records], ["run-a", "run-b"]
            )
            self.assertIn("cost_off_peak_yuan", records[0])
            self.assertIn("cost_peak_yuan", records[0])


if __name__ == "__main__":
    unittest.main()
