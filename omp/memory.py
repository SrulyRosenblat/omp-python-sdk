"""One memory: the object of OMP working spec v0.6, its checksums and its renderings."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import frontmatter

# The standard fields, in the order of the spec's field table (1.3).
FIELDS = (
    "identifier",
    "path",
    "title",
    "protocol_version",
    "media_type",
    "stub",
    "tags",
    "scope",
    "created_at",
    "valid_from",
    "valid_until",
    "version",
    "updated_at",
    "checksum",
    "provenance",
    "evidence",
    "links",
    "weight",
    "body",
)
LIST_FIELDS = ("tags", "scope", "provenance", "evidence", "links")
TIMESTAMP_FIELDS = ("created_at", "valid_from", "valid_until", "updated_at")
RUNTIME_FIELDS = (
    "identifier",
    "path",
    "title",
    "media_type",
    "stub",
    "tags",
    "created_at",
)
RUNTIME_FIELDS += ("valid_until", "body")
_MIME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*(;.*)?$")


def now() -> str:
    """The current UTC time as `YYYY-MM-DDTHH:MM:SSZ`."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> datetime:
    """Parse an ISO 8601 timestamp into an aware datetime, or raise ValueError.

    A timestamp without an offset is read as UTC: `parse_time("2026-01-02T03:04:05Z")`.
    """
    if not isinstance(value, str):
        raise ValueError(f"a timestamp must be a string, not {type(value).__name__}")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def make_key(origin: str | None, identifier: str) -> str:
    """The global key of a memory: its origin plus its identifier, as one string."""
    return json.dumps([origin or "", identifier], ensure_ascii=False)


def split_key(key: str) -> tuple[str, str]:
    """The (origin, identifier) pair inside a key."""
    origin, identifier = json.loads(key)
    return origin, identifier


def body_bytes(record: Memory | dict) -> bytes:
    """The decoded body bytes of a memory or dict (base64 when `body_encoding` says so)."""
    record = _as_dict(record)
    body = record.get("body") or ""
    if not isinstance(body, str):
        raise TypeError(f"body must be a string, not {type(body).__name__}")
    if record.get("body_encoding") == "base64":
        return base64.b64decode(body)
    return body.encode("utf-8")


def body_checksum(record: Memory | dict) -> str:
    """`sha256:` plus the hex SHA-256 of the decoded body bytes (proposal U-1)."""
    return "sha256:" + hashlib.sha256(body_bytes(_as_dict(record))).hexdigest()


def checksum(record: Memory | dict) -> str:
    """The `checksum` of proposal U-1.

    SHA-256 over the UTF-8 bytes of `identifier`, `version` where present,
    `created_at`, `updated_at` where present and `media_type`, each followed by a
    newline, then the decoded body bytes.
    """
    d = _as_dict(record)
    h = hashlib.sha256()
    for name in ("identifier", "version", "created_at", "updated_at", "media_type"):
        value = d.get(name)
        if value is None and name in ("version", "updated_at"):
            continue
        h.update(str("" if value is None else value).encode("utf-8") + b"\n")
    h.update(body_bytes(d))
    return "sha256:" + h.hexdigest()


def _as_dict(record):
    if isinstance(record, Memory):
        d = {name: getattr(record, name) for name in FIELDS}
        d.update(record.extra)
        return d
    return record


def unwrap_version(value):
    """Accept the older `{value, comparator}` object and return the scalar inside."""
    if isinstance(value, dict):
        return value.get("value")
    return value


