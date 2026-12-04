# agent-guard

Three local guardrails for AI coding agents, shipped as one Python package:

| Tool | Problem it addresses | Form |
|---|---|---|
| `limiter` | Several clients share a free tier and get throttled upstream | Local HTTP proxy with a 60-second sliding request window and an optional daily cap per provider |
| `guard` | An agent loops, retries the same failing command, or runs for hours | Child-process supervisor with command, time, and repeated-failure budgets |
| `cost` | You cannot tell which run burned the budget or what caching saved | Reads run logs and reports tokens, cache hit rate, and estimated cost |

None of the tools contain built-in model calls, and none read or store API keys. `limiter` forwards client requests without logging bodies, `guard` supervises a process, and `cost` reads local files.

[中文说明](README.md)

## Layout

```
agent_guard/
  limiter/core.py        sliding-window logic (pure, unit-tested)
  limiter/server.py      forwarding proxy
  guard/limits.py        budgets and repeated-failure logic (pure)
  guard/supervisor.py    process supervision and stop handling
  cost/report.py         log parsing, cost math, CSV ledger
examples/fake_agent.py   synthetic event stream for demos
tests/                   unit tests, synthetic data only
tools/check_repo.py      pre-publish secret/path/term scan
config.example.json      limiter config template
rates.example.json       rate template (placeholder values)
```

## Install

Python 3.10+ and no third-party runtime dependencies.

```bash
git clone <this-repo>
cd agent-guard
python -m agent_guard --help
```

Or install the command:

```bash
python -m pip install -e .
agent-guard --help
```

Examples below use `python -m agent_guard`; after installation, `agent-guard` works the same way.

## 1. limiter

Point an OpenAI-compatible client at:

```
http://127.0.0.1:8899/<provider>/v1
```

The first path segment selects a provider. The proxy checks that provider's limits, then forwards to its configured `base` URL. Responses, including SSE streams, are relayed unchanged. Only time, provider, path, and status code go to `usage.jsonl`; request and response bodies are never logged.

### Configure

```bash
cp config.example.json limits.json
```

The addresses and quotas in the template are placeholders. Replace them.

```json
{
  "port": 8899,
  "providers": {
    "my-provider": {
      "base": "https://api.example.com/v1",
      "rpm": 20,
      "daily": 100
    }
  }
}
```

| Key | Meaning |
|---|---|
| `host` | Listen address, default `127.0.0.1`. Do not expose the proxy on `0.0.0.0` |
| `port` | Listen port, default `8899` |
| `state_file` | Counter state, relative to the config file |
| `usage_log` | Request log, relative to the config file |
| `providers.<name>.base` | Upstream OpenAI-compatible root URL, usually ending in `/v1` |
| `providers.<name>.rpm` | Requests admitted per 60-second window; `null` = unlimited, `0` = reject all |
| `providers.<name>.daily` | Requests admitted per local calendar day; `null` = unlimited, `0` = reject all |

`limits.json`, `state.json`, and `usage.jsonl` are ignored by Git.

### Run

```bash
python -m agent_guard limiter --config limits.json --check
python -m agent_guard limiter --config limits.json
curl http://127.0.0.1:8899/health
```

`--check` validates the file and prints a summary without listening. Counters survive restarts in `state.json` and reset when the local date changes.

### Client setup

Set the client base URL to `http://127.0.0.1:8899/my-provider/v1` and keep the real upstream API key in the client. The proxy forwards `Authorization`, `Content-Type`, `Accept`, `User-Agent`, and a few related headers as-is. It does not store or replace keys.

Routing:

| Client request | Forwarded to |
|---|---|
| `/<provider>`, `/<provider>/`, `/<provider>/v1` | `<base>/models` |
| `/<provider>/v1/chat/completions` | `<base>/chat/completions` |
| Any other `/<provider>/...` | `<base>/...`, query string preserved |

### Behaviour

- The window is a sliding 60 seconds, not a fixed clock minute. Timestamps live in memory and in `state.json`.
- When the window is full, the proxy waits for the oldest request to expire and retries once (up to about 60 seconds). A concurrent request may take the slot; otherwise the client gets `429`.
- The daily counter uses the local date. Over the cap, the proxy returns `429` with `Retry-After` when a wait can be computed.
- A request is counted before it goes upstream. Upstream failures and client cancellations do not refund the slot. This is deliberately conservative.
- If both `rpm` and `daily` are set, both must pass.

