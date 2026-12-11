import copy
import hashlib
import json

import pytest

import omp
from omp.memory import body_checksum, checksum

# SPEC.md lines 11 to 40
EXAMPLE = json.loads("""
{
  "identifier": "9b2e7c14-3f6a-4d1e-8a5b-2c7f9e0d4b31",
  "protocol_version": "0.6",
  "path": "team/preferences/status-update-day.md",
  "title": "Status updates move to Friday",
  "media_type": "text/markdown",
  "tags": ["preference", "team-process"],
  "scope": ["team:platform"],
  "created_at": "2026-09-15T09:30:00Z",
  "valid_from": "2026-09-15T00:00:00Z",
  "version": { "value": 2, "comparator": "integer" },
  "checksum": "sha256:9f2c1e0b6d4a8f3e2b1c7d5a9e0f4b3c8d2a6e1f7b9c3d5e8a0f2b4c6d1e3a5",
  "provenance": [
    { "id": "user:jordan", "kind": "human", "contribution": "instructed", "at": "2026-09-15T09:28:00Z" },
    { "id": "agent:notes-assistant", "kind": "agent", "contribution": "authored", "name": "example-model-1" },
    { "id": "user:sam", "kind": "human", "contribution": "approved", "at": "2026-09-15T09:30:00Z" },
    { "id": "agent:review-judge", "kind": "agent", "contribution": "verified", "name": "example-judge-1", "at": "2026-10-01T12:00:00Z" }
  ],
  "evidence": [
    { "ref": "transcripts/2026-09-15-standup#turn-14", "relation": "stated" },
    { "ref": "https://wiki.example.com/team/process", "relation": "observed", "dangling": true }
  ],
  "links": [
    { "target": "9b2e7c14-3f6a-4d1e-8a5b-2c7f9e0d4b31", "version": 1, "rel": "supersedes" }
  ],
  "weight": 1.7,
  "body": "Status updates are due Fridays from Sep 15. They were due Tuesdays before that."
}
""")

APPENDIX_A = """---
identifier: 9b2e7c14-3f6a-4d1e-8a5b-2c7f9e0d4b31
protocol_version: "0.6"
path: team/preferences/status-update-day.md
title: Status updates move to Friday
media_type: text/markdown
tags: [preference, team-process]
created_at: 2026-09-15T09:30:00Z
version: 2
provenance:
  - { id: user:jordan, kind: human, contribution: instructed }
  - { id: agent:notes-assistant, kind: agent, contribution: authored }
---

Status updates are due Fridays from Sep 15. They were due Tuesdays
before that.
"""

APPENDIX_B = """---
identifier: MEMORY.md
media_type: text/markdown
created_at: 2026-10-14T00:00:00Z
---

The user prefers concise answers.
"""


def test_example_round_trips_with_every_field():
    data = copy.deepcopy(EXAMPLE)
    data["cognee.accuracy"] = 0.93
    m = omp.Memory.from_dict(data)
    assert m.version == 2
    assert m.extra == {"cognee.accuracy": 0.93}
    out = m.to_dict()
    expected = dict(data, version=2)  # I-4: the version object is written as its scalar
    assert out == expected
    assert omp.Memory.from_dict(out).to_dict() == expected
    assert omp.check(m) == []


def test_appendix_a_parses():
    m = omp.loads(APPENDIX_A)
    assert m.created_at == "2026-09-15T09:30:00Z"
    assert m.protocol_version == "0.6"
    assert m.version == 2 and isinstance(m.version, int)
    assert m.tags == ["preference", "team-process"]
    assert [p["contribution"] for p in m.provenance] == ["instructed", "authored"]
    assert m.body == (
        "Status updates are due Fridays from Sep 15. They were due Tuesdays\nbefore that.\n"
    )
    assert omp.check(m) == []


def test_appendix_b_parses():
    m = omp.loads(APPENDIX_B)
    assert m.identifier == "MEMORY.md"
    assert m.created_at == "2026-10-14T00:00:00Z"
    assert m.provenance == [] and m.version is None
    assert m.body == "The user prefers concise answers.\n"
    assert omp.check(m) == []


def test_u1_checksum_by_hand():
    m = omp.Memory(
        "hello",
        identifier="id-1",
        version="rv-1",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-02T00:00:00Z",
        media_type="text/plain",
    )
    data = b"id-1\nrv-1\n2026-01-01T00:00:00Z\n2026-01-02T00:00:00Z\ntext/plain\nhello"
    assert checksum(m) == "sha256:" + hashlib.sha256(data).hexdigest()
    # without version and updated_at they are skipped, not hashed as empty lines
    m.version = m.updated_at = None
    data = b"id-1\n2026-01-01T00:00:00Z\ntext/plain\nhello"
    assert checksum(m) == "sha256:" + hashlib.sha256(data).hexdigest()
    assert body_checksum(m) == "sha256:" + hashlib.sha256(b"hello").hexdigest()


def test_base64_body_checksum_hashes_decoded_bytes():
    m = omp.Memory("AAEC", media_type="application/octet-stream", extra={"body_encoding": "base64"})
    assert body_checksum(m) == "sha256:" + hashlib.sha256(b"\x00\x01\x02").hexdigest()


