import json

import pytest

import omp
from omp import frontmatter


def outcomes(receipt):
    return [line.outcome for line in receipt]


def test_bare_folder_with_plain_memory_md(tmp_path):
    (tmp_path / "MEMORY.md").write_text("The user prefers concise answers.\n")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "deploy.md").write_text("Deploy on Tuesdays.\n")
    (tmp_path / ".hidden.md").write_text("skip me")
    (tmp_path / "binary.bin").write_bytes(b"\xff\xfe\x00")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    store = omp.open(tmp_path)
    assert isinstance(store, omp.FolderStore)
    m = store.get("MEMORY.md")
    assert m.identifier == "MEMORY.md" and m.path == "MEMORY.md"
    assert m.media_type == "text/markdown" and m.created_at.endswith("Z")
    assert m.body == "The user prefers concise answers.\n"
    assert m.provenance == [] and m.version is None
    assert [x.identifier for x in store.recall("deploy")] == ["notes/deploy.md"]
    assert sorted(x.identifier for x in store.all()) == ["MEMORY.md", "notes/deploy.md"]
    store.export()

    # reading never rewrote a bare file
    for path, data in before.items():
        assert path.read_bytes() == data
    assert (tmp_path / ".omp" / "state.json").is_file()


def test_crud_writes_files(tmp_path):
    store = omp.open(tmp_path / "mem")
    m = store.remember("Status updates are due Fridays.", title="Status updates move to Friday")
    path = tmp_path / "mem" / "status-updates-move-to-friday.md"
    assert path.is_file()
    meta, body = frontmatter.split(path.read_text())
    assert meta["identifier"] == m.identifier and meta["version"] == m.version
    assert meta["origin"] == store.origin and body == "Status updates are due Fridays."

    nested = store.remember("Nested.", path="team/a.md")
    assert (tmp_path / "mem" / "team" / "a.md").is_file()
    store.revise(m.identifier, "Due Thursdays now.")
    assert "Due Thursdays now." in path.read_text()
    store.delete(nested.identifier)
    assert not (tmp_path / "mem" / "team" / "a.md").exists()

    # a store reopened from disk keeps its origin and memories
    again = omp.open(tmp_path / "mem")
    assert again.origin == store.origin
    assert again.get(m.identifier).body == "Due Thursdays now."
    assert again.get(nested.identifier) is None
    assert again.head == store.head


def test_revising_a_bare_file_keeps_its_identifier(tmp_path):
    (tmp_path / "MEMORY.md").write_text("Concise answers.\n")
    store = omp.open(tmp_path)
    r = store.revise("MEMORY.md", "Short answers.\n", by="user:jordan")
    assert r.identifier == "MEMORY.md"
    meta, body = frontmatter.split((tmp_path / "MEMORY.md").read_text())
    assert meta["identifier"] == "MEMORY.md" and meta["version"] == r.version
    assert body == "Short answers.\n"
    assert len(list(tmp_path.glob("*.md"))) == 1


def test_feed_gives_bare_files_front_matter(tmp_path):
    (tmp_path / "MEMORY.md").write_text("Concise answers.\n")
    store = omp.open(tmp_path)
    feed = store.changes()
    assert feed["memories"][0]["identifier"] == "MEMORY.md"
    assert feed["memories"][0]["version"]["value"].startswith("rv-")
    meta, body = frontmatter.split((tmp_path / "MEMORY.md").read_text())
    assert meta["identifier"] == "MEMORY.md" and body == "Concise answers.\n"


def test_hand_edit_mints_exactly_one_revision(tmp_path):
    store = omp.open(tmp_path)
    m = store.remember("Original text.", title="Edited by hand")
    path = tmp_path / "edited-by-hand.md"
    cursor = store.head
    path.write_text(path.read_text().replace("Original text.", "Changed by a person."))

    got = store.get(m.identifier)
    assert got.body == "Changed by a person."
    assert got.version != m.version
    assert got.extra["ancestors"] == [m.version]
    assert [x["version"] for x in got.links if x["rel"] == "supersedes"] == [m.version]
    assert got.provenance == []
    assert got.checksum == got.compute_checksum()
    # the file was rewritten with the new revision; reading again changes nothing
    assert frontmatter.split(path.read_text())[0]["version"] == got.version
    assert store.get(m.identifier).version == got.version
    store.recall("person")
    assert len(store.changes(since=cursor)["memories"]) == 1
    assert store.get(m.identifier).version == got.version

    # a new store reading the same folder agrees
    assert omp.open(tmp_path).get(m.identifier).version == got.version


