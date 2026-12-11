"""Serve a store's agent tools to MCP clients, over stdio or Streamable HTTP.

`omp.serve_mcp(store)` speaks the Model Context Protocol on stdin and stdout until stdin
closes; `omp.serve_mcp(store, port=8765)` serves `http://127.0.0.1:8765/mcp` on a background
thread. Either way it offers exactly `store.tools()` and runs them through `store.call()`.

Only tools: `initialize`, `ping`, `tools/list` and `tools/call`. The HTTP side is stateless:
no sessions, no server-to-client stream, a JSON answer to every request.
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler

from . import __version__, oauth
from .server import MAX_BODY, REQUEST_TIMEOUT, WELL_KNOWN, _Fail
from .server import _bind, _check_store, _read_exactly, _token_scopes, _verifier

# newest first; the same list as the official `mcp` package's SUPPORTED_PROTOCOL_VERSIONS
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
LATEST = PROTOCOL_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

SCOPE_FOR = {"remember": "omp:write", "recall": "omp:read"}  # what each tool needs over HTTP
HTTP_CONTRIBUTOR = "agent:mcp-client"


class _RPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _error(id, code, message):
    return {"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}}


def _fits(value, spec):
    """Whether `value` has the JSON Schema type `spec` names (the few types the tools use)."""
    kind = spec.get("type")
    if kind == "string":
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "array":
        items = spec.get("items") or {}
        return isinstance(value, list) and all(_fits(v, items) for v in value)
    return True


class Handler:
    """Answers one parsed JSON-RPC message at a time; the protocol without the transport.

    Writes are made `by` the given contributor, else `agent:<clientInfo.name>` from
    `initialize`, else `agent:mcp-client`.
    """

    def __init__(self, store, by: str | None = None, name: str = "omp-memory"):
        _check_store(store, ("tools", "call"), "an MCP server")
        self.store = store
        self.by = by
        self.name = name
        self.client_name = None

    def __repr__(self):
        return f"Handler({self.store!r}, by={self.contributor!r}, name={self.name!r})"

    @property
    def contributor(self) -> str:
        """Who writes are made by: `by`, else `agent:<client name>`, else `agent:mcp-client`."""
        if self.by:
            return self.by
        return f"agent:{self.client_name}" if self.client_name else HTTP_CONTRIBUTOR

    def handle_text(self, text: str) -> dict | None:
        """The reply to one serialized message, or None when there is none to send."""
        try:
            message = json.loads(text)
        except ValueError:
            return _error(None, PARSE_ERROR, "the message is not JSON")
        return self.handle(message)

    def handle(self, message) -> dict | None:
        """The reply (a dict) to one message, or None for a notification or a response."""
        if isinstance(message, list):
            return _error(None, INVALID_REQUEST, "batches are not supported")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, 'not a JSON-RPC 2.0 message ("jsonrpc": "2.0")')
        if "method" not in message:
            if "id" in message and ("result" in message or "error" in message):
                return None  # a response: this server sends no requests, so nothing waits on it
            return _error(None, INVALID_REQUEST, "a message needs a method")
        if "id" not in message:
            return None  # a notification (notifications/initialized and the rest): no reply
        id, method = message["id"], message["method"]
        if not isinstance(id, (str, int)) or isinstance(id, bool):
            return _error(None, INVALID_REQUEST, "id must be a string or an integer")
        if not isinstance(method, str):
            return _error(id, INVALID_REQUEST, "method must be a string")
        params = message.get("params")
        if params is None:
            params = {}
        try:
            if not isinstance(params, dict):
                raise _RPCError(INVALID_PARAMS, "params must be an object")
            result = self._dispatch(method, params)
        except _RPCError as e:
            return _error(id, e.code, e.message)
        except Exception as e:  # a bug here must still answer the request
            return _error(id, INTERNAL_ERROR, f"{type(e).__name__}: {e}")
        return {"jsonrpc": "2.0", "id": id, "result": result}

    def _dispatch(self, method, params):
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.store.tools(format="mcp")}
        if method == "tools/call":
            return self._call(params)
        raise _RPCError(METHOD_NOT_FOUND, f"method not found: {method}")

    def _initialize(self, params):
        version = params.get("protocolVersion")
        if not isinstance(version, str):
            raise _RPCError(INVALID_PARAMS, "protocolVersion is required")
        info = params.get("clientInfo")
        if isinstance(info, dict) and isinstance(info.get("name"), str) and info["name"].strip():
            self.client_name = info["name"].strip()
        return {
            "protocolVersion": version if version in PROTOCOL_VERSIONS else LATEST,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "version": __version__},
        }

    def _call(self, params):
        name, args = params.get("name"), params.get("arguments")
        tools = {t["name"]: t for t in self.store.tools(format="mcp")}
        if not isinstance(name, str):
            raise _RPCError(INVALID_PARAMS, "params.name must be the name of a tool")
        if name not in tools:
            known = ", ".join(sorted(tools))
            raise _RPCError(INVALID_PARAMS, f"unknown tool: {name} (this server has {known})")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise _RPCError(INVALID_PARAMS, "arguments must be an object")
        schema = tools[name]["inputSchema"]
        for field in schema.get("required", []):
            if field not in args:
                raise _RPCError(INVALID_PARAMS, f"{name} needs the argument {field!r}")
        for field, value in args.items():
            spec = schema["properties"].get(field)
            if spec is not None and not _fits(value, spec):
                raise _RPCError(INVALID_PARAMS, f"{field!r} must be of type {spec['type']}")
        try:
            out = self.store.call(name, args, by=self.contributor)
        except KeyError as e:
            return _tool_error(f"no current memory has the identifier {e.args[0]!r}")
        except Exception as e:
            return _tool_error(f"{type(e).__name__}: {e}")
        text = json.dumps(out, ensure_ascii=False)
        return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


# stdio


def serve_stdio(
    store, by: str | None = None, name: str = "omp-memory", stdin=None, stdout=None
) -> None:
    """Answer one JSON-RPC message per line on stdin, on stdout, until stdin closes.

    `stdin` and `stdout` are binary streams and default to the process's own. While it
    runs, `print()` goes to stderr so that nothing but messages reaches stdout.
    """
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    handler = Handler(store, by=by, name=name)
    saved, sys.stdout = sys.stdout, sys.stderr  # a stray print() must not corrupt the stream
    try:
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                reply = handler.handle_text(line.decode("utf-8"))
            except UnicodeDecodeError:
                reply = _error(None, PARSE_ERROR, "the message is not UTF-8")
            if reply is not None:
                stdout.write(json.dumps(reply).encode("ascii") + b"\n")
                stdout.flush()
    finally:
        sys.stdout = saved


# Streamable HTTP


class MCPServer:
    """The MCP endpoint `/mcp` over HTTP on a background thread. Use `omp.serve_mcp()`.

    `url` is the endpoint (it ends in `/mcp`: give that to MCP clients), `port` its port
    and `public_url` the address clients are told. The port is bound on construction;
    `start()` begins answering on a background thread, `serve_forever()` in this one,
    and `close()` stops, or use it as a context manager.
    """

    def __init__(
        self,
        store,
        host: str = "127.0.0.1",
        port: int = 0,
        auth=None,
        public_url: str | None = None,
        by: str | None = None,
        name: str | None = None,
    ):
        self.handler = Handler(store, by=by or HTTP_CONTRIBUTOR, name=name or "omp-memory")
        self._verify = _verifier(auth, host)
        self.authorization_servers = list(getattr(auth, "authorization_servers", None) or [])
        self.store = store
        self.request_timeout = REQUEST_TIMEOUT
        self._httpd = _bind(host, port, _HTTPHandler)
        self._httpd.app = self
        self.port = self._httpd.server_address[1]
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{self.port}/mcp"
        self.public_url = (public_url or self.url).rstrip("/")
        parts = urllib.parse.urlsplit(self.public_url)
        self.public_origin = f"{parts.scheme}://{parts.netloc}".lower()
        self._thread = None
        self._closed = False

    @property
    def metadata_url(self):
        """Where the protected resource metadata (RFC 9728) for the endpoint is served."""
        return oauth._well_known(self.public_url, "oauth-protected-resource")

    def start(self) -> MCPServer:
        """Begin answering on a background thread; returns the server. A second call does
        nothing, and a closed server cannot be started again."""
        if self._closed:
            raise RuntimeError(f"{self!r} is closed; call omp.serve_mcp() for a new one")
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
            )
            self._thread.start()
        return self

    def serve_forever(self) -> None:
        """Serve in this thread until interrupted (Ctrl-C), then close."""
        if self._closed:
            raise RuntimeError(f"{self!r} is closed; call omp.serve_mcp() for a new one")
        if self._thread is not None:
            raise RuntimeError(f"{self!r} is already serving on a background thread")
        try:
            self._httpd.serve_forever(poll_interval=0.1)
        except KeyboardInterrupt:
            pass
        finally:
            self.close()

    def close(self) -> None:
        """Stop answering and free the port. A second call does nothing."""
        if self._closed:
            return
        self._closed = True
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join()
        self._httpd.server_close()

    def __enter__(self) -> MCPServer:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self):
        return f"MCPServer({self.url!r}{', closed' if self._closed else ''})"

    def _origin_ok(self, origin):
        if origin is None:
            return True
        parts = urllib.parse.urlsplit(origin)
        if parts.scheme in ("http", "https") and oauth._is_loopback(parts.hostname):
            return True
        return origin.rstrip("/").lower() == self.public_origin

    def _scopes(self, headers):
        """The scopes of the request's token (None without auth); 401 without a valid one."""
        if self._verify is None:
            return None
        scopes, token = _token_scopes(self._verify, headers)
        if scopes is None:
            if self.authorization_servers:
                error = "invalid_token" if token else None
                header = oauth.challenge(self.metadata_url, error=error)
            else:
                header = 'Bearer realm="omp"'
            message = "the token is not valid" if token else "Authorization: Bearer is required"
            raise _Fail(401, "unauthenticated", message, {"WWW-Authenticate": header})
        return scopes

    def _check_scope(self, scopes, message):
        """403 when a tool call lacks the scope its tool needs."""
        if scopes is None or not isinstance(message, dict) or message.get("method") != "tools/call":
            return
        params = message.get("params")
        need = SCOPE_FOR.get(params.get("name")) if isinstance(params, dict) else None
        if need and need not in scopes:
            url = self.metadata_url if self.authorization_servers else None
            header = oauth.challenge(url, error="insufficient_scope", scope=need)
            message = f"the token lacks the scope {need}"
            raise _Fail(403, "forbidden", message, {"WWW-Authenticate": header})


