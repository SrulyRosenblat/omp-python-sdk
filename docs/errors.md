# Errors

The exceptions you can hit when using `omp`, what each one means and what to do about it.

Error messages are written to be read. Most say what was wrong and name the call to use
instead, so print the exception before looking anything up.

## The exceptions

| Exception | Raised by | Meaning | What to do |
|---|---|---|---|
| `omp.MemoryNotFound` | `revise`, `delete`, `forget`, `store.call("remember", ...)` with an `identifier` | No current memory has that identifier. It never existed, was deleted or was forgotten. | Check with `store.get(id)` first, which returns `None` and never raises. A deleted or forgotten identifier cannot be revised: `remember()` the content again under a new one. |
| `omp.CursorExpired` | `store.changes(since=...)`, `store.wait(cursor, ...)` | The cursor was not issued by this store's current change feed. | Call `changes()` again without `since`. Take cursors from `store.head` or from `changes()["cursor"]`. |
| `omp.RemoteError` | Every call on a `RemoteStore`, `store.sync()`, `omp.sync()` | Talking to a remote store failed. `status`, `code` and `message` say how. | Look at `code`. See the table in [Remote stores and sync](remote-and-sync.md#error-handling). |
| `omp.oauth.OAuthError` | The first call on a store connected with `auth=oauth...`, and the `omp.oauth` helpers | A token could not be obtained: discovery, the token request or the sign-in failed, or a URL was refused. | Read the message. Check `e.error` and `e.url`. It is not a `RemoteError`, so catch it separately. |
| `ValueError` | Many calls | An argument has the right type but a value that cannot be used. See below. | Fix the argument. |
| `TypeError` | Many calls | An argument has the wrong type. See below. | Fix the argument. |
| `FileNotFoundError`, `IsADirectoryError`, `NotADirectoryError` | `omp.load`, `omp.open`, `import_from` | The path is missing, or is a folder where a file is needed, or a file where a folder is needed. | Use `omp.open()` for folders, `omp.load()` for one memory file, `import_from()` for an export file. |
| `OSError` | `omp.serve`, `omp.serve_mcp` | The port cannot be bound. | Pick another port, or `port=0` for a free one. |
| `ImportError` | `omp.oauth.jwt` | The `cryptography` package is not installed. | Install the `jwt` extra. |
| `NotImplementedError` | Any method of a bare `omp.Store` subclass | The subclass has not implemented `save`, `load`, `remove` or `all`. | Implement them, or use `omp.MemoryStore()` or `omp.open(path)`. |

`MemoryNotFound` is a `KeyError`, so `except KeyError` catches it. `CursorExpired`,
`RemoteError` and `OAuthError` derive directly from `Exception`.

Things that do **not** raise:

- `store.get(id)` returns `None` for a missing, deleted or forgotten memory.
- `store.recall(...)` returns `[]` when nothing matches.
- `omp.check(m)` returns a list of problems.
- `store.apply()` and `store.import_from()` give a bad item a `rejected` line in the receipt and
  carry on with the rest.
- `omp.connect(url)` does not talk to the server, so it cannot fail because the server is down.

## MemoryNotFound

```python
import omp

store = omp.MemoryStore()

try:
    store.revise("no-such-id", "new text")
except omp.MemoryNotFound as e:
    print(e.identifier)    # no-such-id
    print(e)               # no memory has the identifier 'no-such-id' in this store

m = store.remember("Lunch is at noon.")
store.delete(m)
try:
    store.revise(m, "Lunch is at one.")
except KeyError as e:      # MemoryNotFound is a KeyError
    print(e)               # memory '...' was deleted, so there is nothing to revise; ...
```

## CursorExpired

```python
try:
    store.changes(since="feed:someone-else/3")
except omp.CursorExpired:
    delta = store.changes()            # start again from the beginning
```

## RemoteError and OAuthError

```python
remote = omp.connect("http://127.0.0.1:9")     # nothing is sent yet
try:
    remote.info()
except omp.RemoteError as e:
    print(e.status, e.code)            # None unreachable
    print(e.message)                   # GET http://127.0.0.1:9/omp/info failed: nothing is listening ...
```

`e.code` is `unreachable` when there was no HTTP answer at all, and `invalid` when something
answered but not as an OMP store. Other codes come from the server: `unauthenticated`,
`forbidden`, `cursor_expired`, `too_large` and so on.

`OAuthError` only appears when you pass an `omp.oauth` object as `auth=`. See
[Remote stores and sync](remote-and-sync.md#error-handling).

## ValueError cases

| Call | Cause |
|---|---|
| `store.remember(..., identifier=x)` | The identifier already exists, was deleted or was forgotten. Use `revise()` for an existing one. |
| `store.forget(..., reason=x)` | `reason` is not one of `user_request`, `legal`, `retention_expiry`, `error`. |
| `store.recall(..., limit=-1)` | `limit` is negative. |
| `store.tools(format=x)` | `format` is not `mcp`, `openai` or `anthropic`. |
| `store.call(name, args)` | Unknown tool, a missing `body`, `tags` given as a string, or a `limit` that is not a number. |
| `omp.loads(text)` | The text is neither a JSON object nor markdown with front matter. |
| `omp.load(path)` | The file is not UTF-8, is not valid JSON, or is an export file. |
| `store.import_from(path)` | The file is not an export: it is not JSON, or it holds one memory. |
| Any call on a folder store | `.omp/state.json` in the folder is damaged. The message says how to recover. |
| `omp.connect(url, ...)` | The URL is not `http(s)`, has a query or fragment, `token` is empty or has whitespace, `timeout` is not positive, both `token` and `auth` were given, or a token would go over plain `http` to a host that is not loopback. |
| `omp.serve(..., host=x)`, `omp.serve_mcp(..., host=x)` | A host that is not loopback with `auth=None`. |
| `omp.serve(..., port=x)` | `port` is not an integer from 0 to 65535. |
| `omp.serve_mcp(store, auth=...)` | `auth` was given without `port`. Stdio takes no auth. |

```python
try:
    omp.connect("127.0.0.1:8800")
except ValueError as e:
    print(e)       # not an http(s) URL: '127.0.0.1:8800'; did you mean 'http://127.0.0.1:8800'?

try:
    omp.connect("http://memory.example.com", token="secret")
except ValueError as e:
    print(e)       # refusing to send a token to ...: a store needs https ...
```

## TypeError cases

| Call | Cause |
|---|---|
| `omp.Memory(..., tags="x")`, `store.remember(..., tags="x")` | `tags`, `scope`, `provenance`, `evidence` or `links` is not a list. Write `tags=["x"]`. |
| `omp.Memory(b"...")`, `store.remember(b"...")` | The body is not a string. |
| `store.remember(..., colour="red")` | Not a field of `Memory`. Put other fields in `extra={...}`. |
| `store.revise(..., version=x)` | `revise()` cannot set `identifier`, `version`, `checksum` or an unknown field. |
| `store.get(12.5)` | An identifier is a string, or the `Memory` itself. |
| `store.remember(..., by=x)` | `by` is a string id such as `user:jordan`, or a dict with an `id`. |
| `store.apply("backup.omp.json")` | `apply()` takes a dict, a list or a `Memory`. Use `import_from()` for a path or a store. |
| `store.sync("http://...")` | `sync()` takes what `omp.connect(url)` returns, not a URL. |
| `store.call(name, "...")` | The tool arguments must be a dict. Parse the model's JSON first. |
| `omp.serve(store, auth={"token": "omp:read"})` | The scopes in an auth dict must be a list: `{"token": ["omp:read"]}`. |
| `omp.connect(url, auth="secret")` | `auth` takes an auth object. A fixed bearer token goes in `token=`. |
| `omp.serve("./memory")` | `serve()` and `serve_mcp()` take a store, not a path. Pass `omp.open("./memory")`. |
| `omp.loads(dict)`, `omp.load(bytes)`, `Memory.from_dict(str)` | The wrong reader for the input. The message names the right one. |

```python
try:
    store.remember("User prefers concise answers.", tags="preference")
except TypeError as e:
    print(e)       # tags must be a list, not str; did you mean tags=['preference']?

try:
    omp.serve(store, auth={"secret-token": "omp:read"})
except TypeError as e:
    print(e)       # the scopes of a static token must be a list of strings ...
```

## load() or import_from()?

The two are easy to mix up. Each tells you when you used the wrong one.

| You have | Use |
|---|---|
| One memory in a `.md` or `.json` file | `omp.load(path)` |
| One memory as text | `omp.loads(text)` |
| An export file with many memories | `store.import_from(path)` |
| A folder of memory files | `omp.open(path)` |
| One memory file to add to a store | `store.apply(omp.load(path))` |

```python
store.export_to("backup.omp.json")
try:
    omp.load("backup.omp.json")
except ValueError as e:
    print(e)       # backup.omp.json is an export (it has 'memories'), not one memory; ...
```

## On the command line

The `omp` command catches these and prints `omp: error: <message>` to stderr with exit code 1.
Bad arguments exit with code 2. See [Command line](cli.md#exit-codes-and-output).
