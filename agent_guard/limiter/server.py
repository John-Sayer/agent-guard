"""Local HTTP proxy that applies per-provider limits before forwarding.

A client points its OpenAI-compatible base URL at::

    http://127.0.0.1:8899/<provider>/v1

The first path segment selects a provider from the config file; the rest is
forwarded to that provider's ``base`` URL.  Request bodies are streamed to the
upstream server and response bodies are relayed unchanged (including SSE).
Only status codes and paths are written to the usage log; message content is
never recorded.
"""

from __future__ import annotations

import argparse
import http.client
import json
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .core import SlidingWindowLimiter

FORWARD_HEADERS = (
    "Authorization",
    "Content-Type",
    "Accept",
    "User-Agent",
    "HTTP-Referer",
    "X-Title",
)
READ_CHUNK = 8192
UPSTREAM_TIMEOUT = 300
MAX_WAIT_SECONDS = 60.5


class ConfigError(ValueError):
    """Raised when the limiter config is missing or malformed."""


def _resolve(base_dir: Path, value: Any) -> Path:
    path = Path(str(value))
    return path if path.is_absolute() else base_dir / path


def load_config(path: Path) -> dict[str, Any]:
    """Load and validate a limiter config file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {path}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件 {path} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("配置文件顶层必须是 JSON 对象。")

    providers = data.get("providers")
    if not isinstance(providers, dict) or not providers:
        raise ConfigError("providers 必须是非空对象。")
    for name, rule in providers.items():
        if not isinstance(rule, dict):
            raise ConfigError(f"渠道 {name} 的配置必须是对象。")
        base = rule.get("base")
        if not isinstance(base, str) or not base.strip():
            raise ConfigError(f"渠道 {name} 缺少字符串 base。")
        parsed = urllib.parse.urlparse(base)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigError(f"渠道 {name} 的 base 必须是 http(s) URL。")
        for key in ("rpm", "daily"):
            value = rule.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ConfigError(f"渠道 {name} 的 {key} 必须是非负整数或 null。")

    try:
        port = int(data.get("port", 8899))
    except (TypeError, ValueError) as exc:
        raise ConfigError("port 必须是整数。") from exc
    if not 0 <= port <= 65535:
        raise ConfigError("port 必须在 0..65535 之间。")

    base_dir = path.resolve().parent
    return {
        "host": str(data.get("host", "127.0.0.1")),
        "port": port,
        "providers": providers,
        "state_path": _resolve(base_dir, data.get("state_file", "state.json")),
        "usage_path": _resolve(base_dir, data.get("usage_log", "usage.jsonl")),
    }


class LimiterHandler(BaseHTTPRequestHandler):
    """One request: pick provider, reserve a slot, relay upstream."""

    protocol_version = "HTTP/1.1"
    server_version = "agent-guard-limiter/0.1"
    config: dict[str, Any]
    limiter: SlidingWindowLimiter

    # -- small helpers -------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        """Silence the default one-line-per-request log."""

    def handle_one_request(self) -> None:
        """Client disconnects are normal for streaming clients."""
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    def _json(self, code: int, payload: dict, extra: dict | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (extra or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _route(self) -> tuple[str, str, str]:
        parts = urllib.parse.urlsplit(self.path)
        segments = parts.path.lstrip("/").split("/", 1)
        provider = segments[0]
        rest = "/" + segments[1] if len(segments) > 1 else ""
        return provider, rest, parts.query

    def _log_usage(self, provider: str, path: str, status: int) -> None:
        row = {
            "t": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "provider": provider,
            "path": path,
            "status": status,
        }
        try:
            with Path(self.config["usage_path"]).open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    @staticmethod
    def _upstream_path(base_path: str, rest: str, query: str) -> str:
        if rest in ("", "/", "/v1"):
            path = "/models"
        elif rest.startswith("/v1/"):
            path = rest[len("/v1"):]
        else:
            path = rest
        target = base_path.rstrip("/") + path
        return target + ("?" + query if query else "")

    # -- proxy ---------------------------------------------------------

    def _proxy(self, method: str) -> None:
        provider, rest, query = self._route()
        rule = self.config["providers"].get(provider)
        if rule is None:
            self._json(404, {"error": {"message": f"未知渠道 {provider}"}})
            return

        body = b""
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            body = self.rfile.read(length)

        decision = self.limiter.acquire(
            provider, rule.get("rpm"), rule.get("daily")
        )
        if not decision.allowed and decision.retry_after:
            # Match the original behaviour: wait for the oldest request to
            # leave the window, then try once more.  A concurrent request may
            # still win the freed slot; in that case the client gets 429.
            time.sleep(min(decision.retry_after, MAX_WAIT_SECONDS))
            decision = self.limiter.acquire(
                provider, rule.get("rpm"), rule.get("daily")
            )
        if not decision.allowed:
            retry_after = max(1, int(decision.retry_after + 0.999))
            self._log_usage(provider, rest or "/", 429)
            self._json(
                429,
                {
                    "error": {
                        "message": decision.reason,
                        "type": "local_rate_limit",
                    }
                },
                {"Retry-After": str(retry_after)} if decision.retry_after else None,
            )
            return

        base = urllib.parse.urlparse(rule["base"])
        target = self._upstream_path(base.path, rest, query)
        headers = {}
        for key in FORWARD_HEADERS:
            value = self.headers.get(key)
            if value:
                headers[key] = value
        headers.setdefault("Accept", "text/event-stream")
        # Each proxy request uses a fresh upstream connection, so ask the
        # server not to keep it alive after the response.
        headers["Connection"] = "close"

        connection_class = (
            http.client.HTTPSConnection
            if base.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = connection_class(base.netloc, timeout=UPSTREAM_TIMEOUT)
        headers_sent = False
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            self._log_usage(provider, rest or "/", resp.status)

            self.send_response(resp.status)
            self.send_header(
                "Content-Type", resp.getheader("Content-Type", "application/json")
            )
            for name in ("Cache-Control",):
                value = resp.getheader(name)
                if value:
                    self.send_header(name, value)

            chunked = (
                resp.getheader("Transfer-Encoding", "").lower() == "chunked"
            )
            content_length = resp.getheader("Content-Length")
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            elif content_length is not None:
                self.send_header("Content-Length", content_length)
            else:
                # No framing from upstream: the only safe signal for the
                # client is connection close.
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()
            headers_sent = True

            while True:
                chunk = resp.read(READ_CHUNK)
                if not chunk:
                    break
                if chunked:
                    self.wfile.write(
                        f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n"
                    )
                else:
                    self.wfile.write(chunk)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as exc:
            self._log_usage(provider, rest or "/", 599)
            if not headers_sent:
                self._json(502, {"error": {"message": f"转发失败：{exc}"}})
            else:
                self.close_connection = True
        finally:
            conn.close()

    # -- HTTP verbs ----------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        self._proxy("POST")

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(200, {"ok": True, "state": self.limiter.state})
            return
        self._proxy("GET")


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Do not print tracebacks for ordinary client disconnects."""
        import sys

        exc = sys.exc_info()[1]
        if isinstance(
            exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)
        ):
            return
        super().handle_error(request, client_address)


