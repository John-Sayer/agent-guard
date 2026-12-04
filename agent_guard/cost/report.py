"""Estimate token cost from Codex-style run logs."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any

# Example rates in CNY per million tokens.  They are placeholders copied from
# the original personal script, not a quote from any vendor.  Replace them with
# the rates on your own bill, or pass --rates with a JSON file.
DEFAULT_RATES: dict[str, dict[str, float]] = {
    "off_peak": {"hit": 0.02, "miss": 1.0, "out": 4.0},
    "peak": {"hit": 0.04, "miss": 2.0, "out": 8.0},
}

USAGE_RE = re.compile(r'"usage"\s*:\s*(\{[^{}]*\})')


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0

    @property
    def miss_tokens(self) -> int:
        return max(0, self.input_tokens - self.cached_input_tokens)

    @property
    def hit_rate(self) -> float:
        return (
            100.0 * self.cached_input_tokens / self.input_tokens
            if self.input_tokens
            else 0.0
        )


@dataclass(frozen=True)
class RunUsage:
    name: str
    usage: Usage


@dataclass(frozen=True)
class CostEstimate:
    phase: str
    cost: float
    no_cache_cost: float
    saved_percent: float


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    return 0


def usage_from_mapping(mapping: Any, depth: int = 0) -> Usage | None:
    """Extract one usage object; returns None when no token fields exist.

    The usage object may be nested under ``usage`` or under a wrapper such as
    ``{"msg": {"usage": {...}}}``; search a few levels down.
    """
    if not isinstance(mapping, dict) or depth > 4:
        return None

    has_input = any(
        key in mapping
        for key in ("input_tokens", "cached_input_tokens", "cache_read_input_tokens")
    )
    has_output = "output_tokens" in mapping
    if has_input or has_output:
        cached = mapping.get("cached_input_tokens")
        if cached is None:
            cached = mapping.get("cache_read_input_tokens", 0)
        return Usage(
            input_tokens=_as_int(mapping.get("input_tokens")),
            cached_input_tokens=_as_int(cached),
            output_tokens=_as_int(mapping.get("output_tokens")),
        )

    for value in mapping.values():
        if isinstance(value, dict):
            found = usage_from_mapping(value, depth + 1)
            if found is not None:
                return found
    return None


def parse_usage_line(line: str) -> Usage | None:
    """Parse one JSONL line, falling back to a regex for truncated logs."""
    line = line.strip()
    if not line:
        return None
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        value = None
    if value is not None:
        return usage_from_mapping(value)
    match = USAGE_RE.search(line)
    if match:
        try:
            return usage_from_mapping(json.loads(match.group(1)))
        except json.JSONDecodeError:
            return None
    return None


def last_usage(events_path: Path) -> Usage | None:
    """Return the last usage object in a run's event log."""
    last = None
    try:
        with events_path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                found = parse_usage_line(line)
                if found is not None:
                    last = found
    except OSError:
        return None
    return last


def collect_runs(runs_dir: Path) -> tuple[list[RunUsage], int]:
    """Collect run subdirectories that contain ``events.jsonl``.

    Returns the rows and the number of run directories without usable usage.
    """
    rows: list[RunUsage] = []
    skipped = 0
    for entry in sorted(runs_dir.iterdir()):
        if not entry.is_dir():
            continue
        events = entry / "events.jsonl"
        if not events.is_file():
            continue
        found = last_usage(events)
        if found is None:
            skipped += 1
            continue
        rows.append(RunUsage(entry.name, found))
    return rows, skipped


def load_rates(path: Path | None) -> dict[str, dict[str, float]]:
    """Load phase rates from JSON, or return the built-in example rates."""
    if path is None:
        return DEFAULT_RATES
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ValueError(f"无法读取费率文件 {path}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"费率文件 {path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict) or not data:
        raise ValueError("费率文件必须是非空对象，形如 {\"peak\": {...}}。")
    rates: dict[str, dict[str, float]] = {}
    for phase, rule in data.items():
        if str(phase).startswith("_"):
            continue
        if not isinstance(rule, dict):
            raise ValueError(f"费率 {phase} 必须是对象。")
        parsed = {}
        for key in ("hit", "miss", "out"):
            value = rule.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"费率 {phase}.{key} 必须是数字。")
            if value < 0:
                raise ValueError(f"费率 {phase}.{key} 不能为负。")
            parsed[key] = float(value)
        rates[str(phase)] = parsed
    if not rates:
        raise ValueError("费率文件里没有有效阶段。")
    return rates


def estimate(usage: Usage, rates: dict[str, dict[str, float]]) -> list[CostEstimate]:
    """Compute cached and no-cache cost for every rate phase."""
    estimates = []
    for phase, rate in rates.items():
        cost = (
            usage.cached_input_tokens * rate["hit"]
            + usage.miss_tokens * rate["miss"]
            + usage.output_tokens * rate["out"]
        ) / 1_000_000
        no_cache = (
            usage.input_tokens * rate["miss"]
            + usage.output_tokens * rate["out"]
        ) / 1_000_000
        saved = 100.0 * (1 - cost / no_cache) if no_cache else 0.0
        estimates.append(CostEstimate(phase, cost, no_cache, saved))
    return estimates


