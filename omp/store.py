"""Stores: local writes, the receiving rules, the change feed, export and import, agent tools.

`Store` holds all of the behaviour. A subclass supplies storage only: `save`,
`load`, `remove`, `all` and optionally `search`. `MemoryStore` keeps everything
in a dict and is the simplest example.

What the store knows beyond the served revision of each memory lives in
`store.state`, a JSON-serialisable dict persisted through `load_state()` and
`save_state()`:

- `origin`, `feed_id`, `seq`: who the store is, its change log's name and counter
- `log`: key -> seq of the last change to that memory (one seq per operation)
- `sources`: key -> where that change came from, for echo suppression
- `tombstones`: key -> forget record
- `deleted`: key -> the delete revision, when a delete is the served revision
- `branches`: key -> the other concurrent current revisions (interchange dicts)
- `peers`: free for the sync client (cursors per remote)

A delete revision is a dict with `"kind": "delete"` and no body.
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import threading
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .memory import (
    FIELDS,
    Memory,
    body_checksum,
    check,
    checksum,
    make_key,
    now,
    parse_time,
    split_key,
    unwrap_version,
    wire_memory,
)

PROTOCOL_VERSION = "0.6"
FORGET_REASONS = ("user_request", "legal", "retention_expiry", "error")
MAX_ANCESTORS = 32


class CursorExpired(Exception):
    """The cursor was issued by another feed (or one that was rebuilt). Pull again without it."""


class MemoryNotFound(KeyError):
    """No current memory has this identifier: it never existed, was deleted or was forgotten.

    A KeyError, so `except KeyError` keeps working. `identifier` is what was asked
    for (also `args[0]`) and `str()` of it says why nothing was found.
    """

    def __init__(self, identifier, message=None):
        super().__init__(identifier)
        self.identifier = identifier
        self.message = message or f"no memory has the identifier {identifier!r} in this store"

    def __str__(self):
        return self.message


@dataclass
class ReceiptLine:
    """The outcome for one incoming revision or tombstone."""

    identifier: str | None
    origin: str | None
    version: object
    outcome: str
    reason: str | None = None
    current: list | None = None

    def to_dict(self) -> dict:
        """The sync binding's receipt shape."""
        out = {"origin": self.origin, "identifier": self.identifier}
        if self.version is not None:
            out["version"] = self.version
        out["outcome"] = self.outcome
        if self.reason:
            out["reason"] = self.reason
        if self.current is not None:
            out["current"] = list(self.current)
        return out


class Receipt:
    """What an import or a push did, one `ReceiptLine` per item.

        receipt = store.import_from("backup.omp.json")
        for line in receipt:
            print(line.identifier, line.outcome, line.reason)

    Iterable, indexable and sized; `lines` is the list itself. `dry_run` is True
    when nothing was stored. An empty receipt is falsy.
    """

    def __init__(self, lines: Iterable[ReceiptLine], dry_run: bool = False) -> None:
        self.lines = list(lines)
        self.dry_run = dry_run

    def __iter__(self) -> Iterator[ReceiptLine]:
        return iter(self.lines)

    def __len__(self) -> int:
        return len(self.lines)

    def __getitem__(self, index):
        return self.lines[index]

    def outcomes(self) -> list[str]:
        """The outcome of every line, in order: `["accepted", "unchanged", ...]`."""
        return [line.outcome for line in self.lines]

    def to_dict(self) -> dict:
        """The sync binding's shape: `{"receipts": [...], "dry_run": bool}`."""
        return {
            "receipts": [line.to_dict() for line in self.lines],
            "dry_run": self.dry_run,
        }

    def __repr__(self):
        return f"Receipt({self.outcomes()!r})"


# revision records (interchange dicts, or delete revisions)


def _is_delete(rec):
    return rec.get("kind") == "delete"


def _vstr(rec):
    v = rec.get("version")
    return None if v is None else str(v)


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _lineage(rec):
    """Every revision id a record says it replaces: `ancestors` plus `supersedes` links."""
    ident, origin = rec.get("identifier"), rec.get("origin")
    out = [str(a) for a in rec.get("ancestors") or []]
    for link in rec.get("links") or []:
        if (
            isinstance(link, dict)
            and link.get("rel") == "supersedes"
            and link.get("target") == ident
            and link.get("origin") in (None, origin)
            and link.get("version") is not None
        ):
            out.append(str(link["version"]))
    return out


def _later(r, c):
    """True when revision r supersedes revision c."""
    cv = _vstr(c)
    if cv is None:
        # an unversioned copy (a bare file) is superseded by a versioned one with the same body
        return _vstr(r) is not None and _same_content(r, c)
    lineage = _lineage(r)
    if cv in lineage:
        return True
    rv, held = r.get("version"), c.get("version")
    return not lineage and _is_int(rv) and _is_int(held) and rv > held


def _same_content(a, b):
    if _is_delete(a) or _is_delete(b):
        return _is_delete(a) and _is_delete(b)
    try:
        return body_checksum(a) == body_checksum(b)
    except ValueError:
        return False


def _normal(rec):
    return Memory.from_dict(rec).to_dict()


def _heads(slot):
    return ([slot["served"]] if slot["served"] is not None else []) + list(slot["branches"])


