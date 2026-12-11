"""The MCP server: the message handler, stdio and HTTP end to end, auth, and the official client."""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import omp
from omp import mcp as omp_mcp
from omp import oauth

try:
    from authserver import AuthServer
except ImportError:  # tests/ became a package
    from tests.authserver import AuthServer

SDK = str(Path(__file__).resolve().parent.parent)
ENV = {**os.environ, "PYTHONPATH": SDK + os.pathsep + os.environ.get("PYTHONPATH", "")}
_direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def rpc(id, method, params=None):
    message = {"jsonrpc": "2.0", "id": id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def init(version="2025-06-18", name="test-client"):
    return {
        "protocolVersion": version,
        "capabilities": {},
        "clientInfo": {"name": name, "version": "1.0"},
    }


def call(id, name, arguments):
    return rpc(id, "tools/call", {"name": name, "arguments": arguments})


def payload(reply):
    """The JSON a successful tool call returned."""
    result = reply["result"]
    assert result["isError"] is False
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    return json.loads(result["content"][0]["text"])


# the message handler


def test_handler_initialize_negotiates_the_version():
    handler = omp_mcp.Handler(omp.MemoryStore())
    for version in omp_mcp.PROTOCOL_VERSIONS:
        reply = handler.handle(rpc(1, "initialize", init(version)))
        assert reply["id"] == 1 and reply["result"]["protocolVersion"] == version
    reply = handler.handle(rpc(2, "initialize", init("1999-01-01")))["result"]
    assert reply["protocolVersion"] == omp_mcp.LATEST == "2025-11-25"
    assert reply["capabilities"] == {"tools": {"listChanged": False}}
    assert reply["serverInfo"] == {"name": "omp-memory", "version": omp.__version__}


def test_handler_ping_list_and_notifications():
    store = omp.MemoryStore()
    handler = omp_mcp.Handler(store)
    assert handler.handle(rpc("a", "ping")) == {"jsonrpc": "2.0", "id": "a", "result": {}}
    assert handler.handle(rpc(3, "tools/list"))["result"] == {"tools": store.tools()}
    assert handler.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert handler.handle({"jsonrpc": "2.0", "method": "notifications/whatever"}) is None
    assert handler.handle({"jsonrpc": "2.0", "id": 9, "result": {}}) is None


def test_handler_tools_call():
    store = omp.MemoryStore()
    handler = omp_mcp.Handler(store)
    handler.handle(rpc(1, "initialize", init(name="handler-test")))
    out = payload(handler.handle(call(2, "remember", {"body": "Reports are due Fridays."})))
    m = store.get(out["identifier"])
    assert m.body == "Reports are due Fridays."
    assert m.provenance[-1]["id"] == "agent:handler-test"
    assert m.provenance[-1]["kind"] == "agent"

    found = payload(handler.handle(call(3, "recall", {"query": "fridays"})))
    assert [x["identifier"] for x in found] == [out["identifier"]]

    revised = {"identifier": out["identifier"], "body": "Reports are due Thursdays."}
    assert payload(handler.handle(call(4, "remember", revised)))["identifier"] == m.identifier
    assert store.get(m.identifier).body == "Reports are due Thursdays."
    assert store.get(m.identifier).provenance[-1]["contribution"] == "edited"


def test_handler_errors():
    handler = omp_mcp.Handler(omp.MemoryStore())

    def code(message):
        return handler.handle(message)["error"]["code"]

    assert code(rpc(1, "resources/list")) == -32601
    assert code(call(2, "forget", {"identifier": "x"})) == -32602
    assert code(call(3, "remember", {"title": "no body"})) == -32602
    assert code(call(4, "recall", {"query": 5})) == -32602
    assert code(rpc(5, "tools/call", {"name": "recall", "arguments": ["x"]})) == -32602
    assert code({"jsonrpc": "2.0", "id": 6}) == -32600
    assert code({"id": 7, "method": "ping"}) == -32600
    assert code([rpc(8, "ping")]) == -32600
    assert handler.handle_text("{not json")["error"]["code"] == -32700
    assert handler.handle_text("{not json")["id"] is None

    failed = handler.handle(call(9, "remember", {"identifier": "missing", "body": "x"}))
    assert failed["id"] == 9 and "error" not in failed
    assert failed["result"]["isError"] is True
    assert "missing" in failed["result"]["content"][0]["text"]


# stdio end to end


def run_stdio(folder, messages, *extra):
    lines = "".join(json.dumps(m) + "\n" for m in messages)
    done = subprocess.run(
        [sys.executable, "-m", "omp", "mcp", str(folder), *extra],
        input=lines.encode(),
        capture_output=True,
        env=ENV,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr.decode()
    text = done.stdout.decode()
    assert text.endswith("\n")
    replies = [json.loads(line) for line in text.splitlines()]
    assert all(isinstance(r, dict) for r in replies)
    return replies


def test_stdio_end_to_end(tmp_path):
    folder = tmp_path / "memory"
    replies = run_stdio(
        folder,
        [
            rpc(1, "initialize", init(name="stdio-test")),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            rpc(2, "tools/list"),
            call(3, "remember", {"body": "The deploy window is Tuesday.", "tags": ["ops"]}),
            call(4, "recall", {"query": "deploy"}),
        ],
    )
    assert [r["id"] for r in replies] == [1, 2, 3, 4]  # nothing for the notification
    assert replies[1]["result"]["tools"] == omp.MemoryStore().tools()
    identifier = payload(replies[2])["identifier"]
    assert [x["identifier"] for x in payload(replies[3])] == [identifier]

    m = omp.open(folder).get(identifier)
    assert m.body == "The deploy window is Tuesday."
    assert m.provenance[0]["id"] == "agent:stdio-test" and m.provenance[0]["kind"] == "agent"


def test_stdio_by_overrides_the_client_name(tmp_path):
    folder = tmp_path / "memory"
    replies = run_stdio(
        folder,
        [rpc(1, "initialize", init(name="ignored")), call(2, "remember", {"body": "x"})],
        "--by",
        "agent:claude-code",
    )
    m = omp.open(folder).get(payload(replies[1])["identifier"])
    assert m.provenance[0]["id"] == "agent:claude-code"


# HTTP end to end


def post(url, body, headers=None):
    """(status, headers, parsed body or None) of a POST."""
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json, text/event-stream")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    return _open(request)


def _open(request):
    try:
        with _direct.open(request, timeout=10) as response:
            raw = response.read()
            return response.status, response.headers, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, e.headers, json.loads(raw) if raw else None


def test_http_end_to_end(tmp_path):
    store = omp.open(tmp_path / "memory")
    with omp.serve_mcp(store, port=0) as server:
        assert server.url == f"http://127.0.0.1:{server.port}/mcp"
        status, headers, reply = post(server.url, rpc(1, "initialize", init(name="named")))
        assert status == 200 and headers["Content-Type"].startswith("application/json")
        assert reply["result"]["protocolVersion"] == "2025-06-18"
        assert "Mcp-Session-Id" not in headers

        version = {"MCP-Protocol-Version": "2025-06-18"}
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        status, _, body = post(server.url, note, version)
        assert (status, body) == (202, None)

        status, _, reply = post(server.url, rpc(2, "tools/list"), version)
        assert reply["result"]["tools"] == store.tools()
        _, _, reply = post(server.url, call(3, "remember", {"body": "Lunch is at noon."}), version)
        identifier = payload(reply)["identifier"]
        _, _, reply = post(server.url, call(4, "recall", {"query": "lunch"}), version)
        assert [x["identifier"] for x in payload(reply)] == [identifier]
        _, _, reply = post(server.url, rpc(5, "prompts/list"), version)
        assert reply["error"]["code"] == -32601

        # stateless: the contributor is never taken from clientInfo
        m = omp.open(tmp_path / "memory").get(identifier)
        assert m.provenance[0]["id"] == "agent:mcp-client"
        assert m.provenance[0]["kind"] == "agent"

        assert post(server.url, b"{oops")[0] == 400
        assert post(server.url, b"{oops")[2]["error"]["code"] == -32700
        assert post(server.url, [rpc(6, "ping")])[0] == 400
        for method in ("GET", "DELETE"):
            assert _open(urllib.request.Request(server.url, method=method))[0] == 405
        assert post(server.url.replace("/mcp", "/other"), rpc(7, "ping"))[0] == 404

        foreign = {"Origin": "https://evil.example"}
        assert post(server.url, rpc(8, "ping"), foreign)[0] == 403
        assert post(server.url, rpc(9, "ping"), {"Origin": "http://localhost:3000"})[0] == 200
        status, _, reply = post(server.url, rpc(10, "ping"), {"MCP-Protocol-Version": "1999"})
        assert status == 400 and "2025-11-25" in reply["error"]["message"]


def test_http_by_and_public_origin(tmp_path):
    store = omp.MemoryStore()
    public = "https://memory.example.com/mcp"
    with store.serve_mcp(port=0, by="agent:claude-code", public_url=public) as server:
        _, _, reply = post(server.url, call(1, "remember", {"body": "x"}))
        assert store.get(payload(reply)["identifier"]).provenance[0]["id"] == "agent:claude-code"
        assert post(server.url, rpc(2, "ping"), {"Origin": "https://memory.example.com"})[0] == 200
        assert post(server.url, rpc(3, "ping"), {"Origin": "https://other.example.com"})[0] == 403


def test_http_cli(tmp_path):
    folder = tmp_path / "memory"
    command = [sys.executable, "-m", "omp", "mcp", str(folder), "--port", "0"]
    command += ["--by", "agent:cli"]
    process = subprocess.Popen(command, env=ENV, stderr=subprocess.PIPE)
    try:
        line = process.stderr.readline().decode()  # printed once the socket is bound
        url = line.split(" at ")[-1].strip()
        assert url.startswith("http://127.0.0.1:") and url.endswith("/mcp")
        _, _, reply = post(url, call(1, "remember", {"body": "From the command line."}))
        m = omp.open(folder).get(payload(reply)["identifier"])
        assert m.provenance[0]["id"] == "agent:cli"
    finally:
        process.terminate()
        process.wait(timeout=10)
        process.stderr.close()


# HTTP auth


def test_http_static_tokens():
    tokens = {"rw": ["omp:read", "omp:write"], "ro": ["omp:read"]}
    store = omp.MemoryStore()
    with omp.serve_mcp(store, port=0, auth=tokens) as server:
        status, headers, _ = post(server.url, rpc(1, "ping"))
        assert status == 401 and headers["WWW-Authenticate"].startswith("Bearer")
        assert post(server.url, rpc(2, "ping"), {"Authorization": "Bearer nope"})[0] == 401

        rw = {"Authorization": "Bearer rw"}
        _, _, reply = post(server.url, call(3, "remember", {"body": "Only writers."}), rw)
        identifier = payload(reply)["identifier"]

        ro = {"Authorization": "Bearer ro"}
        assert post(server.url, rpc(4, "tools/list"), ro)[0] == 200
        _, _, reply = post(server.url, call(5, "recall", {"query": "writers"}), ro)
        assert [x["identifier"] for x in payload(reply)] == [identifier]
        status, headers, _ = post(server.url, call(6, "remember", {"body": "No."}), ro)
        assert status == 403
        assert 'error="insufficient_scope"' in headers["WWW-Authenticate"]
        assert 'scope="omp:write"' in headers["WWW-Authenticate"]
        assert len(store.recall("")) == 1


def test_http_oauth_metadata_and_challenges():
    with AuthServer() as auth:
        auth.add_client("store", "store-secret")
        verifier = oauth.introspection(
            auth.issuer + "/introspect",
            "store",
            "store-secret",
            authorization_servers=[auth.issuer],
        )
        with omp.serve_mcp(omp.MemoryStore(), port=0, auth=verifier) as server:
            metadata_url = (
                f"http://127.0.0.1:{server.port}/.well-known/oauth-protected-resource/mcp"
            )
            assert server.metadata_url == metadata_url
            status, headers, _ = post(server.url, rpc(1, "ping"))
            assert status == 401
            assert headers["WWW-Authenticate"] == f'Bearer resource_metadata="{metadata_url}"'
            status, headers, _ = post(server.url, rpc(2, "ping"), {"Authorization": "Bearer x"})
            assert status == 401 and 'error="invalid_token"' in headers["WWW-Authenticate"]

            with _direct.open(metadata_url, timeout=10) as response:
                doc = json.loads(response.read())
            assert doc == oauth.resource_metadata(server.url, [auth.issuer])
            assert doc["resource"] == server.url

            reader = {"Authorization": "Bearer " + auth.issue(scope="omp:read")}
            assert post(server.url, call(3, "recall", {"query": "x"}), reader)[0] == 200
            status, headers, _ = post(server.url, call(4, "remember", {"body": "x"}), reader)
            assert status == 403
            assert f'resource_metadata="{metadata_url}"' in headers["WWW-Authenticate"]
            assert 'error="insufficient_scope"' in headers["WWW-Authenticate"]


def test_http_auth_rules():
    with pytest.raises(ValueError):
        omp.serve_mcp(omp.MemoryStore(), port=0, host="0.0.0.0")
    with pytest.raises(ValueError):
        omp.serve_mcp(omp.MemoryStore(), auth={"t": ["omp:read"]})  # stdio takes no auth

    def unreachable(token):
        raise oauth.OAuthError("the authorization server is down")

    with omp.serve_mcp(omp.MemoryStore(), port=0, auth=unreachable) as server:
        assert post(server.url, rpc(1, "ping"), {"Authorization": "Bearer t"})[0] == 503


# the official MCP client


def _official(run):
    """Run an async client function with a timeout, so a hang fails instead of blocking."""
    pytest.importorskip("mcp")
    import asyncio

    import anyio

    async def main():
        with anyio.fail_after(30):
            return await run()

    return asyncio.run(main())


async def _round_trip(read, write):
    from mcp import ClientSession, types

    info = types.Implementation(name="interop-test", version="1.0")
    async with ClientSession(read, write, client_info=info) as session:
        result = await session.initialize()
        assert result.protocolVersion == omp_mcp.LATEST
        assert result.serverInfo.name == "omp-memory"
        listed = await session.list_tools()
        assert [t.name for t in listed.tools] == ["remember", "recall"]
        assert listed.tools[0].inputSchema == omp.MemoryStore().tools()[0]["inputSchema"]
        made = await session.call_tool("remember", {"body": "Interop works.", "tags": ["test"]})
        assert not made.isError
        identifier = json.loads(made.content[0].text)["identifier"]
        found = await session.call_tool("recall", {"query": "interop"})
        assert [x["identifier"] for x in json.loads(found.content[0].text)] == [identifier]
        missing = await session.call_tool("remember", {"identifier": "nope", "body": "x"})
        assert missing.isError
        await session.send_ping()
        return identifier


def test_official_client_over_stdio(tmp_path):
    pytest.importorskip("mcp")
    from mcp.client.stdio import StdioServerParameters, stdio_client

    folder = tmp_path / "memory"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "omp", "mcp", str(folder)],
        env={"PYTHONPATH": ENV["PYTHONPATH"]},
    )

    async def run():
        async with stdio_client(params) as (read, write):
            return await _round_trip(read, write)

    identifier = _official(run)
    m = omp.open(folder).get(identifier)
    assert m.provenance[0]["id"] == "agent:interop-test"


