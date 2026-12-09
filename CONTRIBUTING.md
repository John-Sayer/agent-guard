# 贡献指南

## 报告问题

在 Issue 中说明：

- Python 版本和操作系统；
- 用的是 `limiter`、`guard` 还是 `cost`；
- 最小配置和复现步骤；删除真实端点、API key、额度和任务日志；
- 期望结果、实际结果和相关日志。

不要提交 `limits.json`、`state.json`、`usage.jsonl`、`rates.json`、`ledger.csv` 或 `.agent-guard/` 里的运行数据。

## 提交修改

1. Fork 仓库并从 `main` 创建分支。
2. 保持改动聚焦，一个 PR 解决一个问题。
3. 不引入第三方运行时依赖；工具只使用 Python 标准库。
4. 修改限速算法、监督器、成本解析或配置后运行：

```bash
python -m unittest discover -s tests -v
python tools/check_repo.py
```

5. 在 PR 中说明改动、测试结果和安全影响。

## 代码风格

- `limiter` 只记录时间、渠道、路径和状态码，不记录请求体、回复内容或 `Authorization`。
- `guard` 的止损阈值和退出码改动要有测试。
- `cost` 的日志解析、费率和缓存口径改动要有测试。
- 不提交真实配置、运行状态、日志、CSV 台账或密钥。

## 许可

提交的贡献按 Apache License 2.0 授权。
