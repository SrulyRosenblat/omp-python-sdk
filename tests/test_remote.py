"""The SDK client and the SDK server against each other (sync spec 14, tests T1-T6, T9, T11-T14)."""

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import omp
from omp.remote import _body_candidates

ALL = ["omp:read", "omp:write", "omp:forget"]


@pytest.fixture
def hub():
    """A served in-memory store, no auth (loopback)."""
    with omp.serve(omp.MemoryStore()) as server:
        yield server


def heads(store, m):
    """The versions of every current revision of `m` held by `store` (served and branches)."""
    st = store.state
    served = store.load(m.key)
    version = served.version if served else (st["deleted"].get(m.key) or {}).get("version")
    out = {str(b["version"]) for b in st["branches"].get(m.key, [])}
    return out | ({str(version)} if version is not None else set())


def contents(store):
    """Every current revision a store holds, tombstones left out."""
    return sorted(
        (d["origin"], d["identifier"], str(d.get("version")), d["body"])
        for d in store.export()["memories"]
        if not d.get("tombstone")
    )


def files_text(root):
    return "".join(p.read_text("utf-8") for p in root.rglob("*") if p.is_file())


# --- a remote behaves like a store ---------------------------------------------------------


def test_remote_store_crud_seen_by_a_second_client(hub):
    one, two = omp.connect(hub.url), omp.connect(hub.url)

    m = one.remember("Status updates are due Fridays.", title="Status", tags=["preference"])
    assert two.get(m.identifier).body == "Status updates are due Fridays."
    assert [x.identifier for x in two.recall("Fridays")] == [m.identifier]
    assert hub.store.get(m.identifier).title == "Status"

    two.revise(m.identifier, "Status updates are due Mondays.", by="agent:notes")
    assert one.get(m.identifier).body == "Status updates are due Mondays."
    assert one.recall("Fridays") == []

    one.delete(m.identifier)
    assert two.get(m.identifier) is None
    assert hub.store.get(m.identifier) is None

    secret = two.remember("The door code is 4512.")
    assert one.get(secret.identifier).body == "The door code is 4512."
    one.forget(secret.identifier, reason="user_request")
    assert two.get(secret.identifier) is None and two.recall("door") == []
    assert secret.key in hub.store.state["tombstones"]
    assert "4512" not in json.dumps(hub.store.export())


# --- sync between stores through a served one ----------------------------------------------


def test_two_folders_converge_branch_and_resolve(hub, tmp_path):
    a, b = omp.open(tmp_path / "a"), omp.open(tmp_path / "b")
    remote = omp.connect(hub.url)
    first = [a.remember(f"Note {n}", title=f"note {n}") for n in range(3)]
    a.sync(remote)
    result = b.sync(remote)
    assert result.pulled.outcomes() == ["accepted"] * 3 and len(result.pushed) == 0

    # T1 catch-up: b was offline while a changed things
    a.revise(first[0].identifier, "Note 0, edited")
    later = a.remember("Note 3", title="note 3")
    a.sync(remote)
    b.sync(remote)
    assert contents(a) == contents(b) == contents(hub.store)
    assert b.get(later.identifier).body == "Note 3"

    # T5 concurrent edits: a branch on all three
    m = first[1]
    va = a.revise(m.identifier, "Edited on A").version
    vb = b.revise(m.identifier, "Edited on B").version
    a.sync(remote)
    assert b.sync(remote).pushed.outcomes() == ["branched"]
    # the feed carries both current revisions; a already held its own
    assert sorted(a.sync(remote).pulled.outcomes()) == ["branched", "unchanged"]
    for store in (a, b, hub.store):
        assert heads(store, m) == {va, vb}
    assert a.get(m.identifier).body == "Edited on A"  # each keeps serving what it held
    assert b.get(m.identifier).body == "Edited on B"
    seen = {d["identifier"]: d for d in b.call("recall", {"query": "Edited on"})}
    assert seen[m.identifier]["other_versions"] is True

    # T6 resolution: one revise supersedes both, everywhere
    vr = a.revise(m.identifier, "Edited on both").version
    a.sync(remote)
    b.sync(remote)
    for store in (a, b, hub.store):
        assert heads(store, m) == {vr}
        assert store.get(m.identifier).body == "Edited on both"
    assert contents(a) == contents(b) == contents(hub.store)