def test_defaults_and_runtime():
    m = omp.Memory("Status updates are due Fridays.", title="Friday", tags=["preference"])
    assert m.media_type == "text/markdown"
    assert m.created_at.endswith("Z") and len(m.created_at) == 20
    assert len(m.identifier) == 36
    m.scope = ["team:x"]
    m.checksum = "sha256:00"
    m.version = 3
    m.origin = "store:x"
    rt = m.to_runtime()
    assert set(rt) == {
        "identifier",
        "title",
        "media_type",
        "tags",
        "created_at",
        "body",
    }
    md = m.to_markdown()
    assert md.startswith("---\nidentifier: ") and "checksum" not in md
    assert omp.loads(m.to_markdown(full=True)) == m


def test_wire_shape():
    m = omp.Memory("x", version="rv-1", origin="store:a")
    wire = m.to_wire()
    assert wire["version"] == {"value": "rv-1", "comparator": "ancestry"}
    assert wire["body_checksum"].startswith("sha256:")
    assert omp.Memory.from_dict(wire).version == "rv-1"


def test_check_finds_problems():
    problems = omp.check(
        {
            "identifier": "x",
            "media_type": "not a type",
            "created_at": "yesterday",
            "body": 3,
            "tags": "a",
            "provenance": [{"id": "u"}, {"kind": "human"}],
        }
    )
    assert len(problems) == 6
    assert omp.check({"body": "x"}) == [
        "missing required field 'identifier'",
        "missing required field 'media_type'",
        "missing required field 'created_at'",
    ]


def test_load_files(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(EXAMPLE))
    assert omp.load(tmp_path / "a.json").title == "Status updates move to Friday"
    (tmp_path / "b.md").write_text(APPENDIX_B)
    assert omp.load(tmp_path / "b.md").identifier == "MEMORY.md"
    (tmp_path / "bare.md").write_text("plain\n")
    (tmp_path / "side.txt").write_text("side body")
    (tmp_path / "side.txt.meta.yaml").write_text("identifier: s1\ntags: [x]\n")
    bare = omp.load(tmp_path / "bare.md")
    assert bare.identifier == "bare.md" and bare.path == "bare.md" and bare.body == "plain\n"
    assert omp.check(bare) == []
    side = omp.load(tmp_path / "side.txt")
    assert side.identifier == "s1" and side.tags == ["x"] and side.media_type == "text/plain"


# mistakes a new user makes: each one says what was wrong


def test_constructor_rejects_wrong_types_with_a_hint():
    with pytest.raises(TypeError, match=r"tags must be a list.*tags=\['preference'\]"):
        omp.Memory("x", tags="preference")
    with pytest.raises(TypeError, match="body must be a string, not int"):
        omp.Memory(123)
    with pytest.raises(TypeError, match="body_encoding"):
        omp.Memory(b"raw")
    with pytest.raises(TypeError, match="extra must be a dict"):
        omp.Memory("x", extra=["a"])
    assert omp.Memory("x", tags=("a", "b")).tags == ["a", "b"]


def test_from_dict_and_loads_reject_non_text():
    with pytest.raises(TypeError, match="needs a dict, not str.*omp.loads"):
        omp.Memory.from_dict('{"body": "x"}')
    with pytest.raises(TypeError, match="needs a dict, not NoneType"):
        omp.Memory.from_dict(None)
    with pytest.raises(TypeError, match="needs a string, not NoneType"):
        omp.loads(None)
    with pytest.raises(TypeError, match="from_dict"):
        omp.loads({"body": "x"})
    assert omp.loads(b'{"identifier": "a", "body": "hi"}').body == "hi"


def test_loads_says_what_is_wrong_with_the_text():
    with pytest.raises(ValueError, match="empty"):
        omp.loads("  \n")
    with pytest.raises(ValueError, match="not valid JSON"):
        omp.loads("{oops")
    with pytest.raises(ValueError, match="is an export.*import_from"):
        omp.loads(json.dumps({"manifest": {}, "memories": []}))
    with pytest.raises(ValueError, match="not closed"):
        omp.loads("---\ntags: [a, b\n---\n\nbody")


def test_load_names_the_file_and_the_way_out(tmp_path):
    with pytest.raises(FileNotFoundError):
        omp.load(tmp_path / "nope.md")
    with pytest.raises(IsADirectoryError, match="omp.open"):
        omp.load(tmp_path)
    with pytest.raises(TypeError, match="file path"):
        omp.load(None)
    (tmp_path / "list.json").write_text("[1, 2]")
    with pytest.raises(ValueError, match="list.json holds a JSON list"):
        omp.load(tmp_path / "list.json")
    (tmp_path / "bad.json").write_text("{oops")
    with pytest.raises(ValueError, match="bad.json is not valid JSON"):
        omp.load(tmp_path / "bad.json")
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ValueError, match="bin.dat is not UTF-8"):
        omp.load(tmp_path / "bin.dat")
    (tmp_path / "export.json").write_text(json.dumps({"manifest": {}, "memories": []}))
    with pytest.raises(ValueError, match="export.json is an export"):
        omp.load(tmp_path / "export.json")
    (tmp_path / "broken.md").write_text("---\ntags: [a\n---\n\nbody")
    with pytest.raises(ValueError, match="broken.md"):
        omp.load(tmp_path / "broken.md")


def test_body_checksum_takes_a_memory_or_a_dict():
    m = omp.Memory("hello")
    assert body_checksum(m) == body_checksum(m.to_dict()) == m.compute_body_checksum()
    assert omp.memory.body_bytes(m) == b"hello"
    with pytest.raises(ValueError, match="string"):
        omp.memory.parse_time(5)