class Memory:
    """One memory: the standard fields as attributes, everything else in `extra`.

        m = omp.Memory("Status updates are due Fridays.", title="Status", tags=["preference"])

    `body` is the text of the memory. `identifier` (a fresh UUID), `created_at`
    (now) and `media_type` (`text/markdown`) are filled in when not given. Fields
    the spec does not name go in `extra={...}` and are written back by `to_dict()`.
    To read a memory that already exists use `Memory.from_dict()`, `omp.loads()`
    or `omp.load()`; `omp.check(m)` lists what is wrong with one.
    """

    def __init__(
        self,
        body="",
        *,
        identifier=None,
        path=None,
        title=None,
        protocol_version=None,
        media_type=None,
        stub=None,
        tags=None,
        scope=None,
        created_at=None,
        valid_from=None,
        valid_until=None,
        version=None,
        updated_at=None,
        checksum=None,
        provenance=None,
        evidence=None,
        links=None,
        weight=None,
        origin=None,
        extra=None,
    ) -> None:
        if body is not None and not isinstance(body, str):
            raise TypeError(
                f"body must be a string, not {type(body).__name__}; for binary content pass "
                "base64 text and extra={'body_encoding': 'base64'}"
            )
        given = {"tags": tags, "scope": scope, "provenance": provenance}
        given.update(evidence=evidence, links=links)
        for name, value in given.items():
            if isinstance(value, (str, bytes, dict)):
                raise TypeError(
                    f"{name} must be a list, not {type(value).__name__}; "
                    f"did you mean {name}=[{value!r}]?"
                )
        if extra is not None and not isinstance(extra, dict):
            raise TypeError(f"extra must be a dict, not {type(extra).__name__}")
        self.origin = origin
        self.identifier = identifier or str(uuid.uuid4())
        self.path = path
        self.title = title
        self.protocol_version = protocol_version
        self.media_type = media_type or "text/markdown"
        self.stub = stub
        self.tags = list(tags or [])
        self.scope = list(scope or [])
        self.created_at = created_at or now()
        self.valid_from = valid_from
        self.valid_until = valid_until
        self.version = unwrap_version(version)
        self.updated_at = updated_at
        self.checksum = checksum
        self.provenance = list(provenance or [])
        self.evidence = list(evidence or [])
        self.links = list(links or [])
        self.weight = weight
        self.body = body
        self.extra = dict(extra or {})

    # construction and renderings

    @classmethod
    def from_dict(cls, data: dict) -> Memory:
        """Read a memory in interchange or wire form. Nothing is filled in or reformatted.

        Missing fields stay None, so run `omp.check()` on anything you did not write:
        `Memory.from_dict({"identifier": "a", "body": "..."})`.
        """
        if not isinstance(data, dict):
            hint = (
                "; use omp.loads(text) for JSON or markdown text" if isinstance(data, str) else ""
            )
            raise TypeError(f"from_dict() needs a dict, not {type(data).__name__}{hint}")
        m = cls.__new__(cls)
        m.origin = data.get("origin")
        for name in FIELDS:
            value = data.get(name)
            if name in LIST_FIELDS:
                value = (
                    copy.deepcopy(value)
                    if isinstance(value, list)
                    else ([] if value is None else value)
                )
            elif name == "version":
                value = unwrap_version(value)
            m.__dict__[name] = value
        m.extra = {
            k: copy.deepcopy(v) for k, v in data.items() if k not in FIELDS and k != "origin"
        }
        return m

    def to_dict(self) -> dict:
        """Interchange form: every field, leaving out those that are None or an empty list."""
        out = {}
        if self.origin is not None:
            out["origin"] = self.origin
        for name in FIELDS:
            value = getattr(self, name)
            if value is None or (isinstance(value, list) and not value):
                continue
            out[name] = copy.deepcopy(value)
        for k, v in self.extra.items():
            out[k] = copy.deepcopy(v)
        return out

    def to_runtime(self) -> dict:
        """Runtime form (proposal U-12): what an agent sees."""
        out = {}
        for name in RUNTIME_FIELDS:
            value = getattr(self, name)
            if name == "stub":
                if value is True:
                    out["stub"] = True
                continue
            if name in ("identifier", "media_type", "body") or value not in (None, []):
                out[name] = copy.deepcopy(value)
        return out

    def to_markdown(self, full: bool = False) -> str:
        """The runtime form as front matter plus body; `full=True` renders every field."""
        data = self.to_dict() if full else self.to_runtime()
        body = data.pop("body", "") or ""
        return frontmatter.join(data, body)

    def to_wire(self) -> dict:
        """The sync binding's wire shape (sync spec 13)."""
        return wire_memory(self.to_dict())

    def copy(self) -> Memory:
        """An independent copy: changing it never changes this memory."""
        return Memory.from_dict(self.to_dict() | {"body": self.body})

    # identity and checksums

    @property
    def key(self) -> str:
        """The global key: origin plus identifier."""
        return make_key(self.origin, self.identifier)

    def compute_checksum(self) -> str:
        """The `checksum` this memory should carry (see `checksum()`); nothing is set."""
        return checksum(self)

    def compute_body_checksum(self) -> str:
        """`sha256:` plus the SHA-256 of the decoded body; nothing is set."""
        return body_checksum(self)

    def __eq__(self, other):
        return isinstance(other, Memory) and self.to_dict() == other.to_dict()

    def __repr__(self):
        label = self.title or (self.body or "")[:40]
        return f"Memory({self.identifier!r}, {label!r})"


def wire_memory(record: dict) -> dict:
    """Turn an interchange dict into the sync wire shape: `version` as {value, comparator}."""
    out = dict(record)
    if out.get("version") is not None:
        out["version"] = {"value": str(out["version"]), "comparator": "ancestry"}
    if "body_checksum" not in out and out.get("body") is not None:
        out["body_checksum"] = body_checksum(out)
    return out


