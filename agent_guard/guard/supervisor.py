"""Supervise an agent command and stop it when a budget is exhausted.

The supervisor watches an event stream in the Codex ``--json`` style: one JSON
object per line, with ``item.completed`` events for command executions and a
final ``turn.completed`` / ``turn.failed`` event that may carry ``usage``.

Events are read either from the child's stdout or, with ``--events``, from a
JSONL file that the child appends to.  The child's stdout is always echoed.

The supervisor owns only the process it started.  On Windows it stops the
whole tree with ``taskkill /T``; on POSIX it starts the child in a new session
and kills the process group.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

from agent_guard import __version__

from .limits import DEFAULTS, EventTail, FailureTracker, evaluate_budget


# -- small file/task helpers -------------------------------------------


def save_json(path: Path, value: dict) -> None:
    """Atomically replace a state file owned by this task."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(temp, path)


def load_json(path: Path) -> dict:
    """Read an existing ledger; a corrupt ledger is an error, not a reset."""
    return json.loads(path.read_text("utf-8-sig")) if path.exists() else {}


def task_identity(cwd: Path, explicit: str | None) -> tuple[str, str]:
    """Derive a stable key from an explicit task id or the workspace path."""
    identity = (
        "id:" + explicit.strip()
        if explicit
        else "workspace:" + str(cwd.resolve()).casefold()
    )
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return key, identity


