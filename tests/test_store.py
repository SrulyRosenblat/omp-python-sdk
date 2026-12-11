import json
import threading
import time

import pytest

import omp
from omp.store import MemoryNotFound


@pytest.fixture(params=["memory", "folder"])
def make_store(request, tmp_path):
    count = iter(range(100))

    def make():
        if request.param == "memory":
            return omp.MemoryStore()
        return omp.open(tmp_path / f"store{next(count)}")

    return make


def outcomes(receipt):
    return [line.outcome for line in receipt]


# local operations


def test_crud(make_store):
    store = make_store()
    assert store.origin.startswith("store:")
    m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
    assert m.origin == store.origin
    assert m.version.startswith("rv-") and len(m.version) == 15
    assert m.provenance[0]["kind"] == "human" and m.provenance[0]["contribution"] == "authored"
    assert m.checksum == m.compute_checksum()
    assert m.extra["body_checksum"] == m.compute_body_checksum()
    assert [r.identifier for r in store.recall("concise")] == [m.identifier]
    assert store.recall("nothing matches this") == []
    assert store.get(m.identifier).body == m.body

    r = store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
    assert r.version != m.version
    assert r.extra["ancestors"] == [m.version]
    assert {
        "target": m.identifier,
        "version": m.version,
        "rel": "supersedes",
    } in r.links
    assert r.provenance[-1] == {
        **r.provenance[-1],
        "kind": "agent",
        "contribution": "edited",
    }
    assert store.get(m.identifier).body == "User prefers short answers."
    r2 = store.revise(m.identifier, "Shorter.")
    assert r2.extra["ancestors"] == [r.version, m.version]
    assert [link["version"] for link in r2.links if link["rel"] == "supersedes"] == [r.version]

    store.delete(m.identifier, by="user:jordan")
    assert store.get(m.identifier) is None
    assert store.recall("shorter") == []

    f = store.remember("Secret thing to forget.")
    tomb = store.forget(f.identifier, reason="user_request", by="user:jordan")
    assert tomb["reason"] == "user_request" and tomb["by"]["contribution"] == "forgot"
    assert store.get(f.identifier) is None
    with pytest.raises(ValueError):
        store.forget(m.identifier, reason="because")


def test_valid_until_left_out_of_recall(make_store):
    store = make_store()
    m = store.remember("Old workaround", valid_until="2000-01-01T00:00:00Z")
    assert store.recall("workaround") == []
    assert store.get(m.identifier) is not None


def test_forget_erases_everywhere(make_store, tmp_path):
    store = make_store()
    m = store.remember("The launch code is swordfish.")
    other = make_store()
    other.import_from(store)
    store.revise(m.identifier, "The launch code is swordfish, really.")
    other.revise(m.identifier, "Swordfish branch on the other side.")
    store.import_from(other)
    assert store.branches(m.identifier)
    store.forget(m.identifier, reason="legal", by="user:jordan")

    assert store.get(m.identifier) is None
    assert store.branches(m.identifier) == []
    assert "swordfish" not in json.dumps(store.state).lower()
    path = tmp_path / "after.omp.json"
    store.export_to(path)
    text = path.read_text()
    assert "swordfish" not in text.lower()
    tombs = [x for x in json.loads(text)["memories"] if x.get("tombstone")]
    assert len(tombs) == 1
    t = tombs[0]
    assert t["identifier"] == m.identifier and t["body"] == "" and t["reason"] == "legal"
    assert t["media_type"] == "text/plain" and t["provenance"][0]["contribution"] == "forgot"
    assert "title" not in t and "tags" not in t
    if isinstance(store, omp.FolderStore):
        for f in store.root.rglob("*"):
            if f.is_file():
                assert "swordfish" not in f.read_text().lower()
    feed = store.changes()
    assert [t["kind"] for t in feed["tombstones"]] == ["forget"]
    assert "swordfish" not in json.dumps(feed).lower()