def totals(rows: list[RunUsage]) -> Usage:
    return Usage(
        input_tokens=sum(row.usage.input_tokens for row in rows),
        cached_input_tokens=sum(row.usage.cached_input_tokens for row in rows),
        output_tokens=sum(row.usage.output_tokens for row in rows),
    )


def format_report(rows: list[RunUsage], rates: dict[str, dict[str, float]]) -> str:
    """Render the table used by the CLI."""
    lines = [
        f"{'run':<30}{'input':>13}{'cached':>13}{'hit%':>8}{'output':>12}"
    ]
    for row in rows:
        usage = row.usage
        lines.append(
            f"{row.name:<30}{usage.input_tokens:>13,}"
            f"{usage.cached_input_tokens:>13,}{usage.hit_rate:>7.1f}%"
            f"{usage.output_tokens:>12,}"
        )
    summary = totals(rows)
    lines.append("-" * 76)
    lines.append(
        f"{'合计':<30}{summary.input_tokens:>13,}"
        f"{summary.cached_input_tokens:>13,}{summary.hit_rate:>7.1f}%"
        f"{summary.output_tokens:>12,}"
    )
    lines.append("")
    for item in estimate(summary, rates):
        lines.append(
            f"[{item.phase}] 估算成本 {item.cost:,.4f} 元；"
            f"若无缓存 {item.no_cache_cost:,.4f} 元；"
            f"缓存省下 {item.saved_percent:.1f}%"
        )
    return "\n".join(lines)


def append_ledger(
    path: Path,
    rows: list[RunUsage],
    rates: dict[str, dict[str, float]],
) -> int:
    """Append new runs to a CSV ledger, deduplicated by run name."""
    phases = list(rates)
    fieldnames = [
        "run",
        "input_tokens",
        "cached_input_tokens",
        "miss_tokens",
        "hit_rate",
        "output_tokens",
        *[f"cost_{phase}_yuan" for phase in phases],
    ]
    existing: set[str] = set()
    write_header = not path.exists() or path.stat().st_size == 0
    if not write_header:
        with path.open(encoding="utf-8", newline="") as stream:
            existing = {
                row.get("run", "")
                for row in csv.DictReader(stream)
            }

    added = 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        if write_header:
            writer.writeheader()
        for row in rows:
            if row.name in existing:
                continue
            usage = row.usage
            record: dict[str, Any] = {
                "run": row.name,
                "input_tokens": usage.input_tokens,
                "cached_input_tokens": usage.cached_input_tokens,
                "miss_tokens": usage.miss_tokens,
                "hit_rate": f"{usage.hit_rate:.2f}",
                "output_tokens": usage.output_tokens,
            }
            for item in estimate(usage, rates):
                record[f"cost_{item.phase}_yuan"] = f"{item.cost:.6f}"
            writer.writerow(record)
            existing.add(row.name)
            added += 1
    return added


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "runs",
        nargs="?",
        default="runs",
        help="包含各 run 子目录的目录（默认：runs）",
    )
    parser.add_argument("--ledger", help="追加写入的 CSV 台账路径")
    parser.add_argument("--rates", help="费率 JSON 文件；省略则用内置示例费率")
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读 JSON，而不是表格",
    )


def run(args: argparse.Namespace) -> int:
    runs_dir = Path(args.runs).expanduser()
    if not runs_dir.is_dir():
        print(f"目录不存在：{runs_dir}")
        return 2
    try:
        rates = load_rates(Path(args.rates).expanduser() if args.rates else None)
    except ValueError as exc:
        print(f"费率错误：{exc}")
        return 2

    rows, skipped = collect_runs(runs_dir)
    if args.json:
        payload = {
            "runs": [
                {
                    "name": row.name,
                    "input_tokens": row.usage.input_tokens,
                    "cached_input_tokens": row.usage.cached_input_tokens,
                    "miss_tokens": row.usage.miss_tokens,
                    "output_tokens": row.usage.output_tokens,
                    "hit_rate": round(row.usage.hit_rate, 4),
                    "costs": {
                        item.phase: round(item.cost, 6)
                        for item in estimate(row.usage, rates)
                    },
                }
                for row in rows
            ],
            "totals": {
                "input_tokens": totals(rows).input_tokens,
                "cached_input_tokens": totals(rows).cached_input_tokens,
                "output_tokens": totals(rows).output_tokens,
                "hit_rate": round(totals(rows).hit_rate, 4),
            },
            "skipped_runs": skipped,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_report(rows, rates))
        if skipped:
            print(f"\n跳过 {skipped} 个没有 usage 的 run。")
        print(
            "\n注：费率是示例占位值，不是供应商报价；请用 --rates 换成你的账单费率。"
        )

    if args.ledger:
        added = append_ledger(Path(args.ledger).expanduser(), rows, rates)
        print(f"台账：新增 {added} 条 → {args.ledger}")
    return 0
