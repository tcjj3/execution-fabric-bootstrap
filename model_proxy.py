from __future__ import annotations

import hmac
import json
import secrets
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class ModelProxyError(RuntimeError):
    pass


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class LeaseModelProxy:
    """Lease-scoped localhost OpenAI-compatible proxy.

    The long-lived upstream credential remains in the parent worker process.
    Sandboxed code receives only a random token that is valid while this
    context manager is alive.
    """

    def __init__(
        self,
        profile: dict[str, Any],
        *,
        timeout_seconds: float,
        max_request_bytes: int = 2 * 1024 * 1024,
        max_response_bytes: int = 4 * 1024 * 1024,
    ) -> None:
        if profile.get("api_style") != "openai_chat":
            raise ModelProxyError(
                "lease model proxy currently requires api_style=openai_chat"
            )
        self.profile = profile
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.max_request_bytes = int(max_request_bytes)
        self.max_response_bytes = int(max_response_bytes)
        self.api_key = secrets.token_urlsafe(32)
        self.base_url = ""
        self._server: _ProxyServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "LeaseModelProxy":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ExecutionFabricLeaseModelProxy/0.1"

            def log_message(self, _format: str, *_args: object) -> None:
                return

            def _send(self, status: int, body: bytes, content_type: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _json_error(self, status: int, message: str) -> None:
                self._send(
                    status,
                    json.dumps(
                        {"error": {"message": message, "type": "ef_model_proxy_error"}},
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )

            def do_GET(self) -> None:
                if self.path == "/health":
                    self._send(200, b'{"status":true}')
                    return
                if self.path == "/v1/models":
                    token = self.headers.get("Authorization", "")
                    expected = "Bearer " + outer.api_key
                    if not hmac.compare_digest(token, expected):
                        self._json_error(401, "unauthorized")
                        return
                    body = {
                        "object": "list",
                        "data": [
                            {"id": model, "object": "model"}
                            for model in outer.profile["allowed_models"]
                        ],
                    }
                    self._send(
                        200,
                        json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                    )
                    return
                self._json_error(404, "not found")

            def do_POST(self) -> None:
                if self.path != "/v1/chat/completions":
                    self._json_error(404, "not found")
                    return
                token = self.headers.get("Authorization", "")
                expected = "Bearer " + outer.api_key
                if not hmac.compare_digest(token, expected):
                    self._json_error(401, "unauthorized")
                    return

                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._json_error(400, "invalid content length")
                    return
                if length <= 0 or length > outer.max_request_bytes:
                    self._json_error(413, "request body outside allowed size")
                    return

                raw = self.rfile.read(length)
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._json_error(400, "invalid JSON")
                    return
                if not isinstance(value, dict):
                    self._json_error(400, "request body must be an object")
                    return

                model = value.get("model")
                if (
                    not isinstance(model, str)
                    or model not in outer.profile["allowed_models"]
                ):
                    self._json_error(403, "model is not allowed by model profile")
                    return
                if value.get("stream") not in {None, False}:
                    self._json_error(400, "streaming is not supported by lease model proxy")
                    return
                value["stream"] = False
                if outer.profile.get("provider_pin") is not None:
                    value["provider"] = outer.profile["provider_pin"]

                upstream_body = json.dumps(
                    value,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                request = urllib.request.Request(
                    outer.profile["endpoint"],
                    data=upstream_body,
                    headers={
                        "Authorization": "Bearer " + outer.profile["api_key"],
                        "Content-Type": "application/json",
                        "User-Agent": "execution-fabric-lease-model-proxy/0.1",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(
                        request,
                        timeout=outer.timeout_seconds,
                    ) as response:
                        status = int(response.status)
                        body = response.read(outer.max_response_bytes + 1)
                        content_type = response.headers.get(
                            "Content-Type", "application/json"
                        )
                except urllib.error.HTTPError as exc:
                    status = int(exc.code)
                    body = exc.read(outer.max_response_bytes + 1)
                    content_type = exc.headers.get(
                        "Content-Type", "application/json"
                    )
                except (TimeoutError, OSError):
                    self._json_error(502, "model upstream request failed")
                    return

                if len(body) > outer.max_response_bytes:
                    self._json_error(502, "model upstream response exceeds allowed size")
                    return
                self._send(status, body, content_type)

        server = _ProxyServer(("127.0.0.1", 0), Handler)
        self._server = server
        host, port = server.server_address[:2]
        self.base_url = f"http://{host}:{port}/v1"
        thread = threading.Thread(
            target=server.serve_forever,
            name="ef-lease-model-proxy",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def redact(self, text: str) -> str:
        if not text:
            return text
        return text.replace(self.api_key, "[EF_MODEL_PROXY_TOKEN_REDACTED]")
