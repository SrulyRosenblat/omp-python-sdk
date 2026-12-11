"""Serve a store over the sync binding's HTTP wire (sync spec 13).

`omp.serve(store)` answers `GET /omp/info`, `GET /omp/changes`, `POST /omp/changes`
and `GET /omp/body`. It speaks plain HTTP; anywhere but loopback, put it behind a
proxy that terminates TLS and pass the address clients use as `public_url`.
"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import oauth
from .memory import body_checksum, make_key, unwrap_version
from .store import MAX_ANCESTORS, PROTOCOL_VERSION, CursorExpired

MAX_WAIT = 25  # seconds a pull may be held open
MAX_PAGE = 100  # items per page of the feed
MAX_BODY = 16 * 1024 * 1024  # bytes a push may carry (Server.max_body)
IDEMPOTENCY_SECONDS = 24 * 3600  # how long a push answer is kept for its Idempotency-Key
REQUEST_TIMEOUT = 60  # seconds a client may stall while sending a request or taking the answer
CAPABILITIES = ["sync/pull", "sync/wait", "sync/push", "sync/body"]
WELL_KNOWN = "/.well-known/oauth-protected-resource"


class _Fail(Exception):
    """An error answer: status, `{"error": code, "message": message}`, extra headers."""

    def __init__(self, status, code, message, headers=None):
        super().__init__(message)
        self.status, self.code, self.message, self.headers = status, code, message, headers


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True


class _HTTPServer6(_HTTPServer):
    address_family = socket.AF_INET6


def _bind(host, port, handler):
    """An HTTP server bound to (host, port), with errors that say what to do about them."""
    if not isinstance(host, str) or not host:
        raise TypeError(f"host must be a string such as '127.0.0.1', not {host!r}")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError(
            f"port must be an integer from 0 to 65535 (0 picks a free one), not {port!r}"
        )
    cls = _HTTPServer6 if ":" in host else _HTTPServer
    try:
        return cls((host, port), handler)
    except OSError as e:
        hint = ""
        if e.errno == errno.EADDRINUSE:
            hint = "; something else is using that port, pass another or port=0 for a free one"
        elif e.errno == errno.EACCES:
            hint = "; ports below 1024 need privileges, pass a higher one"
        reason = e.strerror or str(e)
        raise OSError(e.errno, f"cannot serve on {host}:{port}: {reason}{hint}") from e


def _check_store(store, needs, caller):
    """Refuse at once what is plainly not a store (a path, say), not at the first request."""
    missing = [name for name in needs if not hasattr(store, name)]
    if missing:
        raise TypeError(
            f"{caller} needs a store, such as omp.open(path) or omp.MemoryStore(), "
            f"not {type(store).__name__}"
        )


def _needs(item, is_memory):
    """The scope pushing this item takes: forgets need omp:forget, the rest omp:write."""
    if is_memory:
        return "omp:forget" if item.get("tombstone") is True else "omp:write"
    return "omp:forget" if (item.get("kind") or "forget") == "forget" else "omp:write"


def _validate(body):
    """Structural checks on a push; any failure is a 400 and nothing is applied (sync spec 5)."""

    def bad(message):
        return _Fail(400, "invalid", message)

    if not isinstance(body, dict):
        raise bad("the body must be a JSON object")
    manifest = body.get("manifest")
    if not isinstance(manifest, dict):
        raise bad("manifest is missing")
    if manifest.get("selection") != "changes":
        raise bad('manifest.selection must be "changes"')
    for name in ("memories", "tombstones", "acks", "withdrawn"):
        if name in body and not isinstance(body[name], list):
            raise bad(f"{name} must be a list")
    for name in ("memories", "tombstones", "acks"):
        for n, item in enumerate(body.get(name) or []):
            if not isinstance(item, dict):
                raise bad(f"{name}[{n}] is not an object")
            for field in ("origin", "identifier"):
                if not isinstance(item.get(field), str) or not item[field]:
                    raise bad(f"{name}[{n}] has no {field}")
    for n, item in enumerate(body.get("tombstones") or []):
        if "kind" in item and not isinstance(item["kind"], str):
            raise bad(f"tombstones[{n}].kind must be a string")


def _verifier(auth, host):
    """The token verifier for `auth`: None (loopback only), a dict of token -> scopes, or a
    callable. None comes back as None: every request gets every scope."""
    if auth is None:
        if not oauth._is_loopback(host):
            raise ValueError(
                f"refusing to serve {host!r} without auth; auth=None is for loopback only"
            )
        return None
    if isinstance(auth, dict):
        return oauth.static_tokens(auth)
    if callable(auth):
        return auth
    raise TypeError("auth must be None, a dict of token -> scopes, or a verifier")


def _token_scopes(verify, headers):
    """(scopes, token) of a request's bearer token. `scopes` is None when the token is missing
    (`token` is "") or not valid; a verifier that cannot answer is a 503."""
    value = headers.get("Authorization") or ""
    token = value[7:].strip() if value[:7].lower() == "bearer " else ""
    if not token:
        return None, ""
    try:
        granted = verify(token)
    except oauth.OAuthError as e:
        raise _Fail(503, "unavailable", f"the token cannot be checked now: {e}") from e
    return (None if granted is None else set(granted)), token


class Server:
    """A store served over HTTP on a background thread. Use `omp.serve()`.

    `url` is where it listens and `port` its port; `public_url` the address clients are
    told (the same unless given). `max_body` caps a push in bytes and `request_timeout`
    the seconds a client may stall mid-request. The port is bound on construction;
    `start()` begins answering and `close()` stops, or use it as a context manager.
    """

    def __init__(
        self,
        store,
        host: str = "127.0.0.1",
        port: int = 0,
        auth=None,
        public_url: str | None = None,
    ):
        _check_store(store, ("changes", "apply", "state"), "omp.serve()")
        self._verify = _verifier(auth, host)
        self.store = store
        self.max_body = MAX_BODY
        self.request_timeout = REQUEST_TIMEOUT
        self.authorization_servers = list(getattr(auth, "authorization_servers", None) or [])
        self._httpd = _bind(host, port, _Handler)
        self._httpd.app = self
        self.port = self._httpd.server_address[1]
        self.url = f"http://{f'[{host}]' if ':' in host else host}:{self.port}"
        self.public_url = (public_url or self.url).rstrip("/")
        self._idempotency = {}  # (token hash, key) -> (time, answer)
        self._closing = threading.Event()
        self._thread = None
        self._closed = False

    @property
    def metadata_url(self):
        """Where the protected resource metadata (RFC 9728) is advertised."""
        return oauth._well_known(self.public_url, "oauth-protected-resource")

    def start(self) -> Server:
        """Begin answering on a background thread; returns the server. A second call does
        nothing, and a closed server cannot be started again."""
        if self._closed:
            raise RuntimeError(f"{self!r} is closed; call omp.serve() for a new one")
        if self._thread is None:
            self._thread = threading.Thread(
                target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
            )
            self._thread.start()
        return self

    def close(self) -> None:
        """Stop answering and free the port. Held pulls end at once; a second call does
        nothing."""
        if self._closed:
            return
        self._closed = True
        self._closing.set()
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join()
        self._httpd.server_close()

    def __enter__(self) -> Server:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def __repr__(self):
        state = ", closed" if self._closed else "" if self._thread else ", not started"
        return f"Server({self.url!r}{state})"

    # auth

    def _authorize(self, headers, *need):
        """The scopes of the request's token; 401 without a valid one, 403 without `need`."""
        if self._verify is None:
            scopes = set(oauth.SCOPES)
            token = None
        else:
            scopes, token = _token_scopes(self._verify, headers)
            if scopes is None:
                raise self._unauthenticated(bool(token))
        if need and not scopes & set(need):
            raise _Fail(403, "forbidden", "the token lacks the scope " + " or ".join(need))
        return scopes, token

    def _unauthenticated(self, presented):
        if self.authorization_servers:
            header = oauth.challenge(
                self.metadata_url, error="invalid_token" if presented else None
            )
        else:
            header = 'Bearer realm="omp"'
        message = "the token is not valid" if presented else "Authorization: Bearer is required"
        return _Fail(401, "unauthenticated", message, {"WWW-Authenticate": header})

    # endpoints

    def info(self) -> dict:
        """The answer to `GET /omp/info`."""
        return {
            "protocol_version": PROTOCOL_VERSION,
            "origin": self.store.origin,
            "capabilities": list(CAPABILITIES),
            "feed_id": self.store.state["feed_id"],
            "limits": {
                "max_wait": MAX_WAIT,
                "max_page": MAX_PAGE,
                "inline_body_bytes": self.max_body,
                "ancestors": MAX_ANCESTORS,
            },
        }

    def pull(self, query: dict) -> dict:
        """The answer to `GET /omp/changes` for the query parameters `since`, `limit`, `wait`."""
        since = query.get("since") or None
        try:
            limit = int(query.get("limit") or MAX_PAGE)
            wait = float(query.get("wait") or 0)
        except ValueError:
            raise _Fail(400, "invalid", "limit and wait must be numbers") from None
        if limit < 1 or not wait >= 0 or math.isinf(wait):
            raise _Fail(400, "invalid", "limit must be at least 1 and wait at least 0")
        limit, wait = min(limit, MAX_PAGE), min(wait, MAX_WAIT)
        store = self.store
        try:
            page = store.changes(since, limit)
            if wait and since and not page["memories"] and not page["tombstones"]:
                deadline = time.monotonic() + wait
                while not self._closing.is_set():
                    left = deadline - time.monotonic()
                    if left <= 0 or store.wait(page["cursor"], min(left, 0.5)):
                        break
                page = store.changes(page["cursor"], limit)
        except CursorExpired:
            raise _Fail(410, "cursor_expired", "the cursor is not from this feed") from None
        return page

    def push(self, body, scopes, token, query: dict, key: str | None) -> dict:
        """The answer to `POST /omp/changes`: apply what `scopes` allow of the delta `body`.
        `token` and the Idempotency-Key `key` name the slot a replay is answered from."""
        dry_run = (query.get("dry_run") or "").lower() in ("1", "true", "yes")
        _validate(body)
        store = self.store
        slot = (hashlib.sha256((token or "").encode()).hexdigest(), key)
        with store.lock:
            if key and not dry_run:
                hit = self._idempotency.get(slot)
                if hit and time.time() - hit[0] < IDEMPOTENCY_SECONDS:
                    return hit[1]
            items = [(m, True) for m in body.get("memories") or []]
            items += [(t, False) for t in body.get("tombstones") or []]
            allowed = [(item, is_mem) for item, is_mem in items if _needs(item, is_mem) in scopes]
            delta = {
                "manifest": body["manifest"],
                "memories": [item for item, is_mem in allowed if is_mem],
                "tombstones": [item for item, is_mem in allowed if not is_mem],
            }
            source = body["manifest"].get("origin")
            source = source if isinstance(source, str) else None
            lines = iter(store.apply(delta, source=source, dry_run=dry_run).lines)
            receipts = []
            for item, is_mem in items:
                if _needs(item, is_mem) in scopes:
                    receipts.append(_wire_receipt(next(lines).to_dict()))
                    continue
                receipt = {"origin": item["origin"], "identifier": item["identifier"]}
                if item.get("version") is not None:
                    receipt["version"] = unwrap_version(item["version"])
                receipt.update(outcome="rejected", reason="forbidden")
                receipts.append(receipt)
            answer = {"receipts": receipts, "cursor": store.head, "dry_run": dry_run}
            if key and not dry_run:
                now = time.time()
                self._idempotency = {
                    k: v for k, v in self._idempotency.items() if now - v[0] < IDEMPOTENCY_SECONDS
                }
                self._idempotency[slot] = (now, answer)
            return answer

    def body(self, query: dict) -> dict:
        """The answer to `GET /omp/body` for the query `origin`, `identifier`, `version`."""
        origin, identifier, version = (query.get(k) for k in ("origin", "identifier", "version"))
        if not identifier or not version:
            raise _Fail(400, "invalid", "identifier and version are required")
        store = self.store
        with store.lock:
            key = make_key(origin, identifier)
            if key in store.state["tombstones"]:
                raise _Fail(404, "not_found", "that memory is forgotten")
            held = store.load(key)
            candidates = [held.to_dict()] if held is not None else []
            candidates += store.state["branches"].get(key, [])
            for rec in candidates:
                if str(rec.get("version")) == version and rec.get("kind") != "delete":
                    out = {
                        "origin": rec.get("origin"),
                        "identifier": rec.get("identifier"),
                        "version": str(rec.get("version")),
                        "media_type": rec.get("media_type"),
                        "body": rec.get("body") or "",
                        "body_checksum": rec.get("body_checksum") or body_checksum(rec),
                    }
                    if rec.get("body_encoding"):
                        out["body_encoding"] = rec["body_encoding"]
                    return out
        raise _Fail(404, "not_found", "no body is held for that revision")


