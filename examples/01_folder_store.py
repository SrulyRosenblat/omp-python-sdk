"""A folder of markdown files as a memory store: remember, recall, revise, delete, forget.

Run it with:  python examples/01_folder_store.py
"""

import tempfile
from pathlib import Path

import omp

with tempfile.TemporaryDirectory() as tmp:
    folder = Path(tmp) / "memory"
    store = omp.open(folder)  # created if missing
    print(f"opened a folder store at {folder}")

    # remember: one new memory, one new file
    m = store.remember(
        "User prefers concise answers.",
        title="Answer length",
        tags=["preference"],
        by="user:jordan",
    )
    store.remember("Status updates are due on Fridays.", tags=["decision"], by="user:jordan")
    print(f"remembered {m.identifier} as version {m.version}")

    # recall: a keyword scan over title, body and tags
    for found in store.recall("concise"):
        print(f"recall('concise') found: {found.body!r}")

    # revise: a new version of the same memory, linked to the one before
    revised = store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
    print(f"revised to version {revised.version}; it replaces {revised.extra['ancestors']}")
    print(f"who wrote it: {[p['id'] for p in revised.provenance]}")

    # every memory is one markdown file with front matter
    files = sorted(p.name for p in folder.glob("*.md"))
    print(f"files in the folder: {files}")
    print("--- the revised memory on disk ---")
    texts = [p.read_text(encoding="utf-8") for p in folder.glob("*.md")]
    print(next(t for t in texts if m.identifier in t).rstrip())
    print("---")

    # a file you drop in by hand is a memory too
    (folder / "note.md").write_text("The office is closed on Dec 26.\n", encoding="utf-8")
    print(f"a bare file is recalled too: {[x.identifier for x in store.recall('office')]}")

    # delete: a normal revision; forget: erases the body and leaves a tombstone
    store.delete("note.md", by="user:jordan")
    store.forget(m.identifier, reason="user_request", by="user:jordan")
    print(f"after delete and forget, get() returns {store.get(m.identifier)}")
    print(f"memories left: {[x.body for x in store.recall()]}")

print("done; the temporary folder is removed")
