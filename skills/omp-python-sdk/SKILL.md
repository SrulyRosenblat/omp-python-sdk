---
name: omp-python-sdk
description: Use the `omp` Python package (the Open Memory Protocol SDK, installed as `omp-sdk`) to read, write, store, export, import, serve and sync AI agent memories. Use this skill when working with the Open Memory Protocol in Python, when code imports `omp` or runs the `omp` command, when reading or writing OMP memory folders (markdown files with front matter), when exporting or importing memories, when serving or syncing a memory store over HTTP, or when exposing memory to an agent over MCP.
---

# omp: the Open Memory Protocol SDK for Python

`omp` stores AI agent memories as OMP memory objects. It uses only the standard library and
needs Python 3.10 or later. It is experimental: nothing in it is an adopted standard.

## Install

```bash
pip install git+https://github.com/SrulyRosenblat/omp-python-sdk.git
```

The package is `omp-sdk`. It imports as `omp` and installs an `omp` command.

## The calls that cover most work

```python
import omp

store = omp.open("./memory")         # a folder, one markdown file per memory; created if missing
scratch = omp.MemoryStore()          # same methods, nothing on disk

# remember: a new memory. tags is a list. by= is optional and names the author.
m = store.remember("User prefers concise answers.", title="Answer style",
                   tags=["preference"], by="user:jordan")

store.recall("concise")              # list[Memory], keyword match, at most 10 (limit=None: all)
store.get(m.identifier)              # Memory, or None; never raises

# revise: a new version of the same memory
store.revise(m.identifier, "User prefers short answers.", by="agent:notes")

len(store)                           # current memories
m.identifier in store                # True
for memory in store:
    print(memory.identifier, memory.title, memory.body)

# delete: stops serving it, history stays. forget: erases the content for good.
note = store.remember("Lunch is at noon.")
store.delete(note.identifier)
secret = store.remember("The door code is 4321.")
store.forget(secret.identifier, reason="user_request")

# export to one JSON file, import into another store
store.export_to("backup.omp.json")
receipt = scratch.import_from("backup.omp.json")     # a path, a dict or another store
print(receipt.outcomes())                            # ['accepted', 'accepted']
```

One memory without a store:

```python
one = omp.Memory("Status updates are due Fridays.", title="Status", tags=["decision"])
text = one.to_markdown()             # front matter plus body
same = omp.loads(text)               # from JSON or front-matter markdown text
omp.check(same)                      # [] when fine, else a list of problem strings
# omp.load("memory.md") reads ONE memory from a file
```

Serve a store over HTTP, connect to it, sync with it:

```python
auth = {"secret-token": ["omp:read", "omp:write", "omp:forget"]}   # token -> LIST of scopes
with omp.serve(store, port=0, auth=auth) as server:                # port=0 picks a free port
    remote = omp.connect(server.url, token="secret-token")         # sends nothing yet
    remote.info()                                                  # checks the server is there
    remote.recall("short")                                         # same methods as a local store
    result = scratch.sync(remote)                                  # pull, then push
    result.pulled.outcomes(), result.pushed.outcomes()             # one outcome per change
```

Tools for an agent, with or without MCP:

```python
tools = store.tools(format="anthropic")      # or "openai", or "mcp" (the default)
saved = store.call("remember", {"body": "Standup is at 9.", "tags": ["decision"]})
found = store.call("recall", {"query": "standup"})

mcp_server = omp.serve_mcp(store, port=0)    # HTTP; mcp_server.url ends in /mcp
mcp_server.close()
# omp.serve_mcp(store) with no port speaks MCP on stdio and blocks until stdin closes
```

## The command line