def _lineage_for(identifier, heads):
    """`supersedes` links and `ancestors` for a revision that replaces every head."""
    links, ancestors = [], []
    for h in heads:
        if h.get("version") is not None:
            links.append({"target": identifier, "version": h["version"], "rel": "supersedes"})
            ancestors.append(str(h["version"]))
    for h in heads:
        ancestors.extend(_lineage(h))
    seen, out = set(), []
    for a in ancestors:
        if a not in seen:
            seen.add(a)
            out.append(a)
    return links, out[:MAX_ANCESTORS]


def _new_version():
    return "rv-" + secrets.token_hex(6)


def contributor(by: str | dict, contribution: str) -> dict:
    """A provenance entry for `by` (a string id or a dict). The kind comes from the prefix.

    `contributor("user:jordan", "authored")` is a `human` entry; `agent:` and
    `model:` give `agent`, anything else `system`. A dict needs an `id`.
    """
    if isinstance(by, dict):
        if not isinstance(by.get("id"), str) or not by["id"]:
            raise ValueError(f"by= as a dict needs a non-empty string 'id', got {by!r}")
        entry = dict(by)
        entry.setdefault("kind", _kind(entry["id"]))
    elif isinstance(by, str) and by:
        entry = {"id": by, "kind": _kind(by)}
    else:
        raise TypeError(
            "by= must be a contributor id such as 'user:jordan' or 'agent:notes', "
            f"or a dict with an 'id', not {by!r}"
        )
    entry.setdefault("contribution", contribution)
    entry.setdefault("at", now())
    return entry


def _kind(by):
    prefix = by.split(":", 1)[0].lower()
    if prefix in ("user", "human", "person"):
        return "human"
    if prefix in ("agent", "model"):
        return "agent"
    return "system"


def _expired(memory, when):
    if not memory.valid_until:
        return False
    try:
        return parse_time(memory.valid_until) <= when
    except ValueError:
        return False


def _wire_delete(rec):
    out = {
        "origin": rec["origin"],
        "identifier": rec["identifier"],
        "kind": "delete",
        "removed_at": rec.get("removed_at"),
        "version": {"value": str(rec["version"]), "comparator": "ancestry"},
        "links": copy.deepcopy(rec.get("links") or []),
        "ancestors": list(rec.get("ancestors") or []),
    }
    for name in ("reason", "provenance"):
        if rec.get(name):
            out[name] = copy.deepcopy(rec[name])
    return out


def _wire_forget(tomb):
    out = {
        "origin": tomb["origin"],
        "identifier": tomb["identifier"],
        "kind": "forget",
        "removed_at": tomb["forgotten_at"],
    }
    if tomb.get("reason"):
        out["reason"] = tomb["reason"]
    return out


def _u10(tomb):
    """A forget tombstone as a memory object (proposal U-10)."""
    out = {
        "origin": tomb["origin"],
        "identifier": tomb["identifier"],
        "media_type": "text/plain",
        "created_at": tomb["created_at"],
    }
    if tomb.get("version") is not None:
        out["version"] = tomb["version"]
    if tomb.get("by"):
        out["provenance"] = [copy.deepcopy(tomb["by"])]
    out.update(
        {
            "tombstone": True,
            "forgotten_at": tomb["forgotten_at"],
            "reason": tomb.get("reason"),
            "body": "",
        }
    )
    return out


def _text(name, value, what):
    """Raise TypeError unless `value` is a string. `what` says what belongs there."""
    if not isinstance(value, str):
        raise TypeError(f"{name} needs {what} as a string, not {type(value).__name__}")


def _limit(limit):
    """A recall limit as given: None (no limit) or a non-negative integer."""
    if limit is None:
        return None
    if not _is_int(limit):
        raise TypeError(f"limit must be an integer or None, not {limit!r}")
    if limit < 0:
        raise ValueError(f"limit must be 0 or more, not {limit}")
    return limit