def make_server(config: dict[str, Any]) -> QuietServer:
    limiter = SlidingWindowLimiter(config["state_path"])
    handler = type(
        "BoundLimiterHandler",
        (LimiterHandler,),
        {"config": config, "limiter": limiter},
    )
    return QuietServer((config["host"], config["port"]), handler)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--config",
        default="limits.json",
        help="配置文件路径（默认：limits.json）",
    )
    parser.add_argument("--host", help="覆盖配置里的监听地址")
    parser.add_argument("--port", type=int, help="覆盖配置里的端口")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验配置并打印摘要，不启动服务",
    )


def run(args: argparse.Namespace) -> int:
    try:
        config = load_config(Path(args.config).expanduser())
    except ConfigError as exc:
        print(f"配置错误：{exc}")
        return 2
    if args.host:
        config["host"] = args.host
    if args.port is not None:
        config["port"] = args.port

    if args.check:
        summary = {
            "host": config["host"],
            "port": config["port"],
            "providers": sorted(config["providers"]),
            "state_file": str(config["state_path"]),
            "usage_log": str(config["usage_path"]),
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    server = make_server(config)
    print(
        f"agent-guard limiter 监听 http://{config['host']}:{config['port']}；"
        f"渠道：{', '.join(sorted(config['providers']))}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
