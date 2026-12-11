# Quickstart

This page takes you from nothing to a working memory store.

`omp` is experimental. Nothing here is an adopted OMP standard, and neither are the specs the
SDK follows.

## Install

You need Python 3.10 or later. The SDK has no runtime dependencies.

```bash
pip install git+https://github.com/SrulyRosenblat/omp-python-sdk.git
```

Or install from a clone, which also gives you the examples and the tests:

```bash
git clone https://github.com/SrulyRosenblat/omp-python-sdk.git
cd omp-python-sdk
pip install -e .
```

The package is named `omp-sdk`. It imports as `omp` and installs an `omp` command.

## Your first store

Save this as `quickstart.py` and run it with `python quickstart.py`. It creates a `memory`
folder and a `backup.omp.json` file in the current directory.

```python
import omp

# A store is a folder with one markdown file per memory. It is created if missing.
store = omp.open("./memory")

# remember: write a new memory
m = store.remember("User prefers concise answers.", tags=["preference"], by="user:jordan")
print(m.identifier, m.version)

# recall: find memories by keyword
for found in store.recall("concise"):
    print(found.body)

# revise: write a new version of the same memory
store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
print(store.get(m.identifier).body)

# export: write every memory to one JSON file
store.export_to("backup.omp.json")

# import: read that file into another store and see what happened to each memory
other = omp.MemoryStore()  # a store that keeps everything in memory
for line in other.import_from("backup.omp.json"):
    print(line.identifier, line.outcome)
```

It prints something like this. The identifier and the version are random.

```text
0b0f6a51-5a4e-4a43-9d0c-4c2a8f4f3b1e rv-3f9c2a7d1b20
User prefers concise answers.
User prefers short answers.
0b0f6a51-5a4e-4a43-9d0c-4c2a8f4f3b1e accepted
```

## Look at the file

The `memory` folder now holds one markdown file. Its name is the memory's identifier, because
the memory has no title. The fields are front matter and the text is the body:

```text
---
origin: store:b8ff61e0-6ece-4f43-b8e2-10bdb1f3a624
identifier: 0b0f6a51-5a4e-4a43-9d0c-4c2a8f4f3b1e
media_type: text/markdown
tags: ["preference"]
created_at: 2026-12-11T16:59:39Z
version: rv-9d2e41c07a55
...
---

User prefers short answers.
```

You can edit the file by hand. The store picks the edit up as a new version the next time it
is used.

## The same from the command line

```bash
omp remember ./memory "Status updates are due on Fridays." --tag decision
omp recall ./memory status
omp list ./memory
omp export ./memory backup.omp.json
```

## Where to go next

| To do this | Read |
|---|---|
| Understand the `Memory` object and its file forms | [Memories](memories.md) |
| Use every store method, export, import, or write your own store | [Stores](stores.md) |
| Serve a store over HTTP and sync with it | [Remote stores and sync](remote-and-sync.md) |
| Give an agent the memory tools | [MCP server](mcp.md) |
| Use the `omp` command | [Command line](cli.md) |
| Understand an exception | [Errors](errors.md) |
