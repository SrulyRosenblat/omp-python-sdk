"""Serve a memory folder to MCP clients and talk to it the way a client does.

This starts `python -m omp mcp <folder>` as a child process, which is what an MCP client
such as an editor or a chat app does, and sends it JSON-RPC messages over stdin and stdout.

Run it with:  python examples/04_mcp_server.py
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp) / "memory"
    child = subprocess.Popen(
        [sys.executable, "-m", "omp", "mcp", str(folder), "--by", "agent:example"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    print(f"started: python -m omp mcp {folder}")
    next_id = 0

    def request(method, params=None):
        """Send one request line and read the one answer line."""
        global next_id
        next_id += 1
        message = {"jsonrpc": "2.0", "id": next_id, "method": method, "params": params or {}}
        child.stdin.write(json.dumps(message) + "\n")
        child.stdin.flush()
        answer = json.loads(child.stdout.readline())
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return answer["result"]

    def call(tool, arguments):
        """Call one tool and decode the JSON text it returns."""
        result = request("tools/call", {"name": tool, "arguments": arguments})
        return json.loads(result["content"][0]["text"])

    try:
        hello = request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "example-client", "version": "0"},
            },
        )
        print(f"connected to {hello['serverInfo']['name']}, protocol {hello['protocolVersion']}")
        child.stdin.write('{"jsonrpc": "2.0", "method": "notifications/initialized"}\n')
        child.stdin.flush()

        tools = request("tools/list")["tools"]
        print(f"tools: {[t['name'] for t in tools]}")

        saved = call("remember", {"body": "User prefers concise answers.", "tags": ["preference"]})
        print(f"remember returned identifier {saved['identifier']}")

        found = call("recall", {"query": "concise"})
        print(f"recall returned: {[m['body'] for m in found]}")
    finally:
        child.stdin.close()  # the server stops when its stdin closes
        child.wait(timeout=10)

    print(f"the server exited with code {child.returncode}")
    print(f"the memory is a file in the folder: {[p.name for p in folder.glob('*.md')]}")

print("done; the temporary folder is removed")
