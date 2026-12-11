"""The `omp` command line, also `python -m omp`. Run `omp --help` for the commands.

Every command is a thin call into the library: `omp recall ./memory status` is
`omp.open("./memory").recall("status")`.
"""

import argparse
import json
import os
import sys
import threading
from pathlib import Path

from . import __version__

TOKEN_ENV = "OMP_TOKEN"
ALL_SCOPES = ["omp:read", "omp:write", "omp:forget"]

EPILOG = """\
examples:
  omp remember ./memory "User prefers concise answers." --tag preference
  omp recall ./memory concise
  omp export ./memory backup.omp.json
  omp serve ./memory --port 8800
  omp mcp ./memory

Run `omp <command> --help` for the options of one command.
"""


class _Fail(Exception):
    """A problem to report as `omp: error: ...` with exit code 1."""


def _parser():
    parser = argparse.ArgumentParser(
        prog="omp",
        description="Work with Open Memory Protocol memories and memory folders. "
        "A memory folder is a directory with one markdown file per memory.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"omp {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    def add(name, help, description=None):
        return commands.add_parser(name, help=help, description=description or help.capitalize())

    def token(p, what):
        p.add_argument("--token", help=f"{what} (default: the {TOKEN_ENV} environment variable)")

    p = add(
        "check",
        "check memory files or export files for problems",
        "Read each file and report what is wrong with it. A file is a memory as JSON, a "
        "markdown file with or without front matter, or an export file. Exits 1 if any file "
        "has a problem.",
    )
    p.add_argument("files", nargs="+", metavar="file", help="a memory file or an export file")

    p = add("remember", "add a memory to a folder", "Add one memory to a memory folder.")
    p.add_argument("folder", help="the memory folder (created if missing)")
    p.add_argument("body", help="the text to remember, or - to read it from stdin")
    p.add_argument("--title", help="a short label")
    p.add_argument("--tag", action="append", default=[], help="a tag; repeat for more than one")
    p.add_argument("--by", help="who wrote it, e.g. user:jordan or agent:notes")

    p = add(
        "recall",
        "find memories in a folder",
        "Print the memories in a folder that match a query, best match first. The match is a "
        "plain keyword scan of title, body and tags.",
    )
    p.add_argument("folder", help="the memory folder")
    p.add_argument("query", nargs="*", help="words to look for (none: any memory)")
    p.add_argument("--limit", type=_positive, default=10, help="at most this many (default: 10)")
    p.add_argument("--json", action="store_true", help="print the memories as a JSON array")

    p = add("list", "list every memory in a folder")
    p.add_argument("folder", help="the memory folder")
    p.add_argument("--json", action="store_true", help="print the memories as a JSON array")

    p = add("export", "write a folder's memories to an export file")
    p.add_argument("folder", help="the memory folder")
    p.add_argument("file", help="the export file to write, e.g. backup.omp.json")

    p = add(
        "import",
        "read an export file into a folder",
        "Read an export file into a memory folder and print one outcome per memory. "
        "Importing the same file twice changes nothing.",
    )
    p.add_argument("folder", help="the memory folder (created if missing)")
    p.add_argument("file", help="the export file to read")
    p.add_argument("--dry-run", action="store_true", help="show the outcomes, store nothing")

    p = add(
        "serve",
        "serve a folder over HTTP for remote use and sync",
        "Serve a memory folder over the sync binding's HTTP wire until interrupted. Other "
        "machines reach it with `omp sync` or `omp.connect()`. The server speaks plain HTTP: "
        "anywhere other than localhost, set a token and put a TLS proxy in front of it.",
    )
    p.add_argument("folder", help="the memory folder (created if missing)")
    p.add_argument("--host", default="127.0.0.1", help="the address to bind (default: 127.0.0.1)")
    p.add_argument(
        "--port", type=_port, default=8800, help="the port; 0 picks a free one (default: 8800)"
    )
    token(p, "the bearer token clients must send; it grants read, write and forget")

    p = add(
        "sync",
        "sync a folder with a served store",
        "Pull the changes of the store at a URL into a memory folder, then push the folder's "
        "own changes to it. Prints one outcome per memory moved.",
    )
    p.add_argument("folder", help="the memory folder (created if missing)")
    p.add_argument("url", help="the served store, e.g. http://127.0.0.1:8800")
    token(p, "the bearer token to send")
    p.add_argument("--dry-run", action="store_true", help="show the outcomes, store nothing")

    p = add(
        "mcp",
        "serve a folder to MCP clients",
        "Serve a memory folder's remember and recall tools to Model Context Protocol clients, "
        "over stdio by default or over Streamable HTTP with --port.",
    )
    p.add_argument("folder", help="the memory folder (created if missing)")
    p.add_argument(
        "--port", type=_port, help="serve HTTP at http://127.0.0.1:PORT/mcp instead of stdio"
    )
    p.add_argument("--by", help="the contributor of every write, e.g. agent:claude-code")
    return parser


def _positive(text):
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected a whole number above 0, got {text!r}")
    return value


def _port(text):
    try:
        value = int(text)
    except ValueError:
        value = -1
    if not 0 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"expected a port from 0 to 65535, got {text!r}")
    return value


# helpers


def _open(folder, must_exist=False):
    from .folder import open as open_folder

    path = Path(folder)
    if path.exists() and not path.is_dir():
        raise _Fail(f"{folder} is a file, not a memory folder")
    if must_exist and not path.is_dir():
        raise _Fail(f"no such memory folder: {folder}")
    return open_folder(path)


def _token(args):
    return args.token or os.environ.get(TOKEN_ENV) or None


def _label(memory):
    text = memory.title or " ".join((memory.body or "").split())
    return text if len(text) <= 72 else text[:69] + "..."


def _print_memories(memories, as_json):
    if as_json:
        print(json.dumps([m.to_runtime() for m in memories], indent=2, ensure_ascii=False))
        return
    for m in memories:
        print(f"{m.identifier}  {_label(m)}")
    if not memories:
        print("no memories found", file=sys.stderr)


def _print_receipt(receipt, prefix=""):
    for line in receipt:
        reason = f" ({line.reason})" if line.reason else ""
        print(f"{prefix}{line.outcome}{reason}  {line.identifier}")


def _summary(receipt):
    outcomes = receipt.outcomes()
    counts = [f"{outcomes.count(o)} {o}" for o in dict.fromkeys(outcomes)]
    return ", ".join(counts) or "nothing"


# commands


def _check_file(name):
    """The problems with one file, as a list of strings."""
    from .memory import check, load

    path = Path(name)
    try:
        text = path.read_text(encoding="utf-8")
        if text.lstrip().startswith("{"):
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("memories"), list):  # an export file
                problems = []
                for n, record in enumerate(data["memories"]):
                    if isinstance(record, dict) and record.get("tombstone") is True:
                        continue  # a tombstone: it has no body by design
                    problems += [f"memories[{n}]: {p}" for p in check(record)]
                return problems
        return check(load(path))
    except OSError as e:
        return [e.strerror or str(e)]
    except UnicodeDecodeError:
        return ["not UTF-8 text"]
    except ValueError as e:  # bad JSON or bad front matter
        return [f"cannot be read: {e}"]