def test_replay_late_arrival_and_skipped_revisions(hub):
    remote = omp.connect(hub.url)
    a = omp.MemoryStore()
    m = a.remember("v1")
    old = a.changes()

    # T2 replay: the same push twice, and the same Idempotency-Key twice
    assert [r["outcome"] for r in remote.push(old)["receipts"]] == ["accepted"]
    head = hub.store.head
    assert [r["outcome"] for r in remote.push(old)["receipts"]] == ["unchanged"]
    assert hub.store.head == head

    cursor = a.head
    a.revise(m.identifier, "v2")
    new = a.changes(since=cursor)
    first = remote.push(new, idempotency_key="key-1")
    assert [r["outcome"] for r in first["receipts"]] == ["accepted"]
    head = hub.store.head
    assert remote.push(new, idempotency_key="key-1") == first
    assert hub.store.head == head

    # a pulled page applied twice changes nothing
    b = omp.MemoryStore()
    page = remote.pull()
    assert b.apply(page).outcomes() == ["accepted"]
    assert b.apply(remote.pull()).outcomes() == ["unchanged"]

    # T3 late arrival: the older revision after the newer one is stale
    assert [r["outcome"] for r in remote.push(old)["receipts"]] == ["stale"]
    assert hub.store.get(m.identifier).body == "v2"

    # T4 skipped revisions: a store three revisions behind takes the newest, no branch
    c = omp.MemoryStore()
    c.sync(remote)
    for n in range(3, 6):
        a.revise(m.identifier, f"v{n}")
        a.sync(remote)
    assert c.sync(remote).pulled.outcomes() == ["accepted"]
    assert c.get(m.identifier).body == "v5" and c.branches(m.identifier) == []
    assert heads(c, m) == {str(a.get(m.identifier).version)}


def test_an_unpushed_edit_of_a_memory_forgotten_elsewhere_is_never_sent(hub, tmp_path):
    a, b = omp.open(tmp_path / "a"), omp.open(tmp_path / "b")
    remote = omp.connect(hub.url)
    m = a.remember("The safe combination is 31-07-22.", title="safe")
    a.sync(remote)
    b.sync(remote)
    b.revise(m.identifier, "The safe combination is 31-07-22, changed monthly.")

    a.forget(m.identifier, reason="user_request", by="user:jordan")
    a.sync(remote)
    sent = []
    push = remote.push
    remote.push = lambda delta, **kw: (sent.append(delta), push(delta, **kw))[1]
    result = b.sync(remote)

    assert "31-07-22" not in json.dumps(sent)
    assert "rejected" not in result.pushed.outcomes()
    assert b.get(m.identifier) is None
    assert "31-07-22" not in files_text(tmp_path / "b")


def test_forget_reaches_every_store_and_old_copies_are_rejected(hub, tmp_path):
    a, b = omp.open(tmp_path / "a"), omp.open(tmp_path / "b")
    remote = omp.connect(hub.url)
    m = a.remember("The safe combination is 31-07-22.", title="safe")
    keep = a.remember("Keep this one.", title="keep")
    a.sync(remote)
    b.sync(remote)
    old = a.changes()
    assert "31-07-22" in files_text(tmp_path / "b")

    a.forget(m.identifier, reason="user_request", by="user:jordan")
    a.sync(remote)
    sent = []
    push = remote.push
    remote.push = lambda delta, **kw: (sent.append(delta), push(delta, **kw))[1]
    assert b.sync(remote).pulled.outcomes() == ["accepted"]

    # T11: erased everywhere the tombstone reached
    for store, root in ((a, tmp_path / "a"), (b, tmp_path / "b")):
        assert store.get(m.identifier) is None
        assert m.key in store.state["tombstones"]
        assert "31-07-22" not in files_text(root)
        assert store.get(keep.identifier).body == "Keep this one."
    assert "31-07-22" not in json.dumps(hub.store.export())

    # b acknowledged the forget on its push (sync spec 9.2)
    acks = [ack for delta in sent for ack in delta["acks"]]
    assert acks == [
        {
            "origin": m.origin,
            "identifier": m.identifier,
            "kind": "forget",
            "by": b.origin,
            "applied_at": acks[0]["applied_at"],
        }
    ]
    assert b.state["peers"][remote.url]["acks"] == []

    # an old copy pushed afterwards is rejected
    receipts = remote.push(old)["receipts"]
    outcomes = {r["identifier"]: (r["outcome"], r.get("reason")) for r in receipts}
    assert outcomes[m.identifier] == ("rejected", "forgotten")
    assert outcomes[keep.identifier] == ("unchanged", None)
    assert hub.store.get(m.identifier) is None