| Command | Same as |
|---|---|
| `omp remember ./memory "text" --title T --tag preference --by user:jordan` | `store.remember(...)`; prints the identifier |
| `omp recall ./memory words --limit 5 --json` | `store.recall("words", 5)` |
| `omp list ./memory --json` | every memory |
| `omp export ./memory backup.omp.json` | `store.export_to(...)` |
| `omp import ./memory backup.omp.json --dry-run` | `store.import_from(...)`; one outcome per line |
| `omp check file.md backup.omp.json` | `omp.check(...)`; exits 1 on problems |
| `omp serve ./memory --port 8800 --token T` | `omp.serve(...)`; runs until Ctrl-C |
| `omp sync ./memory http://127.0.0.1:8800 --token T` | `store.sync(omp.connect(...))` |
| `omp mcp ./memory` or `omp mcp ./memory --port 8765` | `omp.serve_mcp(...)`, stdio or HTTP |

`python -m omp` is the same program. `serve` and `sync` also read the token from `OMP_TOKEN`.
Exit codes: 0 fine, 1 failed, 2 bad arguments. An MCP client config for stdio:

```json
{"mcpServers": {"memory": {"command": "python", "args": ["-m", "omp", "mcp", "/abs/path/memory"]}}}
```

## Common mistakes

| Mistake | What happens | Do this |
|---|---|---|
| `tags="preference"` | `TypeError: tags must be a list, not str` | `tags=["preference"]` |
| `auth={"token": "omp:read"}` | `TypeError: the scopes of a static token must be a list of strings` | `auth={"token": ["omp:read"]}` |
| `omp.load("backup.omp.json")` | `ValueError: ... is an export, not one memory` | `store.import_from("backup.omp.json")` |
| `store.import_from("memory.md")` | `ValueError: ... is not an export file` | `store.apply(omp.load("memory.md"))` |
| Assuming `omp.connect(url)` proved the server is up | No error until the first call, then `omp.RemoteError` | Call `remote.info()` right after `connect()` |
| `store.sync("http://host:8800")` | `TypeError: sync() needs a remote store` | `store.sync(omp.connect("http://host:8800"))` |
| `omp.connect("http://host", token=...)` to a host that is not loopback | `ValueError: refusing to send a token` | Use `https://` |
| `omp.serve("./memory")` | `TypeError: omp.serve() needs a store` | `omp.serve(omp.open("./memory"))` |
| `store.revise(unknown_id, ...)` | `omp.MemoryNotFound` (a `KeyError`) | Check `store.get(id)` first, or `remember()` |
| `store.remember(..., identifier=existing)` | `ValueError: ... already exists; use revise()` | `store.revise(existing, ...)` |

Rules worth remembering:

- **Identifiers vs Memory objects.** `get`, `revise`, `delete`, `forget`, `branches` and `in`
  take an identifier string or the `Memory` itself. `remember()` returns a `Memory`; its id is
  `m.identifier`. Tool results from `store.call()` are plain dicts: use `result["identifier"]`.
- **`remember` vs `import_from`/`apply`.** `remember()` is for new content this store authors.
  Memories that come from elsewhere go through `import_from()` or `apply()`, which keep their
  identifier, version and origin.
- **Folder files.** A titled memory is saved as `<title-slug>.md`, an untitled one as
  `<identifier>.md`, and unknown fields go in `extra={...}`. Do not delete `.omp/state.json`.
  Editing a memory file by hand is fine: the store records it as a new revision.
- **Remote errors.** `omp.RemoteError` has `status`, `code` and `message`. `code` is
  `unreachable` when nothing answered and `invalid` when the answer was not from an OMP store.
  `omp.oauth.OAuthError` is a separate exception for token failures.
- **No TLS in the SDK.** `omp.serve()` speaks plain HTTP. Off loopback it needs `auth` and a
  TLS proxy in front.

## More detail

- [Memories](../../docs/memories.md): fields, markdown and JSON forms, `load`, `loads`, `check`
- [Stores](../../docs/stores.md): file naming, receipts and outcomes, branches, your own store
- [Remote stores and sync](../../docs/remote-and-sync.md): scopes, OAuth, timeouts, error codes
- [MCP server](../../docs/mcp.md): transports, tools, client config, auth
- [Command line](../../docs/cli.md): every subcommand with output
- [Errors](../../docs/errors.md): every exception and its fix
- [Spec coverage](../../docs/spec-coverage.md): what is and is not implemented
