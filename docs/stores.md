# Stores

A store holds memories and keeps their history straight. This page covers the two stores that
come with the SDK, every store method, export and import, and writing your own store.

## Two ready stores

```python
import omp

store = omp.open("./memory")     # a folder with one markdown file per memory
scratch = omp.MemoryStore()      # keeps everything in memory; nothing is written to disk
```

`omp.open(path)` creates the folder if it is missing. It is the same as
`omp.FolderStore(path)`. There is nothing to close: every write is on disk when the call
returns.

Both stores have the same methods. So does a remote store, see
[Remote stores and sync](remote-and-sync.md).

## remember

`remember(body, by=None, **fields)` writes a new memory and returns it.

```python
m = store.remember(
    "User prefers concise answers.",
    title="Answer style",
    tags=["preference"],
    by="user:jordan",
)
print(m.identifier, m.version)
```

The keyword arguments are the fields of `Memory`: `title`, `tags`, `identifier`, `path`,
`valid_until`, `extra` and the rest. See [Memories](memories.md#the-fields). An unknown name
raises `TypeError`. An identifier that is already taken raises `ValueError`.

`by=` names who made the change and is optional. An id starting with `user:`, `human:` or
`person:` is recorded as a human. `agent:` or `model:` is an agent. Anything else is a system.
Without `by=` no provenance entry is added.

## recall and get

`recall(query="", limit=10)` returns a list of memories, best match first. The match is a plain
keyword scan of title, body and tags. An empty query matches everything. Memories past their
`valid_until` are left out.

```python
store.recall("concise")          # [Memory(...)]
store.recall()                   # any memory, at most 10
store.recall(limit=None)         # everything
```

`get(identifier)` returns one memory, or `None`. It never raises for a missing, deleted or
forgotten memory.

```python
assert store.get(m.identifier).body == "User prefers concise answers."
assert store.get("no-such-id") is None
```

## revise

`revise(identifier, body=None, by=None, **fields)` writes a new version of a memory and returns
it. The identifier stays the same. The version changes, and the new revision links to the one
it replaces.

```python
revised = store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
assert revised.version != m.version
assert revised.extra["ancestors"] == [m.version]

store.revise(m.identifier, tags=["preference", "style"])     # body unchanged
```

`revise()` cannot set `identifier`, `version` or `checksum`. It raises `omp.MemoryNotFound`
when no current memory has that identifier.

## delete and forget

These are different.

`delete(identifier, by=None, reason=None)` writes a delete revision and returns its version.
The memory stops being served. The history stays, and the delete travels to other stores
through export and sync.

`forget(identifier, reason="user_request", by=None)` erases the content of every revision the
store holds and leaves a tombstone. It returns the tombstone as a dict. It cannot be undone:
any later copy of the memory is rejected on import. `reason` is one of `user_request`, `legal`,
`retention_expiry` or `error`.

```python
note = store.remember("Lunch is at noon today.")
store.delete(note.identifier, by="user:jordan")

secret = store.remember("The door code is 4321.")
tombstone = store.forget(secret.identifier, reason="user_request", by="user:jordan")

assert store.get(note.identifier) is None
assert store.get(secret.identifier) is None
```

After a delete or a forget the identifier cannot be used for a new memory. Both raise
`omp.MemoryNotFound` when there is nothing to delete or forget.

## len, iteration and `in`

A store behaves like a collection of its current memories. Deleted and forgotten ones do not
count.

```python
print(len(store))                    # 1
for memory in store:                 # every current memory
    print(memory.identifier, memory.title)
assert m.identifier in store
assert "no-such-id" not in store
```

Iteration includes memories past `valid_until`. `recall()` does not. A store is always truthy,
so `if store:` does not depend on whether it is empty.

## Pass a Memory in place of an identifier

Wherever a method asks for an identifier, the `Memory` itself works too.

```python
assert m in store
store.revise(m, "User prefers brief answers.")
assert store.get(m).body == "User prefers brief answers."
```

The store looks the memory up by its identifier. It does not read the body or the version of
the object you pass, so an old copy is fine.

## Folder stores on disk

A folder store keeps one file per memory. The front matter holds every field and the rest of
the file is the body.

A new memory's file name is chosen like this:

1. If the memory has a `path` that is a safe relative path, that path is used.
2. Otherwise, if it has a `title`, the name is the title as a slug plus `.md`. The slug is the
   title in lower case with every run of other characters turned into `-`, cut to 60
   characters.
3. Otherwise the name is the identifier as a slug plus `.md`.

If the name is taken, `-2`, `-3` and so on are added. A revision is written to the file the
memory already has, so revising a title does not rename the file.

```python
import os

print(sorted(os.listdir("memory")))      # ['.omp', 'answer-style.md']

untitled = store.remember("Status updates are due on Fridays.")
assert os.path.exists(f"memory/{untitled.identifier}.md")

filed = store.remember("Sprint ends Thursday.", path="work/sprint.md")
assert os.path.exists("memory/work/sprint.md")
```

What else is in the folder:

- `.omp/state.json` holds the store's state: its origin, change log, branches and forget
  tombstones. Do not delete it. Without it the store starts again from the files alone.
- Hidden files and folders are left alone.
- A file that is not UTF-8 text, or whose front matter cannot be read, is skipped and never
  changed.
- A memory whose `path` does not end in `.md` is saved as the bare body, with its fields in a
  `<name>.meta.yaml` sidecar next to it.

### Files you write by hand

Any text file you drop into the folder is a memory. Without front matter, its relative path is
its identifier. The store does not rewrite such a file just because it read it.

```python
with open("memory/office.md", "w", encoding="utf-8") as f:
    f.write("The office is closed on Dec 26.\n")

assert store.get("office.md").body == "The office is closed on Dec 26.\n"
```

If you edit a file the store wrote, the store notices the next time it is used and records the
edit as one new revision.

```python
before = store.get(untitled.identifier)
path = f"memory/{untitled.identifier}.md"
with open(path, encoding="utf-8") as f:
    text = f.read()
with open(path, "w", encoding="utf-8") as f:
    f.write(text.replace("Fridays", "Mondays"))

after = store.get(untitled.identifier)
assert "Mondays" in after.body
assert after.version != before.version
```

A file you remove by hand simply disappears from the store. It is not turned into a delete
revision. Use `store.delete()` when other stores should learn about it.

## Export and import

`export_to(path)` writes every memory to one JSON file and returns the file's manifest.
`import_from(source)` reads one in and returns a `Receipt`.

```python
manifest = store.export_to("backup.omp.json")
print(manifest["origin"], manifest["selection"])     # store:... snapshot

other = omp.MemoryStore()
receipt = other.import_from("backup.omp.json")
for line in receipt:
    print(line.identifier, line.outcome, line.reason)

print(receipt.outcomes())            # ['accepted', 'accepted', ...]
```

`import_from()` takes a path to an export file, an export already parsed into a dict, a list of
memories, or another store:

```python
again = other.import_from(store)                 # another store as the source
assert set(again.outcomes()) == {"unchanged"}    # importing twice changes nothing

preview = omp.MemoryStore().import_from(store, dry_run=True)
assert preview.dry_run                           # the receipt, with nothing stored
```

`export()` returns the same export as a dict without writing a file.

An import keeps each memory's `origin` and `identifier`. Tombstones of forgotten memories are
part of every export, so a forget reaches the other store. Memories whose `use_constraints`
include `no_export` are left out.

### The receipt

A `Receipt` has one `ReceiptLine` per memory. You can loop over it, index it and take its
`len()`. Each line has `identifier`, `origin`, `version`, `outcome` and `reason`.

| Outcome | Meaning |
|---|---|
| `accepted` | Stored as the current revision. |
| `unchanged` | The store already had this revision. |
| `stale` | The store has a later revision. Nothing changed. |
| `branched` | The incoming revision and the store's were written independently. Both are kept. |
| `transformed` | An unversioned memory replaced an unversioned one with different content. |
| `conflict` | Same version as a held revision but different content. Nothing changed. |
| `rejected` | Not stored. `reason` is `forgotten`, `invalid` or `unsupported`. |

A bad item never raises. It gets a `rejected` line and the rest are applied.

### Branches

When two stores revise the same memory independently and then exchange, the receiving store
keeps both revisions. One is served and the other is a branch. `branches(identifier)` returns
the others. `revise()` supersedes all of them and so resolves the branch.

```python
a, b = omp.MemoryStore(), omp.MemoryStore()
shared = a.remember("Standup is at 9.")
b.import_from(a)

a.revise(shared, "Standup is at 9:30.")
b.revise(shared, "Standup is at 10.")

assert b.import_from(a).outcomes() == ["branched"]
assert b.get(shared).body == "Standup is at 10."
assert [x.body for x in b.branches(shared)] == ["Standup is at 9:30."]

b.revise(shared, "Standup is at 9:45.")
assert b.branches(shared) == []
```

## apply

`apply(delta, source=None, dry_run=False)` is the one code path behind imports and sync. Use
it directly when you already hold memories in Python and not in a file.

```python
loose = omp.Memory("Parking is in lot B.", identifier="parking")
receipt = other.apply(loose)                     # one Memory
receipt = other.apply([loose, loose.to_dict()])  # a list of Memory objects or dicts
receipt = other.apply(store.export())            # an export dict
print(receipt.outcomes())
```

`apply()` does not take a file path or a store. Use `import_from()` for those. To bring in one
memory file, load it first: `store.apply(omp.load("memory.md"))`.

Use `remember()` for something new that this store is the author of. Use `apply()` or
`import_from()` for memories that come from somewhere else: they keep their identifier,
version and origin.

## The change feed

Every store keeps a log of its changes. Sync is built on it, and you can read it yourself.

```python
delta = store.changes()                           # everything, as a first page
later = store.changes(since=delta["cursor"])      # what changed after that
assert later["memories"] == [] and later["has_more"] is False
print(store.head)                                 # the cursor of the newest change
```

A delta is a dict with `manifest`, `memories`, `tombstones`, `cursor` and `has_more`. When
`has_more` is true, ask again with the cursor. `store.wait(cursor, timeout)` blocks until
something changes after `cursor` and returns whether it did.

A cursor that this store's feed did not issue raises `omp.CursorExpired`. Call `changes()`
again without `since`.

## Tools for an agent

`store.tools()` and `store.call()` give a model the `remember` and `recall` tools on top of any
store. See [MCP server](mcp.md#the-same-tools-without-mcp).

## Write your own store

To put your own storage behind this API, subclass `omp.Store` and implement four methods.

```python
class DictStore(omp.Store):
    """A store over a plain dict. Replace the dict with your database or API."""

    def __init__(self):
        self.rows = {}

    def save(self, memory):          # store the current revision under memory.key
        self.rows[memory.key] = memory.to_dict()

    def load(self, key):             # -> Memory or None
        row = self.rows.get(key)
        return omp.Memory.from_dict(row) if row else None

    def remove(self, key):           # drop whatever is stored under key
        self.rows.pop(key, None)

    def all(self):                   # -> every stored Memory
        return [omp.Memory.from_dict(row) for row in self.rows.values()]


mine = DictStore()
kept = mine.remember("User prefers concise answers.", by="agent:example")
mine.revise(kept, "User prefers short answers.")
assert mine.recall("short")[0].identifier == kept.identifier
assert len(mine.rows) == 1
```

`memory.key` is the memory's origin plus its identifier as one string. Use it as your primary
key.

The subclass gets everything else from `omp.Store`: versions and lineage, branches, deletes,
forgets and tombstones, export and import, the change feed, sync and the agent tools.

Two more methods are optional:

- `search(query, limit)` returns matching memories, best first. Override it to rank recall
  your own way. The default scans `all()` for keywords.
- `load_state()` and `save_state(state=None)` persist `store.state`, a JSON-ready dict with
  the store's origin, change log, tombstones and branches. By default it is kept in memory
  and lost when the process ends. Override both when your storage outlives the process.

[`examples/05_agent_tools.py`](../examples/05_agent_tools.py) is a complete store of this kind
that runs.