def test_delete_against_edit_is_a_branch(hub, tmp_path):
    a, b = omp.open(tmp_path / "a"), omp.open(tmp_path / "b")
    remote = omp.connect(hub.url)
    m = a.remember("Deploy on Tuesdays.")
    a.sync(remote)
    b.sync(remote)
    deleted = a.delete(m.identifier)
    edited = b.revise(m.identifier, "Deploy on Wednesdays.").version
    a.sync(remote)
    b.sync(remote)
    a.sync(remote)
    for store in (a, b, hub.store):
        assert heads(store, m) == {deleted, edited}  # T12: never a silent loss
    assert [x.body for x in a.branches(m.identifier)] == ["Deploy on Wednesdays."]


def test_walking_away_to_an_empty_server(tmp_path):
    a, b = omp.open(tmp_path / "a"), omp.open(tmp_path / "b")
    old = omp.serve(omp.MemoryStore())
    url, port = old.url, old.port
    remote = omp.connect(url)
    for n in range(3):
        a.remember(f"From A {n}")
        b.remember(f"From B {n}")
    a.sync(remote)
    b.sync(remote)
    a.sync(remote)
    assert contents(a) == contents(b)
    old.close()

    # T13: the server is replaced with an empty one at the same address
    with omp.serve(omp.MemoryStore(), port=port) as fresh:
        assert fresh.url == url
        a.sync(remote)  # 410 -> pull again and push everything
        b.sync(remote)
        assert contents(a) == contents(b) == contents(fresh.store)
        assert len(contents(fresh.store)) == 6
        m = b.remember("After the move")
        b.sync(remote)
        a.sync(remote)
        assert a.get(m.identifier).body == "After the move"


def test_feed_reset_gives_410_and_a_clean_resync(hub):
    remote = omp.connect(hub.url)
    a, b = omp.MemoryStore(), omp.MemoryStore()
    m = a.remember("before the reset")
    a.sync(remote)
    b.sync(remote)
    cursor = b.state["peers"][remote.url]["cursor"]

    hub.store.state["feed_id"] = "feed:rebuilt"  # the server rebuilt its log
    hub.store.save_state()
    with pytest.raises(omp.RemoteError) as info:
        remote.pull(since=cursor)
    assert info.value.status == 410 and info.value.code == "cursor_expired"

    # T14: a clean resync, then changes flow again
    assert b.sync(remote).pulled.outcomes() == ["unchanged"]
    assert b.state["peers"][remote.url]["feed_id"] == "feed:rebuilt"
    a.revise(m.identifier, "after the reset")
    a.sync(remote)
    assert b.sync(remote).pulled.outcomes() == ["accepted"]
    assert b.get(m.identifier).body == "after the reset"


def test_unknown_fields_survive_the_server(hub, tmp_path):
    a, b = omp.MemoryStore(), omp.open(tmp_path / "b")
    remote = omp.connect(hub.url)
    extra = {"x_mood": {"level": 3, "tags": ["calm"]}, ".acme.priority": "high"}
    m = a.remember("Carries fields nobody here knows.", extra=extra)
    a.sync(remote)
    b.sync(remote)  # T9
    for store in (hub.store, b):
        got = store.get(m.identifier)
        assert {k: got.extra.get(k) for k in extra} == extra
        assert got.version == m.version
    c = omp.MemoryStore()
    b.sync(remote)
    c.sync(remote)
    assert {k: c.get(m.identifier).extra.get(k) for k in extra} == extra


