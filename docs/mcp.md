# MCP server

The SDK can serve a store to any Model Context Protocol (MCP) client, such as an editor or a
chat app. The client's model gets two tools, `remember` and `recall`. This page covers running
the server, the tools, client configuration and using the same tools without MCP.

## Run it over stdio

Most MCP clients start the server themselves as a child process and talk to it on stdin and
stdout.

```bash
omp mcp ./memory
```

`python -m omp mcp ./memory` is the same. The folder is created if it is missing. The server
runs until its stdin closes.

A client config for it:

```json
{"mcpServers": {"memory": {"command": "python", "args": ["-m", "omp", "mcp", "./memory"]}}}
```

Use an absolute path for the folder if the client does not start the server in your project
directory. Use the full path of the Python that has `omp` installed if `python` on the
client's `PATH` is a different one.

[`examples/04_mcp_server.py`](../examples/04_mcp_server.py) starts the stdio server and sends
it the messages a client sends.

## Run it over HTTP

```bash
omp mcp ./memory --port 8765
```

This serves Streamable HTTP at `http://127.0.0.1:8765/mcp` until interrupted. A client config
for it:

```json
{"mcpServers": {"memory": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

## Name the writer

Every write is recorded with a contributor. `--by` sets it:

```bash
omp mcp ./memory --by agent:claude-code
```

Without `--by`, writes are made by `agent:<client name>` on stdio, taken from the client's
`initialize` message, and by `agent:mcp-client` on HTTP.

## Run it from Python

`omp.serve_mcp(store, port=None, host="127.0.0.1", auth=None, public_url=None, by=None,
block=False, name="omp-memory")`.

- `port=None` is stdio. The call returns when stdin closes.
- An integer port is HTTP on a background thread. `0` picks a free port. The call returns the
  running `MCPServer`.
- `block=True` serves HTTP in the calling thread until interrupted.

```python
import json
import urllib.request

import omp

store = omp.open("./memory")
server = omp.serve_mcp(store, port=0, by="agent:docs")    # HTTP on a free port
print(server.url)                                         # http://127.0.0.1:53999/mcp


def rpc(method, params=None):
    """Send one JSON-RPC request to the endpoint, the way an MCP client does."""
    message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    request = urllib.request.Request(
        server.url,
        data=json.dumps(message).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request) as answer:
        return json.loads(answer.read())["result"]


print([tool["name"] for tool in rpc("tools/list")["tools"]])     # ['remember', 'recall']

result = rpc("tools/call", {"name": "remember", "arguments": {"body": "Standup is at 9."}})
saved = json.loads(result["content"][0]["text"])
assert store.get(saved["identifier"]).body == "Standup is at 9."

server.close()                         # or use the server in a `with` block
```

`store.serve_mcp(port=8765)` is the same call as a method. Give MCP clients `server.url`. It
ends in `/mcp`.

## The tools

The server offers exactly the tools of `store.tools()`.

| Tool | Arguments | Returns |
|---|---|---|
| `remember` | `body` (required), `title`, `tags` (a list of strings), `identifier` | The saved memory. |
| `recall` | `query` (required), `limit` | A list of matching memories, best first. |

`remember` with an `identifier` revises that memory. Without one it writes a new memory.

A successful call returns its JSON as one text item. Memories are in the runtime form: what an
agent should see, without versions or checksums. See
[Memories](memories.md#markdown-and-json-forms). A memory that has a branch also carries
`"other_versions": true`.

A call that fails inside the store, such as revising an identifier that does not exist, is a
normal result with `isError: true` and the reason as text. A call with a wrong argument type or
an unknown tool name is a JSON-RPC error `-32602`.

## The same tools without MCP

You can hand the tools to a model yourself and run its tool calls. No server is involved.

```python
tools = store.tools()                     # MCP shape: name, description, inputSchema
tools = store.tools(format="openai")      # {"type": "function", "function": {...}}
tools = store.tools(format="anthropic")   # {"name", "description", "input_schema"}

saved = store.call("remember", {"body": "Status updates are due Fridays.", "tags": ["decision"]})
found = store.call("recall", {"query": "status updates"})
assert found[0]["identifier"] == saved["identifier"]

store.call("remember", {"identifier": saved["identifier"], "body": "Status updates: Mondays."})
assert store.get(saved["identifier"]).body == "Status updates: Mondays."
```

`store.call(name, args, by="agent")` takes the tool name and the arguments the model sent, as a
dict, and returns JSON-ready data. It raises `ValueError` for an unknown tool or bad arguments
and `omp.MemoryNotFound` when `remember` names an identifier that no current memory has.

This works on any store, including your own subclass. See
[`examples/05_agent_tools.py`](../examples/05_agent_tools.py).

## Auth on HTTP

`auth` works as for `omp.serve()`, on HTTP only. Passing `auth` with stdio raises `ValueError`.

```python
auth = {"secret-token": ["omp:read", "omp:write"]}
with omp.serve_mcp(store, port=0, auth=auth) as protected:
    print(protected.url)
```

- `recall` needs `omp:read` and `remember` needs `omp:write`.
- A missing or invalid token is a `401`. A missing scope is a `403` with
  `error="insufficient_scope"`.
- `auth=None` is allowed only on a loopback host.
- With an OAuth verifier, the protected resource metadata for the endpoint is served at
  `/.well-known/oauth-protected-resource/mcp`, which is where MCP clients look for it.
  `public_url` is the endpoint's address as clients see it, for example
  `https://memory.example.com/mcp`.

See [Remote stores and sync](remote-and-sync.md#tokens-and-scopes) for the auth dict and the
OAuth verifiers. The `omp mcp` command has no `--token` option, so a protected endpoint is
started from Python.

## Protocol details

The server speaks protocol versions 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05. It
answers with the client's version when it knows it and with 2025-11-25 otherwise.

It answers `initialize`, `ping`, `tools/list` and `tools/call`. Any other method is JSON-RPC
error `-32601`.

On stdio it reads and writes one message per line and writes nothing else to stdout.

On HTTP:

- A POST to `/mcp` carrying a request gets an `application/json` answer.
- A POST carrying a notification or a response gets `202`.
- `GET` and `DELETE` are `405`.
- A request with a foreign `Origin` (not loopback, not the origin of `public_url`) is a `403`.
- A request naming an unsupported `MCP-Protocol-Version` is a `400`.

## What it leaves out

- Resources, prompts, sampling and every other capability but tools.
- Sessions (`Mcp-Session-Id`), server-sent events and the `GET` stream.
- JSON-RPC batches.
- List pagination.
- Progress, cancellation and logging notifications.

The SDK does not depend on the `mcp` package. `tests/test_mcp.py` uses it, when installed, to
check the server against the official client over both transports.