@contextlib.contextmanager
def task_lock(path: Path):
    """Prevent two supervisors from changing the same task ledger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if path.stat().st_size == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("同一任务正在执行，禁止重复派发。") from exc
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("同一任务正在执行，禁止重复派发。") from exc
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def workspace_fingerprint(cwd: Path) -> str | None:
    """Hash the Git state so repeated failures can be compared.

    Only the digest leaves this function; source content is never stored or
    printed.  Untracked files contribute their size and mtime, not content.
    """
    git = shutil.which("git")
    if git is None:
        return None
    prefix = [git, "-c", "safe.directory=" + cwd.as_posix(), "-C", str(cwd)]
    digest = hashlib.sha256()
    for args in (
        ["rev-parse", "HEAD"],
        ["diff", "--no-ext-diff", "--binary", "HEAD"],
        ["status", "--porcelain=v1", "-z", "--untracked-files=all"],
    ):
        try:
            result = subprocess.run(
                prefix + args,
                capture_output=True,
                timeout=15,
                creationflags=_no_window_flags(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode:
            return None
        digest.update(result.stdout)
        if args[0] == "status":
            for record in result.stdout.split(b"\0"):
                if not record.startswith(b"?? "):
                    continue
                candidate = cwd / os.fsdecode(record[3:])
                try:
                    if candidate.is_file():
                        info = candidate.stat()
                        digest.update(
                            str((info.st_size, info.st_mtime_ns)).encode()
                        )
                except OSError:
                    # The file disappeared between status and stat; the next
                    # fingerprint will reflect that.
                    continue
    return digest.hexdigest()


def process_identity(pid: int) -> dict | None:
    """Return the creation marker and liveness of a process.

    On Windows the creation time guards against PID reuse.  On POSIX the
    start time is read from ``/proc`` when available; otherwise only liveness
    is checked, which is deliberately conservative.
    """
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError as exc:
            raise OSError("无法查询前轮进程身份，停止而不重复派发。") from exc
        created = None
        try:
            fields = Path(f"/proc/{pid}/stat").read_text("utf-8").split()
            if len(fields) > 21:
                created = int(fields[21])
        except (OSError, ValueError):
            pass
        return {"created": created, "active": True}

    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
        ctypes.POINTER(wintypes.FILETIME)
    ] * 4
    kernel.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return None
        raise OSError("无法查询前轮进程身份，停止而不重复派发。")
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        code = wintypes.DWORD()
        if not kernel.GetProcessTimes(
            handle, *[ctypes.byref(item) for item in times]
        ):
            raise OSError("读取进程创建时间失败。")
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise OSError("读取进程状态失败。")
        return {
            "created": (times[0].dwHighDateTime << 32)
            | times[0].dwLowDateTime,
            "active": code.value == 259,
        }
    finally:
        kernel.CloseHandle(handle)


def stop_owned_tree(process: subprocess.Popen) -> None:
    """Stop the tree started by this supervisor, never by image name."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        taskkill = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32/taskkill.exe"
        )
        result = subprocess.run(
            [str(taskkill), "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            timeout=15,
            creationflags=_no_window_flags(),
        )
        if result.returncode and process.poll() is None:
            raise RuntimeError("本次执行器进程树未能停止，禁止自动重试。")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            process.kill()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("本次执行器进程树未能停止，禁止自动重试。") from exc


def _read_stdout(process: subprocess.Popen, output: queue.Queue) -> None:
    try:
        for line in process.stdout:
            output.put(line)
    finally:
        output.put(None)


def _write_stdin(process: subprocess.Popen, prompt: str) -> None:
    """Feed the prompt without blocking the supervisor loop."""
    try:
        if process.stdin is not None:
            process.stdin.write(prompt)
            process.stdin.close()
    except (BrokenPipeError, OSError, ValueError):
        pass


# -- supervisor --------------------------------------------------------


def supervise(
    command: list[str],
    cwd: Path,
    prompt: str | None,
    events_path: Path | None,
    state: dict,
    limits: dict,
    state_path: Path,
    work_dir: Path,
    replan_note: str | None,
) -> tuple[int, dict]:
    """Run one supervised attempt and persist its ledger/receipt."""
    start = time.monotonic()
    previous_seconds = float(state.get("elapsed_seconds", 0))
    previous_commands = int(state.get("commands", 0))
    run_commands = 0
    tail = EventTail() if events_path else None
    tracker = FailureTracker(
        {} if replan_note else state.get("failures", {}),
        limits["repeat_failures"],
    )
    stop_reason = None
    usage = None
    terminal = None
    output: queue.Queue = queue.Queue()

    state.update(
        {
            "status": "running",
            "guard_version": __version__,
            "replan_note": replan_note,
            "limits": limits,
            "events": str(events_path) if events_path else None,
            "saved_commands": 0,
        }
    )
    state.pop("stop_reason", None)
    state.pop("usage_unavailable_for_interrupted_run", None)
    save_json(state_path, state)

    def handle_event(event: object) -> None:
        nonlocal terminal, usage, run_commands, stop_reason
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind in ("turn.completed", "turn.failed"):
            terminal = kind
            if isinstance(event.get("usage"), dict):
                usage = event["usage"]
        item = event.get("item")
        if kind != "item.completed" or not isinstance(item, dict):
            return
        if item.get("type") != "command_execution":
            return
        run_commands += 1
        fingerprint = (
            workspace_fingerprint(cwd)
            if item.get("exit_code") not in (0, None)
            else None
        )
        if tracker.observe(item, fingerprint):
            stop_reason = "repeated_failure_without_source_change"

    error_path = work_dir / "supervisor-stderr.log"
    popen_kwargs: dict = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": None,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = _no_window_flags()
    else:
        popen_kwargs["start_new_session"] = True

    with error_path.open("xb") as error:
        popen_kwargs["stderr"] = error
        try:
            process = subprocess.Popen(command, **popen_kwargs)
        except BaseException:
            state["status"] = "supervisor-error"
            save_json(state_path, state)
            raise
        try:
            state["producer_pid"] = process.pid
            state["producer_identity"] = process_identity(process.pid)
            save_json(state_path, state)
        except BaseException:
            state["status"] = "supervisor-error"
            save_json(state_path, state)
            stop_owned_tree(process)
            raise

        worker = threading.Thread(
            target=_read_stdout, args=(process, output), daemon=True
        )
        worker.start()

        if prompt is not None:
            threading.Thread(
                target=_write_stdin,
                args=(process, prompt),
                daemon=True,
            ).start()

        code = 0
        try:
            while True:
                worker.join(timeout=0.2)
                while True:
                    try:
                        line = output.get_nowait()
                    except queue.Empty:
                        break
                    if line is None:
                        continue
                    print(line, end="", flush=True)
                    if tail is None:
                        try:
                            handle_event(json.loads(line))
                        except ValueError:
                            pass

                if tail is not None:
                    for event in tail.read(events_path):
                        handle_event(event)

                elapsed = time.monotonic() - start
                task_commands = previous_commands + run_commands
                task_seconds = previous_seconds + elapsed
                state.update(
                    {
                        "commands": task_commands,
                        "elapsed_seconds": task_seconds,
                        "failures": tracker.failures,
                        "run": str(events_path.parent) if events_path else None,
                    }
                )
                stop_reason = stop_reason or evaluate_budget(
                    run_commands,
                    task_commands,
                    elapsed,
                    task_seconds,
                    limits,
                )
                if stop_reason:
                    state["status"] = "stopped"
                    state["stop_reason"] = stop_reason
                    state["usage_unavailable_for_interrupted_run"] = usage is None
                    save_json(state_path, state)
                    save_json(work_dir / "needs-attention.json", state)
                    stop_owned_tree(process)
                    code = 124
                    break
                if process.poll() is not None and not worker.is_alive():
                    code = process.returncode
                    state["status"] = (
                        "execution-completed"
                        if code == 0 and terminal == "turn.completed"
                        else "failed"
                    )
                    break
                if run_commands != state.get("saved_commands"):
                    state["saved_commands"] = run_commands
                    save_json(state_path, state)
        except BaseException:
            state["status"] = "supervisor-error"
            save_json(state_path, state)
            if stop_reason is None:
                stop_owned_tree(process)
            raise
        finally:
            worker.join(timeout=2)
            if not worker.is_alive() and process.stdout is not None:
                process.stdout.close()

    state["terminal"] = terminal
    state["last_usage"] = usage
    state["elapsed_seconds"] = previous_seconds + (time.monotonic() - start)
    state["exitCode"] = code
    state["attempts"] = int(state.get("attempts", 0)) + 1
    if usage:
        totals = state.setdefault("usage_totals", {})
        for key, value in usage.items():
            if isinstance(value, int) and not isinstance(value, bool):
                totals[key] = int(totals.get(key, 0)) + value
    save_json(state_path, state)
    save_json(work_dir / "receipt.json", state)
    return code, state


# -- command line ------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cwd", default=".", help="被监督命令的工作目录")
    parser.add_argument("--prompt-file", help="把该文件内容从标准输入交给子进程")
    parser.add_argument("--task-id", help="任务身份；默认按 --cwd 归组")
    parser.add_argument(
        "--replan-note",
        help="上轮被止损或异常后，说明新证据/新方案才允许继续",
    )
    parser.add_argument(
        "--budget-reason",
        help="把任一预算提高到默认值以上时必须给出依据",
    )
    parser.add_argument(
        "--events",
        help="子进程追加写入的 JSONL 事件文件；省略则解析子进程 stdout",
    )
    parser.add_argument(
        "--state-dir",
        help="状态目录（默认：~/.agent-guard，可用 AGENT_GUARD_HOME 覆盖）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不启动子进程")
    for key, value in DEFAULTS.items():
        parser.add_argument(
            "--" + key.replace("_", "-"),
            type=int,
            default=value,
            dest=key,
        )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="放在 -- 之后：要监督的命令及参数",
    )