def test_new_file_appears_in_feed(tmp_path):
    store = omp.open(tmp_path)
    cursor = store.head
    (tmp_path / "dropped.md").write_text("Dropped in by hand.\n")
    later = store.changes(since=cursor)
    assert [x["identifier"] for x in later["memories"]] == ["dropped.md"]


def test_two_bare_memory_md_stores_import_each_other(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "MEMORY.md").write_text("A's memory.\n")
    (tmp_path / "b" / "MEMORY.md").write_text("B's memory.\n")
    a, b = omp.open(tmp_path / "a"), omp.open(tmp_path / "b")

    assert outcomes(b.import_from(a)) == ["accepted"]
    assert sorted(outcomes(a.import_from(b))) == ["accepted", "unchanged"]
    assert (tmp_path / "a" / "MEMORY.md").read_text() == "A's memory.\n"
    assert (tmp_path / "b" / "MEMORY.md").read_text() == "B's memory.\n"

    copy_in_b = tmp_path / "b" / "MEMORY-2.md"
    meta, body = frontmatter.split(copy_in_b.read_text())
    assert meta["origin"] == a.origin and meta["identifier"] == "MEMORY.md"
    assert meta["path"] == "MEMORY.md" and body == "A's memory.\n"
    assert b.get("MEMORY.md").body == "B's memory.\n"  # its own origin first
    assert len(b.all()) == 2 and len(a.all()) == 2
    # and again: nothing changes
    assert set(outcomes(b.import_from(a))) == {"unchanged"}
    assert set(outcomes(a.import_from(b))) == {"unchanged"}


def test_non_markdown_path_uses_sidecar(tmp_path):
    store = omp.open(tmp_path)
    m = store.remember('{"a": 1}', media_type="application/json", path="data/config.json")
    assert (tmp_path / "data" / "config.json").read_text() == '{"a": 1}'
    side = frontmatter.parse((tmp_path / "data" / "config.json.meta.yaml").read_text())
    assert side["identifier"] == m.identifier and side["version"] == m.version
    again = omp.open(tmp_path)
    assert again.get(m.identifier).body == '{"a": 1}'
    assert again.get(m.identifier).version == m.version


def test_state_is_json(tmp_path):
    store = omp.open(tmp_path)
    store.remember("x")
    state = json.loads((tmp_path / ".omp" / "state.json").read_text())
    assert state["origin"] == store.origin and state["peers"] == {}
    store.state["peers"]["https://example.com"] = {"cursor": "c"}
    store.save_state()
    assert omp.open(tmp_path).state["peers"] == {"https://example.com": {"cursor": "c"}}


def test_open_rejects_a_file_and_a_non_path(tmp_path):
    (tmp_path / "export.json").write_text("{}")
    with pytest.raises(NotADirectoryError, match="is a file, not a folder.*omp.load"):
        omp.open(tmp_path / "export.json")
    with pytest.raises(TypeError, match="folder path, not NoneType"):
        omp.open(None)
    assert not (tmp_path / "export.json").is_dir()


def test_repr_and_collection_protocol(tmp_path):
    store = omp.open(tmp_path / "memory")
    assert repr(store) == f"FolderStore({str(tmp_path / 'memory')!r})"
    assert len(store) == 0 and list(store) == [] and store
    (tmp_path / "memory" / "MEMORY.md").write_text("plain notes\n")
    m = store.remember("User prefers concise answers.", title="Answer style")
    assert len(store) == 2
    assert m.identifier in store and "MEMORY.md" in store and "nope" not in store
    assert {x.identifier for x in store} == {m.identifier, "MEMORY.md"}


def test_corrupt_state_file_is_named(tmp_path):
    store = omp.open(tmp_path)
    store.remember("kept")
    state = tmp_path / ".omp" / "state.json"
    state.write_text("{broken")
    with pytest.raises(ValueError, match=r"state\.json is not valid JSON.*Restore"):
        omp.open(tmp_path).recall("kept")
    state.write_text("[]")
    with pytest.raises(ValueError, match="holds a JSON list"):
        omp.open(tmp_path).recall("kept")


def test_file_with_mismatched_flow_brackets_is_skipped_not_hung(tmp_path):
    (tmp_path / "bad.md").write_text("---\ntags: [a}\n---\n\nbody\n")
    (tmp_path / "good.md").write_text("fine\n")
    store = omp.open(tmp_path)
    assert [m.identifier for m in store.recall("")] == ["good.md"]
    assert (tmp_path / "bad.md").read_text() == "---\ntags: [a}\n---\n\nbody\n"