def test_dry_run_stores_nothing_on_either_side(hub):
    remote = omp.connect(hub.url)
    other = omp.MemoryStore()
    theirs = other.remember("Held by the server")
    other.sync(remote)
    a = omp.MemoryStore()
    mine = a.remember("Held by a")
    head = hub.store.head

    result = a.sync(remote, dry_run=True)
    assert result.pulled.outcomes() == ["accepted"]
    assert result.pushed.outcomes() == ["accepted"]
    assert result.pulled.dry_run and result.pushed.dry_run
    assert a.get(theirs.identifier) is None
    assert hub.store.get(mine.identifier) is None and hub.store.head == head
    assert remote.url not in a.state["peers"]

    a.sync(remote)
    assert a.get(theirs.identifier) is not None
    assert hub.store.get(mine.identifier) is not None


def test_held_pull_returns_when_another_client_pushes(hub):
    remote = omp.connect(hub.url)
    cursor = remote.pull()["cursor"]
    got = {}

    def held():
        start = time.monotonic()
        got["page"] = remote.pull(since=cursor, wait=20)
        got["elapsed"] = time.monotonic() - start

    thread = threading.Thread(target=held)
    thread.start()
    time.sleep(0.3)
    m = omp.connect(hub.url).remember("wake up")
    thread.join(10)
    assert not thread.is_alive()
    assert [x["identifier"] for x in got["page"]["memories"]] == [m.identifier]
    assert got["elapsed"] < 5

    start = time.monotonic()
    page = remote.pull(since=got["page"]["cursor"], wait=0.5)
    assert page["memories"] == [] and page["cursor"] == got["page"]["cursor"]
    assert 0.4 < time.monotonic() - start < 5

    # sync passes wait on to its first pull
    b = omp.MemoryStore()
    b.sync(remote)
    threading.Timer(0.3, lambda: omp.connect(hub.url).remember("later")).start()
    start = time.monotonic()
    assert b.sync(remote, wait=20).pulled.outcomes() == ["accepted"]
    assert time.monotonic() - start < 5


def test_bodies_left_out_are_fetched(hub):
    a = omp.MemoryStore()
    m = a.remember("A long body that the server chose to leave out.")
    remote = omp.connect(hub.url)
    a.sync(remote)
    pull = remote.pull

    def leave_out_bodies(**kwargs):
        page = pull(**kwargs)
        for rec in page["memories"]:
            del rec["body"]
            rec["body_omitted"] = True
        return page

    remote.pull = leave_out_bodies
    b = omp.MemoryStore()
    assert b.sync(remote).pulled.outcomes() == ["accepted"]
    assert b.get(m.identifier).body == m.body
    with pytest.raises(omp.RemoteError) as info:
        remote._fetch_body(m.origin, m.identifier, "rv-nope")
    assert info.value.status == 404


def test_body_answers_json_or_raw_bytes():
    doc = json.dumps({"body": "hello", "body_encoding": None}).encode()
    assert _body_candidates("application/json; charset=utf-8", doc)[0]["body"] == "hello"
    assert _body_candidates("text/markdown", b"hello")[0] == {
        "body": "hello",
        "body_encoding": None,
    }
    raw = _body_candidates("application/octet-stream", b"\xff\x00")
    assert raw == [{"body": "/wA=", "body_encoding": "base64"}]


def test_withdrawn_entries_remove_the_copy_without_a_tombstone(hub):
    a = omp.MemoryStore()
    m = a.remember("Shared, then not.")
    stays = a.remember("Still shared.")
    remote = omp.connect(hub.url)
    a.sync(remote)
    b = omp.MemoryStore()
    b.sync(remote)
    assert b.get(m.identifier) is not None
    pull = remote.pull

    def withdraw(**kwargs):
        page = pull(**kwargs)
        page["withdrawn"] = [{"origin": m.origin, "identifier": m.identifier}]
        return page

    remote.pull = withdraw
    b.sync(remote)
    assert b.get(m.identifier) is None
    assert m.key not in b.state["tombstones"]
    assert b.get(stays.identifier) is not None
    feed = b.changes()
    assert m.identifier not in json.dumps(feed)  # not passed on
    remote.pull = pull
    assert len(b.sync(remote).pushed) == 0
    assert hub.store.get(m.identifier) is not None