## 2. guard

`guard` starts a child process, reads its event stream, and counts commands and wall-clock time. When a budget is reached, or when the same command keeps failing with the same diagnostics while the Git state is unchanged, it stops the process tree it started, writes a receipt, and exits with `124`.

It does not touch authentication, call a model, or retry automatically.

### Event format

By default the guard reads one JSON object per line from the child's stdout. With `--events`, it tails a JSONL file instead.

```json
{"type":"item.completed","item":{"type":"command_execution","command":"pytest -q","exit_code":1,"aggregated_output":"..."}}
{"type":"turn.completed","usage":{"input_tokens":120000,"cached_input_tokens":80000,"output_tokens":6000}}
```

- Only `item.completed` with `item.type == "command_execution"` counts as a command.
- A non-zero `exit_code` enters failure tracking only when the output contains a recognised compiler or shell diagnostic.
- `turn.completed` / `turn.failed` are terminal; `usage` is optional and accumulates into the task ledger.
- The event file is read from the start of this attempt. Use a fresh file per run.

### Usage

```bash
python -m agent_guard guard \
  --cwd . \
  --prompt-file task.md \
  --events .agent-run/events.jsonl \
  --max-commands 200 \
  --max-minutes 30 \
  -- my-agent --json --cwd . -
```

- Everything after `--` is the command, passed to `subprocess` without a shell.
- `--prompt-file` is optional; its content is written to the child's stdin.
- `--events` is optional; without it, stdout is parsed.
- All options must come before `--`.

Offline demo:

```bash
python -m agent_guard guard --task-id demo-1 --max-commands 3 -- \
  python examples/fake_agent.py --commands 10 --interval 0.1
```

The synthetic agent emits 10 command events. The guard stops after the third, exits `124`, and leaves `receipt.json` plus `needs-attention.json` under `~/.agent-guard/guarded-runs/<id>/`.

### Budgets

| Flag | Default | Meaning |
|---|---:|---|
| `--max-commands` | 400 | Commands per attempt |
| `--task-max-commands` | 800 | Commands across the task |
| `--max-minutes` | 60 | Minutes per attempt |
| `--task-max-minutes` | 120 | Minutes across the task |
| `--repeat-failures` | 3 | Identical failures before stopping |

Limits are inclusive. Raising any budget above its default requires `--budget-reason`; the rule exists so an agent cannot quietly raise its own budget.

Stop reasons in `receipt.json`:

`run_command_budget`, `task_command_budget`, `run_time_budget`, `task_time_budget`, `repeated_failure_without_source_change`.

### Ledger and resume

- State directory: `~/.agent-guard` by default; override with `--state-dir` or `AGENT_GUARD_HOME`.
- Task identity: normalised `--cwd` by default; use `--task-id` to group a business task explicitly.
- `guard-state/<key>.json` stores cumulative commands, cumulative time, recent failures, and the previous producer PID.
- If the last status is `stopped`, `supervisor-error`, or `running`, a rerun is refused. After checking the receipt, pass `--replan-note` with new evidence or a new plan. Failure counts reset; command and time totals continue.
- A per-task file lock prevents two supervisors from updating the same ledger.
- Deleting `guard-state/<key>.json` resets the accumulated budgets. That is a human decision.

### Exit codes

| Code | Meaning |
|---:|---|
| `0` | Child exited successfully and emitted `turn.completed` |
| Child's code | Child failed on its own |
| `124` | Stopped by the guard |
| `2` | Bad arguments, config, ledger, or pre-flight check |

### Platforms

- Windows: `taskkill /T /F` for the tree, `msvcrt` for the lock, `kernel32` for process creation time.
- Linux/macOS: child starts in a new session, `killpg` stops the group, `flock` takes the lock. Linux reads process start time from `/proc`; other systems only check liveness, which is more conservative.
- Repeated-failure detection needs `git`. Outside a Git repository, only the command and time budgets apply.

## 3. cost

`cost` treats every subdirectory of a runs directory as one run, reads the last `usage` object in `events.jsonl`, and reports input, cached input, output, cache hit rate, and estimated cost.

```
runs/
  run-20261205-a/
    events.jsonl
  run-20261205-b/
    events.jsonl
```