class _HTTPHandler(BaseHTTPRequestHandler):
    server_version = "omp-sdk"

    def log_message(self, *args):
        pass

    def setup(self):
        self.timeout = self.server.app.request_timeout  # a stalled client frees its thread
        super().setup()

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def _send(self, status, doc=None, headers=None):
        data = b"" if doc is None else json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if doc is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        if self.headers.get("Transfer-Encoding"):
            raise _Fail(400, "invalid", "send the body with a Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise _Fail(400, "invalid", "Content-Length is not a number") from None
        if length > MAX_BODY:
            self.close_connection = True
            raise _Fail(413, "too_large", f"the request is larger than {MAX_BODY} bytes")
        return _read_exactly(self, length)

    def _handle(self, method):
        app = self.server.app
        path = urllib.parse.urlsplit(self.path).path
        try:
            if path.startswith(WELL_KNOWN) and method == "GET" and app.authorization_servers:
                doc = oauth.resource_metadata(app.public_url, app.authorization_servers)
                return self._send(200, doc)
            if path.rstrip("/") != "/mcp":
                raise _Fail(404, "not_found", f"nothing at {path}; the MCP endpoint is /mcp")
            if not app._origin_ok(self.headers.get("Origin")):
                raise _Fail(403, "forbidden", "this Origin may not use the endpoint")
            if method != "POST":
                raise _Fail(
                    405, "method_not_allowed", f"{method} is not offered", {"Allow": "POST"}
                )
            scopes = app._scopes(self.headers)
            raw = self._read_body()
            try:
                message = json.loads(raw)
            except ValueError:
                return self._send(400, _error(None, PARSE_ERROR, "the body is not JSON"))
            app._check_scope(scopes, message)
            version = self.headers.get("MCP-Protocol-Version")
            if version is not None and version not in PROTOCOL_VERSIONS:
                supported = ", ".join(PROTOCOL_VERSIONS)
                raise _Fail(
                    400,
                    "invalid",
                    f"unsupported MCP-Protocol-Version {version}; this server supports {supported}",
                )
            reply = app.handler.handle(message)
            if reply is None:
                return self._send(202)
            bad = reply.get("error", {}).get("code") in (PARSE_ERROR, INVALID_REQUEST)
            return self._send(400 if bad else 200, reply)
        except _Fail as e:
            code = INTERNAL_ERROR if e.status >= 500 else INVALID_REQUEST
            try:
                self._send(e.status, _error(None, code, e.message), e.headers)
            except OSError:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True  # the client went away or stalled: no one to answer
        except Exception as e:  # a bug here must not kill the connection without an answer
            self._send(500, _error(None, INTERNAL_ERROR, f"{type(e).__name__}: {e}"))


def serve_mcp(
    store,
    port: int | None = None,
    host: str = "127.0.0.1",
    auth=None,
    public_url: str | None = None,
    by: str | None = None,
    block: bool = False,
    name: str = "omp-memory",
) -> MCPServer | None:
    """Serve `store`'s tools to MCP clients.

    `port=None` speaks over stdin and stdout and returns when stdin closes. An integer
    (0 for an OS-chosen port) serves Streamable HTTP at `http://<host>:<port>/mcp` and
    returns the running `MCPServer`, or with `block=True` serves in this thread until
    interrupted. `auth` (HTTP only) is None (loopback only), a dict of token -> scopes or a
    verifier, as for `omp.serve()`; `public_url` is the endpoint's address as clients see it.
    `by` names the contributor of every write.

    Give MCP clients `server.url` (it ends in `/mcp`); stop the server with
    `server.close()` or a `with` block. Raises ValueError for `auth` on stdio or a
    non-loopback `host` without `auth`, TypeError for something that is not a store, and
    OSError when the port cannot be bound.
    """
    if port is None:
        if auth is not None:
            raise ValueError("auth applies to HTTP only; stdio takes no auth")
        serve_stdio(store, by=by, name=name)
        return None
    server = MCPServer(
        store, host=host, port=port, auth=auth, public_url=public_url, by=by, name=name
    )
    if block:
        server.serve_forever()
        return server
    return server.start()