def _cmd_check(args):
    bad = 0
    for name in args.files:
        problems = _check_file(name)
        if problems:
            bad += 1
            for problem in problems:
                print(f"{name}: {problem}")
        else:
            print(f"{name}: ok")
    return 1 if bad else 0


def _cmd_remember(args):
    body = sys.stdin.read() if args.body == "-" else args.body
    if not body.strip():
        raise _Fail("nothing to remember: the body is empty")
    fields = {"tags": args.tag} if args.tag else {}
    if args.title:
        fields["title"] = args.title
    m = _open(args.folder).remember(body, by=args.by, **fields)
    print(m.identifier)
    return 0


def _cmd_recall(args):
    store = _open(args.folder, must_exist=True)
    _print_memories(store.recall(" ".join(args.query), args.limit), args.json)
    return 0


def _cmd_list(args):
    store = _open(args.folder, must_exist=True)
    _print_memories(list(store.all()), args.json)
    return 0


def _cmd_export(args):
    store = _open(args.folder, must_exist=True)
    data = store.export()
    Path(args.file).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", "utf-8")
    print(f"wrote {len(data['memories'])} memories to {args.file}", file=sys.stderr)
    return 0


def _cmd_import(args):
    if not Path(args.file).is_file():
        raise _Fail(f"no such export file: {args.file}")
    try:
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
    except ValueError as e:
        raise _Fail(f"{args.file} is not an export file: {e}") from None
    lists = [data.get(k) for k in ("memories", "tombstones")] if isinstance(data, dict) else []
    if not isinstance(data, list) and not any(isinstance(x, list) for x in lists):
        raise _Fail(f"{args.file} is not an export file: it has no list of memories")
    receipt = _open(args.folder).import_from(data, dry_run=args.dry_run)
    _print_receipt(receipt)
    note = " (dry run, nothing stored)" if args.dry_run else ""
    print(f"{_summary(receipt)}{note}", file=sys.stderr)
    return 0