Recognised fields: `input_tokens`, `cached_input_tokens` (or `cache_read_input_tokens`), `output_tokens`.

```bash
python -m agent_guard cost runs
python -m agent_guard cost runs --rates rates.json
python -m agent_guard cost runs --ledger runs/ledger.csv
python -m agent_guard cost runs --json
```

`--ledger` deduplicates by run name and appends new runs to a CSV, with one cost column per rate phase. The header is written once.

Offline demo:

```bash
python examples/fake_agent.py --run-dir demo-runs/run-1 --commands 2
python examples/fake_agent.py --run-dir demo-runs/run-2 --commands 4
python -m agent_guard cost demo-runs
```

### Rates

Built-in rates are placeholders in CNY per million tokens, not a vendor quote:

```json
{
  "_comment": "replace with your own bill",
  "off_peak": {"hit": 0.02, "miss": 1.0, "out": 4.0},
  "peak":     {"hit": 0.04, "miss": 2.0, "out": 8.0}
}
```

- `hit`: price of a cached input token.
- `miss`: price of an uncached input token.
- `out`: price of an output token.
- Phase names are free-form. Keys starting with `_` are ignored and can hold comments.
- Replace both the built-in values and `rates.example.json` with your own bill.

```
cost        = (cached × hit + (input - cached) × miss + output × out) / 1,000,000
no-cache    = (input × miss + output × out) / 1,000,000
saved       = 1 - cost / no-cache
```

If `cached > input`, miss tokens are clamped to zero; the result is never negative.

### Parsing

- Each line is parsed as JSON first; the last `usage` with token fields wins.
- If a line is not valid JSON, a regex extracts a flat `"usage": {...}` object, which helps with truncated logs.
- Runs without usage are counted as skipped and do not affect totals.
- Run names are directory names; the ledger deduplicates on that name.

## Tests

Synthetic data only, no network, no API keys:

```bash
python -m unittest discover -s tests -v
python tools/check_repo.py
python -m compileall -q agent_guard tests examples tools
```

`check_repo.py` scans for secrets, user-home paths, binary files, and oversized files. To check private terms, put `private_patterns.local.txt` and `terms.local.txt` in `tools/` or in `CHECK_REPO_LOCAL_DIR`. Those files are skipped by the scan and ignored by Git.

## Known limitations

### limiter

- Limits **requests**, not tokens. A 100k-token request and a 1k-token request both count once.
- Counters belong to one proxy process. Do not share a `state.json` between processes; there is no cross-process lock.
- It does not read upstream quota headers or back off on upstream `429`. Local and upstream limits are independent.
- When the window is full, a request may block for up to about 60 seconds before one retry; the client's own timeout may fire first.
- Localhost only and no authentication. Do not expose it to the internet or an untrusted LAN.
- It does not rewrite bodies, compress, or transform SSE; it rate-limits and relays.

### guard

- Budgets only see commands reported in the event stream. If the agent does not report them, they are not counted.
- Repeated-failure detection needs a known diagnostic pattern, a Git repository, and an unchanged source tree. Patterns cover C#/MSBuild/.NET, PowerShell, and some Chinese error text, not every language.
- Stopping prevents further spending; it is not a sandbox. Work done before the threshold may leave partial files.
- Process-tree termination uses platform facilities. A child that escapes its process group may survive.
- It never retries and never decides whether a retry is safe.
- The task ledger is local JSON. Corruption is reported, not reset. Fix or delete it manually.
- Command arguments are written to `plan.json`. Do not put secrets on the command line.

### cost

- Only the last `usage` per run is used; multiple turns in one run are not summed. This assumes a cumulative final value.
- Cache hit rate is `cached_input_tokens / input_tokens`; field semantics may differ between providers.
- Rates are manual estimates. Discounts, tiers, currency conversion, and refunds are out of scope.
- The regex fallback only handles flat `usage` objects.

## Pre-publish check

- The repository contains no API keys, account quotas, expiry dates, internal endpoints, or private model allowlists. Config and rates are placeholders.
- Before publishing, run `python tools/check_repo.py` and confirm that `limits.json`, `state.json`, `usage.jsonl`, and `ledger.csv` are not staged.

## License

Apache License 2.0. See [LICENSE](LICENSE). Dependency and trademark notes are in [NOTICE](NOTICE).