class Store:
    """A memory store. Subclasses implement storage; everything else lives here.

        store = omp.MemoryStore()                 # or omp.open("./memory")
        m = store.remember("User prefers concise answers.", tags=["preference"])
        store.recall("concise")                   # [Memory(...)]
        store.revise(m.identifier, "User prefers short answers.")

    Wherever an identifier is asked for, the Memory itself works too. `len(store)`,
    `for m in store` and `identifier in store` go over the current memories.

    To put your own memory system behind this API, subclass and implement `save`,
    `load`, `remove` and `all` (and `search`, to rank recall your own way).
    """

    # storage: the part a subclass supplies

    def _unimplemented(self, method):
        return NotImplementedError(
            f"{type(self).__name__} must implement {method}; a Store subclass supplies save(), "
            "load(), remove() and all(). Use omp.MemoryStore() or omp.open(path) for a ready one"
        )

    def save(self, memory: Memory) -> None:
        """Store `memory` as the current revision under `memory.key`."""
        raise self._unimplemented("save(memory)")

    def load(self, key: str) -> Memory | None:
        """Return the Memory stored under `key`, or None."""
        raise self._unimplemented("load(key)")

    def remove(self, key: str) -> None:
        """Drop whatever is stored under `key`."""
        raise self._unimplemented("remove(key)")

    def all(self) -> Iterable[Memory]:
        """Every stored Memory."""
        raise self._unimplemented("all()")

    def search(self, query: str, limit: int | None) -> list[Memory]:
        """Memories matching `query`, best first. The default is a keyword scan of `all()`.

        An empty query matches everything; `limit=None` means no limit.
        """
        words = re.findall(r"\w+", (query or "").lower())
        scored = []
        for m in self.all():
            text = " ".join([m.title or "", m.body or "", " ".join(map(str, m.tags))]).lower()
            score = sum(1 for w in words if w in text)
            if score or not words:
                scored.append((score, m))
        scored.sort(key=lambda pair: -pair[0])
        return [m for _, m in scored[:limit]]

    def load_state(self) -> dict | None:
        """Return the saved state dict, or None. In memory by default."""
        return copy.deepcopy(self.__dict__.get("_saved_state"))

    def save_state(self, state: dict | None = None) -> None:
        """Persist `state` (default: `self.state`). In memory by default."""
        state = self.state if state is None else state
        self.__dict__["_saved_state"] = json.loads(json.dumps(state))

    def _refresh(self):
        """Pick up changes made outside the SDK. Called at the start of every operation."""

    # identity, lock and state

    @property
    def lock(self):
        """An RLock held around every public operation."""
        return self.__dict__.setdefault("_lock", threading.RLock())

    @property
    def _cond(self):
        return self.__dict__.setdefault("_condition", threading.Condition(self.lock))

    @property
    def state(self) -> dict:
        """What the store knows beyond its memories (see the module docstring). JSON-ready."""
        st = self.__dict__.get("_state")
        if st is None:
            with self.lock:
                st = self.__dict__.get("_state")
                if st is None:
                    st = self._init_state()
                    self.__dict__["_state"] = st
        return st

    def _init_state(self):
        st = self.load_state() or {}
        fresh = "origin" not in st
        st.setdefault("origin", "store:" + str(uuid.uuid4()))
        st.setdefault("feed_id", "feed:" + secrets.token_hex(6))
        st.setdefault("seq", 0)
        for name in ("log", "sources", "tombstones", "deleted", "branches", "peers"):
            st.setdefault(name, {})
        if fresh:
            self.save_state(st)
        return st

    @property
    def origin(self) -> str:
        """This store's origin, `store:<uuid4>`, generated once and kept."""
        return self.state["origin"]

    @property
    def head(self) -> str:
        """The cursor of the newest change: pass it to `changes(since=...)` or `wait()`."""
        with self.lock:
            return self._cursor(self.state["seq"])

    # the store as a collection of its current memories

    def __repr__(self) -> str:
        return f"{type(self).__name__}()"

    def __bool__(self) -> bool:
        # a store is always truthy, so `if store:` never depends on whether it is empty
        return True

    def __len__(self) -> int:
        """How many current memories the store holds (deleted and forgotten ones are not)."""
        with self.lock:
            self._refresh()
            return sum(1 for _ in self.all())

    def __iter__(self) -> Iterator[Memory]:
        """Every current memory, including those past `valid_until`."""
        with self.lock:
            self._refresh()
            return iter(list(self.all()))

    def __contains__(self, identifier) -> bool:
        """`identifier in store` (or `memory in store`): True when `get()` would find it."""
        if not isinstance(identifier, (str, Memory)):
            return False
        return self.get(identifier) is not None

    # local operations

    def remember(self, body: str, *, by: str | dict | None = None, **fields) -> Memory:
        """Write a new memory and return it.

            m = store.remember("User prefers concise answers.", tags=["preference"],
                               title="Answer style", by="user:jordan")

        `fields` are the keyword arguments of `Memory` (`title`, `tags`, `identifier`,
        `path`, `valid_until`, `extra`, ...). `by` adds a provenance entry; without it
        none is added. Raises ValueError when the identifier is already taken.
        """
        _text("remember()", body, "the text to remember")
        if "origin" in fields:
            raise TypeError("remember() cannot set 'origin': a new memory gets the store's own")
        unknown = [name for name in fields if name != "extra" and name not in FIELDS]
        if unknown:
            raise TypeError(
                f"remember() got an unknown field {unknown[0]!r}; the fields are "
                f"{', '.join(n for n in FIELDS if n != 'body')}. "
                "Put anything else in extra={...}"
            )
        with self.lock:
            self._refresh()
            m = Memory(body, origin=self.origin, **fields)
            if self._known(m.key):
                st = self.state
                if m.key in st["tombstones"]:
                    why = "was forgotten and its identifier cannot be used again"
                elif self.load(m.key) is None:
                    why = "was deleted; pick another identifier"
                else:
                    why = "already exists; use revise() to change it"
                raise ValueError(f"memory {m.identifier!r} {why}")
            if by is not None:
                m.provenance.append(contributor(by, "authored"))
            self._stamp(m)
            self._commit(
                {
                    m.key: {
                        "served": m.to_dict(),
                        "branches": [],
                        "tomb": None,
                        "dirty": True,
                    }
                }
            )
            return m

    def get(self, identifier: str | Memory) -> Memory | None:
        """The served revision of a memory, or None when there is none (never raises for a
        missing, deleted or forgotten one). Prefers this store's own origin."""
        with self.lock:
            self._refresh()
            key = self._key(identifier, missing_ok=True)
            return None if key is None else self.load(key)

    def recall(self, query: str = "", limit: int | None = 10) -> list[Memory]:
        """Current memories matching `query`, leaving out those past `valid_until`.

            store.recall("status updates")        # best matches first, at most 10
            store.recall(limit=None)              # everything

        The match is a plain keyword scan of title, body and tags; an empty query
        matches every memory. Returns `[]` when nothing matches.
        """
        if query is None:
            query = ""
        _text("recall()", query, "the query")
        limit = _limit(limit)
        with self.lock:
            self._refresh()
            when = datetime.now(timezone.utc)
            return [m for m in self.search(query, limit) if not _expired(m, when)]

    def revise(
        self, identifier: str | Memory, body: str | None = None, *, by=None, **fields
    ) -> Memory:
        """Write a revision that supersedes every current revision (so it also resolves a branch).

            store.revise(m.identifier, "User prefers short answers.", by="agent:notes")
            store.revise(m.identifier, tags=["preference", "style"])    # body unchanged

        `fields` may set any standard field except `identifier`, `version`, `checksum`
        and `body`. Returns the new revision. Raises `MemoryNotFound` (a KeyError)
        when no current memory has that identifier.
        """
        if body is not None:
            _text("revise()", body, "the new body")
        for name in fields:
            if name not in FIELDS or name in ("identifier", "version", "checksum"):
                raise TypeError(f"revise() cannot set {name!r}")
        with self.lock:
            self._refresh()
            key = self._key(identifier, verb="revise")
            slot = self._slot(key)
            heads = _heads(slot)
            live = [h for h in heads if not _is_delete(h)]
            if slot["tomb"] is not None or not live:
                raise self._missing(identifier, key, "revise")
            served = slot["served"]
            m = Memory.from_dict(served if served in live else live[0])
            if body is not None:
                m.body = body
            for name, value in fields.items():
                setattr(m, name, value)
            self._supersede(m, heads)
            if by is not None:
                m.provenance.append(contributor(by, "edited"))
            self._stamp(m)
            self._commit(
                {
                    key: {
                        "served": m.to_dict(),
                        "branches": [],
                        "tomb": None,
                        "dirty": True,
                    }
                }
            )
            return m

    def delete(self, identifier: str | Memory, *, by=None, reason: str | None = None) -> str:
        """Write a delete revision. A later revision that supersedes it brings the memory back.

        Returns the version of the delete revision. The memory stops being served, and
        the delete travels in the change feed. To erase the content for good, use
        `forget()`. Raises `MemoryNotFound` (a KeyError) when there is nothing to delete.
        """
        with self.lock:
            self._refresh()
            key = self._key(identifier, verb="delete")
            slot = self._slot(key)
            heads = _heads(slot)
            if slot["tomb"] is not None or not any(not _is_delete(h) for h in heads):
                raise self._missing(identifier, key, "delete")
            origin, ident = split_key(key)
            links, ancestors = _lineage_for(ident, heads)
            rec = {
                "kind": "delete",
                "origin": origin,
                "identifier": ident,
                "version": _new_version(),
                "removed_at": now(),
                "links": links,
                "ancestors": ancestors,
            }
            if reason:
                rec["reason"] = reason
            if by is not None:
                rec["provenance"] = [contributor(by, "deleted")]
            self._commit({key: {"served": rec, "branches": [], "tomb": None, "dirty": True}})
            return rec["version"]

    def forget(self, identifier: str | Memory, *, reason: str = "user_request", by=None) -> dict:
        """Erase a memory's content everywhere in this store and leave a tombstone.

            store.forget(m.identifier, reason="user_request", by="user:jordan")

        `reason` is one of `omp.store.FORGET_REASONS`. Returns the tombstone (a dict).
        It cannot be undone: every later copy of the memory is rejected. Forgetting
        twice returns the first tombstone. Raises `MemoryNotFound` (a KeyError) when
        the store has never held the identifier.
        """
        if reason not in FORGET_REASONS:
            raise ValueError(f"reason must be one of {FORGET_REASONS}, not {reason!r}")
        with self.lock:
            self._refresh()
            key = self._key(identifier, verb="forget")
            slot = self._slot(key)
            if slot["tomb"] is not None:
                return dict(slot["tomb"])
            origin, ident = split_key(key)
            heads = _heads(slot)
            created = next((h["created_at"] for h in heads if h.get("created_at")), None)
            served = slot["served"]
            forgotten_at = now()
            tomb = {
                "origin": origin,
                "identifier": ident,
                "created_at": created or forgotten_at,
                "forgotten_at": forgotten_at,
                "reason": reason,
                "by": contributor(by, "forgot") if by is not None else None,
                "version": served.get("version") if served else None,
            }
            self._commit({key: {"served": None, "branches": [], "tomb": tomb, "dirty": True}})
            return dict(tomb)

    def branches(self, identifier: str | Memory) -> list[Memory]:
        """The other concurrent current revisions of a memory, as Memory objects.

        `[]` when there is no branch (or no such memory). `revise()` resolves one.
        """
        with self.lock:
            self._refresh()
            key = self._key(identifier, missing_ok=True)
            if key is None:
                return []
            branches = self.state["branches"].get(key, [])
            return [Memory.from_dict(b) for b in branches if not _is_delete(b)]

    def withdraw(self, origin: str | None, identifier: str) -> bool:
        """Drop the local copy of a memory a server no longer shares (sync spec 9.3).

        Leaves no tombstone and no feed entry, so the withdrawal is not passed on.
        A forgotten memory keeps its tombstone. Returns True when something was dropped.
        """
        with self.lock:
            key = make_key(origin, identifier)
            st = self.state
            if key in st["tombstones"] or not self._known(key):
                return False
            self.remove(key)
            for name in ("deleted", "branches", "log", "sources"):
                st[name].pop(key, None)
            self.save_state()
            return True

    def sync(self, remote, **kwargs):
        """Pull from a remote store, then push this store's own changes to it (see omp.remote)."""
        from .remote import sync

        return sync(self, remote, **kwargs)

    def serve_mcp(self, **kwargs):
        """Serve this store's tools to MCP clients (see omp.mcp.serve_mcp)."""
        from .mcp import serve_mcp

        return serve_mcp(self, **kwargs)

    # receiving: one code path for import and for sync

    def apply(
        self, delta: dict | list | Memory, source: str | None = None, dry_run: bool = False
    ) -> Receipt:
        """Apply an export file's content or a sync delta and return a Receipt.

            receipt = store.apply([memory, other.to_dict()])
            receipt = store.apply(export_dict, dry_run=True)     # nothing is stored

        `delta` is `{manifest, memories, tombstones}`, or just a list of memories
        (Memory objects or dicts), or one Memory. Bad items never raise: each gets a
        `rejected` line. For a file path or another store use `import_from()`.
        """
        if isinstance(delta, Memory):
            delta = [delta]
        if not isinstance(delta, (dict, list)):
            hint = ""
            if isinstance(delta, (str, os.PathLike, Store)):
                hint = "; use import_from() for a file path or another store"
            raise TypeError(
                "apply() needs an export or delta dict, a list of memories or a Memory, "
                f"not {type(delta).__name__}{hint}"
            )
        with self.lock:
            self._refresh()
            work, lines = {}, []
            for kind, rec, problem in self._incoming(delta):
                if problem:
                    lines.append(
                        ReceiptLine(
                            rec.get("identifier"),
                            rec.get("origin"),
                            rec.get("version"),
                            "rejected",
                            problem,
                        )
                    )
                    continue
                key = make_key(rec["origin"], rec["identifier"])
                slot = work.get(key) or self._slot(key)
                line, new = self._receive(kind, rec, slot)
                lines.append(line)
                if new is not None:
                    work[key] = new
            if not dry_run:
                self._commit(work, source)
            return Receipt(lines, dry_run)

    def _incoming(self, delta):
        """Yield (kind, record, problem) for each item of a delta or export."""
        if isinstance(delta, list):
            delta = {"memories": delta}
        manifest = delta.get("manifest")
        fallback = (manifest.get("origin") if isinstance(manifest, dict) else None) or self.origin
        for raw in delta.get("memories") or []:
            if isinstance(raw, Memory):
                raw = raw.to_dict()
            if not isinstance(raw, dict):
                yield "memory", {}, "invalid"
                continue
            rec = self._normal_item(raw, fallback)
            if rec.get("tombstone") is True:
                by = next(
                    (p for p in rec.get("provenance") or [] if p.get("contribution") == "forgot"),
                    None,
                )
                yield (
                    "forget",
                    self._tomb(rec, rec.get("forgotten_at"), by),
                    self._tomb_problem(rec),
                )
            else:
                problem = self._problem(rec)
                yield "memory", rec if problem else _normal(rec), problem
        for raw in delta.get("tombstones") or []:
            if not isinstance(raw, dict):
                yield "forget", {}, "invalid"
                continue
            rec = self._normal_item(raw, fallback)
            kind = rec.get("kind") or "forget"
            if kind == "forget":
                yield (
                    "forget",
                    self._tomb(rec, rec.get("removed_at"), None),
                    self._tomb_problem(rec),
                )
            elif kind == "delete":
                bad = not isinstance(rec.get("identifier"), str) or rec.get("version") is None
                yield "delete", rec, "invalid" if bad else None
            else:
                yield kind, rec, "unsupported"

    @staticmethod
    def _normal_item(raw, fallback):
        rec = copy.deepcopy(raw)
        if not rec.get("origin"):
            rec["origin"] = fallback
        if "version" in rec:
            rec["version"] = unwrap_version(rec["version"])
        return rec

    @staticmethod
    def _tomb(rec, forgotten_at, by):
        forgotten_at = forgotten_at or now()
        return {
            "origin": rec["origin"],
            "identifier": rec.get("identifier"),
            "created_at": rec.get("created_at") or forgotten_at,
            "forgotten_at": forgotten_at,
            "reason": rec.get("reason"),
            "by": by,
            "version": rec.get("version"),
        }

    @staticmethod
    def _tomb_problem(rec):
        return None if isinstance(rec.get("identifier"), str) and rec["identifier"] else "invalid"

    @staticmethod
    def _problem(rec):
        if rec.get("body_omitted"):
            return "unsupported"
        if check(rec):
            return "invalid"
        if rec.get("version") is not None and not isinstance(rec["version"], (int, str)):
            return "invalid"
        given = rec.get("body_checksum")
        if isinstance(given, str) and given.startswith("sha256:"):
            try:
                if body_checksum(rec) != given:
                    return "invalid"
            except ValueError:
                return "invalid"
        return None

    def _receive(self, kind, rec, slot):
        """The receiving rules for one revision. Returns (line, new slot or None)."""
        line = ReceiptLine(rec["identifier"], rec["origin"], rec.get("version"), "")

        def done(outcome, new=None, reason=None):
            line.outcome, line.reason = outcome, reason
            if outcome == "branched":
                line.current = [h.get("version") for h in _heads(new)]
            return line, new

        if slot["tomb"] is not None:
            return done("unchanged") if kind == "forget" else done("rejected", reason="forgotten")
        heads = _heads(slot)
        if kind == "forget":
            tomb = dict(rec)
            created = next((h["created_at"] for h in heads if h.get("created_at")), None)
            if created:
                tomb["created_at"] = created
            return done(
                "accepted",
                {"served": None, "branches": [], "tomb": tomb, "dirty": True},
            )

        v = _vstr(rec)
        if v is not None:
            for h in heads:
                if _vstr(h) == v:
                    return done("unchanged") if _same_content(h, rec) else done("conflict")
        else:
            # no version: a bare markdown memory
            if not heads:
                return done(
                    "accepted",
                    {"served": rec, "branches": [], "tomb": None, "dirty": True},
                )
            if any(_vstr(h) is not None for h in heads):
                return done("conflict")
            if _normal(heads[0]) == rec:
                return done("unchanged")
            new = {"served": rec, "branches": [], "tomb": None, "dirty": True}
            return done("transformed", new)

        if any(_later(h, rec) for h in heads):
            return done("stale")
        remaining = [h for h in heads if not _later(rec, h)]
        if not remaining:
            return done("accepted", {"served": rec, "branches": [], "tomb": None, "dirty": True})
        served = slot["served"]
        if served is not None and any(h is served for h in remaining):
            others = [h for h in remaining if h is not served]
            new = {"served": served, "branches": others + [rec], "tomb": None}
            new["dirty"] = slot.get("dirty", False)
        else:
            new = {"served": rec, "branches": remaining, "tomb": None, "dirty": True}
        return done("branched", new)

    # the change feed

    def changes(
        self, since: str | None = None, limit: int = 100, exclude_source: str | None = None
    ) -> dict:
        """A delta in the sync wire shape: changes after `since`, or the current state.

            delta = store.changes()                      # everything, as a first page
            delta = store.changes(since=delta["cursor"]) # what changed after that

        `delta["has_more"]` says whether to ask again with `delta["cursor"]`. A cursor
        this feed did not issue raises `CursorExpired`: call again without `since`.
        """
        with self.lock:
            self._refresh()
            self._stamp_unversioned()
            st = self.state
            start = 0 if since is None else self._cursor_seq(since)
            groups = {}
            for key, seq in st["log"].items():
                if seq > start:
                    groups.setdefault(seq, []).append(key)
            memories, tombstones = [], []
            last, count, has_more = start, 0, False
            for seq in sorted(groups):
                if count >= limit:
                    has_more = True
                    break
                last = seq
                for key in groups[seq]:
                    if exclude_source is not None and st["sources"].get(key) == exclude_source:
                        continue
                    mems, tombs = self._feed_items(key)
                    memories += mems
                    tombstones += tombs
                    count += len(mems) + len(tombs)
            manifest = {
                "protocol_version": PROTOCOL_VERSION,
                "origin": self.origin,
                "selection": "changes",
                "exported_at": now(),
                "version_comparator": "ancestry",
                "feed_id": st["feed_id"],
            }
            return {
                "manifest": manifest,
                "memories": memories,
                "tombstones": tombstones,
                "withdrawn": [],
                "acks": [],
                "cursor": self._cursor(last if has_more else st["seq"]),
                "has_more": has_more,
            }

    def wait(self, cursor: str, timeout: float | None) -> bool:
        """Block until the head moves past `cursor` or `timeout` seconds pass. True if it moved."""
        with self.lock:
            seq = self._cursor_seq(cursor)
            return self._cond.wait_for(lambda: self.state["seq"] > seq, timeout)

    def _feed_items(self, key):
        slot = self._slot(key)
        if slot["tomb"] is not None:
            return [], [_wire_forget(slot["tomb"])]
        mems, tombs = [], []
        for h in _heads(slot):
            if _is_delete(h):
                tombs.append(_wire_delete(h))
            else:
                mems.append(wire_memory(h))
        return mems, tombs

    def _stamp_unversioned(self):
        """Give every served memory without a version (a bare file) one, before it is fed."""
        stamped = []
        for m in self.all():
            if m.version is None:
                self._stamp(m)
                self.save(m)
                stamped.append(m.key)
        if stamped:
            self._log(stamped, None)

    def _cursor(self, seq):
        return f"{self.state['feed_id']}/{seq}"

    def _cursor_seq(self, cursor):
        st = self.state
        problem = (
            f"cursor {cursor!r} was not issued by this store's current change feed; "
            "use a cursor from store.head or from changes()['cursor'], or pull again without one"
        )
        if not isinstance(cursor, str):
            raise CursorExpired(problem)
        feed_id, _, seq = cursor.rpartition("/")
        if feed_id != st["feed_id"] or not seq.isdigit() or int(seq) > st["seq"]:
            raise CursorExpired(problem)
        return int(seq)

    # export and import

    def export(self) -> dict:
        """A snapshot export as a dict: `{manifest, memories}`. Tombstones of forgotten
        memories are included; memories marked `no_export` are not."""
        with self.lock:
            self._refresh()
            st = self.state
            memories, media = [], set()

            def add(rec):
                if "no_export" in (rec.get("use_constraints") or []):
                    return
                memories.append(rec)
                media.add(rec.get("media_type"))

            for m in self.all():
                add(m.to_dict())
            for branches in st["branches"].values():
                for rec in branches:
                    if not _is_delete(rec):
                        add(copy.deepcopy(rec))
            for tomb in st["tombstones"].values():
                memories.append(_u10(tomb))
            manifest = {
                "protocol_version": PROTOCOL_VERSION,
                "origin": self.origin,
                "exported_at": now(),
                "selection": "snapshot",
                "intent": "copy",
                "media_types": sorted(t for t in media if t),
                "version_comparator": "ancestry",
            }
            return {"manifest": manifest, "memories": memories}

    def export_to(self, path: str | os.PathLike) -> dict:
        """Write a snapshot export file (JSON) and return its manifest:
        `store.export_to("backup.omp.json")`."""
        data = self.export()
        Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")
        return data["manifest"]

    def import_from(
        self, source: str | os.PathLike | dict | list | Store, dry_run: bool = False
    ) -> Receipt:
        """Import an export file (a path), its parsed content, or another Store.

            receipt = store.import_from("backup.omp.json")
            receipt = store.import_from(other_store, dry_run=True)   # nothing is stored

        Returns a Receipt with one line per memory; importing the same thing twice
        gives `unchanged` lines. Raises ValueError when a file is not an export.
        """
        if isinstance(source, Store):
            data = source.export()
        elif isinstance(source, (dict, list)):
            data = source
        elif isinstance(source, (str, os.PathLike)):
            data = self._read_export(Path(source))
        else:
            raise TypeError(
                "import_from() needs a path to an export file, an export dict, a list of "
                f"memories or another Store, not {type(source).__name__}"
            )
        manifest = data.get("manifest") if isinstance(data, dict) else None
        origin = manifest.get("origin") if isinstance(manifest, dict) else None
        return self.apply(data, source=origin, dry_run=dry_run)

    @staticmethod
    def _read_export(path):
        if path.is_dir():
            raise IsADirectoryError(
                f"{path} is a folder, not an export file; to import a folder of memories "
                "pass the store itself: import_from(omp.open(path))"
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as e:
            raise ValueError(
                f"{path} is not an export file (it is not JSON: {e}); "
                "a single memory file is read with omp.load(path)"
            ) from e
        if not isinstance(data, (dict, list)):
            raise ValueError(f"{path} is not an export file: it holds a JSON {type(data).__name__}")
        if isinstance(data, dict) and "memories" not in data and "tombstones" not in data:
            if "body" in data or "identifier" in data:
                raise ValueError(
                    f"{path} holds one memory, not an export; "
                    "use store.apply(omp.load(path)) to bring it in"
                )
        return data

    # agent tools

    def tools(self, format: str = "mcp") -> list[dict]:
        """Tool definitions for `remember` and `recall`: MCP shape, or "openai" / "anthropic".

        Hand them to a model, then run each tool call it makes with `store.call()`.
        """
        defs = [
            {
                "name": "remember",
                "description": "Save something worth remembering. Pass `identifier` to revise "
                "an existing memory instead of creating a new one.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "body": {"type": "string", "description": "What to remember."},
                        "title": {"type": "string", "description": "A short label."},
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Kinds or topics, e.g. preference, decision.",
                        },
                        "identifier": {
                            "type": "string",
                            "description": "The identifier of a memory to revise.",
                        },
                    },
                    "required": ["body"],
                },
            },
            {
                "name": "recall",
                "description": "Find memories relevant to a query.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "What to look for."},
                        "limit": {
                            "type": "integer",
                            "description": "At most this many.",
                        },
                    },
                    "required": ["query"],
                },
            },
        ]
        if format == "mcp":
            return defs
        if format == "openai":
            return [
                {
                    "type": "function",
                    "function": {
                        "name": d["name"],
                        "description": d["description"],
                        "parameters": d["inputSchema"],
                    },
                }
                for d in defs
            ]
        if format == "anthropic":
            return [
                {
                    "name": d["name"],
                    "description": d["description"],
                    "input_schema": d["inputSchema"],
                }
                for d in defs
            ]
        raise ValueError(f"format must be 'mcp', 'openai' or 'anthropic', not {format!r}")

    def call(self, name: str, args: dict | None, by: str | dict | None = "agent") -> dict | list:
        """Run one tool call and return JSON-ready runtime-form data. `scope` is ignored.

            store.call("remember", {"body": "Status updates are due Fridays."})   # a dict
            store.call("recall", {"query": "status updates"})                     # a list

        `name` and `args` are what the model sent. Raises ValueError for an unknown
        tool or bad arguments, and `MemoryNotFound` when `remember` names an
        `identifier` that no current memory has.
        """
        if args is not None and not isinstance(args, dict):
            raise TypeError(
                f"call() needs the tool's arguments as a dict, not {type(args).__name__}; "
                "parse the model's JSON arguments first"
            )
        args = dict(args or {})
        if name == "remember":
            if not isinstance(args.get("body"), str):
                raise ValueError("the remember tool needs a 'body' argument (a string)")
            tags = args.get("tags")
            if isinstance(tags, str):
                raise ValueError("the remember tool's 'tags' argument must be a list of strings")
            fields = {k: args[k] for k in ("title", "tags") if args.get(k) is not None}
            if args.get("identifier"):
                m = self.revise(args["identifier"], args["body"], by=by, **fields)
            else:
                m = self.remember(args["body"], by=by, **fields)
            return self._runtime(m)
        if name == "recall":
            limit = args.get("limit") or 10
            try:
                limit = int(limit)
            except (TypeError, ValueError):
                raise ValueError(
                    f"the recall tool's 'limit' argument must be an integer, not {limit!r}"
                ) from None
            query = args.get("query")
            if query is not None and not isinstance(query, str):
                raise ValueError("the recall tool's 'query' argument must be a string")
            found = self.recall(query or "", limit)
            return [self._runtime(m) for m in found]
        raise ValueError(f"unknown tool {name!r}; the tools are 'remember' and 'recall'")

    def _runtime(self, m):
        out = m.to_runtime()
        if self.state["branches"].get(m.key):
            out["other_versions"] = True
        return out

    # internals

    def _stamp(self, m):
        m.version = _new_version()
        m.updated_at = now()
        m.extra["body_checksum"] = body_checksum(m)
        m.checksum = checksum(m)

    @staticmethod
    def _supersede(m, heads):
        def own(link):
            return (
                isinstance(link, dict)
                and link.get("rel") == "supersedes"
                and link.get("target") == m.identifier
                and link.get("origin") in (None, m.origin)
            )

        links, ancestors = _lineage_for(m.identifier, heads)
        m.links = [link for link in m.links if not own(link)] + links
        m.extra.pop("ancestors", None)
        m.extra.pop("body_checksum", None)
        if ancestors:
            m.extra["ancestors"] = ancestors

    def _slot(self, key):
        st = self.state
        m = self.load(key)
        served = m.to_dict() if m is not None else st["deleted"].get(key)
        return {
            "served": served,
            "branches": list(st["branches"].get(key, [])),
            "tomb": st["tombstones"].get(key),
            "dirty": False,
        }

    def _known(self, key):
        st = self.state
        if key in st["tombstones"] or key in st["deleted"] or key in st["branches"]:
            return True
        return self.load(key) is not None

    def _missing(self, identifier, key=None, verb="find"):
        """The MemoryNotFound for an identifier that names no current memory, saying why."""
        if isinstance(identifier, Memory):
            identifier = identifier.identifier
        why = None
        if key is not None and key in self.state["tombstones"]:
            why = f"memory {identifier!r} was forgotten, so there is nothing to {verb}"
        elif key is not None:
            why = f"memory {identifier!r} was deleted, so there is nothing to {verb}"
            if verb == "revise":
                why += "; remember() it again under a new identifier"
        return MemoryNotFound(identifier, why)

    def _key(self, identifier, missing_ok=False, verb="find"):
        if isinstance(identifier, Memory):
            if identifier.origin and self._known(identifier.key):
                return identifier.key
            identifier = identifier.identifier
        elif identifier is not None and not isinstance(identifier, (str, int)):
            raise TypeError(
                "an identifier must be a string (or the Memory itself), "
                f"not {type(identifier).__name__}"
            )
        own = make_key(self.origin, identifier)
        if self._known(own):
            return own
        st = self.state
        keys = set(st["log"]) | set(st["tombstones"]) | set(st["deleted"]) | set(st["branches"])
        keys |= {m.key for m in self.all()}
        for key in sorted(keys):
            if split_key(key)[1] == identifier and self._known(key):
                return key
        if missing_ok:
            return None
        raise self._missing(identifier, verb=verb)

    def _commit(self, slots, source=None):
        if not slots:
            return
        for key, new in slots.items():
            self._write_slot(key, self._slot(key), new)
        self._log(list(slots), source)

    def _write_slot(self, key, old, new):
        st = self.state
        old_live = old["served"] is not None and not _is_delete(old["served"])
        if new["tomb"] is not None:
            if old_live:
                self.remove(key)
            st["deleted"].pop(key, None)
            st["branches"].pop(key, None)
            st["tombstones"][key] = new["tomb"]
            return
        served = new["served"]
        if served is not None and _is_delete(served):
            if old_live:
                self.remove(key)
            st["deleted"][key] = served
        elif served is not None:
            if new.get("dirty") or not old_live:
                self.save(Memory.from_dict(served))
            st["deleted"].pop(key, None)
        if new["branches"]:
            st["branches"][key] = new["branches"]
        else:
            st["branches"].pop(key, None)

    def _log(self, keys, source):
        st = self.state
        st["seq"] += 1
        for key in keys:
            st["log"][key] = st["seq"]
            if source is None:
                st["sources"].pop(key, None)
            else:
                st["sources"][key] = source
        self.save_state()
        self._cond.notify_all()


class MemoryStore(Store):
    """A store that keeps everything in memory: `store = omp.MemoryStore()`.

    Nothing is written to disk; use `export_to()` to keep a copy, or `omp.open(path)`
    for a store that lives in a folder.
    """

    def __init__(self) -> None:
        self._memories = {}

    def __repr__(self) -> str:
        n = len(self.__dict__.get("_memories", ()))
        return f"{type(self).__name__}({n} {'memory' if n == 1 else 'memories'})"

    def save(self, memory):
        self._memories[memory.key] = memory.copy()

    def load(self, key):
        m = self._memories.get(key)
        return m.copy() if m is not None else None

    def remove(self, key):
        self._memories.pop(key, None)

    def all(self):
        return [m.copy() for m in self._memories.values()]
