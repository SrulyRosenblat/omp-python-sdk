# Memories

A `Memory` is one memory: a body of text plus the fields of the OMP memory object. This page
covers making one, writing it as markdown or JSON, reading one back and checking it.

You rarely build a `Memory` by hand. A store does it for you in `store.remember()`, see
[Stores](stores.md). Build one directly when you want a memory without a store.

## Make a memory

The first argument is the body. Every other field is a keyword argument.

```python
import omp

m = omp.Memory(
    "Status updates are due Fridays from Sep 15.",
    title="Status updates move to Friday",
    tags=["preference"],
)
print(m.identifier)   # a fresh UUID
print(m.media_type)   # text/markdown
print(m.created_at)   # now, as 2026-12-11T16:59:39Z
```

Three fields are filled in when you do not give them: `identifier` (a new UUID), `created_at`
(the current UTC time) and `media_type` (`text/markdown`).

## The fields

Each standard field is an attribute. A field you did not set is `None`, or `[]` for the list
fields.

| Attribute | What the SDK does with it |
|---|---|
| `body` | The text. Must be a string. |
| `identifier` | Names the memory. Stays the same across revisions. |
| `title` | A short label. A folder store uses it for the file name. |
| `tags` | A list of strings. Recall searches them. |
| `media_type` | The type of the body. Default `text/markdown`. |
| `created_at` | An ISO 8601 timestamp. Never reformatted. |
| `valid_from`, `valid_until` | Timestamps. `recall()` leaves out a memory past `valid_until`. |
| `version`, `updated_at`, `checksum` | Set by a store on every revision it writes. |
| `provenance` | A list of entries saying who did what. A store adds one when you pass `by=`. |
| `links` | A list. A store adds a `supersedes` link on every revision. |
| `path` | A relative file path. A folder store saves the memory there. |
| `scope`, `evidence` | Lists, kept as given. |
| `protocol_version`, `stub`, `weight` | Kept as given. |
| `origin` | The store the memory was first written in. Set by the store. |
| `extra` | A dict with every other field, in order. |

Fields the spec does not name go in `extra`. They are written back out with the rest.

```python
m = omp.Memory("Door code is 4321.", extra={"use_constraints": ["no_export"]})
assert m.to_dict()["use_constraints"] == ["no_export"]
```

The list fields must be lists. A bare string raises `TypeError`:

```python
try:
    omp.Memory("hello", tags="preference")
except TypeError as e:
    print(e)   # tags must be a list, not str; did you mean tags=['preference']?
```

## Markdown and JSON forms

A memory has two forms.

- The **interchange form** has every field. It is what goes in export files and on disk.
- The **runtime form** is what an agent sees. It has only `identifier`, `path`, `title`,
  `media_type`, `stub`, `tags`, `created_at`, `valid_until` and `body`.

```python
m = omp.Memory(
    "Status updates are due Fridays from Sep 15.",
    identifier="status-day",
    title="Status updates move to Friday",
    tags=["preference"],
    created_at="2026-09-01T10:00:00Z",
)

m.to_dict()                  # interchange form, as a dict
m.to_runtime()               # runtime form, as a dict
print(m.to_markdown())       # runtime form: front matter plus body
m.to_markdown(full=True)     # interchange form: every field as front matter
```

`to_markdown()` prints:

```text
---
identifier: status-day
title: Status updates move to Friday
media_type: text/markdown
tags: ["preference"]
created_at: 2026-09-01T10:00:00Z
---

Status updates are due Fridays from Sep 15.
```

`to_dict()` leaves out fields that are `None` or an empty list. For JSON, pass it to
`json.dumps`:

```python
import json

text = json.dumps(m.to_dict(), indent=2)
```

`m.to_wire()` gives the sync binding's wire shape, where `version` is an object. You only need
it when you build a sync delta by hand.

## Read a memory

`omp.loads(text)` reads a string. It accepts JSON or markdown with front matter and works out
which it is.

```python
again = omp.loads(m.to_markdown())
assert again.title == "Status updates move to Friday"

again = omp.loads(text)          # the JSON from above
assert again == m                # two memories are equal when their to_dict() is equal
```

`omp.load(path)` reads a file. It accepts:

- a `.json` file holding one memory object,
- a markdown file with front matter,
- a file with a `<name>.meta.yaml` sidecar next to it (front matter wins where both set a
  field),
- a file with neither. Its name becomes the identifier, and `created_at` comes from the
  file's timestamp.

```python
from pathlib import Path

Path("memory.md").write_text(m.to_markdown(), encoding="utf-8")
print(omp.load("memory.md").identifier)      # status-day

Path("note.md").write_text("The office is closed on Dec 26.\n", encoding="utf-8")
print(omp.load("note.md").identifier)        # note.md
```

`Memory.from_dict(data)` reads a dict you already parsed.

None of the readers fill anything in or reformat anything. A field missing from the source
stays `None`. Run `omp.check()` on anything you did not write yourself.

`load()` and `loads()` read **one** memory. An export file holds many, so `omp.load()` refuses
it with a `ValueError`. Read export files with `store.import_from(path)`, see
[Stores](stores.md#export-and-import).

## Check a memory

`omp.check(memory)` returns a list of problems. An empty list means the memory is fine. It
takes a `Memory` or a dict and never raises.

```python
print(omp.check(m))                    # []
print(omp.check({"body": "hello"}))
# ["missing required field 'identifier'", "missing required field 'media_type'",
#  "missing required field 'created_at'"]
```

It checks that `identifier`, `media_type`, `created_at` and `body` are present, that
`media_type` looks like a MIME type, that timestamps are ISO 8601, that the list fields are
lists and that each provenance entry has an `id` and a `kind` of `human`, `agent` or `system`.

From the command line, `omp check <file>...` does the same for files. See
[Command line](cli.md#omp-check).

## Other things a memory can do

```python
copy = m.copy()                  # an independent copy
m.key                            # origin plus identifier as one string; stores index by it
m.compute_checksum()             # the checksum the memory should carry; sets nothing
m.compute_body_checksum()        # sha256 of the body; sets nothing
```
