"""A small YAML-subset reader and writer for front matter and `.meta.yaml` sidecars.

Standard library only, so behaviour never depends on whether PyYAML is installed.
The reader handles plain and quoted scalars, flow lists and maps, block lists and
maps, lists of maps and `|` / `>` block strings. Timestamps stay strings. The
writer puts one key per line and writes nested values as JSON flow syntax, which
is valid YAML.

    meta, body = frontmatter.split(text)      # (dict or None, str)
    text = frontmatter.join(meta, body)
    meta = frontmatter.parse("title: Hello\ntags: [a, b]\n")
    text = frontmatter.dump({"title": "Hello", "tags": ["a", "b"]})

Anything the reader cannot make sense of raises ValueError.
"""

from __future__ import annotations

import json
import re

_INT = re.compile(r"^[-+]?(0|[1-9][0-9]*)$")
_FLOAT = re.compile(r"^[-+]?([0-9]+\.[0-9]*|\.[0-9]+|[0-9]+)([eE][-+]?[0-9]+)?$")
_KEY = re.compile(
    r"""^("(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^\s#'"{\[\-?:,][^:#]*?|-[^\s:][^:#]*?)\s*:(?:\s+|$)"""
)
_PLAIN_SAFE = re.compile(r"^[A-Za-z0-9_/.][A-Za-z0-9_ ./:@+()=-]*$")
# words other YAML readers turn into booleans; quoted on write so they stay strings
_YAML11_WORDS = {"yes", "no", "on", "off", "y", "n"}


def _need_str(name, text):
    if not isinstance(text, str):
        hint = "; decode it first, e.g. data.decode('utf-8')" if isinstance(text, bytes) else ""
        raise TypeError(f"{name}() needs a string, not {type(text).__name__}{hint}")


def _need_map(name, meta):
    if not isinstance(meta, dict):
        raise TypeError(f"{name}() needs a dict of metadata, not {type(meta).__name__}")


def split(text: str) -> tuple[dict | None, str]:
    """Split a document into (metadata dict or None, body).

    Front matter is YAML between `---` lines at the very top. One blank line
    after the closing `---` is a separator and not part of the body. A document
    without front matter comes back as `(None, text)`; front matter that cannot
    be read raises ValueError.
    """
    _need_str("split", text)
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return None, text
    lines = text.splitlines(keepends=True)
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r\n") == "---":
            meta = parse("".join(lines[1:i]))
            body = "".join(lines[i + 1 :])
            if body.startswith("\r\n"):
                body = body[2:]
            elif body.startswith("\n"):
                body = body[1:]
            return meta, body
    return None, text


def join(meta: dict, body: str) -> str:
    """Render metadata and a body as a front-matter document: `join({"title": "Hi"}, "text")`."""
    _need_map("join", meta)
    _need_str("join", body)
    return "---\n" + dump(meta) + "---\n\n" + body


# reading


def parse(text: str) -> dict:
    """Parse a YAML-subset document whose top level is a map; ValueError if it cannot be read.

    An empty document is `{}`: `parse("title: Hello\ntags: [a, b]\n")`.
    """
    _need_str("parse", text)
    lines = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            lines.append((None, raw))
            continue
        lines.append((len(raw) - len(raw.lstrip(" ")), raw))
    value, _ = _block(lines, 0, 0)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("front matter must be a map")
    return value


def _next(lines, i):
    while i < len(lines) and lines[i][0] is None:
        i += 1
    return i


def _block(lines, i, indent):
    """Read the block (map or list) starting at line i with the given indent."""
    i = _next(lines, i)
    if i >= len(lines) or lines[i][0] < indent:
        return None, i
    ind, raw = lines[i]
    if raw.strip().startswith("- ") or raw.strip() == "-":
        return _list(lines, i, ind)
    return _map(lines, i, ind)


def _map(lines, i, indent, first=None):
    out = {}
    while True:
        if first is not None:
            text, first = first, None
        else:
            i = _next(lines, i)
            if i >= len(lines) or lines[i][0] != indent:
                return out, i
            text = lines[i][1].strip()
            if text.startswith("- ") or text == "-":
                return out, i
            i += 1
        m = _KEY.match(text)
        if not m:
            raise ValueError(f"cannot read line: {text!r}")
        key = _scalar(m.group(1).strip(), key=True)
        rest = _strip_comment(text[m.end() :]).strip()
        out[key], i = _value(lines, i, indent, rest)


def _list(lines, i, indent):
    out = []
    while True:
        i = _next(lines, i)
        if i >= len(lines) or lines[i][0] != indent:
            return out, i
        text = lines[i][1].strip()
        if not (text.startswith("- ") or text == "-"):
            return out, i
        i += 1
        rest = _strip_comment(text[1:]).strip()
        if rest and not rest.startswith(("[", "{", '"', "'")) and _KEY.match(rest):
            # a list of maps written in block form: "- key: value" then more keys
            inner = indent + 2 + (len(text[1:]) - len(text[1:].lstrip(" ")) - 1)
            item, i = _map(lines, i, inner, first=rest)
            out.append(item)
        else:
            item, i = _value(lines, i, indent, rest)
            out.append(item)


