# omp: a Python SDK for the Open Memory Protocol

A small, standard-library-only Python SDK for the [Open Memory Protocol](https://github.com/The-AI-Disclosures-Project/Open-Memory-Protocol). It
targets the editors' working spec v0.6 ([`SPEC.md`](https://github.com/The-AI-Disclosures-Project/Open-Memory-Protocol/blob/main/SPEC.md)) for the memory object and
exchange, and the draft sync binding for the change feed and the receiving rules.

Experimental. Nothing here is an adopted OMP standard, and neither are the specs it follows.

## Install

```bash
pip install -e .            # no runtime dependencies
pip install -e '.[jwt]'     # adds cryptography, used only by omp.oauth.jwt()
pip install -e '.[dev]'     # pytest and ruff
```

Python 3.10 or later. The package is `omp-sdk` and imports as `omp`.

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

# your own memory system
class MyStore(omp.Store):
    def save(self, memory): ...    # store the current revision under memory.key
    def load(self, key): ...       # -> Memory or None
    def remove(self, key): ...
    def all(self): ...             # -> iterable of Memory
    def search(self, query, limit): ...   # optional; the default scans all()

# an agent
tools = store.tools()                     # remember / recall, MCP shape (inputSchema)
tools = store.tools(format="openai")      # {"type": "function", "function": {...}}
tools = store.tools(format="anthropic")   # {"name", "description", "input_schema"}
result = store.call("recall", {"query": "status updates"})
```

`omp.MemoryStore()` keeps everything in memory. A subclass that implements only `save`, `load`,
`remove` and `all` gets everything else: versions and lineage, branches, deletes, forgets and
tombstones, export and import, the change feed and the agent tools. Its store state (origin,
change log, tombstones, branches) is kept in memory unless it also overrides `load_state()` and
`save_state(state=None)`.

## What is implemented

- **The memory object.** Every field of the 1.3 table as an attribute, plus `origin`; any other
  field, including proposed and dot-prefixed extension fields, is kept in `memory.extra` in order
  and written back. Timestamps are never reformatted.
- **Front matter.** A YAML-subset reader and writer of its own (never PyYAML), which reads spec
  Appendices A and B verbatim, plus `<file>.meta.yaml` sidecars (front matter wins).
- **Stores.** `remember`, `recall`, `get`, `revise`, `delete`, `forget`, `branches`, every
  revision stamped with a fresh `version`, `supersedes` links, `ancestors`, `updated_at`,
  `checksum`, `body_checksum` and, when `by=` is given, a provenance entry. Without `by=` no entry
  is added (3.1.5: never guess).
- **Receiving.** `store.apply(delta)` is the one code path for imports and for sync. Outcomes:
  `accepted`, `unchanged`, `stale`, `branched`, `transformed`, `conflict`, `rejected` (reasons
  `forgotten`, `invalid`, `unsupported`). Concurrent revisions are all kept; `revise` supersedes
  every one of them and so resolves a branch. A delete against a concurrent edit is a branch.
- **Forget.** Erases the body of every revision held, including branches, keeps a tombstone
  forever, sends it in every export and feed, and rejects any later copy of the memory.
- **Export and import.** A JSON snapshot file with a manifest. Imports keep `origin` and
  `identifier`, never fail on a dangling link or evidence reference, and are idempotent.
- **The change feed.** `store.changes(since, limit, exclude_source)`, `store.head` and
  `store.wait(cursor, timeout)`, in the sync binding's wire shape. A cursor from another feed
  raises `omp.CursorExpired`.
- **Folder store.** `omp.open(path)`: one file per memory, state in `.omp/state.json`. Bare
  files are read as memories and never rewritten just because they were read. A hand edit to a
  versioned file becomes exactly one new revision.

## What is not implemented

- Profiles (minimal, audit, access-controlled, markdown loading): out of scope by decision. No
  profile checks, no profile names in manifests.
- Full-history exports (U-6), hash chains (`previous_checksum`, U-5) and undo windows.
- Merging by rule (sync spec 6.2): concurrent revisions always stay a branch, never `merged`.
- Re-graining, staging imported memories, and `pending` review of incoming revisions.
- `store.apply()` and file imports ignore acknowledgements and `withdrawn` entries and reject
  `body_omitted` as `unsupported`. `store.sync()` handles all three (see Remote stores and auth).
- A file removed from a folder by hand simply disappears from the store; it is not turned into a
  delete revision.
- Recall is a plain keyword scan. Ranking is left to implementations.

## Where the SDK follows a proposed rule

Most of what the SDK does rests on v0.6 proposals that the group has not yet accepted:

| Rule | Where it shows |
|---|---|
| I-4 scalar `version` | `version` is a scalar on the object; the older `{value, comparator}` object is unwrapped on read |
| I-8 identifier kept on import | imports keep `origin` + `identifier`; a per-memory `origin` travels on export |
| I-17 string body, `body_encoding` | checksums hash base64-decoded bytes when `body_encoding: base64` |
| I-21 extension fields | unknown fields are preserved in `extra` |
| I-23b `use_constraints` | memories carrying `no_export` are left out of every export |
| U-1 `checksum`, `body_checksum` | both set on every revision the SDK writes |
| U-10 tombstone as a memory object | how forgets appear in export files |
| U-11 `scope` from a tool | a `scope` argument to `store.call()` is ignored |
| U-12 runtime projection | `to_runtime()` never carries `checksum`, `scope`, `origin`, `version` or lineage |
| U-14 retry identity, `conflict` | re-imports are `unchanged`; same version with a different body is `conflict` |
| U-15 bare files and sidecars | how the folder store and `omp.load` read files without front matter |

The versioning, lineage, branch, delete and feed rules come from the sync binding draft, whose
comparator is `ancestry`: a revision is later than another when the other's version is in its
`ancestors` or `supersedes` links. For records from other systems with integer versions and no
lineage, the larger integer is later.

Two deliberate departures:

- **No `imported` provenance entry.** Proposal I-22 asks a receiver to add one. The SDK follows
  sync spec 7.1 instead: an incoming record is never modified, and what the store learns about
  where it came from stays in its own state and in the receipt.
- **Received `checksum` values are kept, not verified.** U-1 is only proposed and other systems
  hash differently. A wrong `body_checksum` is rejected as `invalid`.

## Remote stores and auth

The draft sync binding's HTTP wire, both ends.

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

**Client.** `omp.connect(url, token=None, auth=None, timeout=30)` returns a `RemoteStore`: an
in-memory replica that pulls from the server before every read (`get`, `recall`, `branches`,
`export`) and pushes after every write (`remember`, `revise`, `delete`, `forget`). If the server
refuses a write, the replica is dropped and rebuilt from the server, and `omp.RemoteError` is
raised. The raw calls are there too: `info()`, `pull(since=None, limit=None, wait=None)` and
`push(delta, dry_run=False, idempotency_key=None)`. Every error from the server is an
`omp.RemoteError` with `status`, `code` and `message`; the only retry is one after a
401, once `auth.rejected()` has been told. A token is never sent over plain `http` except
to a loopback host: `connect()` refuses before any request is made.

**Sync.** `store.sync(remote, dry_run=False, wait=None)` pulls every page of the remote's feed
since the cursor kept in `store.state["peers"][remote.url]` and applies it with the same
receiving rules as an import, then pushes this store's own changes since its last push, leaving
out what came from that remote. A `410` or a changed `feed_id` means the server lost or rebuilt
its log: the client pulls again from the start and pushes its whole current state, so a store
replaced by an empty one gets everything back. Bodies a server left out (`body_omitted`) are
fetched from `GET /omp/body`, whether the answer is a JSON object or the raw bytes. `withdrawn`
entries remove the local copy without a tombstone and are never passed on. A forget applied
from a pull is acknowledged in `acks` on the push that follows.

**Server.** `omp.serve(store, host="127.0.0.1", port=0, auth=None, public_url=None,
block=False)` answers `GET /omp/info`, `GET /omp/changes` (`since`, `limit`, `wait` up to 25
seconds), `POST /omp/changes` (`dry_run`, `Idempotency-Key`: a replay returns the first
answer and applies nothing) and `GET /omp/body`, with the error bodies and codes of the sync
spec's table (`410 cursor_expired`, `413 too_large` above `server.max_body`, 16 MiB by
default). A push is checked as a whole first; a malformed one is a 400 and nothing is applied.
The store's `conflict` outcome goes on the wire as `rejected` / `invalid`.

`auth` is `None` (only when bound to loopback), a dict of token to scopes, or a verifier such as
`oauth.introspection(...)` or `oauth.jwt(...)`. Both GETs need `omp:read`. A push needs
`omp:write` or `omp:forget` (else 403), and inside it a forget without `omp:forget`, or a memory
or delete without `omp:write`, gets a `rejected` / `forbidden` receipt while the rest is applied.
When the verifier names `authorization_servers`, the server publishes
`/.well-known/oauth-protected-resource` and points every 401 at it, which is how
`oauth.client_credentials()` and `oauth.login()` find the authorization server with nothing but
the store's address. If the verifier cannot reach the authorization server the answer is 503,
never 401.

**TLS is not in the SDK.** The server speaks plain HTTP. Anywhere other than loopback, run it
behind a proxy that terminates TLS, and pass the address clients use as `public_url`: it is the
resource named in the metadata document and in the 401 challenges.

What the remote side leaves out: merging by rule, routes (everything syncs), trust levels and
`pending` review, per-token visibility (the server never sends `withdrawn`), and the undo
window. The server accepts acknowledgements but neither stores nor relays them. It never leaves
a body out of its feed. Live sync loops are left to the caller: `store.sync(remote, wait=25)` in
a loop is one.

`tests/test_interop.py` runs the SDK against the Files store prototype of the sync binding
(`sync-store-files/server.py`, in the `omp-sync-binding` repository). Set
`OMP_SYNC_STORE_FILES` to its folder, or keep that repository beside this one; without it the
module is skipped.

## MCP server

The same two tools, `remember` and `recall`, served to any Model Context Protocol client.

```python
omp.serve_mcp(store)                          # stdio: returns when stdin closes
server = omp.serve_mcp(store, port=8765)      # Streamable HTTP at http://127.0.0.1:8765/mcp
server.url                                    # server.close(), or use it as a context manager
store.serve_mcp(port=8765)                    # the same call as a method
```

```bash
python -m omp mcp ./memory                    # stdio; `omp mcp ./memory` once installed
python -m omp mcp ./memory --port 8765        # HTTP
python -m omp mcp ./memory --by agent:claude-code
```

A client config for stdio, and for HTTP:

```json
{"mcpServers": {"memory": {"command": "python", "args": ["-m", "omp", "mcp", "./memory"]}}}
{"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

`omp.serve_mcp(store, port=None, host="127.0.0.1", auth=None, public_url=None, by=None,
block=False, name="omp-memory")`. `port=None` is stdio; any integer, 0 for an OS-chosen port,
is HTTP on a background thread, or in the calling thread with `block=True`. The tools are
exactly `store.tools()` and every call goes through `store.call()`; a successful call returns
its JSON as one text item, and a call that fails (revising an identifier that does not exist)
is a result with `isError: true`. Writes are made `by` the contributor given, else
`agent:<clientInfo.name>` on stdio and `agent:mcp-client` on HTTP, so the provenance entry is
always of kind `agent`.

It speaks protocol versions 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05 (the ones the
official `mcp` Python package supports), answering a client's version when it knows it and
2025-11-25 otherwise. It answers `initialize`, `ping`, `tools/list` and `tools/call`; anything
else is JSON-RPC `-32601`. On stdio it reads and writes one message per line and writes
nothing else to stdout. On HTTP a POST to `/mcp` carrying a request gets `application/json`, one
carrying a notification or a response gets `202`; `GET` and `DELETE` are `405`. A request with
a foreign `Origin` (not loopback, not the origin of `public_url`) is a `403`, and one naming an
unsupported `MCP-Protocol-Version` a `400`.

`auth` works as for `omp.serve()`, on HTTP only: `recall` needs `omp:read`, `remember` needs
`omp:write`, a missing or invalid token is a `401` and a missing scope a `403` with
`error="insufficient_scope"`. With an OAuth verifier the protected resource metadata for the
endpoint is served at `/.well-known/oauth-protected-resource/mcp`, which is where MCP clients
look for it; `public_url` is the endpoint's address as clients see it, e.g.
`https://memory.example.com/mcp`.

What it leaves out: resources, prompts, sampling and every other capability but tools;
sessions (`Mcp-Session-Id`), server-sent events and the `GET` stream; JSON-RPC batches; list
pagination; progress, cancellation and logging notifications. The SDK does not depend on the
`mcp` package; `tests/test_mcp.py` uses it, when installed, to check the server against the
official client over both transports.

## Test

```bash
pip install -e '.[dev]'
pytest
```

## License

Apache 2.0 (see [LICENSE](LICENSE)).
