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

import copy
import json
import re
import secrets
import threading
import uuid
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


@dataclass
class ReceiptLine:
    """The outcome for one incoming revision or tombstone."""

    identifier: str | None
    origin: str | None
    version: object
    outcome: str
    reason: str | None = None
    current: list | None = None

    def to_dict(self):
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
    """What an import or a push did, one line per item."""

    def __init__(self, lines, dry_run=False):
        self.lines = list(lines)
        self.dry_run = dry_run

    def __iter__(self):
        return iter(self.lines)

    def __len__(self):
        return len(self.lines)

    def __getitem__(self, index):
        return self.lines[index]

    def outcomes(self):
        """The outcome of every line, in order."""
        return [line.outcome for line in self.lines]

    def to_dict(self):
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


def contributor(by, contribution):
    """A provenance entry for `by` (a string id or a dict). The kind comes from the prefix."""
    if isinstance(by, dict):
        entry = dict(by)
        entry.setdefault("kind", _kind(str(entry.get("id", ""))))
    else:
        entry = {"id": by, "kind": _kind(by)}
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


class Store:
    """A memory store. Subclasses implement storage; everything else lives here."""

    # storage: the part a subclass supplies

    def save(self, memory):
        """Store `memory` as the current revision under `memory.key`."""
        raise NotImplementedError

    def load(self, key):
        """Return the Memory stored under `key`, or None."""
        raise NotImplementedError

    def remove(self, key):
        """Drop whatever is stored under `key`."""
        raise NotImplementedError

    def all(self):
        """Every stored Memory."""
        raise NotImplementedError

    def search(self, query, limit):
        """Memories matching `query`, best first. The default is a keyword scan of `all()`."""
        words = re.findall(r"\w+", (query or "").lower())
        scored = []
        for m in self.all():
            text = " ".join([m.title or "", m.body or "", " ".join(map(str, m.tags))]).lower()
            score = sum(1 for w in words if w in text)
            if score or not words:
                scored.append((score, m))
        scored.sort(key=lambda pair: -pair[0])
        return [m for _, m in scored[:limit]]

    def load_state(self):
        """Return the saved state dict, or None. In memory by default."""
        return copy.deepcopy(self.__dict__.get("_saved_state"))

    def save_state(self, state=None):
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
    def state(self):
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
    def origin(self):
        """This store's origin, `store:<uuid4>`, generated once and kept."""
        return self.state["origin"]

    @property
    def head(self):
        """The cursor of the newest change."""
        with self.lock:
            return self._cursor(self.state["seq"])

    # local operations

    def remember(self, body, *, by=None, **fields):
        """Write a new memory and return it."""
        with self.lock:
            self._refresh()
            m = Memory(body, origin=self.origin, **fields)
            if self._known(m.key):
                raise ValueError(f"memory {m.identifier!r} already exists; use revise()")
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

    def get(self, identifier):
        """The served revision of a memory, or None. Prefers this store's own origin."""
        with self.lock:
            self._refresh()
            key = self._key(identifier, missing_ok=True)
            return None if key is None else self.load(key)

    def recall(self, query="", limit=10):
        """Current memories matching `query`, leaving out those past `valid_until`."""
        with self.lock:
            self._refresh()
            when = datetime.now(timezone.utc)
            return [m for m in self.search(query, limit) if not _expired(m, when)]

    def revise(self, identifier, body=None, *, by=None, **fields):
        """Write a revision that supersedes every current revision (so it also resolves a branch)."""
        with self.lock:
            self._refresh()
            key = self._key(identifier)
            slot = self._slot(key)
            heads = _heads(slot)
            live = [h for h in heads if not _is_delete(h)]
            if slot["tomb"] is not None or not live:
                raise KeyError(identifier)
            served = slot["served"]
            m = Memory.from_dict(served if served in live else live[0])
            if body is not None:
                m.body = body
            for name, value in fields.items():
                if name not in FIELDS or name in (
                    "identifier",
                    "version",
                    "checksum",
                    "body",
                ):
                    raise TypeError(f"revise() cannot set {name!r}")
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

    def delete(self, identifier, *, by=None, reason=None):
        """Write a delete revision. A later revision that supersedes it brings the memory back."""
        with self.lock:
            self._refresh()
            key = self._key(identifier)
            slot = self._slot(key)
            heads = _heads(slot)
            if slot["tomb"] is not None or not any(not _is_delete(h) for h in heads):
                raise KeyError(identifier)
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

    def forget(self, identifier, *, reason="user_request", by=None):
        """Erase a memory's content everywhere in this store and leave a tombstone."""
        if reason not in FORGET_REASONS:
            raise ValueError(f"reason must be one of {FORGET_REASONS}")
        with self.lock:
            self._refresh()
            key = self._key(identifier)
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

    def branches(self, identifier):
        """The other concurrent current revisions of a memory, as Memory objects."""
        with self.lock:
            self._refresh()
            key = self._key(identifier, missing_ok=True)
            if key is None:
                return []
            branches = self.state["branches"].get(key, [])
            return [Memory.from_dict(b) for b in branches if not _is_delete(b)]

    def withdraw(self, origin, identifier):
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

    def apply(self, delta, source=None, dry_run=False):
        """Apply an export file's content or a sync delta and return a Receipt."""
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
        manifest = delta.get("manifest") or {}
        fallback = manifest.get("origin") or self.origin
        for raw in delta.get("memories") or []:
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

    def changes(self, since=None, limit=100, exclude_source=None):
        """A delta in the sync wire shape: changes after `since`, or the current state."""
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

    def wait(self, cursor, timeout):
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
        if not isinstance(cursor, str):
            raise CursorExpired(cursor)
        feed_id, _, seq = cursor.rpartition("/")
        if feed_id != st["feed_id"] or not seq.isdigit() or int(seq) > st["seq"]:
            raise CursorExpired(cursor)
        return int(seq)

    # export and import

    def export(self):
        """A snapshot export as a dict: `{manifest, memories}`."""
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

    def export_to(self, path):
        """Write a snapshot export file and return its manifest."""
        data = self.export()
        Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")
        return data["manifest"]

    def import_from(self, source, dry_run=False):
        """Import an export file (a path), its parsed content, or another Store."""
        if isinstance(source, Store):
            data = source.export()
        elif isinstance(source, (dict, list)):
            data = source
        else:
            data = json.loads(Path(source).read_text(encoding="utf-8"))
        origin = data.get("manifest", {}).get("origin") if isinstance(data, dict) else None
        return self.apply(data, source=origin, dry_run=dry_run)

    # agent tools

    def tools(self, format="mcp"):
        """Tool definitions for `remember` and `recall`: MCP shape, or "openai" / "anthropic"."""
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
        raise ValueError("format must be 'mcp', 'openai' or 'anthropic'")

    def call(self, name, args, by="agent"):
        """Run one tool call and return JSON-ready runtime-form data. `scope` is ignored."""
        args = dict(args or {})
        if name == "remember":
            fields = {k: args[k] for k in ("title", "tags") if args.get(k) is not None}
            if args.get("identifier"):
                m = self.revise(args["identifier"], args["body"], by=by, **fields)
            else:
                m = self.remember(args["body"], by=by, **fields)
            return self._runtime(m)
        if name == "recall":
            found = self.recall(args.get("query", ""), int(args.get("limit") or 10))
            return [self._runtime(m) for m in found]
        raise ValueError(f"unknown tool {name!r}")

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

    def _key(self, identifier, missing_ok=False):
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
        raise KeyError(identifier)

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
    """A store that keeps everything in memory."""

    def __init__(self):
        self._memories = {}

    def save(self, memory):
        self._memories[memory.key] = memory.copy()

    def load(self, key):
        m = self._memories.get(key)
        return m.copy() if m is not None else None

    def remove(self, key):
        self._memories.pop(key, None)

    def all(self):
        return [m.copy() for m in self._memories.values()]