def test_old_export_cannot_resurrect(make_store, tmp_path):
    store = make_store()
    m = store.remember("Forget me later.")
    old = tmp_path / "old.omp.json"
    store.export_to(old)
    store.forget(m.identifier)
    receipt = store.import_from(old)
    line = next(x for x in receipt if x.identifier == m.identifier)
    assert (line.outcome, line.reason) == ("rejected", "forgotten")
    assert store.get(m.identifier) is None

    # a second store that sees the tombstone first also refuses the old copy
    other = make_store()
    other.import_from(store)
    assert outcomes(other.import_from(old)) == ["rejected"]


def test_import_twice_is_unchanged(make_store, tmp_path):
    a = make_store()
    a.remember("one")
    a.remember("two", title="Second")
    gone = a.remember("three")
    a.forget(gone.identifier)
    path = tmp_path / "a.omp.json"
    manifest = a.export_to(path)
    assert manifest["selection"] == "snapshot" and manifest["intent"] == "copy"
    assert manifest["version_comparator"] == "ancestry" and manifest["origin"] == a.origin

    b = make_store()
    first = b.import_from(path)
    assert sorted(outcomes(first)) == ["accepted", "accepted", "accepted"]
    count = len(b.all())
    head = b.head
    second = b.import_from(path)
    assert outcomes(second) == ["unchanged"] * 3
    assert len(b.all()) == count == 2
    assert b.head == head
    # import keeps origin and identifier
    for m in b.all():
        assert m.origin == a.origin and a.get(m.identifier) == m


def test_concurrent_revisions_branch_and_resolve(make_store):
    a, b = make_store(), make_store()
    m = a.remember("Deploy on Tuesdays.")
    b.import_from(a)
    a.revise(m.identifier, "Deploy on Fridays.")
    b.revise(m.identifier, "Deploy on Mondays.")

    ra = a.import_from(b)
    rb = b.import_from(a)
    assert "branched" in outcomes(ra) and "branched" in outcomes(rb)
    line = next(x for x in ra if x.outcome == "branched")
    assert len(line.current) == 2 and line.to_dict()["current"] == line.current
    # each keeps serving what it held, and keeps the other as a branch
    assert a.get(m.identifier).body == "Deploy on Fridays."
    assert [x.body for x in a.branches(m.identifier)] == ["Deploy on Mondays."]
    assert b.get(m.identifier).body == "Deploy on Mondays."
    assert [x.body for x in b.branches(m.identifier)] == ["Deploy on Fridays."]
    assert a.call("recall", {"query": "deploy"})[0]["other_versions"] is True
    # exchanging again changes nothing
    assert set(outcomes(a.import_from(b))) == {"unchanged"}

    fixed = a.revise(m.identifier, "Deploy on Wednesdays.", by="user:jordan")
    assert len([x for x in fixed.links if x["rel"] == "supersedes"]) == 2
    assert a.branches(m.identifier) == []
    rb = b.import_from(a)
    assert outcomes(rb) == ["accepted"]
    assert b.get(m.identifier).body == "Deploy on Wednesdays."
    assert b.branches(m.identifier) == []
    assert "other_versions" not in b.call("recall", {"query": "deploy"})[0]


def test_stale_and_catching_up(make_store):
    a, b, c = make_store(), make_store(), make_store()
    m = a.remember("v1")
    b.import_from(a)
    c.import_from(a)
    a.revise(m.identifier, "v2")
    old = a.export()
    a.revise(m.identifier, "v3")
    a.revise(m.identifier, "v4")
    b.import_from(a)
    assert b.get(m.identifier).body == "v4"
    assert outcomes(b.apply(old)) == ["stale"]
    assert b.get(m.identifier).body == "v4"

    # c is several revisions behind and takes the newest with no branch
    assert outcomes(c.import_from(a)) == ["accepted"]
    assert c.get(m.identifier).body == "v4" and c.branches(m.identifier) == []


