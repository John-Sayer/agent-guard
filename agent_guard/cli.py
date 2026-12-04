"""Single entry point for the three tools."""

from __future__ import annotations

import argparse
import subprocess
import sys

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-guard",
        description="AI 编程代理的本地护栏：限速、执行止损、成本报表。",
    )
    parser.add_argument(
        "--version", action="version", version=f"agent-guard {__version__}"
    )
    sub = parser.add_subparsers(dest="tool", required=True)

    limiter_parser = sub.add_parser(
        "limiter", help="按渠道限速的本地 HTTP 转发代理"
    )
    from .limiter import server as limiter_server

    limiter_server.add_arguments(limiter_parser)

    guard_parser = sub.add_parser(
        "guard", help="按命令数/时长/重复失败止损的执行监督器"
    )
    from .guard import supervisor

    supervisor.add_arguments(guard_parser)

    cost_parser = sub.add_parser("cost", help="从 run 日志统计 token 与成本")
    from .cost import report

    report.add_arguments(cost_parser)
    return parser


def _ensure_utf8() -> None:
    """Make Chinese output readable when stdout is a pipe or legacy console."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8()
    args = build_parser().parse_args(argv)
    try:
        if args.tool == "limiter":
            from .limiter import server

            return server.run(args)
        if args.tool == "guard":
            from .guard import supervisor

            return supervisor.run(args)
        if args.tool == "cost":
            from .cost import report

            return report.run(args)
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"{args.tool} 失败：{exc}", file=sys.stderr)
        return 2
    return 2
