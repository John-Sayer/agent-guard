# agent-guard

给 AI 编程代理用的三个本地护栏工具，放在一个包里：

| 工具 | 解决的问题 | 形态 |
|---|---|---|
| `limiter` | 多个客户端共用免费额度时，请求发得太快被上游封禁 | 本地 HTTP 转发代理，按渠道做 60 秒滑动窗口限速和每日上限 |
| `guard` | 代理陷入死循环、反复改同一处、单次任务跑几个小时烧额度 | 子进程监督器，按命令数、时长、重复失败止损 |
| `cost` | 月底不知道钱花在哪个 run、缓存到底省了多少 | 读取 run 日志，统计 token、缓存命中率和估算成本 |

三个工具都不内置模型调用，也不读取或保存密钥；`limiter` 只转发客户端发来的请求，不记录请求或回复内容；`guard` 只监督进程；`cost` 只读本地日志。

[English README](README.en.md)

## 目录

```
agent_guard/
  limiter/core.py        限速算法（纯逻辑，可单测）
  limiter/server.py      本地转发代理
  guard/limits.py        预算阈值与重复失败判定（纯逻辑）
  guard/supervisor.py    子进程监督与止损
  cost/report.py         日志解析、成本计算、CSV 台账
examples/fake_agent.py   合成事件流，用于演示和手工验证
tests/                   单元测试，全部使用合成数据
tools/check_repo.py      发布前检查密钥、个人路径、私有词
config.example.json      限速代理配置模板
rates.example.json       费率模板（占位值，不是报价）
```

## 安装

要求 Python 3.10 或更高版本，没有第三方依赖。

直接用：

```bash
git clone <this-repo>
cd agent-guard
python -m agent_guard --help
```

或者安装成命令：

```bash
python -m pip install -e .
agent-guard --help
```

下面所有示例都写成 `python -m agent_guard ...`，安装后也可以把前缀换成 `agent-guard`。

## 一、limiter：按渠道限速的本地代理

### 它做什么

客户端把 OpenAI 兼容的 base URL 指向本服务：

```
http://127.0.0.1:8899/<provider>/v1
```

代理按第一段路径选择渠道，先检查该渠道的限额，再把请求转发到配置里的 `base`。响应原样回传，包括 SSE 流式输出。只记录时间、渠道、路径、状态码到 `usage.jsonl`，不记录请求体或回复。

### 配置

复制模板并改成自己的渠道：

```bash
cp config.example.json limits.json
```

`config.example.json` 里的地址和额度都是占位值，必须替换。最小配置：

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

字段：

| 字段 | 含义 |
|---|---|
| `host` | 监听地址，默认 `127.0.0.1`。不要改成 `0.0.0.0` 暴露到局域网 |
| `port` | 监听端口，默认 `8899` |
| `state_file` | 计数状态文件，相对配置文件所在目录 |
| `usage_log` | 请求日志，相对配置文件所在目录 |
| `providers.<name>.base` | 上游 OpenAI 兼容接口的根地址，通常以 `/v1` 结尾 |
| `providers.<name>.rpm` | 每 60 秒最多放行多少个请求；`null` 表示不限；`0` 表示全部拒绝 |
| `providers.<name>.daily` | 每个自然日最多放行多少个请求；`null` 表示不限；`0` 表示全部拒绝 |

`limits.json`、`state.json`、`usage.jsonl` 已在 `.gitignore` 里，不会被误提交。

### 启动和自检

```bash
python -m agent_guard limiter --config limits.json --check
python -m agent_guard limiter --config limits.json
```

`--check` 只校验配置并打印摘要，不启动服务。启动后：

```bash
curl http://127.0.0.1:8899/health
```

返回当前进程内的窗口计数和每日计数。计数跨重启保留在 `state.json`；跨自然日自动清零。

### 客户端接入

以某个客户端为例，把 base URL 改成：

```
http://127.0.0.1:8899/my-provider/v1
```

API key 仍然填上游的真实 key。代理会把客户端的 `Authorization`、`Content-Type`、`Accept`、`User-Agent` 等请求头原样转发，不保存、不替换密钥。

路径规则：

| 客户端请求 | 转发到 |
|---|---|
| `/<provider>`、`/<provider>/`、`/<provider>/v1` | `<base>/models` |
| `/<provider>/v1/chat/completions` | `<base>/chat/completions` |
| 其他 `/<provider>/...` | `<base>/...`，保留查询字符串 |

### 限速行为

- 窗口是 60 秒滑动窗口，不是固定分钟边界；放行时间戳保留在内存和 `state.json`。
- 窗口满了以后，代理会等最老的一次请求滑出窗口，再重试一次（最多约 60 秒）。并发下可能被别人抢先，此时返回 `429`。
- 每日上限按本地日期计数，超限直接 `429`，响应带 `Retry-After`（如果能算出等待时间）。
- 每次放行都在请求上游之前计数；上游失败、超时、客户端取消都不会退还额度。这是有意的保守做法。
- 如果 `rpm` 和 `daily` 同时设置，两个条件都要满足。