def test_official_client_over_http(tmp_path):
    pytest.importorskip("mcp")
    import httpx
    from mcp.client.auth.utils import build_protected_resource_metadata_discovery_urls
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth_utils import resource_url_from_server_url
    from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS

    assert set(SUPPORTED_PROTOCOL_VERSIONS) == set(omp_mcp.PROTOCOL_VERSIONS)
    store = omp.open(tmp_path / "memory")
    with omp.serve_mcp(store, port=0, auth={"t": ["omp:read", "omp:write"]}) as server:
        # where the official client looks for the metadata of this endpoint, and as what resource
        assert resource_url_from_server_url(server.url) == server.url
        urls = build_protected_resource_metadata_discovery_urls(None, server.url)
        assert urls[0] == server.metadata_url

        async def run():
            headers = {"Authorization": "Bearer t"}
            async with httpx.AsyncClient(headers=headers, trust_env=False, timeout=30) as http:
                async with streamable_http_client(server.url, http_client=http) as streams:
                    return await _round_trip(streams[0], streams[1])

        identifier = _official(run)
    assert store.get(identifier).provenance[0]["id"] == "agent:mcp-client"


# mistakes: clear refusals, clean stops


def test_tool_name_must_be_a_string_and_unknown_tools_list_the_known():
    h = omp_mcp.Handler(omp.MemoryStore())
    for name in (None, ["recall"], 5):
        reply = h.handle(rpc(1, "tools/call", {"name": name, "arguments": {}}))
        assert reply["error"]["code"] == omp_mcp.INVALID_PARAMS
        assert "name of a tool" in reply["error"]["message"]
    reply = h.handle(call(2, "forget", {}))
    assert reply["error"]["code"] == omp_mcp.INVALID_PARAMS
    assert "unknown tool: forget (this server has recall, remember)" in reply["error"]["message"]