def run(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        raise ValueError(f"--cwd 不是目录：{cwd}")

    prompt = None
    prompt_file = None
    if args.prompt_file:
        prompt_file = Path(args.prompt_file).expanduser()
        if not prompt_file.is_file():
            raise ValueError(f"--prompt-file 不存在：{prompt_file}")
        prompt = prompt_file.read_text("utf-8-sig")

    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise ValueError("必须用 -- 传入要监督的命令。")

    limits = {key: getattr(args, key) for key in DEFAULTS}
    if any(value < 1 for value in limits.values()):
        raise ValueError("预算必须为正整数。")
    if any(limits[key] > DEFAULTS[key] for key in limits) and not args.budget_reason:
        raise ValueError("提高预算须用 --budget-reason 记录依据，不增加用户审批。")

    home = Path(
        args.state_dir
        or os.environ.get("AGENT_GUARD_HOME")
        or (Path.home() / ".agent-guard")
    ).expanduser()
    key, identity = task_identity(cwd, args.task_id)
    state_path = home / "guard-state" / (key + ".json")
    events_path = Path(args.events).expanduser().resolve() if args.events else None

    plan = {
        "guard_version": __version__,
        "task_key": key,
        "identity": identity,
        "cwd": str(cwd),
        "command": command,
        "prompt_file": str(prompt_file) if prompt_file else None,
        "events": str(events_path) if events_path else None,
        "limits": limits,
        "budget_reason": args.budget_reason,
        "inferencePlanned": not args.dry_run,
    }
    if args.dry_run:
        plan["inferenceRequested"] = False
        plan["existing_commands"] = load_json(state_path).get("commands", 0)
        print(json.dumps(plan, ensure_ascii=False))
        return 0

    with task_lock(state_path.with_suffix(".lock")):
        state = load_json(state_path)
        if state.get("producer_pid") and state.get("producer_identity"):
            observed = process_identity(int(state["producer_pid"]))
            if (
                observed
                and observed["active"]
                and observed["created"]
                == state["producer_identity"].get("created")
            ):
                raise ValueError("前轮生产者仍在运行，禁止重叠派发。")
        if state.get("status") in ("stopped", "supervisor-error", "running") and (
            not args.replan_note
        ):
            raise ValueError(
                "上轮未正常收尾；核对检查点后，用 --replan-note 写明新证据或新方案。"
            )
        if int(state.get("commands", 0)) >= limits["task_max_commands"] or (
            float(state.get("elapsed_seconds", 0))
            >= limits["task_max_minutes"] * 60
        ):
            raise ValueError(
                "同一任务累计预算已用完；不得换提示词清零，"
                "需说明依据并显式提高对应预算。"
            )

        work_dir = home / "guarded-runs" / uuid.uuid4().hex
        work_dir.mkdir(parents=True)
        if prompt is not None:
            (work_dir / "task.txt").write_text(prompt, encoding="utf-8")
        plan["prompt_sha256"] = (
            hashlib.sha256(prompt.encode("utf-8")).hexdigest() if prompt else None
        )
        save_json(work_dir / "plan.json", plan)
        state.update(
            {
                "task_key": key,
                "identity": identity,
                "budget_reason": args.budget_reason,
            }
        )

        code, receipt = supervise(
            command,
            cwd,
            prompt,
            events_path,
            state,
            limits,
            state_path,
            work_dir,
            args.replan_note,
        )
        print(
            json.dumps(
                {
                    "receipt": str(work_dir / "receipt.json"),
                    "status": receipt["status"],
                    "exitCode": code,
                },
                ensure_ascii=False,
            )
        )
        return code