def test_delete_against_concurrent_edit_is_a_branch(make_store):
    a, b = make_store(), make_store()
    m = a.remember("Keep or drop?")
    b.import_from(a)
    a.delete(m.identifier)
    b.revise(m.identifier, "Keep, edited.")

    # deletes do not travel in exports, so exchange through the feed
    ra = a.apply(b.changes())
    rb = b.apply(a.changes())
    assert outcomes(ra) == ["branched"]
    # a's feed carries b's own edit (unchanged) and a's delete (branched)
    assert sorted(outcomes(rb)) == ["branched", "unchanged"]
    assert [x.body for x in a.branches(m.identifier)] == ["Keep, edited."]
    assert b.get(m.identifier).body == "Keep, edited."
    feed = b.changes()
    assert [t["kind"] for t in feed["tombstones"]] == ["delete"]
    # resolving brings the memory back everywhere
    b.revise(m.identifier, "Keep, decided.")
    assert outcomes(a.apply(b.changes())) == ["accepted"]
    assert a.get(m.identifier).body == "Keep, decided."


def test_delete_travels_in_the_feed(make_store):
    a, b = make_store(), make_store()
    m = a.remember("Temporary")
    b.import_from(a)
    v = a.delete(m.identifier, reason="duplicate")
    feed = a.changes()
    assert feed["memories"] == []
    delete = feed["tombstones"][0]
    assert delete["kind"] == "delete" and delete["reason"] == "duplicate"
    assert delete["version"] == {"value": v, "comparator": "ancestry"}
    assert delete["ancestors"] == [m.version]
    assert delete["links"] == [{"target": m.identifier, "version": m.version, "rel": "supersedes"}]
    assert outcomes(b.apply(feed)) == ["accepted"]
    assert b.get(m.identifier) is None
    assert outcomes(b.apply(feed)) == ["unchanged"]
    # deleted memories are left out of exports (absence is not deletion)
    assert b.export()["memories"] == []


def test_dangling_references_survive(make_store):
    store = make_store()
    rec = {
        "origin": "store:elsewhere",
        "identifier": "derived-1",
        "media_type": "text/plain",
        "created_at": "2026-01-01T00:00:00Z",
        "version": "rv-x",
        "evidence": [
            {"ref": "missing-memory", "relation": "derived"},
            {
                "ref": "https://gone.example.com",
                "relation": "observed",
                "dangling": True,
            },
            "a person said so",
        ],
        "links": [{"target": "not-here", "rel": "derived_from", "origin": "store:nowhere"}],
        "example.note": {"kept": True},
        "body": "Derived.",
    }
    receipt = store.import_from({"manifest": {"origin": "store:elsewhere"}, "memories": [rec]})
    assert outcomes(receipt) == ["accepted"]
    got = store.get("derived-1")
    assert got.to_dict() == rec
    exported = [x for x in store.export()["memories"] if x["identifier"] == "derived-1"][0]
    assert exported == rec


def test_receiving_rules_edge_cases(make_store):
    store = make_store()
    base = {
        "identifier": "m1",
        "media_type": "text/plain",
        "created_at": "2026-01-01T00:00:00Z",
        "body": "hello",
    }
    manifest = {"origin": "store:other"}
    # bare memory: accepted, then unchanged, then transformed
    assert outcomes(store.apply({"manifest": manifest, "memories": [base]})) == ["accepted"]
    assert outcomes(store.apply({"manifest": manifest, "memories": [base]})) == ["unchanged"]
    changed = dict(base, body="hello again")
    assert outcomes(store.apply({"manifest": manifest, "memories": [changed]})) == ["transformed"]
    assert store.get("m1").body == "hello again"

    # same version, different content: conflict, nothing applied
    v1 = dict(base, identifier="m2", version="rv-1")
    assert outcomes(store.apply({"manifest": manifest, "memories": [v1]})) == ["accepted"]
    clash = dict(v1, body="other")
    assert outcomes(store.apply({"manifest": manifest, "memories": [clash]})) == ["conflict"]
    assert store.get("m2").body == "hello"
    # a bare copy against a versioned one is a conflict
    bare = dict(base, identifier="m2")
    assert outcomes(store.apply({"manifest": manifest, "memories": [bare]})) == ["conflict"]

    # a wrong body_checksum is rejected as invalid
    bad = dict(base, identifier="m3", version="rv-9", body_checksum="sha256:" + "0" * 64)
    receipt = store.apply({"manifest": manifest, "memories": [bad]})
    assert (receipt[0].outcome, receipt[0].reason) == ("rejected", "invalid")
    # a foreign checksum is kept and not verified
    odd = dict(base, identifier="m4", checksum="sha256:not-ours")
    assert outcomes(store.apply({"manifest": manifest, "memories": [odd]})) == ["accepted"]
    assert store.get("m4").checksum == "sha256:not-ours"

    # integer versions from another system order by number when there is no lineage
    i2 = dict(base, identifier="m5", version=2)
    i1 = dict(base, identifier="m5", version=1, body="older")
    i3 = dict(base, identifier="m5", version=3, body="newer")
    store.apply({"manifest": manifest, "memories": [i2]})
    assert outcomes(store.apply({"manifest": manifest, "memories": [i1]})) == ["stale"]
    assert outcomes(store.apply({"manifest": manifest, "memories": [i3]})) == ["accepted"]

    # dry run reports and stores nothing
    new = dict(base, identifier="m6")
    receipt = store.apply({"manifest": manifest, "memories": [new]}, dry_run=True)
    assert outcomes(receipt) == ["accepted"] and receipt.dry_run
    assert store.get("m6") is None


