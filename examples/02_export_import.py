"""Move memories between two stores with an export file, and read the receipt.

Run it with:  python examples/02_export_import.py
"""

import json
import tempfile
from pathlib import Path

import omp

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    laptop = omp.open(tmp / "laptop")
    phone = omp.MemoryStore()  # keeps everything in memory

    first = laptop.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
    laptop.remember("Status updates are due on Fridays.", by="user:jordan")

    # export: one JSON file with a manifest and every memory
    backup = tmp / "backup.omp.json"
    manifest = laptop.export_to(backup)
    count = len(json.loads(backup.read_text(encoding="utf-8"))["memories"])
    print(f"exported {count} memories from {manifest['origin']} to {backup.name}")

    # import: the receipt has one line per memory
    receipt = phone.import_from(backup)
    for line in receipt:
        print(f"  {line.identifier}  {line.outcome}")
    print(f"the phone store recalls: {[m.body for m in phone.recall()]}")

    # importing the same file again changes nothing
    print(f"import again: {phone.import_from(backup).outcomes()}")

    # a revision on the laptop arrives as a newer version
    laptop.revise(first.identifier, "User prefers short answers.", by="user:jordan")
    print(f"after a revise: {phone.import_from(laptop).outcomes()}")  # a Store works as a source
    print(f"the phone store now has: {phone.get(first.identifier).body!r}")

    # dry_run shows what an import would do and stores nothing
    laptop.remember("The office is closed on Dec 26.")
    print(f"dry run: {phone.import_from(laptop, dry_run=True).outcomes()}")
    print(f"the phone store still has {len(phone.recall())} memories")

    # a forget travels as a tombstone and removes the memory on the other side
    laptop.forget(first.identifier, by="user:jordan")
    for line in phone.import_from(laptop):
        print(f"  {line.identifier}  {line.outcome}")
    print(f"the forgotten memory on the phone: {phone.get(first.identifier)}")

print("done; the temporary folder is removed")