def _value(lines, i, indent, rest):
    if rest in ("|", "|-", "|+", ">", ">-", ">+"):
        return _block_string(lines, i, indent, rest)
    if rest:
        return _flow_or_scalar(rest), i
    j = _next(lines, i)
    if j < len(lines):
        ind, raw = lines[j]
        if ind > indent or (ind == indent and raw.strip().startswith("- ")):
            return _block(lines, j, ind)
    return None, i


def _block_string(lines, i, indent, style):
    parts = []
    block_indent = None
    while i < len(lines):
        ind, raw = lines[i]
        if ind is not None:
            if ind <= indent:
                break
            if block_indent is None:
                block_indent = ind
        parts.append(raw[block_indent:] if ind is not None else "")
        i += 1
    while parts and parts[-1] == "":
        parts.pop()
    if style.startswith(">"):
        text = " ".join(p for p in parts if p)
    else:
        text = "\n".join(parts)
    if not style.endswith("-"):
        text += "\n"
    return text, i


def _strip_comment(text):
    """Drop a trailing ` # comment` that is outside quotes."""
    quote = None
    for k, ch in enumerate(text):
        if quote:
            if ch == "\\" and quote == '"':
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (k == 0 or text[k - 1] in " \t"):
            return text[:k]
    return text


def _flow_or_scalar(text):
    if text[0] in "[{":
        try:
            value, pos = _flow(text, 0)
        except IndexError:
            closer = "]" if text[0] == "[" else "}"
            raise ValueError(
                f"flow value is not closed (missing {closer!r} or a closing quote): {text!r}"
            ) from None
        if text[pos:].strip():
            raise ValueError(f"unexpected text after flow value: {text!r}")
        return value
    return _scalar(text)


def _skip(text, pos):
    while pos < len(text) and text[pos] in " \t\r\n":
        pos += 1
    return pos


def _flow(text, pos):
    """Read one flow value starting at pos; return (value, next pos)."""
    pos = _skip(text, pos)
    ch = text[pos]
    if ch == "[":
        out = []
        pos = _skip(text, pos + 1)
        while text[pos] != "]":
            start = pos
            item, pos = _flow(text, pos)
            out.append(item)
            pos = _skip(text, pos)
            if text[pos] == ",":
                pos = _skip(text, pos + 1)
            elif pos == start or text[pos] != "]":
                # nothing was read, or a stray '}' / ':' stopped the item: never loop on it
                raise ValueError(f"expected ',' or ']' in flow list: {text!r}")
        return out, pos + 1
    if ch == "{":
        out = {}
        pos = _skip(text, pos + 1)
        while text[pos] != "}":
            key, pos = _flow_token(text, pos, key=True)
            pos = _skip(text, pos)
            if text[pos] != ":":
                raise ValueError(f"expected ':' in flow map: {text!r}")
            value, pos = _flow(text, pos + 1)
            out[key] = value
            pos = _skip(text, pos)
            if text[pos] == ",":
                pos = _skip(text, pos + 1)
        return out, pos + 1
    return _flow_token(text, pos)


def _flow_token(text, pos, key=False):
    pos = _skip(text, pos)
    if text[pos] in "[{":
        return _flow(text, pos)
    if text[pos] == '"':
        end = pos + 1
        while text[end] != '"':
            end += 2 if text[end] == "\\" else 1
        return _scalar(text[pos : end + 1], key=key), end + 1
    if text[pos] == "'":
        end = pos + 1
        while True:
            if text[end] == "'":
                if end + 1 < len(text) and text[end + 1] == "'":
                    end += 2
                    continue
                break
            end += 1
        return _scalar(text[pos : end + 1], key=key), end + 1
    end = pos
    while end < len(text):
        ch = text[end]
        if ch in ",]}":
            break
        if ch == ":" and (end + 1 == len(text) or text[end + 1] in " ,]}"):
            if key:
                break
        end += 1
    return _scalar(text[pos:end].strip(), key=key), end


def _scalar(token, key=False):
    if token.startswith('"') and token.endswith('"') and len(token) >= 2:
        return json.loads(token)
    if token.startswith("'") and token.endswith("'") and len(token) >= 2:
        return token[1:-1].replace("''", "'")
    if key:
        return token
    if token in ("", "~", "null", "Null", "NULL"):
        return None
    if token in ("true", "True", "TRUE"):
        return True
    if token in ("false", "False", "FALSE"):
        return False
    if _INT.match(token):
        return int(token)
    if _FLOAT.match(token):
        return float(token)
    return token


# writing


def dump(meta: dict) -> str:
    """Write a map as YAML, one key per line, nested values as JSON flow syntax.

    `dump({"title": "Hello", "tags": ["a"]})` is `'title: Hello\ntags: ["a"]\n'`.
    """
    _need_map("dump", meta)
    out = []
    for key, value in meta.items():
        out.append(f"{_plain_or_quoted(str(key), key=True)}: {_dump_value(value)}\n")
    return "".join(out)


def _dump_value(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    if isinstance(value, str):
        return _plain_or_quoted(value)
    try:
        return json.dumps(value, ensure_ascii=False)
    except TypeError as e:
        raise TypeError(
            f"cannot write a {type(value).__name__} as front matter; "
            "use strings, numbers, booleans, None, lists and dicts"
        ) from e


def _plain_or_quoted(text, key=False):
    if _PLAIN_SAFE.match(text) and text == text.strip() and ": " not in text:
        if key or (_scalar(text) == text and text.lower() not in _YAML11_WORDS):
            return text
    return json.dumps(text, ensure_ascii=False)
