"""Remote stores over the sync binding's HTTP wire, and sync between two stores.

`omp.connect(url)` returns a `RemoteStore`: an in-memory replica of a store at
`url` that pulls before every read and pushes after every write, so it can be
used like any other store. It also exposes the raw calls of the wire: `info()`,
`pull()`, `push()` and `body()`.

`sync(store, remote)` (also `store.sync(remote)`) keeps any store in step with a
remote one: it pulls the remote's changes since the cursor the store keeps for
that remote, then pushes the store's own changes since its last push.
"""

from __future__ import annotations

import base64
import http.client
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
import uuid

from .memory import body_checksum, make_key, now, unwrap_version
from .oauth import _is_loopback
from .store import PROTOCOL_VERSION, CursorExpired, MemoryStore, Receipt, ReceiptLine

PAGE = 100  # items asked for per pull, and sent per push


class RemoteError(Exception):
    """An error from a remote store: `status` (None when no HTTP answer), `code`, `message`.

    `code` and `message` come from the server's `{"error", "message"}` body. When the
    server answered 200 but rejected the item a `RemoteStore` write sent, `status` is
    None and `code` is the receipt's reason (for example `forbidden` or `forgotten`).

    Without an HTTP answer `code` is `unreachable` (nothing listening, a wrong host, a
    timeout) or `invalid` (something answered, but not as an OMP store); `message` says
    which and what to check.
    """

    def __init__(self, status: int | None, code: str, message: str):
        prefix = f"HTTP {status} " if status else ""
        super().__init__(f"{prefix}{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


class _Token:
    """A fixed bearer token in the shape of the client auth contract."""

    def __init__(self, token):
        self._token = token

    def token(self, resource):
        return self._token

    def rejected(self, resource, www_authenticate=None):
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # never carry a bearer token to wherever a redirect points


def _error(status, raw, method="", url="", headers=None):
    """The RemoteError for an HTTP error answer: the server's own code and message when the
    body is the sync binding's `{"error", "message"}`, else what was asked and what to check."""
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        doc = None
    if isinstance(doc, dict) and isinstance(doc.get("error"), str) and doc["error"]:
        message = doc.get("message")
        return RemoteError(status, doc["error"], message if isinstance(message, str) else "")
    asked = f"{method} {url}".strip() or "the request"
    location = headers.get("Location") if headers is not None else None
    if 300 <= status < 400 and location:
        return RemoteError(
            status,
            "http_error",
            f"{asked} redirects to {location}; redirects are never followed, "
            "so connect to the address it points at",
        )
    nested = doc.get("error") if isinstance(doc, dict) else None
    if isinstance(nested, dict) and isinstance(nested.get("message"), str):
        text = nested["message"]  # a JSON-RPC error, e.g. from an MCP endpoint
    else:
        text = (raw or b"").decode("utf-8", "replace").strip()
    text = " ".join(text.split())[:200]
    said = f" (it said: {text})" if text and not text.startswith("<") else ""
    return RemoteError(
        status,
        "http_error",
        f"{asked} did not answer as an OMP store{said}; check the address given to omp.connect()",
    )


def _unreachable(method, url, error, timeout):
    """The RemoteError for a request that got no HTTP answer."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    parts = urllib.parse.urlsplit(url)
    if isinstance(reason, TimeoutError) or "timed out" in str(reason):
        detail = (
            f"no answer within {timeout:g} seconds; the store may be busy or the address "
            "wrong (a longer limit is omp.connect(url, timeout=...))"
        )
    elif isinstance(reason, ConnectionRefusedError):
        detail = (
            f"nothing is listening at {parts.netloc} (connection refused); "
            "check the host and port, and that the store is being served"
        )
    elif isinstance(reason, socket.gaierror):
        detail = f"the host {parts.hostname!r} was not found; check the address"
    elif isinstance(reason, ssl.SSLCertVerificationError):
        detail = f"the TLS certificate of {parts.netloc} could not be verified: {reason}"
    elif isinstance(reason, ssl.SSLError) and any(
        marker in str(reason).upper()
        # OpenSSL words "the other end is not speaking TLS" differently by version
        for marker in ("WRONG_VERSION_NUMBER", "RECORD LAYER FAILURE", "RECORD_LAYER_FAILURE")
    ):
        detail = (
            f"{parts.netloc} does not speak TLS; if it is a plain-http store "
            "(omp.serve() is), connect with http:// instead of https://"
        )
    elif isinstance(reason, http.client.HTTPException):
        detail = (
            f"{parts.netloc} did not answer with valid HTTP "
            f"({type(reason).__name__}: {reason}); is it an OMP store?"
        )
        return RemoteError(None, "invalid", f"{method} {url} failed: {detail}")
    else:
        detail = str(reason) or type(reason).__name__
    return RemoteError(None, "unreachable", f"{method} {url} failed: {detail}")


def _check_token(token):
    """Refuse a fixed token that could never be sent as a Bearer header (never echoed)."""
    if not isinstance(token, str):
        raise TypeError(f"token must be a string, not {type(token).__name__}")
    if not token:
        raise ValueError("token is empty; pass token=None to connect without one")
    if not token.isascii() or any(c <= " " or c == "\x7f" for c in token):
        raise ValueError(
            "token has whitespace or non-ASCII characters; check for a stray newline or quote"
        )


def _check_lists(doc, status, what, names):
    for name in names:
        if doc.get(name) is not None and not isinstance(doc[name], list):
            raise RemoteError(
                status, "invalid", f"{what} answered with `{name}` that is not a list"
            )


class SyncResult:
    """What one `sync()` did: `pulled` and `pushed` are Receipts.

    `pulled` has one line for each change the remote sent and what this store did with
    it; `pushed` one for each change sent and what the remote did with it.
    """

    def __init__(self, pulled: Receipt, pushed: Receipt):
        self.pulled = pulled
        self.pushed = pushed

    def __repr__(self):
        return f"SyncResult(pulled={self.pulled!r}, pushed={self.pushed!r})"


class RemoteStore(MemoryStore):
    """A store reached over HTTP, held as an in-memory replica. Use `omp.connect()`.

    `url` is the store's base address (no `/omp/...` path), `timeout` the seconds one
    request may take. Nothing is sent until the first call. Every failure to talk to
    the store is a `RemoteError`; a failure to get a token from an `omp.oauth` auth
    object is an `omp.oauth.OAuthError`.
    """

    def __init__(
        self, url: str, token: str | None = None, auth: object = None, timeout: float = 30
    ):
        super().__init__()
        if token is not None and auth is not None:
            raise ValueError("pass token= or auth=, not both")
        if not isinstance(url, str):
            raise TypeError(
                f"url must be a string such as 'http://127.0.0.1:8800', not {type(url).__name__}"
            )
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout > 0:
            raise ValueError(f"timeout must be a positive number of seconds, not {timeout!r}")
        if token is not None:
            _check_token(token)
        elif auth is not None and not callable(getattr(auth, "token", None)):
            raise TypeError(
                "auth must be an object with token(resource) and rejected(resource, "
                "www_authenticate), such as omp.oauth.login(); a fixed bearer token goes "
                f"in token=, not auth= (got {type(auth).__name__})"
            )
        self.url = url.strip().rstrip("/")
        self.auth = _Token(token) if token is not None else auth
        self.timeout = timeout
        try:
            parts = urllib.parse.urlsplit(self.url)
            parts.port  # a port that is not a number raises here, not at the first request
        except ValueError as e:
            raise ValueError(f"not an http(s) URL: {url!r} ({e})") from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            hint = "" if "://" in url else f"; did you mean 'http://{url.strip()}'?"
            raise ValueError(f"not an http(s) URL: {url!r}{hint}")
        if parts.query or parts.fragment:
            raise ValueError(f"{url!r} has a query or fragment; pass the store's base address only")
        if self.auth is not None and parts.scheme != "https" and not _is_loopback(parts.hostname):
            raise ValueError(
                f"refusing to send a token to {url!r}: a store needs https "
                "(plain http only to a loopback host, sync spec 11)"
            )
        handlers = [_NoRedirect()]
        if _is_loopback(parts.hostname):
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    def __repr__(self):
        return f"RemoteStore({self.url!r})"

    # the raw calls of the wire

    def info(self) -> dict:
        """`GET /omp/info`: who the store is and what it supports. Needs no token, so it
        is also the cheapest check that the address is right and the store is up."""
        return self._json("GET", "/omp/info", send_token=False)

    def pull(
        self, since: str | None = None, limit: int | None = None, wait: float | None = None
    ) -> dict:
        """`GET /omp/changes`: one page of the feed, as the server sent it.

        `since` is the cursor of an earlier page (None starts from the beginning), `limit`
        the most items wanted, `wait` the seconds the server may hold the request open
        until there is something new. Raises `RemoteError` (status 410 for a cursor the
        server no longer knows).
        """
        params = {"since": since, "limit": limit, "wait": wait}
        extra = wait if isinstance(wait, (int, float)) and wait > 0 else 0
        page = self._json("GET", "/omp/changes", params, extra_timeout=extra)
        what = f"GET {self.url}/omp/changes"
        if "cursor" not in page and "memories" not in page:
            raise RemoteError(
                200,
                "invalid",
                f"{what} answered with JSON that is not a page of an OMP feed (no `cursor`, "
                "no `memories`); check the address given to omp.connect()",
            )
        if page.get("manifest") is not None and not isinstance(page["manifest"], dict):
            raise RemoteError(
                200, "invalid", f"{what} answered with a `manifest` that is not an object"
            )
        _check_lists(page, 200, what, ("memories", "tombstones", "withdrawn"))
        return page

    def push(self, delta: dict, dry_run: bool = False, idempotency_key: str | None = None) -> dict:
        """`POST /omp/changes`: send a delta; returns `{receipts, cursor, dry_run}`.

        `delta` has the shape of `store.changes()`. With `dry_run=True` the server says
        what it would do and stores nothing. A repeat with the same `idempotency_key`
        gets the first answer again. Raises `RemoteError` when the server refuses the
        whole push; a refusal of one item is a `rejected` receipt instead.
        """
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        params = {"dry_run": "true" if dry_run else None}
        answer = self._json("POST", "/omp/changes", params, body=delta, headers=headers)
        if not isinstance(answer.get("receipts"), list):
            raise RemoteError(
                200,
                "invalid",
                f"POST {self.url}/omp/changes answered without a list of `receipts`, so "
                "nothing says the push was applied; check the address given to omp.connect()",
            )
        return answer

    def _fetch_body(self, origin, identifier, version):
        """`GET /omp/body`: candidate `{body, body_encoding}` readings of a left-out body.

        Servers answer either a JSON object with `body` or the raw bytes; both are
        returned as candidates, JSON first, for the caller to check against the checksum.
        """
        params = {"origin": origin, "identifier": identifier, "version": version}
        _, headers, raw = self._request("GET", "/omp/body", params)
        return _body_candidates(headers.get("Content-Type") or "", raw)

    # HTTP

    def _request(
        self, method, path, params=None, body=None, headers=None, send_token=True, extra_timeout=0
    ):
        query = {k: v for k, v in (params or {}).items() if v is not None}
        url = self.url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        use_auth = send_token and self.auth is not None
        timeout = self.timeout + extra_timeout
        for attempt in (1, 2):
            sent = {"Accept": "application/json", **(headers or {})}
            if data is not None:
                sent["Content-Type"] = "application/json"
            if use_auth:
                token = self.auth.token(self.url)
                if not isinstance(token, str) or not token:
                    raise RemoteError(
                        None,
                        "unauthenticated",
                        f"{type(self.auth).__name__}.token() gave no token for {self.url} "
                        f"(it returned {type(token).__name__})",
                    )
                sent["Authorization"] = "Bearer " + token
            try:
                request = urllib.request.Request(url, data=data, headers=sent, method=method)
                try:
                    with self._opener.open(request, timeout=timeout) as resp:
                        return resp.status, resp.headers, resp.read()
                except urllib.error.HTTPError as e:
                    status, answer, raw = e.code, e.headers, e.read()
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                raise _unreachable(method, url, e, timeout) from e
            except ValueError as e:  # a URL or header value http.client will not send
                raise RemoteError(None, "invalid", f"{method} {url} could not be sent: {e}") from e
            if status == 401 and use_auth and attempt == 1:
                rejected = getattr(self.auth, "rejected", None)
                if callable(rejected):
                    rejected(self.url, answer.get("WWW-Authenticate"))
                continue
            error = _error(status, raw, method, url, answer)
            if status in (404, 501) and "/omp" in urllib.parse.urlsplit(self.url).path:
                error = RemoteError(
                    status,
                    error.code,
                    f"{error.message} (omp.connect() takes the store's base address, "
                    f"without /omp/...; got {self.url})",
                )
            if status == 401 and self.auth is None:
                error = RemoteError(
                    status,
                    error.code,
                    f"{error.message} (this store needs a token: "
                    "pass token= or auth= to omp.connect())",
                )
            raise error

    def _json(self, method, path, params=None, **kwargs):
        status, _, raw = self._request(method, path, params, **kwargs)
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            raise RemoteError(
                status,
                "invalid",
                f"{method} {self.url}{path} did not return a JSON object; "
                "check that the address given to omp.connect() is an OMP store",
            )
        return doc

    # a store: pull before a read, push after a write

    def remember(self, body, **kwargs):
        with self.lock:
            self._sync()
            m = super().remember(body, **kwargs)
            self._push_checked(m.key)
            return m

    def revise(self, identifier, body=None, **kwargs):
        with self.lock:
            self._sync()
            m = super().revise(identifier, body, **kwargs)
            self._push_checked(m.key)
            return m

    def delete(self, identifier, **kwargs):
        with self.lock:
            self._sync()
            key = self._key(identifier)
            version = super().delete(identifier, **kwargs)
            self._push_checked(key)
            return version

    def forget(self, identifier, **kwargs):
        with self.lock:
            self._sync()
            key = self._key(identifier)
            tomb = super().forget(identifier, **kwargs)
            self._push_checked(key)
            return tomb

    def get(self, identifier):
        with self.lock:
            self._sync()
            return super().get(identifier)

    def recall(self, query="", limit=10):
        with self.lock:
            self._sync()
            return super().recall(query, limit)

    def branches(self, identifier):
        with self.lock:
            self._sync()
            return super().branches(identifier)

    def export(self):
        with self.lock:
            self._sync()
            return super().export()

    def _sync(self):
        sync(self, self)

    def _push_checked(self, key):
        """Push the replica's write; if the server refused it, drop the replica and raise."""
        try:
            pages, cursor = _outgoing(self, self)
            receipt = _push(self, self, pages, cursor, dry_run=False)
        except RemoteError:
            self._reset()
            raise
        for line in receipt:
            if line.outcome == "rejected" and make_key(line.origin, line.identifier) == key:
                self._reset()
                raise RemoteError(
                    None,
                    line.reason or "rejected",
                    f"{self.url} rejected the change to {line.identifier}",
                )

    def _reset(self):
        """Forget the replica (keeping its origin); the next call pulls everything again."""
        origin = self.origin
        self._memories = {}
        self.__dict__["_saved_state"] = {"origin": origin}
        self.__dict__["_state"] = None


def connect(
    url: str, token: str | None = None, auth: object = None, timeout: float = 30
) -> RemoteStore:
    """A store at `url` that speaks the sync binding, used like a local store.

    `url` is the store's base address, e.g. `http://127.0.0.1:8800`. `token` is a bearer
    token; `auth` is an object with `token(resource)` and `rejected(resource,
    www_authenticate)`, such as `omp.oauth.login()`. A token is never sent over plain
    http except to a loopback host. `timeout` is the seconds one request may take.

    Nothing is sent here: a bad argument raises ValueError or TypeError at once, and a
    store that cannot be reached raises `RemoteError` at the first call (`info()` is a
    cheap one to check with).
    """
    return RemoteStore(url, token=token, auth=auth, timeout=timeout)


# sync


def sync(store, remote, dry_run: bool = False, wait: float | None = None) -> SyncResult:
    """Pull `remote`'s changes into `store`, then push `store`'s own changes to `remote`.

    `remote` is what `omp.connect(url)` returns. Cursors are kept in
    `store.state["peers"][remote.url]`. With `dry_run=True` nothing is stored on either
    side and no cursor moves. `wait` holds the first pull open for up to that many
    seconds until the remote has something new. Returns a `SyncResult`; raises
    `RemoteError` when the remote cannot be reached or refuses.
    """
    if not all(hasattr(remote, name) for name in ("url", "pull", "push")):
        if isinstance(remote, str):
            got = f"the string {remote!r}; pass omp.connect({remote!r})"
        else:
            got = f"{type(remote).__name__}; pass what omp.connect(url) returns"
        raise TypeError(
            f"sync() needs a remote store, not {got} "
            "(to copy between two local stores use other.import_from(store))"
        )
    # Take what to send before pulling: a pulled revision that branches with a local
    # one marks the memory as coming from the remote, which would hide the local one.
    pages, cursor = _outgoing(store, remote)
    pulled, reset = _pull(store, remote, dry_run, wait, ack=store is not remote)
    if reset:
        # The remote lost or rebuilt its log and may have lost memories: send everything.
        pages, cursor = _outgoing(store, remote, full=True)
    if not dry_run:
        pages = _without_forgotten(store, pages)
    pushed = _push(store, remote, pages, cursor, dry_run)
    return SyncResult(pulled, pushed)


def _without_forgotten(store, pages):
    """Drop memories the pull just made this store forget: their content must not be sent."""
    dead = store.state["tombstones"]
    out = []
    for page in pages:
        keep = [
            m for m in page["memories"] if make_key(m.get("origin"), m["identifier"]) not in dead
        ]
        if keep or page["tombstones"]:
            out.append({**page, "memories": keep})
    return out


def _peer(store, url):
    return dict(store.state["peers"].get(url) or {})


def _pull(store, remote, dry_run, wait, ack=True):
    """Pull every page since the stored cursor. Returns (Receipt, whether the feed reset)."""
    peer = _peer(store, remote.url)
    cursor, feed_id = peer.get("cursor"), peer.get("feed_id")
    reset, lines, acks = False, [], []
    while True:
        try:
            page = remote.pull(since=cursor, limit=PAGE, wait=wait)
        except RemoteError as e:
            if e.status == 410 and cursor is not None:
                cursor, reset = None, True
                continue
            raise
        fid = (page.get("manifest") or {}).get("feed_id")
        if cursor is not None and feed_id and fid and fid != feed_id:
            cursor, reset = None, True
            continue
        feed_id = fid or feed_id
        wait = None
        _fill_bodies(remote, page)
        receipt = store.apply(page, source=remote.url, dry_run=dry_run)
        lines += receipt.lines
        if not dry_run:
            if ack:
                acks += _acks(store, page, receipt)
            for w in page.get("withdrawn") or []:
                if isinstance(w, dict) and isinstance(w.get("identifier"), str):
                    store.withdraw(w.get("origin"), w["identifier"])
        moved = page.get("cursor") and page["cursor"] != cursor
        cursor = page.get("cursor") or cursor
        if not page.get("has_more") or not moved:
            break
    if not dry_run:
        with store.lock:
            entry = store.state["peers"].setdefault(remote.url, {})
            entry.update(cursor=cursor, feed_id=feed_id)
            if reset:
                entry["pushed"] = None
            if acks:
                entry["acks"] = entry.get("acks", []) + acks
            store.save_state()
    return Receipt(lines, dry_run), reset


def _fill_bodies(remote, page):
    """Fetch every body the page left out (sync spec 12.2)."""
    fallback = (page.get("manifest") or {}).get("origin")
    for rec in page.get("memories") or []:
        if not isinstance(rec, dict) or not rec.get("body_omitted"):
            continue
        version = unwrap_version(rec.get("version"))
        candidates = remote._fetch_body(
            rec.get("origin") or fallback, rec.get("identifier"), version
        )
        if rec.get("body_encoding") == "base64":
            candidates = [c for c in candidates if c.get("body_encoding") == "base64"] or candidates
        chosen = candidates[0]
        for c in candidates:
            trial = {"body": c["body"], "body_encoding": c.get("body_encoding")}
            if rec.get("body_checksum") in (None, body_checksum(trial)):
                chosen = c
                break
        rec.pop("body_omitted")
        rec["body"] = chosen["body"]
        if chosen.get("body_encoding"):
            rec["body_encoding"] = chosen["body_encoding"]


def _body_candidates(content_type, raw):
    out = []
    if "json" in content_type.lower():
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if isinstance(doc, dict) and isinstance(doc.get("body"), str):
            out.append({"body": doc["body"], "body_encoding": doc.get("body_encoding")})
    try:
        out.append({"body": raw.decode("utf-8"), "body_encoding": None})
    except UnicodeDecodeError:
        pass
    out.append({"body": base64.b64encode(raw).decode("ascii"), "body_encoding": "base64"})
    return out


def _acks(store, page, receipt):
    """Acknowledgements for the forgets this page made us apply (sync spec 9.2)."""
    items = [(m, True) for m in page.get("memories") or []]
    items += [(t, False) for t in page.get("tombstones") or []]
    out = []
    for (item, is_memory), line in zip(items, receipt.lines):
        if not isinstance(item, dict) or line.outcome != "accepted":
            continue
        if is_memory:
            forget = item.get("tombstone") is True
        else:
            forget = (item.get("kind") or "forget") == "forget"
        if forget:
            out.append(
                {
                    "origin": line.origin,
                    "identifier": line.identifier,
                    "kind": "forget",
                    "by": store.origin,
                    "applied_at": now(),
                }
            )
    return out


def _outgoing(store, remote, full=False):
    """This store's changes to send: (pages of the feed, the cursor after them)."""
    peer = _peer(store, remote.url)
    since = None if full else peer.get("pushed")
    exclude = None if full else remote.url
    pages = []
    while True:
        try:
            page = store.changes(since=since, limit=PAGE, exclude_source=exclude)
        except CursorExpired:
            since = None
            continue
        if page["memories"] or page["tombstones"]:
            pages.append(page)
        since = page["cursor"]
        if not page["has_more"]:
            return pages, since


def _push(store, remote, pages, cursor, dry_run):
    """Send the pages (and any pending acks). Returns the remote's receipts as a Receipt."""
    acks = list(_peer(store, remote.url).get("acks") or [])
    deltas = [{"memories": p["memories"], "tombstones": p["tombstones"]} for p in pages]
    if acks and not deltas:
        deltas = [{"memories": [], "tombstones": []}]
    lines = []
    for n, delta in enumerate(deltas):
        manifest = {
            "protocol_version": PROTOCOL_VERSION,
            "origin": store.origin,
            "selection": "changes",
            "exported_at": now(),
        }
        body = {"manifest": manifest, **delta, "acks": acks if n == 0 else []}
        key = None if dry_run else str(uuid.uuid4())
        answer = remote.push(body, dry_run=dry_run, idempotency_key=key)
        lines += [_line(r) for r in answer.get("receipts") or [] if isinstance(r, dict)]
    if not dry_run:
        with store.lock:
            entry = store.state["peers"].setdefault(remote.url, {})
            entry["pushed"] = cursor
            if acks:
                sent = {json.dumps(a, sort_keys=True) for a in acks}
                rest = [
                    a for a in entry.get("acks", []) if json.dumps(a, sort_keys=True) not in sent
                ]
                entry["acks"] = rest
            store.save_state()
    return Receipt(lines, dry_run)


def _line(r):
    return ReceiptLine(
        r.get("identifier"),
        r.get("origin"),
        unwrap_version(r.get("version")),
        r.get("outcome"),
        r.get("reason"),
        r.get("current"),
    )