## 二、guard：死循环和超长执行止损

### 它做什么

`guard` 启动一个子进程，读取它的事件流，累计命令数和运行时长。达到任一预算，或识别出“源码没变、同一命令反复报同一个错”，就结束**自己启动的**进程树，写入止损记录，返回退出码 `124`。

它不修改子进程的认证、不调用模型、不自动重试。

### 事件格式

默认从子进程 stdout 逐行读取 JSON；也可以用 `--events` 指定一个 JSONL 文件，让子进程自己追加。支持的最小事件集：

```json
{"type":"item.completed","item":{"type":"command_execution","command":"pytest -q","exit_code":1,"aggregated_output":"..."}}
{"type":"turn.completed","usage":{"input_tokens":120000,"cached_input_tokens":80000,"output_tokens":6000}}
```

- `item.completed` + `item.type == "command_execution"` 才算一条命令。
- `exit_code` 非 0 且输出里出现编译器/Shell 诊断（`error CS####`、`MSB####`、`NETSDK####`、`ParserError`、`not recognized`、`无法将...识别` 等）时，才进入重复失败判定。
- `turn.completed` / `turn.failed` 是终态；`usage` 可选，会累计到任务账本。
- 事件文件从本次启动开始读；请每次用新文件，不要复用上一轮的日志。

### 用法

```bash
python -m agent_guard guard \
  --cwd . \
  --prompt-file task.md \
  --events .agent-run/events.jsonl \
  --max-commands 200 \
  --max-minutes 30 \
  -- my-agent --json --cwd . -
```

说明：

- `--` 之后是要监督的命令，原样传给 `subprocess`，不经过 Shell。
- `--prompt-file` 可选；给了就把文件内容写入子进程 stdin。
- `--events` 可选；省略时解析子进程 stdout。
- `--cwd` 是子进程工作目录，也用于默认任务身份和 Git 指纹。
- 所有选项要写在 `--` 前面。

不联网的演示：

```bash
python -m agent_guard guard --task-id demo-1 --max-commands 3 -- \
  python examples/fake_agent.py --commands 10 --interval 0.1
```

合成代理会输出 10 条命令事件，监督器在第 3 条后止损，退出码 `124`，并在 `~/.agent-guard/guarded-runs/<id>/` 留下 `receipt.json` 和 `needs-attention.json`。

### 预算

| 参数 | 默认值 | 含义 |
|---|---:|---|
| `--max-commands` | 400 | 单次运行最多命令数 |
| `--task-max-commands` | 800 | 同一任务累计最多命令数 |
| `--max-minutes` | 60 | 单次运行最多分钟数 |
| `--task-max-minutes` | 120 | 同一任务累计最多分钟数 |
| `--repeat-failures` | 3 | 同一失败重复几次后止损 |

阈值是包含边界的：达到即停。把任一预算调到默认值以上，必须用 `--budget-reason` 写明依据；这条规则是给“代理自己给自己加预算”设的闸。

止损原因会写进 `receipt.json` 的 `stop_reason`：

- `run_command_budget`
- `task_command_budget`
- `run_time_budget`
- `task_time_budget`
- `repeated_failure_without_source_change`

### 任务账本与恢复

- 默认状态目录：`~/.agent-guard`；可用 `--state-dir` 或环境变量 `AGENT_GUARD_HOME` 覆盖。
- 任务身份默认取 `--cwd` 的规范化路径；需要把同一业务任务固定在一起时，用 `--task-id`。
- `guard-state/<key>.json` 保存累计命令数、累计时长、最近失败、上次进程信息。
- 上一轮状态是 `stopped`、`supervisor-error`、`running` 时，直接重跑会被拒绝；核对检查点后，用 `--replan-note` 写明新证据或新方案再继续。继续时失败计数重置，命令数和时长继续累计。
- 同一任务有文件锁，避免两个监督器同时改账。
- 想彻底重来，删除对应的 `guard-state/<key>.json`。这会丢掉累计预算，属于人工决定。

### 退出码

| 退出码 | 含义 |
|---:|---|
| `0` | 子进程成功退出，且收到 `turn.completed` |
| 子进程原码 | 子进程自己失败退出 |
| `124` | 被监督器止损 |
| `2` | 参数、配置、账本或前置检查失败 |

### 平台

- Windows：用 `taskkill /T /F` 结束进程树，用 `msvcrt` 做任务锁，用 `kernel32` 查询进程创建时间。
- Linux/macOS：子进程在新会话中启动，用 `killpg` 结束进程组，用 `flock` 做任务锁；Linux 上从 `/proc` 读取进程启动时间，其他平台只检查存活，判断更保守。
- 重复失败判定需要 `git`；不是 Git 仓库时只按命令数和时长止损。

## 三、cost：token 与成本报表

### 它做什么

扫描一个 `runs` 目录，每个子目录视为一次 run，读取 `events.jsonl` 里最后一个 `usage` 对象，汇总输入、缓存命中、输出 token，并按配置的费率估算成本。

目录结构：

```
runs/
  run-20261205-a/
    events.jsonl
  run-20261205-b/
    events.jsonl
```

