"""Adapt a database you already have into an OMP store. Here the database is SQLite.

Four methods over your own storage are enough. Export, sync, the HTTP server and the
agent tools then work on it like on any other store.

Run it with:  python examples/06_adapt_sqlite.py
"""

import json
import os
import sqlite3
import tempfile

import omp


class SqliteStore(omp.Store):
    """OMP on top of a SQLite table. Swap the SQL for your own database or API."""

    def __init__(self, path):
        # omp.serve() answers requests on other threads
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS memories (key TEXT PRIMARY KEY, data TEXT)")

    def save(self, memory):
        self.db.execute(
            "REPLACE INTO memories VALUES (?, ?)", (memory.key, json.dumps(memory.to_dict()))
        )
        self.db.commit()

    def load(self, key):
        row = self.db.execute("SELECT data FROM memories WHERE key = ?", (key,)).fetchone()
        return omp.Memory.from_dict(json.loads(row[0])) if row else None

    def remove(self, key):
        self.db.execute("DELETE FROM memories WHERE key = ?", (key,))
        self.db.commit()

    def all(self):
        rows = self.db.execute("SELECT data FROM memories").fetchall()
        return [omp.Memory.from_dict(json.loads(data)) for (data,) in rows]


def main():
    with tempfile.TemporaryDirectory() as work:
        store = SqliteStore(os.path.join(work, "memories.db"))

        m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
        store.revise(m, "User prefers short answers.", by="agent:notes")
        print("recalled from SQLite:", store.recall("short")[0].body)

        backup = os.path.join(work, "backup.omp.json")
        store.export_to(backup)
        print("exported to", os.path.basename(backup))

        print("agent tools:", [tool["name"] for tool in store.tools()])

        # Serve the SQLite store and sync a folder of markdown with it.
        with omp.serve(store, port=0) as server:
            folder = omp.open(os.path.join(work, "memory"))
            result = folder.sync(omp.connect(server.url))
            print("synced to a folder:", [line.outcome for line in result.pulled])
            print("the folder now recalls:", folder.recall("short")[0].body)
        store.db.close()


if __name__ == "__main__":
    main()
