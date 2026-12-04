"""Local guardrails for AI coding agents.

Three small tools that share one package:

- ``agent_guard.limiter``: a local HTTP proxy that rate-limits requests per
  provider before forwarding them upstream.
- ``agent_guard.guard``: a supervisor that stops a runaway agent run by
  command count, wall-clock time, or repeated failures without source changes.
- ``agent_guard.cost``: a report that reads run logs and estimates token cost.

No third-party runtime dependencies.
"""

__version__ = "0.1.0"