def test_conflict_is_rejected_invalid_on_the_wire(hub):
    remote = omp.connect(hub.url)
    a = omp.MemoryStore()
    a.remember("original")
    delta = a.changes()
    remote.push(delta)
    rec = delta["memories"][0]
    rec["body"] = "same version, other body"
    rec["body_checksum"] = omp.memory.body_checksum(rec)
    (receipt,) = remote.push(delta)["receipts"]
    assert (receipt["outcome"], receipt["reason"]) == ("rejected", "invalid")


# --- static-token auth and request limits --------------------------------------------------


@pytest.fixture
def guarded():
    tokens = {"rw": ALL, "ro": ["omp:read"], "no-forget": ["omp:read", "omp:write"]}
    with omp.serve(omp.MemoryStore(), auth=tokens) as server:
        yield server


def test_static_tokens(guarded):
    url = guarded.url
    assert omp.connect(url).info()["capabilities"] == [
        "sync/pull",
        "sync/wait",
        "sync/push",
        "sync/body",
    ]
    for client in (omp.connect(url), omp.connect(url, token="wrong")):
        with pytest.raises(omp.RemoteError) as info:
            client.pull()
        assert (info.value.status, info.value.code) == (401, "unauthenticated")

    rw = omp.connect(url, token="rw")
    m = rw.remember("Shared by rw.")

    ro = omp.connect(url, token="ro")
    assert ro.get(m.identifier).body == "Shared by rw."
    with pytest.raises(omp.RemoteError) as info:
        ro.remember("Not allowed")
    assert (info.value.status, info.value.code) == (403, "forbidden")
    assert ro.recall("allowed") == []

    # a forget without omp:forget is rejected; the memories beside it are applied
    a = omp.MemoryStore()
    a.sync(rw)
    a.forget(m.identifier)
    fresh = a.remember("Pushed beside the forget.")
    nf = omp.connect(url, token="no-forget")
    result = a.sync(nf)
    got = {(line.identifier, line.outcome, line.reason) for line in result.pushed}
    assert got == {
        (fresh.identifier, "accepted", None),
        (m.identifier, "rejected", "forbidden"),
    }
    assert guarded.store.get(fresh.identifier) is not None
    assert guarded.store.get(m.identifier).body == "Shared by rw."

    # through a RemoteStore the refusal is an error and the replica stays truthful
    with pytest.raises(omp.RemoteError) as info:
        nf.forget(m.identifier)
    assert info.value.code == "forbidden"
    assert nf.get(m.identifier).body == "Shared by rw."