def _cmd_serve(args):
    from .server import serve

    token = _token(args)
    auth = {token: ALL_SCOPES} if token else None
    if auth is None and args.host not in ("127.0.0.1", "localhost", "::1"):
        raise _Fail(
            f"serving on {args.host} needs a token: pass --token or set {TOKEN_ENV} "
            "(only 127.0.0.1, localhost and ::1 can be served without one)"
        )
    store = _open(args.folder)
    try:
        server = serve(store, host=args.host, port=args.port, auth=auth)
    except OSError as e:
        raise _Fail(f"cannot listen on {args.host}:{args.port}: {e.strerror or e}") from None
    how = "token required" if token else "no token, localhost only"
    print(
        f"serving {args.folder} at {server.url} ({how}); Ctrl-C stops it",
        file=sys.stderr,
        flush=True,
    )
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0


def _cmd_sync(args):
    from .remote import connect, sync

    remote = connect(args.url, token=_token(args))
    result = sync(_open(args.folder), remote, dry_run=args.dry_run)
    _print_receipt(result.pulled, "pulled  ")
    _print_receipt(result.pushed, "pushed  ")
    note = " (dry run, nothing stored)" if args.dry_run else ""
    print(
        f"pulled: {_summary(result.pulled)}; pushed: {_summary(result.pushed)}{note}",
        file=sys.stderr,
    )
    return 0


def _cmd_mcp(args):
    from . import mcp as omp_mcp

    store = _open(args.folder)
    if args.port is None:
        try:
            omp_mcp.serve_stdio(store, by=args.by)
        except KeyboardInterrupt:
            pass
        return 0
    try:
        server = omp_mcp.MCPServer(store, port=args.port, by=args.by)
    except OSError as e:
        raise _Fail(f"cannot listen on 127.0.0.1:{args.port}: {e.strerror or e}") from None
    print(f"serving {args.folder} at {server.url}", file=sys.stderr, flush=True)
    server.serve_forever()
    return 0


_COMMANDS = {
    "check": _cmd_check,
    "remember": _cmd_remember,
    "recall": _cmd_recall,
    "list": _cmd_list,
    "export": _cmd_export,
    "import": _cmd_import,
    "serve": _cmd_serve,
    "sync": _cmd_sync,
    "mcp": _cmd_mcp,
}


def main(argv=None):
    """Run the command line and return its exit code: 0 fine, 1 failed, 2 bad arguments."""
    from .remote import RemoteError

    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        return _COMMANDS[args.command](args)
    except _Fail as e:
        message = str(e)
    except RemoteError as e:
        message = str(e)
    except BrokenPipeError:  # the reader of our output went away, e.g. `omp list | head`
        return 1
    except OSError as e:
        message = f"{e.strerror}: {e.filename}" if e.strerror and e.filename else str(e)
    except ValueError as e:
        message = str(e)
    print(f"omp: error: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