def _from_json(text, where):
    """One memory from JSON text; `where` names the source in error messages."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ValueError(f"{where} is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(
            f"{where} holds a JSON {type(data).__name__}, not one memory object; "
            "to read many memories use store.import_from()"
        )
    if "memories" in data and "body" not in data and "identifier" not in data:
        raise ValueError(
            f"{where} is an export (it has 'memories'), not one memory; "
            "use store.import_from() to read it"
        )
    return Memory.from_dict(data)


def loads(text: str | bytes) -> Memory:
    """Read a memory from JSON or from front-matter markdown (sniffed).

        m = omp.loads('{"identifier": "a", "body": "hello"}')
        m = omp.loads("---\ntitle: Hello\n---\n\nhello")

    Raises ValueError when the text is neither. Nothing is filled in: run
    `omp.check(m)` to see what a memory lacks.
    """
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError as e:
            raise ValueError(f"the bytes are not UTF-8 text: {e}") from e
    if not isinstance(text, str):
        hint = "; use Memory.from_dict() for a dict" if isinstance(text, dict) else ""
        hint = "; use omp.load(path) for a file" if isinstance(text, os.PathLike) else hint
        raise TypeError(f"loads() needs a string, not {type(text).__name__}{hint}")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        return _from_json(text, "the text")
    meta, body = frontmatter.split(text)
    if meta is None:
        if not stripped:
            raise ValueError("the text is empty: no JSON object and no front matter")
        raise ValueError("no JSON object and no front matter; use omp.load(path) for a bare file")
    return Memory.from_dict({**meta, "body": body})


def load(path: str | os.PathLike) -> Memory:
    """Read a memory from a `.json` file, or a markdown file with front matter, a
    `.meta.yaml` sidecar or neither (proposal U-15).

        m = omp.load("memory.md")

    A file with no metadata at all still loads: its name becomes the identifier.
    Raises FileNotFoundError for a missing file and ValueError for one that cannot
    be read as a memory. For a whole folder use `omp.open(path)`.
    """
    if not isinstance(path, (str, os.PathLike)):
        hint = "; use omp.loads(text) for text" if isinstance(path, bytes) else ""
        raise TypeError(f"load() needs a file path, not {type(path).__name__}{hint}")
    path = Path(path)
    if path.is_dir():
        raise IsADirectoryError(
            f"{path} is a folder, not a memory file; use omp.open(path) for a folder of memories"
        )
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"{path} is not UTF-8 text, so it cannot be read as a memory") from e
    if path.suffix == ".json" or text.lstrip().startswith("{"):
        return _from_json(text, str(path))
    try:
        return from_file(path, path.name, text)
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e


def from_file(path: str | os.PathLike, rel: str, text: str) -> Memory:
    """Read a memory file whose place relative to its root is `rel` (proposal U-15)."""
    path = Path(path)
    meta, body = frontmatter.split(text)
    sidecar = path.with_name(path.name + ".meta.yaml")
    side = frontmatter.parse(sidecar.read_text(encoding="utf-8")) if sidecar.is_file() else None
    if meta is None and side is None:
        data = {"identifier": rel, "path": rel}
    else:
        data = {**(side or {}), **(meta or {})}
        data.setdefault("identifier", rel)
    data.setdefault("media_type", "text/markdown" if rel.endswith(".md") else "text/plain")
    if "created_at" not in data:
        st = os.stat(path)
        stamp = getattr(st, "st_birthtime", None) or st.st_mtime
        data["created_at"] = datetime.fromtimestamp(stamp, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    data["body"] = body
    return Memory.from_dict(data)


def check(memory: Memory | dict) -> list[str]:
    """Return a list of problems with a memory or dict; an empty list means it is fine.

    omp.check(omp.Memory("hello"))          # []
    omp.check({"body": "hello"})            # ["missing required field 'identifier'", ...]
    """
    d = memory.to_dict() if isinstance(memory, Memory) else memory
    if not isinstance(d, dict):
        return ["a memory must be an object"]
    problems = []
    for name in ("identifier", "media_type", "created_at", "body"):
        if d.get(name) is None:
            problems.append(f"missing required field {name!r}")
    if "body" in d and d["body"] is not None and not isinstance(d["body"], str):
        problems.append("'body' must be a string")
    if isinstance(d.get("identifier"), str) and not d["identifier"]:
        problems.append("'identifier' is empty")
    media_type = d.get("media_type")
    if media_type is not None and not (isinstance(media_type, str) and _MIME.match(media_type)):
        problems.append(f"'media_type' is not a MIME type: {media_type!r}")
    for name in TIMESTAMP_FIELDS + ("forgotten_at",):
        if d.get(name) is not None:
            try:
                parse_time(d[name])
            except ValueError:
                problems.append(f"{name!r} is not an ISO 8601 timestamp: {d[name]!r}")
    for name in LIST_FIELDS:
        if name in d and d[name] is not None and not isinstance(d[name], list):
            problems.append(f"{name!r} must be a list")
    entries = d.get("provenance") if isinstance(d.get("provenance"), list) else []
    for n, entry in enumerate(entries):
        if not isinstance(entry, dict) or not entry.get("id"):
            problems.append(f"provenance[{n}] needs an 'id'")
        elif entry.get("kind") not in ("human", "agent", "system"):
            problems.append(f"provenance[{n}] 'kind' must be human, agent or system")
    return problems