def _wire_receipt(receipt):
    """`conflict` is not a sync outcome: on the wire it is `rejected` / `invalid`."""
    if receipt.get("outcome") == "conflict":
        receipt["outcome"], receipt["reason"] = "rejected", "invalid"
    return receipt


def _read_exactly(handler, length):
    """The `length` bytes of a request body; a client that stalls or stops short is a 408/400."""
    if length <= 0:
        return b""
    try:
        raw = handler.rfile.read(length)
    except TimeoutError:
        handler.close_connection = True
        raise _Fail(408, "timeout", "the request body did not arrive in time") from None
    if len(raw) < length:
        handler.close_connection = True
        raise _Fail(400, "invalid", "the body is shorter than its Content-Length")
    return raw


class _Handler(BaseHTTPRequestHandler):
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

    def _send(self, status, doc, headers=None):
        data = json.dumps(doc, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self, limit):
        if self.headers.get("Transfer-Encoding"):
            raise _Fail(400, "invalid", "send the body with a Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise _Fail(400, "invalid", "Content-Length is not a number") from None
        if length > limit:
            self.close_connection = True
            raise _Fail(413, "too_large", f"the request is larger than {limit} bytes")
        raw = _read_exactly(self, length)
        try:
            return json.loads(raw)
        except ValueError:
            raise _Fail(400, "invalid", "the body is not JSON") from None

    def _handle(self, method):
        app = self.server.app
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        query = {
            k: v[-1] for k, v in urllib.parse.parse_qs(parts.query, keep_blank_values=True).items()
        }
        try:
            if path.startswith(WELL_KNOWN) and method == "GET" and app.authorization_servers:
                doc = oauth.resource_metadata(app.public_url, app.authorization_servers)
                return self._send(200, doc)
            if path == "/omp/info" and method == "GET":
                return self._send(200, app.info())
            if path == "/omp/changes" and method == "GET":
                app._authorize(self.headers, "omp:read")
                return self._send(200, app.pull(query))
            if path == "/omp/changes" and method == "POST":
                scopes, token = app._authorize(self.headers, "omp:write", "omp:forget")
                body = self._read_json(app.max_body)
                key = self.headers.get("Idempotency-Key")
                return self._send(200, app.push(body, scopes, token, query, key))
            if path == "/omp/body" and method == "GET":
                app._authorize(self.headers, "omp:read")
                return self._send(200, app.body(query))
            if path.startswith("/omp/"):
                raise _Fail(501, "unsupported", f"{method} {path} is not offered by this store")
            raise _Fail(
                404, "not_found", f"nothing at {path}; this store's endpoints are under /omp/"
            )
        except _Fail as e:
            try:
                self._send(e.status, {"error": e.code, "message": e.message}, e.headers)
            except OSError:
                self.close_connection = True
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True  # the client went away or stalled: no one to answer
        except Exception as e:  # a bug here must not kill the connection without an answer
            self._send(500, {"error": "internal", "message": f"{type(e).__name__}: {e}"})


def serve(
    store,
    host: str = "127.0.0.1",
    port: int = 0,
    auth=None,
    public_url: str | None = None,
    block: bool = False,
) -> Server:
    """Serve `store` over the sync binding and return the running `Server`.

    `port=0` lets the OS pick a free port; read it from `server.port` or `server.url`.
    `auth` is None (loopback only), a dict of token -> list of scopes (`omp:read`,
    `omp:write`, `omp:forget`), or a verifier such as `omp.oauth.introspection(...)` or
    `omp.oauth.jwt(...)`. `public_url` is the address clients use when the server sits
    behind a TLS-terminating proxy. With `block=True` the call serves in this thread
    until interrupted (Ctrl-C), then closes; otherwise stop it with `server.close()` or
    a `with` block.

    Raises ValueError for a non-loopback `host` without `auth`, TypeError for something
    that is not a store, and OSError when the port cannot be bound.
    """
    server = Server(store, host=host, port=port, auth=auth, public_url=public_url)
    if not block:
        return server.start()
    try:
        server._httpd.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return server