def test_apply_accepts_sync_delta_shapes(make_store):
    store = make_store()
    delta = {
        "manifest": {"origin": "store:sender", "selection": "changes"},
        "memories": [
            {
                "origin": "store:author",
                "identifier": "w1",
                "media_type": "text/plain",
                "created_at": "2026-01-01T00:00:00Z",
                "version": {"value": "rv-a", "comparator": "ancestry"},
                "body": "wire body",
            }
        ],
        "tombstones": [
            {
                "origin": "store:author",
                "identifier": "f1",
                "kind": "forget",
                "removed_at": "2026-02-01T00:00:00Z",
            },
        ],
        "withdrawn": [],
        "acks": [],
    }
    receipt = store.apply(delta, source="peer:x")
    assert outcomes(receipt) == ["accepted", "accepted"]
    assert receipt[0].to_dict() == {
        "origin": "store:author",
        "identifier": "w1",
        "version": "rv-a",
        "outcome": "accepted",
    }
    m = store.get("w1")
    assert m.origin == "store:author" and m.version == "rv-a"
    later = {
        "origin": "store:author",
        "identifier": "f1",
        "media_type": "text/plain",
        "created_at": "2026-01-01T00:00:00Z",
        "body": "resurrect?",
    }
    receipt = store.apply({"memories": [later]})
    assert (receipt[0].outcome, receipt[0].reason) == ("rejected", "forgotten")


def test_custom_subclass_gets_everything():
    class DictStore(omp.Store):
        def __init__(self):
            self.rows = {}

        def save(self, memory):
            self.rows[memory.key] = memory.to_dict()

        def load(self, key):
            row = self.rows.get(key)
            return omp.Memory.from_dict(row) if row else None

        def remove(self, key):
            self.rows.pop(key, None)

        def all(self):
            return [omp.Memory.from_dict(r) for r in self.rows.values()]

    a, b = DictStore(), DictStore()
    m = a.remember("Custom stores work.", by="user:jordan")
    assert a.recall("custom")[0].identifier == m.identifier
    a.revise(m.identifier, "Custom stores still work.")
    assert outcomes(b.import_from(a)) == ["accepted"]
    assert b.get(m.identifier).body == "Custom stores still work."
    assert a.call("recall", {"query": "custom"})[0]["identifier"] == m.identifier
    assert len(b.changes()["memories"]) == 1
    a.forget(m.identifier)
    assert outcomes(b.import_from(a)) == ["accepted"]
    assert b.get(m.identifier) is None
    assert isinstance(a.lock, type(threading.RLock()))


