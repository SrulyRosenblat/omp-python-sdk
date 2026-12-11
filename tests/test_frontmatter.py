import pytest

from omp import frontmatter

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


def test_appendix_a_types():
    meta, body = frontmatter.split(APPENDIX_A)
    assert meta["created_at"] == "2026-09-15T09:30:00Z"
    assert meta["protocol_version"] == "0.6"
    assert meta["version"] == 2
    assert meta["tags"] == ["preference", "team-process"]
    assert meta["provenance"][0] == {
        "id": "user:jordan",
        "kind": "human",
        "contribution": "instructed",
    }
    assert body.startswith("Status updates are due Fridays")


def test_block_lists_and_maps():
    text = """
title: 'It''s here'
tags:
  - a
  - "b c"
links:
- target: x
  rel: supersedes
  version: 3
nested:
  inner: 1.5
  flag: true
  nothing: null
note: |
  line one
  line two
"""
    meta = frontmatter.parse(text)
    assert meta["title"] == "It's here"
    assert meta["tags"] == ["a", "b c"]
    assert meta["links"] == [{"target": "x", "rel": "supersedes", "version": 3}]
    assert meta["nested"] == {"inner": 1.5, "flag": True, "nothing": None}
    assert meta["note"] == "line one\nline two\n"


def test_round_trip_through_writer():
    meta = {
        "identifier": "a/b.md",
        "protocol_version": "0.6",
        "title": "Colon: inside",
        "yes_word": "yes",
        "created_at": "2026-09-15T09:30:00Z",
        "version": 2,
        "weight": 1.7,
        "stub": True,
        "tags": ["x", "y z"],
        "provenance": [{"id": "user:j", "kind": "human"}],
        "cognee.accuracy": 0.9,
        "quote": 'say "hi" # not a comment',
        "empty": "",
    }
    assert frontmatter.parse(frontmatter.dump(meta)) == meta


def test_no_front_matter():
    assert frontmatter.split("just text\n") == (None, "just text\n")


def test_unclosed_flow_value_is_a_value_error():
    for text in ("a: [1, 2", "a: {b: 1", 'a: ["x]', "a: [{b: 1]"):
        with pytest.raises(ValueError):
            frontmatter.parse(text)
    with pytest.raises(ValueError, match="not closed"):
        frontmatter.parse("tags: [a, b")


def test_mismatched_flow_brackets_raise_instead_of_hanging():
    # these used to loop forever
    for text in ("a: [}", "a: [1 2}", "a: {b: [1}]}"):
        with pytest.raises(ValueError, match="flow list"):
            frontmatter.parse(text)
    assert frontmatter.parse("a: [1, 2,]\nb: [ ]\nc: [x: 1, http://x.y/z]") == {
        "a": [1, 2],
        "b": [],
        "c": ["x: 1", "http://x.y/z"],
    }


def test_wrong_argument_types_are_named():
    with pytest.raises(TypeError, match="parse.. needs a string, not NoneType"):
        frontmatter.parse(None)
    with pytest.raises(TypeError, match="decode"):
        frontmatter.split(b"---\na: 1\n---\n")
    with pytest.raises(TypeError, match="dump.. needs a dict"):
        frontmatter.dump(["a"])
    with pytest.raises(TypeError, match="join.. needs a dict"):
        frontmatter.join(None, "body")
    with pytest.raises(TypeError, match="cannot write a set"):
        frontmatter.dump({"a": {1, 2}})
