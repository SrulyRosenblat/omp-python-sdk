"""A store that is a folder of markdown files. A bare folder with a plain `MEMORY.md` works."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

from . import frontmatter
from .memory import from_file
from .store import Store

STATE_DIR = ".omp"


def _fingerprint(data, side):
    h = hashlib.sha256(data)
    if side is not None:
        h.update(b"\0" + side)
    return h.hexdigest()


def _slug(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60].strip("-")
    return slug or "memory"


def _safe_rel(path):
    """`path` as a safe relative file path, or None (proposal I-19 shape)."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        return None
    parts = path.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        return None
    if path.endswith(".meta.yaml"):
        return None
    return path


class FolderStore(Store):
    """One file per memory: front matter (every field) plus the body.

    State lives in `<root>/.omp/state.json`. Files without front matter are read
    as memories (proposal U-15) and are rewritten only when the SDK revises them
    or first includes them in the sync feed. A file whose bytes changed since the
    store last wrote or saw it is a hand edit and becomes one new revision.

        store = omp.open("./memory")       # the same as omp.FolderStore("./memory")
        store.remember("User prefers concise answers.", title="Answer style")
        # -> ./memory/answer-style.md

    Hidden files and folders are left alone, and a file that is not UTF-8 text or
    whose front matter cannot be read is skipped, never changed.
    """

    def __init__(self, root: str | os.PathLike) -> None:
        if not isinstance(root, (str, os.PathLike)):
            raise TypeError(
                f"a folder store needs a folder path, not {type(root).__name__}: "
                'omp.open("./memory")'
            )
        self.root = Path(root)
        if self.root.exists() and not self.root.is_dir():
            raise NotADirectoryError(
                f"{self.root} is a file, not a folder; omp.open() takes a folder of memories. "
                "Use omp.load(path) to read one memory file, or store.import_from(path) "
                "for an export file"
            )
        self.root.mkdir(parents=True, exist_ok=True)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({str(self.root)!r})"

    # state

    def load_state(self):
        path = self.root / STATE_DIR / "state.json"
        if not path.is_file():
            return None
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            state, problem = None, f"is not valid JSON ({e})"
        else:
            problem = f"holds a JSON {type(state).__name__}, not an object"
        if not isinstance(state, dict):
            raise ValueError(
                f"the store state file {path} {problem}. Restore it from a backup; or delete "
                "it to start again from the memory files alone, which loses the store's origin, "
                "change log, branches and forget tombstones"
            )
        return state

    def save_state(self, state=None):
        state = self.state if state is None else state
        folder = self.root / STATE_DIR
        folder.mkdir(exist_ok=True)
        tmp = folder / "state.json.tmp"
        tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, folder / "state.json")

    @property
    def _files(self):
        return self.state.setdefault("files", {})

    @property
    def _prints(self):
        return self.state.setdefault("prints", {})

    # reading the folder

    def _walk(self):
        """Yield (rel, data bytes, sidecar bytes or None) for every candidate file."""
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if name.startswith(".") or name.endswith(".meta.yaml"):
                    continue
                full = Path(dirpath) / name
                rel = full.relative_to(self.root).as_posix()
                data = full.read_bytes()
                side_path = full.with_name(name + ".meta.yaml")
                side = side_path.read_bytes() if side_path.is_file() else None
                yield rel, data, side

    def _parse(self, rel, data):
        try:
            text = data.decode("utf-8")
            m = from_file(self.root / rel, rel, text)
        except (UnicodeDecodeError, ValueError, IndexError):
            return None
        if not m.origin:
            m.origin = self.origin
        return m

    def _scan(self):
        """Every memory in the folder: {key: (rel, Memory, fingerprint)}; first file wins."""
        found = {}
        for rel, data, side in self._walk():
            m = self._parse(rel, data)
            if m is not None and m.key not in found:
                found[m.key] = (rel, m, _fingerprint(data, side))
        return found

    def _refresh(self):
        """Record new files and turn hand edits into revisions."""
        files, prints, log = self._files, self._prints, self.state["log"]
        changed, new_keys, edits = False, [], []
        found = self._scan()
        for key, (rel, m, fp) in found.items():
            if files.get(key) != rel:
                files[key] = rel
                changed = True
            old = prints.get(rel)
            if old == fp:
                continue
            prints[rel] = fp
            changed = True
            if old is None:
                if key not in log:
                    new_keys.append(key)
            elif m.version is None:
                new_keys.append(key)
            else:
                edits.append(m)
        for key, rel in list(files.items()):
            if key not in found:
                files.pop(key)
                prints.pop(rel, None)
                changed = True
        for m in edits:
            # a hand edit: one new revision built from the file, superseding what it said
            branches = self.state["branches"].get(m.key, [])
            self._supersede(m, [m.to_dict()])
            self._stamp(m)
            rec = m.to_dict()
            self._commit(
                {
                    m.key: {
                        "served": rec,
                        "branches": branches,
                        "tomb": None,
                        "dirty": True,
                    }
                }
            )
        if new_keys:
            self._log(new_keys, None)
        elif changed and not edits:
            self.save_state()

    # storage

    def save(self, memory):
        files = self._files
        rel = files.get(memory.key)
        if rel is None or not (self.root / rel).is_file():
            rel = self._place(memory)
        full = self.root / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        side_path = full.with_name(full.name + ".meta.yaml")
        if rel.endswith(".md"):
            data = memory.to_markdown(full=True).encode("utf-8")
            side = side_path.read_bytes() if side_path.is_file() else None
        else:
            meta = memory.to_dict()
            data = (meta.pop("body", "") or "").encode("utf-8")
            side = frontmatter.dump(meta).encode("utf-8")
            _write(side_path, side)
        _write(full, data)
        files[memory.key] = rel
        self._prints[rel] = _fingerprint(data, side)

    def _place(self, memory):
        taken = set(self._files.values())
        rel = _safe_rel(memory.path) or _slug(memory.title or memory.identifier) + ".md"
        stem, dot, ext = rel.rpartition(".")
        if not dot or "/" in ext:
            stem, ext = rel, ""
        n = 1
        while rel in taken or (self.root / rel).exists():
            n += 1
            rel = f"{stem}-{n}.{ext}" if ext else f"{stem}-{n}"
        return rel

    def load(self, key):
        rel = self._files.get(key)
        if rel is not None and (self.root / rel).is_file():
            m = self._parse(rel, (self.root / rel).read_bytes())
            if m is not None and m.key == key:
                return m
        hit = self._scan().get(key)
        return hit[1] if hit else None

    def remove(self, key):
        rel = self._files.pop(key, None)
        if rel is None:
            hit = self._scan().get(key)
            rel = hit[0] if hit else None
        if rel is None:
            return
        self._prints.pop(rel, None)
        full = self.root / rel
        for path in (full, full.with_name(full.name + ".meta.yaml")):
            if path.is_file():
                path.unlink()

    def all(self):
        return [m for _, m, _ in self._scan().values()]


def _write(path, data):
    tmp = path.with_name("." + path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def open(path: str | os.PathLike) -> FolderStore:
    """Open a folder of markdown memories as a store. The folder is created if missing.

        store = omp.open("./memory")
        store.recall("concise")

    Any folder of text files works, with or without front matter. There is nothing
    to close: every write is on disk when the call returns.
    """
    return FolderStore(path)
