"""Remote stores over the sync binding's HTTP wire, and sync between two stores.

`omp.connect(url)` returns a `RemoteStore`: an in-memory replica of a store at
`url` that pulls before every read and pushes after every write, so it can be
used like any other store. It also exposes the raw calls of the wire: `info()`,
`pull()`, `push()` and `body()`.

`sync(store, remote)` (also `store.sync(remote)`) keeps any store in step with a
remote one: it pulls the remote's changes since the cursor the store keeps for
that remote, then pushes the store's own changes since its last push.
"""

import base64
import json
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
    """

    def __init__(self, status, code, message):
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


def _error(status, raw):
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        text = (raw or b"").decode("utf-8", "replace").strip()[:200]
        return RemoteError(status, "http_error", text or f"HTTP {status}")
    return RemoteError(status, doc.get("error") or "http_error", doc.get("message") or "")


class SyncResult:
    """What one `sync()` did: `pulled` and `pushed` are Receipts."""

    def __init__(self, pulled, pushed):
        self.pulled = pulled
        self.pushed = pushed

    def __repr__(self):
        return f"SyncResult(pulled={self.pulled!r}, pushed={self.pushed!r})"


class RemoteStore(MemoryStore):
    """A store reached over HTTP, held as an in-memory replica. Use `omp.connect()`."""

    def __init__(self, url, token=None, auth=None, timeout=30):
        super().__init__()
        if token is not None and auth is not None:
            raise ValueError("pass token= or auth=, not both")
        self.url = url.rstrip("/")
        self.auth = _Token(token) if token is not None else auth
        self.timeout = timeout
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"not an http(s) URL: {url!r}")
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

    def info(self):
        """`GET /omp/info`: who the store is and what it supports."""
        return self._json("GET", "/omp/info", send_token=False)

    def pull(self, since=None, limit=None, wait=None):
        """`GET /omp/changes`: one page of the feed, as the server sent it."""
        params = {"since": since, "limit": limit, "wait": wait}
        return self._json("GET", "/omp/changes", params, extra_timeout=wait or 0)

    def push(self, delta, dry_run=False, idempotency_key=None):
        """`POST /omp/changes`: send a delta; returns `{receipts, cursor, dry_run}`."""
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        params = {"dry_run": "true" if dry_run else None}
        return self._json("POST", "/omp/changes", params, body=delta, headers=headers)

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
        for attempt in (1, 2):
            sent = {"Accept": "application/json", **(headers or {})}
            if data is not None:
                sent["Content-Type"] = "application/json"
            if use_auth:
                sent["Authorization"] = "Bearer " + self.auth.token(self.url)
            request = urllib.request.Request(url, data=data, headers=sent, method=method)
            try:
                with self._opener.open(request, timeout=self.timeout + extra_timeout) as resp:
                    return resp.status, resp.headers, resp.read()
            except urllib.error.HTTPError as e:
                status, answer, raw = e.code, e.headers, e.read()
            except (urllib.error.URLError, OSError) as e:
                raise RemoteError(None, "unreachable", f"{method} {url} failed: {e}") from e
            if status == 401 and use_auth and attempt == 1:
                self.auth.rejected(self.url, answer.get("WWW-Authenticate"))
                continue
            raise _error(status, raw)

    def _json(self, method, path, params=None, **kwargs):
        status, _, raw = self._request(method, path, params, **kwargs)
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            raise RemoteError(status, "invalid", f"{method} {path} did not return a JSON object")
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


def connect(url, token=None, auth=None, timeout=30):
    """A store at `url` that speaks the sync binding, used like a local store.

    `token` is a bearer token; `auth` is an object with `token(resource)` and
    `rejected(resource, www_authenticate)`, such as `omp.oauth.login()`. A token is
    never sent over plain http except to a loopback host.
    """
    return RemoteStore(url, token=token, auth=auth, timeout=timeout)


# sync


def sync(store, remote, dry_run=False, wait=None):
    """Pull `remote`'s changes into `store`, then push `store`'s own changes to `remote`.

    Cursors are kept in `store.state["peers"][remote.url]`. With `dry_run=True` nothing
    is stored on either side and no cursor moves. `wait` holds the first pull open for
    up to that many seconds until the remote has something new.
    """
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
