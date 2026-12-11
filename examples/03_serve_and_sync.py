"""Serve a store over HTTP on localhost, use it remotely, and sync a local folder with it.

Run it with:  python examples/03_serve_and_sync.py
"""

import tempfile
from pathlib import Path

import omp

TOKEN = "example-token"  # a real deployment would use a long random secret

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    served = omp.open(tmp / "served")
    served.remember("Status updates are due on Fridays.", by="user:jordan")

    # serve: port=0 lets the system pick a free port; the server runs on a background thread
    auth = {TOKEN: ["omp:read", "omp:write", "omp:forget"]}
    with omp.serve(served, port=0, auth=auth) as server:
        print(f"serving the store at {server.url}")

        # connect: a remote store has the same methods as a local one
        remote = omp.connect(server.url, token=TOKEN)
        print(f"the remote store recalls: {[m.body for m in remote.recall()]}")
        remote.remember("User prefers concise answers.", by="agent:example")
        print(f"after a remote remember the served folder holds {len(served.recall())} memories")

        # a wrong token is refused
        try:
            omp.connect(server.url, token="wrong").recall()
        except omp.RemoteError as e:
            print(f"a wrong token gets: {e.status} {e.code}")

        # sync: pull the remote's changes, then push this store's own
        laptop = omp.open(tmp / "laptop")
        laptop.remember("The office is closed on Dec 26.", by="user:jordan")
        result = laptop.sync(remote)
        print(f"sync pulled {result.pulled.outcomes()} and pushed {result.pushed.outcomes()}")
        print(f"the laptop has {len(laptop.recall())} memories, the server {len(served.recall())}")

        # a second sync has nothing new to store on either side
        result = laptop.sync(remote)
        print(f"sync again: pulled {result.pulled.outcomes()}, pushed {result.pushed.outcomes()}")

    print("the server is closed")

print("done; the temporary folder is removed")