`usage` 里认识的字段：

- `input_tokens`
- `cached_input_tokens`（也接受 `cache_read_input_tokens`）
- `output_tokens`

### 用法

```bash
python -m agent_guard cost runs
python -m agent_guard cost runs --rates rates.json
python -m agent_guard cost runs --ledger runs/ledger.csv
python -m agent_guard cost runs --json
```

`--ledger` 会按 run 名去重，把新 run 追加进 CSV，并给每个费率阶段写一列成本。表头只写一次。

没有真实日志时，用合成数据演示：

```bash
python examples/fake_agent.py --run-dir demo-runs/run-1 --commands 2
python examples/fake_agent.py --run-dir demo-runs/run-2 --commands 4
python -m agent_guard cost demo-runs
```

### 费率

内置费率只是占位示例，单位是“元 / 百万 token”，不是任何供应商的报价：

```json
{
  "_comment": "换成自己的账单费率",
  "off_peak": {"hit": 0.02, "miss": 1.0, "out": 4.0},
  "peak":     {"hit": 0.04, "miss": 2.0, "out": 8.0}
}
```

- `hit`：缓存命中的输入 token 单价。
- `miss`：未命中缓存的输入 token 单价。
- `out`：输出 token 单价。
- 阶段名可以自定义；以 `_` 开头的键会被忽略，可用来写注释。
- 内置值和 `rates.example.json` 都只是结构示例，请按自己的账单改。

成本算法：

```
成本 = (cached × hit + (input - cached) × miss + output × out) / 1,000,000
无缓存成本 = (input × miss + output × out) / 1,000,000
缓存节省比例 = 1 - 成本 / 无缓存成本
```

如果 `cached > input`，未命中 token 按 0 计，不产生负数。

### 解析细节

- 优先把整行当 JSON 解析，取最后一个含 token 字段的 `usage`。
- 整行不是合法 JSON 时，退回正则匹配一个扁平的 `"usage": {...}`，用于日志被截断的情况。
- 没有 `usage` 的 run 会计入“跳过”，不影响合计。
- run 名取子目录名，台账按它去重。

## 测试与自检

全部使用合成数据，不访问网络，不需要 API key：

```bash
python -m unittest discover -s tests -v
python tools/check_repo.py
```

逐个文件做语法检查：

```bash
python -m compileall -q agent_guard tests examples tools
```

`compileall` 等价于对每个文件跑 `py_compile`，在 PowerShell 里也不用担心通配符展开。

`check_repo.py` 会扫描密钥、用户目录一类本机路径、二进制和大文件。要检查私有词，在 `tools/` 或 `CHECK_REPO_LOCAL_DIR` 指向的目录放 `private_patterns.local.txt` 和 `terms.local.txt`；这两个文件不会被扫描，也在 `.gitignore` 里。

## 已知限制

### limiter

- 限的是**请求数**，不是 token 数。一个请求带 10 万 token 和带 1 千 token 算一次。
- 计数只在单个代理进程内有效；不要用多个进程共享同一个 `state.json`，没有跨进程锁。
- 不读取上游返回的配额头，也不根据上游 `429` 自动降速；上游限流和本地限流是两套。
- 窗口满时最多阻塞约 60 秒再重试一次；客户端自己的超时可能先到。
- 只监听本机，没有认证。不要把它暴露到公网或不可信局域网。
- 转发时不改请求体、不压缩、不重写 SSE；只负责限速和透传。

### guard

- 预算只对**事件流里报告的命令**生效。代理不报告命令，就数不到。
- 重复失败判定依赖输出里出现已知诊断模式，且工作目录是 Git 仓库、源码确实没变。模式覆盖 C#/MSBuild/.NET、PowerShell 和部分中文报错，不覆盖所有语言。
- 止损是“停止继续烧”，不是沙箱：达到阈值前的操作已经发生，可能留下半成品文件。
- 结束进程树用平台能力；如果子进程主动脱离进程组，可能漏杀。
- 不自动重试，也不判断“重试是否安全”。
- 任务账本是本地 JSON，损坏时会明确报错而不是清零；需要人工修复或删除。
- 命令参数会写进 `plan.json`；不要把密钥直接放在命令行里。

### cost

- 每个 run 只取最后一个 `usage`，不累加同一 run 的多次 turn。按“最终累计值”设计，适合一次性 run 日志。
- 缓存命中率的定义是 `cached_input_tokens / input_tokens`；不同供应商的字段语义可能不同。
- 费率是手工配置的估算值，不含折扣、阶梯价、汇率和退款。
- 正则回退只支持扁平的 `usage` 对象。

## 发布前检查

- 仓库不包含任何 API key、账号额度、到期日、内部端点或私有模型白名单。配置和费率都是占位模板。
- 发布前请跑 `python tools/check_repo.py`，并确认 `limits.json`、`state.json`、`usage.jsonl`、`ledger.csv` 没有被 `git add`。

## 许可

Apache License 2.0，见 [LICENSE](LICENSE)。依赖和商标说明见 [NOTICE](NOTICE)。
