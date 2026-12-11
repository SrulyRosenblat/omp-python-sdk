# Remote stores and sync

This page covers serving a store over HTTP, using a served store from another process, keeping
two stores in step, tokens, OAuth and what goes wrong.

The wire is the draft OMP sync binding. Like the rest of the SDK it is experimental.
[`examples/03_serve_and_sync.py`](../examples/03_serve_and_sync.py) runs the whole flow on
localhost.

## Serve a store

`omp.serve(store)` serves any store over HTTP on a background thread and returns the running
`Server`.

```python
import omp

shared = omp.open("./shared")
shared.remember("Status updates are due on Fridays.", by="user:jordan")

auth = {"secret-token": ["omp:read", "omp:write", "omp:forget"]}
server = omp.serve(shared, port=0, auth=auth)     # port=0 picks a free port
print(server.url, server.port)                    # http://127.0.0.1:53211 53211
```

The full signature is `omp.serve(store, host="127.0.0.1", port=0, auth=None, public_url=None,
block=False)`.

- `port=0` lets the system pick a free port. Read it from `server.port` or `server.url`.
- `block=True` serves in the calling thread until interrupted with Ctrl-C, then closes.
- Stop a background server with `server.close()`, or use it in a `with` block.
- `host` other than loopback needs `auth`. Without it `serve()` raises `ValueError`.