def test_tools_and_call(make_store):
    store = make_store()
    tools = store.tools()
    assert [t["name"] for t in tools] == ["remember", "recall"]
    assert all(set(t) == {"name", "description", "inputSchema"} for t in tools)
    assert tools[0]["inputSchema"]["required"] == ["body"]
    assert store.tools(format="mcp") == tools
    openai = store.tools(format="openai")
    assert openai[1]["type"] == "function" and openai[1]["function"]["name"] == "recall"
    assert set(openai[0]["function"]) == {"name", "description", "parameters"}
    assert openai[0]["function"]["parameters"] == tools[0]["inputSchema"]
    anthropic = store.tools(format="anthropic")
    assert all(set(t) == {"name", "description", "input_schema"} for t in anthropic)
    assert anthropic[1]["input_schema"] == tools[1]["inputSchema"]
    with pytest.raises(ValueError, match="mcp.*openai.*anthropic"):
        store.tools(format="gemini")

    out = store.call(
        "remember",
        {"body": "Status is due Fridays.", "tags": ["x"], "scope": ["admin"]},
    )
    assert set(out) >= {"identifier", "media_type", "body"}
    assert "scope" not in out and "checksum" not in out and "version" not in out
    m = store.get(out["identifier"])
    assert m.scope == []
    assert m.provenance[0]["kind"] == "agent"
    found = store.call("recall", {"query": "fridays", "scope": ["admin"]})
    assert [x["identifier"] for x in found] == [out["identifier"]]
    out2 = store.call("remember", {"identifier": out["identifier"], "body": "Due Thursdays."})
    assert out2["identifier"] == out["identifier"]
    assert store.get(out["identifier"]).body == "Due Thursdays."
    json.dumps(found)


# the feed


def test_feed(make_store):
    store = make_store()
    m1 = store.remember("first")
    full = store.changes()
    assert full["manifest"]["selection"] == "changes"
    assert full["manifest"]["feed_id"] == store.state["feed_id"]
    assert [x["identifier"] for x in full["memories"]] == [m1.identifier]
    assert full["memories"][0]["version"] == {
        "value": m1.version,
        "comparator": "ancestry",
    }
    assert full["memories"][0]["body_checksum"] == m1.extra["body_checksum"]
    assert full["cursor"] == store.head and full["has_more"] is False
    assert full["withdrawn"] == [] and full["acks"] == []

    cursor = full["cursor"]
    assert store.changes(since=cursor)["memories"] == []
    m2 = store.remember("second")
    later = store.changes(since=cursor)
    assert [x["identifier"] for x in later["memories"]] == [m2.identifier]

    with pytest.raises(omp.CursorExpired):
        store.changes(since="feed:other/1")
    with pytest.raises(omp.CursorExpired):
        store.changes(since=omp.MemoryStore().head)


def test_feed_pages_and_exclude_source(make_store):
    store = make_store()
    for n in range(5):
        store.remember(f"local {n}")
    # one apply call is one seq: a page never splits it
    batch = {
        "manifest": {"origin": "store:peer"},
        "memories": [
            {
                "identifier": f"p{n}",
                "media_type": "text/plain",
                "created_at": "2026-01-01T00:00:00Z",
                "version": "rv-p",
                "body": f"peer {n}",
            }
            for n in range(3)
        ],
    }
    store.apply(batch, source="peer:a")
    page = store.changes(limit=2)
    assert len(page["memories"]) == 2 and page["has_more"]
    seen = [x["identifier"] for x in page["memories"]]
    while page["has_more"]:
        page = store.changes(since=page["cursor"], limit=2)
        seen += [x["identifier"] for x in page["memories"]]
    assert len(seen) == 8 and page["cursor"] == store.head
    # the last page holds the three peer memories together even though limit is 2
    assert [x["identifier"] for x in page["memories"]][-3:] == ["p0", "p1", "p2"]

    mine = store.changes(exclude_source="peer:a")
    assert len(mine["memories"]) == 5
    assert all(x["origin"] == store.origin for x in mine["memories"])


def test_wait_wakes_on_write(make_store):
    store = make_store()
    cursor = store.head
    assert store.wait(cursor, 0.05) is False

    def write():
        time.sleep(0.1)
        store.remember("written by another thread")

    t = threading.Thread(target=write)
    t.start()
    started = time.monotonic()
    assert store.wait(cursor, 5) is True
    assert time.monotonic() - started < 4
    t.join()
    assert len(store.changes(since=cursor)["memories"]) == 1


def test_feed_round_trip_between_stores(make_store):
    a, b = make_store(), make_store()
    m = a.remember("synced")
    assert outcomes(b.apply(a.changes(), source=a.origin)) == ["accepted"]
    assert b.changes(exclude_source=a.origin)["memories"] == []
    assert outcomes(b.apply(a.changes())) == ["unchanged"]
    assert b.get(m.identifier) == a.get(m.identifier)


