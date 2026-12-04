#!/usr/bin/env python3
"""Synthetic agent event stream for demos and manual checks.

It never calls a network or a model.  It prints one Codex-style JSON event per
line and, with ``--run-dir``, also writes ``events.jsonl`` there so the cost
report can be exercised.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commands", type=int, default=5)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--input-tokens", type=int, default=120_000)
    parser.add_argument("--cached-input-tokens", type=int, default=80_000)
    parser.add_argument("--output-tokens", type=int, default=6_000)
    args = parser.parse_args()

    stream = None
    if args.run_dir:
        args.run_dir.mkdir(parents=True, exist_ok=True)
        stream = (args.run_dir / "events.jsonl").open("w", encoding="utf-8")

    def emit(event: dict) -> None:
        line = json.dumps(event, ensure_ascii=False)
        print(line, flush=True)
        if stream is not None:
            stream.write(line + "\n")
            stream.flush()

    try:
        for index in range(args.commands):
            time.sleep(args.interval)
            emit(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": f"echo step-{index + 1}",
                        "exit_code": 0,
                        "aggregated_output": "ok",
                    },
                }
            )
        emit(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": args.input_tokens,
                    "cached_input_tokens": args.cached_input_tokens,
                    "output_tokens": args.output_tokens,
                },
            }
        )
    finally:
        if stream is not None:
            stream.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