def test_malformed_push_is_400_and_stores_nothing(hub):
    remote = omp.connect(hub.url)
    a = omp.MemoryStore()
    a.remember("a good memory")
    good = a.changes()
    head = hub.store.head
    bad_pushes = [
        {**good, "memories": good["memories"] + [{"identifier": "no-origin", "body": "x"}]},
        {**good, "memories": good["memories"] + ["not an object"]},
        {**good, "manifest": {"selection": "snapshot"}},
        {**good, "tombstones": "nope"},
        ["not", "an", "object"],
    ]
    for body in bad_pushes:
        with pytest.raises(omp.RemoteError) as info:
            remote.push(body)
        assert (info.value.status, info.value.code) == (400, "invalid")
    request = urllib.request.Request(hub.url + "/omp/changes", data=b"{not json", method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(urllib.error.HTTPError) as raw:
        opener.open(request, timeout=10)
    assert raw.value.code == 400
    assert hub.store.head == head and hub.store.all() == []


def test_oversized_push_is_413(hub):
    hub.max_body = 2000
    a = omp.MemoryStore()
    a.remember("x" * 5000)
    with pytest.raises(omp.RemoteError) as info:
        omp.connect(hub.url).push(a.changes())
    assert (info.value.status, info.value.code) == (413, "too_large")
    assert hub.store.all() == []


def test_unknown_endpoint_is_501(hub):
    with pytest.raises(omp.RemoteError) as info:
        omp.connect(hub.url)._json("GET", "/omp/federate")
    assert (info.value.status, info.value.code) == (501, "unsupported")


def test_refusals_before_any_request(monkeypatch):
    with pytest.raises(ValueError):
        omp.serve(omp.MemoryStore(), host="0.0.0.0", auth=None)

    calls = []
    monkeypatch.setattr(
        urllib.request.OpenerDirector, "open", lambda *a, **k: calls.append(a) or 1 / 0
    )

    class Auth:
        def token(self, resource):
            calls.append(resource)
            return "x"

        def rejected(self, resource, www_authenticate=None):
            calls.append(resource)

    with pytest.raises(ValueError, match="https"):
        omp.connect("http://example.com", token="x")
    with pytest.raises(ValueError, match="https"):
        omp.connect("http://memory.example.com:8800/", auth=Auth())
    assert calls == []
    omp.connect("https://memory.example.com", token="x")  # fine, and still no request
    omp.connect("http://localhost:8800", token="x")
    assert calls == []


# --- mistakes a new user makes: clear errors, never a raw traceback ------------------------


def answering(body, status=200, headers=None):
    """A localhost HTTP server that gives every request the same answer."""
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


@pytest.fixture
def fake():
    """`fake(body, status=200, headers=None)` -> the URL of a server that always says that."""
    started = []

    def start(body, status=200, headers=None):
        started.append(answering(body, status, headers))
        return f"http://127.0.0.1:{started[-1].server_address[1]}"

    yield start
    for httpd in started:
        httpd.shutdown()
        httpd.server_close()


def read_all(sock):
    """Everything a server sends before it closes the connection."""
    sock.settimeout(10)
    out = b""
    while chunk := sock.recv(4096):
        out += chunk
    return out


def free_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_connect_refuses_bad_arguments_at_once(hub):
    with pytest.raises(TypeError, match="url must be a string"):
        omp.connect(None)
    with pytest.raises(ValueError, match="did you mean 'http://127.0.0.1:8800'"):
        omp.connect("127.0.0.1:8800")
    with pytest.raises(ValueError, match="query or fragment"):
        omp.connect(hub.url + "?x=1")
    with pytest.raises(ValueError, match="not an http"):
        omp.connect("http://127.0.0.1:port")
    for timeout in (0, -1, None, "5", True):
        with pytest.raises(ValueError, match="timeout must be a positive number"):
            omp.connect(hub.url, timeout=timeout)
    with pytest.raises(TypeError, match="token must be a string"):
        omp.connect(hub.url, token=123)
    with pytest.raises(ValueError, match="token is empty"):
        omp.connect(hub.url, token="")
    for token in ("two words", "line\nbreak", "tök"):
        with pytest.raises(ValueError, match="whitespace or non-ASCII") as info:
            omp.connect(hub.url, token=token)
        assert token not in str(info.value)  # a token is never echoed
    for auth in ("secret", {"secret": ["omp:read"]}):
        with pytest.raises(TypeError, match="token=, not auth="):
            omp.connect(hub.url, auth=auth)
    # surrounding whitespace and a trailing slash are not part of the address
    assert omp.connect(f"  {hub.url}/ \n").url == hub.url


def test_unreachable_stores_say_what_to_check(hub):
    port = free_port()
    with pytest.raises(omp.RemoteError, match="nothing is listening at 127.0.0.1") as info:
        omp.connect(f"http://127.0.0.1:{port}").recall("x")
    assert (info.value.status, info.value.code) == (None, "unreachable")

    with pytest.raises(omp.RemoteError, match="http:// instead of https://") as info:
        omp.connect(hub.url.replace("http://", "https://"), timeout=5).info()
    assert info.value.code == "unreachable"

    import socket

    with socket.socket() as silent:  # accepts connections and never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen(1)
        url = f"http://127.0.0.1:{silent.getsockname()[1]}"
        started = time.monotonic()
        with pytest.raises(
            omp.RemoteError, match=r"no answer within 0.3 seconds.*timeout="
        ) as info:
            omp.connect(url, timeout=0.3).info()
        assert time.monotonic() - started < 5
        assert (info.value.status, info.value.code) == (None, "unreachable")

    with socket.socket() as rude:  # answers, but not with HTTP
        rude.bind(("127.0.0.1", 0))
        rude.listen(1)

        def talk():
            conn, _ = rude.accept()
            conn.recv(1000)
            conn.sendall(b"220 smtp ready\r\n")
            conn.close()

        thread = threading.Thread(target=talk, daemon=True)
        thread.start()
        with pytest.raises(omp.RemoteError, match="did not answer with valid HTTP") as info:
            omp.connect(f"http://127.0.0.1:{rude.getsockname()[1]}", timeout=5).info()
        assert (info.value.status, info.value.code) == (None, "invalid")
        thread.join()


def test_a_missing_token_says_how_to_pass_one(guarded):
    with pytest.raises(omp.RemoteError, match=r"pass token= or auth= to omp.connect\(\)") as info:
        omp.connect(guarded.url).recall("x")
    assert (info.value.status, info.value.code) == (401, "unauthenticated")
    with pytest.raises(omp.RemoteError) as info:
        omp.connect(guarded.url, token="wrong").recall("x")
    assert info.value.message == "the token is not valid"


def test_an_auth_object_that_gives_no_token_is_a_remote_error(hub):
    class Broken:
        def token(self, resource):
            return None

    with pytest.raises(omp.RemoteError, match=r"Broken.token\(\) gave no token") as info:
        omp.connect(hub.url, auth=Broken()).pull()
    assert info.value.code == "unauthenticated"

    class TokenOnly:  # no rejected(): a 401 is still the server's 401, not an AttributeError
        def token(self, resource):
            return "wrong"

    with omp.serve(omp.MemoryStore(), auth={"right": ALL}) as server:
        with pytest.raises(omp.RemoteError) as info:
            omp.connect(server.url, auth=TokenOnly()).pull()
        assert info.value.status == 401


def test_the_wrong_address_is_named_as_such(hub, fake):
    # the store's address with a path of the wire tacked on
    with pytest.raises(omp.RemoteError, match="base address, without /omp/") as info:
        omp.connect(hub.url + "/omp").recall("x")
    assert info.value.status == 501

    # some other web server
    for body, status in ((b"<html>Not here</html>", 404), (b"", 500), (b"plain words", 502)):
        with pytest.raises(omp.RemoteError, match="did not answer as an OMP store") as info:
            omp.connect(fake(body, status)).recall("x")
        assert (info.value.status, info.value.code) == (status, "http_error")
        assert "<html>" not in info.value.message
    assert "it said: plain words" in info.value.message

    # an MCP endpoint: its JSON-RPC error is not mistaken for an OMP one
    with omp.serve_mcp(omp.MemoryStore(), port=0) as mcp_server:
        with pytest.raises(omp.RemoteError, match="the MCP endpoint is /mcp") as info:
            omp.connect(mcp_server.url).recall("x")
        assert (info.value.status, info.value.code) == (404, "http_error")

    # a redirect is never followed, and says where it points
    url = fake(b"", 302, {"Location": "https://elsewhere.example/store"})
    with pytest.raises(omp.RemoteError, match="redirects to https://elsewhere.example/store"):
        omp.connect(url).info()


def test_answers_that_are_not_the_wire_are_remote_errors(fake):
    pages = [
        b"<html>hello</html>",
        b"[]",
        b"{}",
        b'{"memories": 5, "cursor": "c"}',
        b'{"memories": [], "tombstones": "no", "cursor": "c"}',
        b'{"manifest": "text", "memories": [], "cursor": "c"}',
    ]
    for body in pages:
        remote = omp.connect(fake(body))
        for use in (lambda: remote.recall("x"), lambda: remote.remember("x"), remote.pull):
            with pytest.raises(omp.RemoteError) as info:
                use()
            assert (info.value.status, info.value.code) == (200, "invalid"), body
        with pytest.raises(omp.RemoteError):
            omp.MemoryStore().sync(remote)

    # a page that reads as an empty feed, but a push that is never acknowledged: the write
    # must not pass for stored
    for body in (b'{"memories": [], "cursor": "c"}', b'{"cursor": "c", "receipts": 5}'):
        remote = omp.connect(fake(body))
        with pytest.raises(omp.RemoteError, match="receipts") as info:
            remote.remember("never stored")
        assert info.value.code == "invalid"
        assert remote.all() == []  # the replica was dropped with the failed write


def test_sync_needs_a_remote_store(hub):
    store = omp.MemoryStore()
    with pytest.raises(TypeError, match=r"pass omp.connect\('http"):
        store.sync(hub.url)
    with pytest.raises(TypeError, match="needs a remote store, not MemoryStore"):
        omp.sync(store, omp.MemoryStore())


# --- the server: clear refusals, clean stops -----------------------------------------------


def test_serve_refuses_bad_arguments(hub):
    store = omp.MemoryStore()
    with pytest.raises(TypeError, match="needs a store"):
        omp.serve("./memory")
    with pytest.raises(OSError, match=r"cannot serve on 127.0.0.1:\d+.*port=0") as info:
        omp.serve(store, port=hub.port)
    assert info.value.errno is not None
    for port in ("8800", 70000, -1, True):
        with pytest.raises(ValueError, match="port must be an integer"):
            omp.serve(store, port=port)
    with pytest.raises(TypeError, match="list of strings"):
        omp.serve(store, auth={"secret": "omp:read"})  # would grant 'o', 'm', 'p', ...
    with pytest.raises(TypeError, match="auth must be"):
        omp.serve(store, auth="secret")


def test_server_lifecycle_and_repr():
    server = omp.Server(omp.MemoryStore())
    assert repr(server) == f"Server('{server.url}', not started)"
    assert server.start() is server.start()  # a second start is the same server, one thread
    assert repr(server) == f"Server('{server.url}')"
    assert omp.connect(server.url).info()["origin"] == server.store.origin
    server.close()
    server.close()
    assert repr(server) == f"Server('{server.url}', closed)"
    with pytest.raises(RuntimeError, match="is closed"):
        server.start()
    with pytest.raises(omp.RemoteError, match="nothing is listening"):
        omp.connect(server.url).info()
    # the port is free again
    with omp.serve(omp.MemoryStore(), port=server.port) as again:
        assert again.port == server.port


def test_a_stalled_client_does_not_hold_a_thread_forever(hub):
    import socket

    hub.request_timeout = 0.3
    before = threading.active_count()
    with socket.create_connection(("127.0.0.1", hub.port)) as s:
        s.sendall(b"POST /omp/changes HTTP/1.1\r\nContent-Length: 100\r\n\r\n{")
        answer = read_all(s)
    assert answer.startswith(b"HTTP/1.0 408") and b'"timeout"' in answer
    with socket.create_connection(("127.0.0.1", hub.port)) as s:
        s.sendall(b"GET /omp/info HTTP/1.1\r\n")  # headers that never end
        assert read_all(s) == b""  # dropped, nothing to answer
    deadline = time.monotonic() + 5
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.05)
    assert threading.active_count() <= before
    assert omp.connect(hub.url).info()["origin"] == hub.store.origin  # and still serving


def test_a_body_shorter_than_its_content_length_is_400(hub):
    import socket

    with socket.create_connection(("127.0.0.1", hub.port)) as s:
        s.sendall(b"POST /omp/changes HTTP/1.1\r\nContent-Length: 100\r\n\r\n{}")
        s.shutdown(socket.SHUT_WR)
        answer = read_all(s)
    assert answer.startswith(b"HTTP/1.0 400") and b"shorter than its Content-Length" in answer


def test_a_wrong_path_on_the_server_says_where_the_endpoints_are(hub):
    request = urllib.request.Request(hub.url + "/mcp", data=b"{}", method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with pytest.raises(urllib.error.HTTPError) as raw:
        opener.open(request, timeout=10)
    assert raw.value.code == 404
    assert "under /omp/" in json.loads(raw.value.read())["message"]