def test_serve_mcp_refuses_bad_arguments():
    store = omp.MemoryStore()
    with pytest.raises(TypeError, match="needs a store"):
        omp.serve_mcp("./memory", port=0)
    with pytest.raises(TypeError, match="needs a store"):
        omp_mcp.Handler("./memory")
    with pytest.raises(ValueError, match="port must be an integer"):
        omp.serve_mcp(store, port="8765")
    with omp.serve_mcp(store, port=0) as server:
        with pytest.raises(OSError, match=r"cannot serve on 127.0.0.1:\d+.*port=0"):
            omp.serve_mcp(store, port=server.port)


def test_mcp_server_lifecycle_and_repr():
    server = omp.serve_mcp(omp.MemoryStore(), port=0)
    assert repr(server) == f"MCPServer('{server.url}')"
    assert "agent:mcp-client" in repr(server.handler)
    assert server.start() is server
    with pytest.raises(RuntimeError, match="already serving"):
        server.serve_forever()
    assert post(server.url, rpc(1, "ping"))[0] == 200
    server.close()
    server.close()
    assert repr(server) == f"MCPServer('{server.url}', closed)"
    with pytest.raises(RuntimeError, match="is closed"):
        server.start()
    with pytest.raises(RuntimeError, match="is closed"):
        server.serve_forever()


def test_http_stalled_client_is_answered_408():
    import socket

    with omp.serve_mcp(omp.MemoryStore(), port=0) as server:
        server.request_timeout = 0.3
        with socket.create_connection(("127.0.0.1", server.port)) as s:
            s.sendall(b"POST /mcp HTTP/1.1\r\nContent-Length: 100\r\n\r\n{")
            s.settimeout(10)
            answer = s.recv(4096)  # the status line is enough
        assert answer.startswith(b"HTTP/1.0 408")
        assert post(server.url, rpc(1, "ping"))[0] == 200