# mistakes a new user makes: each one says what was wrong


def test_missing_memory_is_a_key_error_that_explains_itself(make_store):
    store = make_store()
    for call in (store.revise, store.delete, store.forget):
        with pytest.raises(KeyError) as info:
            call("nope")
        assert isinstance(info.value, MemoryNotFound)
        assert info.value.args[0] == info.value.identifier == "nope"
        assert str(info.value) == "no memory has the identifier 'nope' in this store"

    m = store.remember("to delete", identifier="gone")
    store.delete(m.identifier)
    with pytest.raises(MemoryNotFound, match="'gone' was deleted.*new identifier"):
        store.revise("gone", "again")
    with pytest.raises(MemoryNotFound, match="was deleted, so there is nothing to delete"):
        store.delete("gone")
    with pytest.raises(ValueError, match="'gone' was deleted; pick another identifier"):
        store.remember("again", identifier="gone")

    store.forget("gone")
    with pytest.raises(MemoryNotFound, match="was forgotten"):
        store.revise("gone", "again")
    with pytest.raises(ValueError, match="was forgotten and its identifier cannot be used"):
        store.remember("again", identifier="gone")

    store.remember("here", identifier="here")
    with pytest.raises(ValueError, match="already exists; use revise"):
        store.remember("twice", identifier="here")


def test_remember_and_revise_reject_bad_arguments(make_store):
    store = make_store()
    with pytest.raises(TypeError, match="text to remember as a string, not NoneType"):
        store.remember(None)
    with pytest.raises(TypeError, match="not int"):
        store.remember(123)
    with pytest.raises(TypeError, match=r"unknown field 'titel'.*extra="):
        store.remember("x", titel="T")
    with pytest.raises(TypeError, match="cannot set 'origin'"):
        store.remember("x", origin="store:other")
    with pytest.raises(TypeError, match="tags must be a list"):
        store.remember("x", tags="preference")
    with pytest.raises(TypeError, match="by= must be a contributor id"):
        store.remember("x", by=5)
    with pytest.raises(ValueError, match="needs a non-empty string 'id'"):
        store.remember("x", by={"kind": "human"})
    assert len(store) == 0  # nothing was written by any of the failed calls

    m = store.remember("x", extra={"x.note": 1}, by={"id": "user:jordan"})
    assert m.extra["x.note"] == 1 and m.provenance[0]["kind"] == "human"
    with pytest.raises(TypeError, match="new body as a string"):
        store.revise(m.identifier, 5)
    with pytest.raises(TypeError, match="cannot set 'bogus'"):
        store.revise(m.identifier, "y", bogus=1)
    with pytest.raises(TypeError, match="identifier must be a string"):
        store.revise(["a"], "y")
    with pytest.raises(ValueError, match="not 'because'"):
        store.forget(m.identifier, reason="because")
    assert store.get(m.identifier).version == m.version


def test_a_memory_works_wherever_an_identifier_does(make_store):
    store = make_store()
    m = store.remember("first")
    assert store.get(m) == m
    r = store.revise(m, "second")
    assert r.identifier == m.identifier and store.get(m).body == "second"
    assert store.branches(m) == []
    store.delete(r)
    assert store.get(m) is None
    assert store.forget(m)["identifier"] == m.identifier


def test_store_is_a_collection_of_its_current_memories(make_store):
    store = make_store()
    assert len(store) == 0 and list(store) == [] and "x" not in store
    assert bool(store) is True  # an empty store is still a store
    a = store.remember("alpha")
    b = store.remember("beta", valid_until="2001-01-01T00:00:00Z")
    c = store.remember("gamma")
    store.delete(c.identifier)
    assert len(store) == 2
    assert sorted(m.body for m in store) == ["alpha", "beta"]
    assert a.identifier in store and a in store and b.identifier in store
    assert c.identifier not in store and 5 not in store and None not in store


def test_memory_store_repr():
    store = omp.MemoryStore()
    assert repr(store) == "MemoryStore(0 memories)"
    store.remember("one")
    assert repr(store) == "MemoryStore(1 memory)"