From the command line: `omp serve ./shared --port 8800 --token secret-token`. See
[Command line](cli.md#omp-serve).

The server answers `GET /omp/info`, `GET /omp/changes`, `POST /omp/changes` and
`GET /omp/body`.

## Connect to a store

`omp.connect(url, token=None, auth=None, timeout=30)` returns a `RemoteStore`. It has the same
methods as a local store.

```python
remote = omp.connect(server.url, token="secret-token")

print(remote.info()["origin"])        # asks the server who it is
print([m.body for m in remote.recall("status")])
added = remote.remember("User prefers concise answers.", by="agent:example")
assert shared.get(added.identifier) is not None
```

`url` is the store's base address, without any `/omp/...` path.

**`connect()` sends nothing.** It only checks its arguments. A wrong address or a server that is
down shows up at the first call that talks to the server. Call `remote.info()` right after
connecting when you want to know early. `info()` needs no token, so it checks the address and
not the token.

A `RemoteStore` is an in-memory replica. It pulls from the server before every read (`get`,
`recall`, `branches`, `export`) and pushes after every write (`remember`, `revise`, `delete`,
`forget`). If the server refuses a write, the replica is dropped and rebuilt from the server,
and `omp.RemoteError` is raised.

The raw calls of the wire are there too: `remote.info()`,
`remote.pull(since=None, limit=None, wait=None)` and
`remote.push(delta, dry_run=False, idempotency_key=None)`.

## Sync a local store with a remote one

`store.sync(remote)` pulls the remote's changes into the local store, then pushes the local
store's own changes to the remote. `omp.sync(store, remote)` is the same call.

```python
laptop = omp.open("./laptop")
laptop.remember("The office is closed on Dec 26.", by="user:jordan")

result = laptop.sync(remote)
print(result.pulled.outcomes())       # ['accepted', 'accepted']
print(result.pushed.outcomes())       # ['accepted']
assert len(laptop) == len(shared) == 3

again = laptop.sync(remote)           # nothing new to store on either side
print(again.pulled.outcomes())        # ['unchanged']: the laptop's own memory, echoed back
assert again.pushed.outcomes() == []
assert len(laptop.sync(remote).pulled) == 0
```

`sync()` returns a `SyncResult`. `pulled` and `pushed` are receipts, with the same outcomes as
an import. See [Stores](stores.md#the-receipt).

- `store.sync(remote, dry_run=True)` returns the receipts both ways. Nothing is stored on
  either side and no cursor moves.
- `store.sync(remote, wait=25)` holds the first pull open for up to that many seconds until the
  remote has something new. The server caps the wait at 25 seconds. A loop around this call is
  a live sync; the SDK does not run one for you.
- The second argument must be what `omp.connect()` returns. A URL string raises `TypeError`.

The store remembers where it got to with each remote in `store.state["peers"][remote.url]`, so
the next sync sends only what is new. If the server lost or rebuilt its change log, the client
pulls again from the start and pushes its whole current state.

To copy between two local stores, sync is not needed. Use `other.import_from(store)`.

From the command line: `omp sync ./laptop http://127.0.0.1:8800 --token secret-token`.

## Tokens and scopes

The simplest `auth` for a server is a dict of bearer token to a list of scopes.

```python
readonly = {"reader-token": ["omp:read"]}
with omp.serve(shared, port=0, auth=readonly) as reader_server:
    reader = omp.connect(reader_server.url, token="reader-token")
    assert len(reader.recall()) == 3
    try:
        reader.remember("This is refused.")
    except omp.RemoteError as e:
        print(e.status, e.code)       # 403 forbidden
```

The scopes must be a list. `{"reader-token": "omp:read"}` raises `TypeError`.

| Scope | Allows |
|---|---|
| `omp:read` | Pulling changes and bodies. |
| `omp:write` | Pushing memories, revisions and deletes. |
| `omp:forget` | Pushing forgets. |

A push needs `omp:write` or `omp:forget`, otherwise it is a 403. Inside a push, a forget
without `omp:forget`, or a memory or delete without `omp:write`, gets a `rejected` receipt
with the reason `forbidden` while the rest is applied.

`auth=None` means no token at all. It is allowed only when the server is bound to a loopback
host.

On the client, `omp.connect(url, token="...")` sends the token as a bearer header. A token is
never sent over plain `http` except to a loopback host: `connect()` raises `ValueError` before
any request is made. Redirects are never followed.

`omp serve` and `omp sync` read the token from `--token` or from the `OMP_TOKEN` environment
variable. The token given to `omp serve` gets all three scopes.

## OAuth

The helpers are in `omp.oauth`. They use only the standard library, except `oauth.jwt()`.

### Client side

Pass one of these as `auth=` to `omp.connect()`.

```python
from omp import oauth

# a service talking to a store: the client credentials grant
service = oauth.client_credentials("my-client-id", "my-client-secret")
store_a = omp.connect("https://memory.example.com", auth=service)

# a person: sign in once in the browser (PKCE), then refresh quietly
person = oauth.login()
store_b = omp.connect("https://memory.example.com", auth=person)
```

Nothing is requested here. The first call to the store asks for a token, and
`oauth.login()` then opens the browser and waits up to `timeout` seconds (default 300).

- Both find the authorization server from the store itself. Pass `issuer=` to name it, or
  `token_url=` to `client_credentials()`.
- `scope` is one space-separated string. The default is `"omp:read omp:write"`.
- `login()` caches tokens per store in `~/.omp/tokens.json` with mode 0600. `cache=None` keeps
  them in memory only. Without a `client_id` the SDK registers itself with the authorization
  server.
- Every OAuth URL must be `https`, or plain `http` to a loopback host.

Pass `token=` or `auth=`, not both. A fixed bearer token goes in `token=`.

### Server side

Pass a verifier as `auth=` to `omp.serve()`.

```python
verifier = oauth.introspection(
    "https://auth.example.com/oauth/introspect",
    "store-client-id",
    "store-client-secret",
    authorization_servers=["https://auth.example.com"],
)
with omp.serve(shared, port=0, auth=verifier, public_url="https://memory.example.com") as s:
    print(s.public_url)               # https://memory.example.com
```

`oauth.introspection()` asks the authorization server about each token and caches the answer
for `cache_seconds` (default 60).

`oauth.jwt()` checks signed JWT access tokens against the issuer's keys. It needs the
`cryptography` package and raises `ImportError` without it.

<!-- no-run -->
```python
verifier = oauth.jwt("https://auth.example.com", audience="https://memory.example.com")
server = omp.serve(shared, port=8800, auth=verifier, public_url="https://memory.example.com")
```

Install the extra with
`pip install 'omp-sdk[jwt] @ git+https://github.com/SrulyRosenblat/omp-python-sdk.git'`, or
`pip install -e '.[jwt]'` from a clone.

When the verifier names `authorization_servers`, the server publishes
`/.well-known/oauth-protected-resource` and points every 401 at it. That is how
`oauth.client_credentials()` and `oauth.login()` find the authorization server with nothing
but the store's address. If the verifier cannot reach the authorization server the answer is
503, never 401.

## TLS

TLS is not in the SDK. The server speaks plain HTTP. Anywhere other than loopback, run it
behind a proxy that terminates TLS, and pass the address clients use as `public_url`. That
address is the resource named in the metadata document and in the 401 challenges.

## Timeouts and limits

On the client, `timeout` is the seconds one request may take. The default is 30.

```python
patient = omp.connect(server.url, token="secret-token", timeout=120)
```

A pull with `wait=` gets that many seconds on top. A request that runs out of time raises
`omp.RemoteError` with the code `unreachable`.

On the server, two attributes can be changed after `omp.serve()` returns:

```python
server.request_timeout = 10           # seconds a client may stall mid-request (default 60)
server.max_body = 1024 * 1024         # most bytes one push may carry (default 16 MiB)
```

A push above `max_body` is refused with `413 too_large`.

## Error handling

Every failure to talk to a store is an `omp.RemoteError`. It has three attributes:

- `status`: the HTTP status, or `None` when there was no HTTP answer.
- `code`: a short machine-readable word.
- `message`: what happened and what to check.

```python
nowhere = omp.connect("http://127.0.0.1:9")       # no error yet: nothing is sent
try:
    nowhere.info()
except omp.RemoteError as e:
    print(e.status, e.code)           # None unreachable

try:
    omp.connect(server.url, token="wrong-token").recall()
except omp.RemoteError as e:
    print(e.status, e.code)           # 401 unauthenticated
```

| `code` | `status` | Meaning |
|---|---|---|
| `unreachable` | `None` | No HTTP answer: nothing is listening, the host was not found, the TLS certificate failed, or the request timed out. |
| `invalid` | `None`, 200 or 400 | Something answered, but not as an OMP store, or the server found the request malformed. |
| `http_error` | any | An HTTP error whose body is not an OMP error, for example a redirect or another service's 404. |
| `unauthenticated` | 401 | The token is missing or not valid. |
| `forbidden` | 403 or `None` | The token lacks a scope. `None` when one write was refused inside a push that was otherwise accepted. |
| `forgotten` | `None` | A `RemoteStore` write was refused because the server has forgotten that memory. |
| `cursor_expired` | 410 | The server no longer knows the cursor. `sync()` handles this itself. |
| `too_large` | 413 | The push is larger than the server allows. |
| `unsupported` | 501 | The path is not part of the store. Usually the URL given to `connect()` includes `/omp`. |
| `unavailable` | 503 | The server could not check the token with its authorization server. |

The client retries only once: after a 401, when it has an `auth` object that may hold a stale
token.

`omp.oauth.OAuthError` is separate and is not a `RemoteError`. It is raised when an OAuth
helper cannot get a token: discovery failed, the token request was refused, or the sign-in
timed out. It has `error` (the OAuth error code, when the server sent one) and `url`.

```python
try:
    oauth.client_credentials("id", "secret", token_url="http://auth.example.com/token")
except oauth.OAuthError as e:
    print(e)      # refusing to use token endpoint ...: OAuth needs https ...
```

Catch both when you use OAuth:

```python
def read_remote(store):
    try:
        return store.recall()
    except omp.RemoteError as e:
        print(f"the store did not answer: {e.code}")
    except oauth.OAuthError as e:
        print(f"could not get a token: {e}")
    return []

assert len(read_remote(remote)) == 3
server.close()
```

Bad arguments raise `ValueError` or `TypeError` at once, before anything is sent. See
[Errors](errors.md).

## What the remote side leaves out

- Merging by rule. Concurrent revisions stay a branch.
- Routes. Everything syncs.
- Trust levels and `pending` review.
- Per-token visibility. The server never sends `withdrawn`.
- The undo window.
- The server accepts acknowledgements but neither stores nor relays them.
- The server never leaves a body out of its feed.

A client does handle these when another server sends them: bodies a server left out
(`body_omitted`) are fetched from `GET /omp/body`, `withdrawn` entries remove the local copy
without a tombstone and are never passed on, and a forget applied from a pull is acknowledged
on the push that follows. A replayed push with the same `Idempotency-Key` gets the first
answer and applies nothing. A malformed push is a 400 and nothing is applied.
