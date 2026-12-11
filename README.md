# omp: a Python SDK for the Open Memory Protocol

`omp` reads, writes, stores, exchanges and syncs AI agent memories in the format of the
[Open Memory Protocol](https://github.com/The-AI-Disclosures-Project/Open-Memory-Protocol) (OMP).
It uses only the Python standard library.

Experimental. Nothing here is an adopted OMP standard, and neither are the specs it follows.

## Install

Python 3.10 or later. No runtime dependencies.

```bash
pip install git+https://github.com/SrulyRosenblat/omp-python-sdk.git
```

Or from a clone, which also gives you the examples and the tests:

```bash
git clone https://github.com/SrulyRosenblat/omp-python-sdk.git
cd omp-python-sdk
pip install -e .
```

The package is named `omp-sdk` and imports as `omp`. It also installs an `omp` command.

## Quickstart

Save this as `quickstart.py` and run it. It creates a `memory` folder and a `backup.omp.json`
file in the current directory.

```python
import omp

# A store is a folder with one markdown file per memory. It is created if missing.
store = omp.open("./memory")

# remember: write a new memory
m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
print(m.identifier, m.version)

# recall: find memories by keyword
for found in store.recall("concise"):
    print(found.body)

# revise: write a new version of the same memory
store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
print(store.get(m.identifier).body)

# export: write every memory to one JSON file
store.export_to("backup.omp.json")

# import: read that file into another store and see what happened to each memory
other = omp.MemoryStore()  # a store that keeps everything in memory
for line in other.import_from("backup.omp.json"):
    print(line.identifier, line.outcome)
```

It prints something like this. The identifier and the version are random.

```text
0b0f6a51-5a4e-4a43-9d0c-4c2a8f4f3b1e rv-3f9c2a7d1b20
User prefers concise answers.
User prefers short answers.
0b0f6a51-5a4e-4a43-9d0c-4c2a8f4f3b1e accepted
```

Now look at the file in `./memory`. It is plain markdown with the memory's fields as front
matter. You can edit it by hand, and the store picks the edit up as a new version.

The same from the command line:

```bash
omp remember ./memory "Status updates are due on Fridays." --tag decision
omp recall ./memory status
omp list ./memory
omp export ./memory backup.omp.json
```

## Adapt an existing memory store

Already have a memory system? Subclass `omp.Store`, implement four methods over your own
storage, and it speaks OMP. This one wraps a [Pinecone](https://www.pinecone.io) index:

```python
import json

import omp


class PineconeStore(omp.Store):
    """OMP on top of a Pinecone index whose `chunk_text` field has integrated embedding."""

    def __init__(self, index, namespace="memories"):
        self.docs, self.ns = index.documents, namespace

    def save(self, memory):          # store the current revision under memory.key
        self.docs.upsert(namespace=self.ns, documents=[{
            "_id": memory.key,
            "chunk_text": memory.body,                  # the text Pinecone embeds
            "omp": json.dumps(memory.to_dict()),        # the whole memory, to get it back
        }])

    def load(self, key):             # -> Memory or None
        got = self.docs.fetch(namespace=self.ns, ids=[key], include_fields=["omp"])
        doc = got["documents"].get(key)
        return omp.Memory.from_dict(json.loads(doc["omp"])) if doc else None

    def remove(self, key):
        self.docs.delete(namespace=self.ns, ids=[key])

    def all(self):                   # -> every stored Memory
        keys = [doc._id for doc in self.docs.list(namespace=self.ns)]
        return [m for m in map(self.load, keys) if m]

    def search(self, query, limit):  # optional: recall by meaning instead of keywords
        if not query:
            return list(self.all())[:limit]
        found = self.docs.search(
            namespace=self.ns, top_k=limit or 10, include_fields=["omp"],
            score_by=[{"type": "embed", "fields": ["chunk_text"], "query": query}],
        )
        return [omp.Memory.from_dict(json.loads(match.omp)) for match in found.matches]
```

Then use it like any other store:

```python
import os

from pinecone import Pinecone

pc = Pinecone(api_key=os.environ["PINECONE_API_KEY"])
store = PineconeStore(pc.index(name="agent-memory"))

m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
store.revise(m, "User prefers short answers.", by="agent:notes")
store.recall("how long should replies be?")     # semantic search, through Pinecone

store.export_to("backup.omp.json")              # a portable OMP export file
store.tools(format="anthropic")                 # remember / recall tools for an agent
omp.open("./memory").import_from(store)         # or copy it into a folder of markdown
server = omp.serve(store, port=8800)            # or serve it so other OMP stores can sync
```

The four methods are all you have to write. `omp.Store` supplies the rest: versions and
lineage, branches, deletes, forgets and tombstones, export and import, the change feed, sync,
the HTTP server and the agent tools. `memory.key` is the memory's origin plus its identifier;
use it as your primary key.

Two optional overrides: `search(query, limit)`, used above to recall by meaning, and
`load_state()` with `save_state(state=None)` to persist the store's change log and tombstones,
which are otherwise kept in memory.

The adapter follows Pinecone's Documents API (Python SDK v10 or later). The tests run it
against a stand-in index with the documented response shapes, not against Pinecone itself.
Pinecone is eventually consistent, so a memory may take a moment to show up in a search.
[`examples/06_adapt_sqlite.py`](examples/06_adapt_sqlite.py) is the same idea over SQLite and
runs with no account. More detail: [Stores](docs/stores.md#write-your-own-store).

## Quick tour

```python
import omp

# one memory
m = omp.Memory("Status updates are due Fridays from Sep 15.",
               title="Status updates move to Friday", tags=["preference"])
m.to_dict()        # interchange form: every field
m.to_runtime()     # runtime form: what an agent sees
m.to_markdown()    # runtime form as front matter + body (spec Appendix A)
m = omp.load("memory.json")       # also reads .md with front matter, a sidecar, or neither
m = omp.loads(text)               # JSON or front-matter markdown, sniffed
omp.check(m)                      # [] or a list of problem strings

# a store
store = omp.open("./memory")      # a folder of markdown; a bare folder works
m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
store.recall("concise")           # list[Memory], current reads only
store.get(m.identifier)
store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
store.delete(m.identifier, by="user:jordan")
store.forget(m.identifier, reason="user_request", by="user:jordan")   # leaves a tombstone

# exchange
store.export_to("backup.omp.json")
receipt = other.import_from("backup.omp.json")     # also accepts another Store
for line in receipt:
    print(line.identifier, line.outcome, line.reason)

# an agent
tools = store.tools()                     # remember / recall, MCP shape (inputSchema)
tools = store.tools(format="openai")      # {"type": "function", "function": {...}}
tools = store.tools(format="anthropic")   # {"name", "description", "input_schema"}
result = store.call("recall", {"query": "status updates"})
```

## Use a served store

`omp.connect()` gives you a served store that you use like a local one, and `sync()` keeps a
local folder in step with it.

```python
import omp
from omp import oauth

# serve a store
server = omp.serve(store, port=8800, auth={"secret-token": ["omp:read", "omp:write"]})
server.url, server.port            # server.close(), or use it as a context manager

# use a served store like a local one
remote = omp.connect("http://127.0.0.1:8800", token="secret-token")
m = remote.remember("Status updates are due Fridays.")
remote.recall("status")

# keep a local store in step with it
store = omp.open("./memory")
result = store.sync(remote)        # pull, then push; also omp.sync(store, remote)
result.pulled, result.pushed       # Receipts
store.sync(remote, dry_run=True)   # the receipts both ways, nothing stored, no cursor moved
```

`auth` also takes the OAuth helpers in `omp.oauth` (`client_credentials`, `login`,
`introspection`, `jwt`). `omp.RemoteError` says what went wrong when a store is unreachable or
refuses a request. Details: [Remote stores and sync](docs/remote-and-sync.md).

## Examples

The scripts in [`examples/`](examples) each run on their own, work in a temporary folder and
print what they do.

| Script | What it shows |
|---|---|
| [`01_folder_store.py`](examples/01_folder_store.py) | remember, recall, revise, delete and forget in a folder store, and the files on disk |
| [`02_export_import.py`](examples/02_export_import.py) | moving memories between two stores with an export file, and reading the receipt |
| [`03_serve_and_sync.py`](examples/03_serve_and_sync.py) | serving a store over HTTP on localhost, using it remotely, and syncing a folder with it |
| [`04_mcp_server.py`](examples/04_mcp_server.py) | serving a folder to MCP clients and calling its tools the way a client does |
| [`05_agent_tools.py`](examples/05_agent_tools.py) | the `remember` and `recall` tools for an agent, on top of your own storage |
| [`06_adapt_sqlite.py`](examples/06_adapt_sqlite.py) | adapting an existing database, a SQLite table, into an OMP store that exports, serves and syncs |

```bash
python examples/01_folder_store.py
```

## Documentation

The guides are in [`docs/`](docs/README.md). Each covers one job.

| Page | What it covers |
|---|---|
| [Quickstart](docs/quickstart.md) | Install the SDK and get a working store in a few minutes |
| [Memories](docs/memories.md) | The `Memory` object, its markdown and JSON forms, `load`, `loads` and `check` |
| [Stores](docs/stores.md) | Folder stores, the store methods, export and import, and writing your own store |
| [Remote stores and sync](docs/remote-and-sync.md) | Serving a store over HTTP, connecting to one, syncing, tokens and OAuth |
| [MCP server](docs/mcp.md) | Giving an agent the `remember` and `recall` tools over MCP or directly |
| [Command line](docs/cli.md) | Every `omp` subcommand with an example and its output |
| [Errors](docs/errors.md) | The exceptions you can hit, what each means and what to do |
| [Spec coverage](docs/spec-coverage.md) | What is implemented, what is not, and which proposed rules the SDK follows |

## Agent skill

[`skills/omp-python-sdk`](skills/omp-python-sdk/SKILL.md) is a skill that teaches an AI coding
agent to use this library. Copy or symlink that folder into `~/.claude/skills/`, or into a
project's `.claude/skills/`, to make it available. See
[Install this skill](docs/README.md#install-this-skill).

## Development

```bash
pip install -e '.[dev,jwt]' # pytest, ruff and cryptography
pytest
ruff check
```

The tests run every script in `examples/`, the quickstart above and every Python block in
`docs/` and in the skill.

Some tests are skipped unless something extra is present:

- `tests/test_interop.py` runs the SDK against the Files store prototype of the sync binding
  (`sync-store-files/server.py` in the `omp-sync-binding` repository). That repository is
  private. Without access to it these tests are skipped, and that is expected. With access, set
  `OMP_SYNC_STORE_FILES` to the path of its `sync-store-files` folder.
- Three tests in `tests/test_mcp.py` check the MCP server against the official client and need
  the `mcp` package.
- The JWT tests in `tests/test_oauth.py` and one in `tests/test_auth_e2e.py` need `cryptography`,
  which the `jwt` extra installs.

## License

Apache 2.0 (see [LICENSE](LICENSE)).