def test_recall_arguments(make_store):
    store = make_store()
    for n in range(12):
        store.remember(f"note {n}")
    assert len(store.recall("note")) == 10
    assert len(store.recall("note", limit=None)) == 12
    assert len(store.recall(None, limit=3)) == 3
    assert store.recall("note", limit=0) == []
    with pytest.raises(ValueError, match="limit must be 0 or more"):
        store.recall("note", limit=-1)  # used to drop the last match silently
    with pytest.raises(TypeError, match="limit must be an integer or None, not '3'"):
        store.recall("note", limit="3")
    with pytest.raises(TypeError, match="query as a string"):
        store.recall(5)


def test_call_reports_bad_tool_arguments():
    store = omp.MemoryStore()
    with pytest.raises(ValueError, match="needs a 'body' argument"):
        store.call("remember", {})
    with pytest.raises(ValueError, match="'tags' argument must be a list"):
        store.call("remember", {"body": "x", "tags": "preference"})
    with pytest.raises(ValueError, match="'limit' argument must be an integer, not 'many'"):
        store.call("recall", {"query": "x", "limit": "many"})
    with pytest.raises(TypeError, match="arguments as a dict, not str"):
        store.call("recall", '{"query": "x"}')
    with pytest.raises(ValueError, match="unknown tool 'forget'; the tools are"):
        store.call("forget", {})
    with pytest.raises(KeyError) as info:
        store.call("remember", {"body": "x", "identifier": "nope"})
    assert info.value.args[0] == "nope"
    assert store.call("recall", None) == [] and len(store) == 0


def test_apply_accepts_memory_objects_and_rejects_other_types(make_store):
    store = make_store()
    one = omp.Memory("one", origin="store:elsewhere", version="rv-1")
    two = omp.Memory("two", origin="store:elsewhere", version="rv-1")
    assert outcomes(store.apply(one)) == ["accepted"]
    assert outcomes(store.apply([one, two, two.to_dict()])) == [
        "unchanged",
        "accepted",
        "unchanged",
    ]
    assert store.get(two.identifier).body == "two"
    with pytest.raises(TypeError, match="not NoneType"):
        store.apply(None)
    with pytest.raises(TypeError, match="not str; use import_from"):
        store.apply("backup.omp.json")
    assert outcomes(store.apply({"manifest": "junk", "memories": [5]})) == ["rejected"]


def test_import_from_says_what_the_source_is_instead(make_store, tmp_path):
    store = make_store()
    files = tmp_path / "files"
    files.mkdir()
    with pytest.raises(TypeError, match="not NoneType"):
        store.import_from(None)
    with pytest.raises(FileNotFoundError):
        store.import_from(files / "nope.json")
    with pytest.raises(IsADirectoryError, match=r"import_from\(omp.open\(path\)\)"):
        store.import_from(files)
    (files / "note.md").write_text("just a note\n")
    with pytest.raises(ValueError, match=r"note.md is not an export file.*omp.load"):
        store.import_from(files / "note.md")
    (files / "one.json").write_text(json.dumps(omp.Memory("one").to_dict()))
    with pytest.raises(ValueError, match="holds one memory, not an export"):
        store.import_from(files / "one.json")
    (files / "text.json").write_text('"hello"')
    with pytest.raises(ValueError, match="holds a JSON str"):
        store.import_from(files / "text.json")
    assert outcomes(store.apply(omp.load(files / "one.json"))) == ["accepted"]
    assert outcomes(store.import_from({"manifest": None, "memories": []})) == []


def test_cursor_expired_says_where_cursors_come_from():
    store = omp.MemoryStore()
    with pytest.raises(omp.CursorExpired, match=r"cursor 'bogus' was not issued.*store.head"):
        store.changes(since="bogus")
    with pytest.raises(omp.CursorExpired, match="cursor 3 "):
        store.wait(3, 0)


def test_half_written_subclass_names_the_missing_method():
    class Half(omp.Store):
        def all(self):
            return []

    with pytest.raises(NotImplementedError, match=r"Half must implement load\(key\)"):
        Half().remember("x")
    assert repr(Half()) == "Half()" and Half().recall("x") == []
