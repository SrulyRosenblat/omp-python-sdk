# Command line

Installing the package installs an `omp` command. `python -m omp` is the same program. Every
command is a thin call into the library.

```text
omp check <file>...
omp remember <folder> <text>
omp recall <folder> [words]
omp list <folder>
omp export <folder> <file>
omp import <folder> <file>
omp serve <folder>
omp sync <folder> <url>
omp mcp <folder>
```

A memory folder is a directory with one markdown file per memory, the same thing
`omp.open(path)` opens. See [Stores](stores.md#folder-stores-on-disk).

`omp --help` lists the commands. `omp <command> --help` shows the options of one.
`omp --version` prints `omp 0.1.0`.

## Exit codes and output

| Code | Meaning |
|---|---|
| 0 | Success. |
| 1 | A failure. The reason is printed to stderr as `omp: error: ...`. |
| 2 | Bad arguments, or no command given. |

Results go to stdout. Summaries and notices go to stderr, so piping stdout gives clean data.
The identifiers in the examples below are random; yours will differ.

## omp remember

Adds one memory to a folder and prints its identifier. The folder is created if missing.

```console
$ omp remember ./memory "User prefers concise answers." --title "Answer style" --tag preference --by user:jordan
f80ad527-f84d-48da-9a8e-d3685f1e5054
```

| Option | Meaning |
|---|---|
| `--title TEXT` | A short label. The file is named after it: `memory/answer-style.md`. |
| `--tag TAG` | A tag. Repeat it for more than one. |
| `--by WHO` | Who wrote it, for example `user:jordan` or `agent:notes`. |

Pass `-` as the text to read it from stdin:

```console
$ echo "Status updates are due on Fridays." | omp remember ./memory - --tag decision
3dca59af-1bf7-4e27-925d-180cc0063de5
```

An empty text is an error.

## omp recall

Prints the memories that match the words, best match first. Each line is the identifier and
then the title, or the start of the body when there is no title.

```console
$ omp recall ./memory concise
f80ad527-f84d-48da-9a8e-d3685f1e5054  Answer style
```

With no words it prints any memory, up to the limit. When nothing matches it prints
`no memories found` to stderr and still exits 0.

| Option | Meaning |
|---|---|
| `--limit N` | At most this many. Default 10. |
| `--json` | Print the memories as a JSON array in the runtime form. |

```console
$ omp recall ./memory status --json
[
  {
    "identifier": "3dca59af-1bf7-4e27-925d-180cc0063de5",
    "media_type": "text/markdown",
    "tags": [
      "decision"
    ],
    "created_at": "2026-12-11T16:59:39Z",
    "body": "Status updates are due on Fridays.\n"
  }
]
```

The folder must exist:

```console
$ omp recall ./nope anything
omp: error: no such memory folder: ./nope
```

## omp list

Prints every memory in a folder. `--json` prints them as a JSON array.

```console
$ omp list ./memory
3dca59af-1bf7-4e27-925d-180cc0063de5  Status updates are due on Fridays.
f80ad527-f84d-48da-9a8e-d3685f1e5054  Answer style
```

## omp export

Writes every memory in a folder to one export file.

```console
$ omp export ./memory backup.omp.json
wrote 2 memories to backup.omp.json
```

## omp import

Reads an export file into a folder and prints one outcome per memory. The folder is created
if missing. The last line is a summary on stderr.

```console
$ omp import ./copy backup.omp.json
accepted  3dca59af-1bf7-4e27-925d-180cc0063de5
accepted  f80ad527-f84d-48da-9a8e-d3685f1e5054
2 accepted
```

Importing the same file twice changes nothing:

```console
$ omp import ./copy backup.omp.json
unchanged  3dca59af-1bf7-4e27-925d-180cc0063de5
unchanged  f80ad527-f84d-48da-9a8e-d3685f1e5054
2 unchanged
```

`--dry-run` shows the outcomes and stores nothing:

```console
$ omp import ./other backup.omp.json --dry-run
accepted  3dca59af-1bf7-4e27-925d-180cc0063de5
accepted  f80ad527-f84d-48da-9a8e-d3685f1e5054
2 accepted (dry run, nothing stored)
```

The outcomes are explained in [Stores](stores.md#the-receipt).

## omp check

Reads each file and reports what is wrong with it. A file can be a memory as JSON, a markdown
file with or without front matter, or an export file. It exits 1 if any file has a problem.

```console
$ omp check memory/answer-style.md backup.omp.json
memory/answer-style.md: ok
backup.omp.json: ok
```

```console
$ echo '{"body": "hello"}' > bad.json
$ omp check bad.json
bad.json: missing required field 'identifier'
bad.json: missing required field 'media_type'
bad.json: missing required field 'created_at'
```

## omp serve

Serves a folder over HTTP until interrupted with Ctrl-C. Other machines reach it with
`omp sync` or `omp.connect()`.

```console
$ omp serve ./memory --port 8801 --token s3cret
serving ./memory at http://127.0.0.1:8801 (token required); Ctrl-C stops it
```

| Option | Meaning |
|---|---|
| `--host HOST` | The address to bind. Default `127.0.0.1`. |
| `--port PORT` | The port. `0` picks a free one. Default 8800. |
| `--token TOKEN` | The bearer token clients must send. Default: the `OMP_TOKEN` environment variable. |

The token grants all three scopes: read, write and forget. Without a token only `127.0.0.1`,
`localhost` and `::1` can be served.

The server speaks plain HTTP. Anywhere other than localhost, set a token and put a TLS proxy in
front of it. See [Remote stores and sync](remote-and-sync.md#tls).

## omp sync

Pulls the changes of a served store into a folder, then pushes the folder's own changes to it.
Prints one line per memory moved and a summary on stderr. The folder is created if missing.

```console
$ omp sync ./laptop http://127.0.0.1:8801 --token s3cret
pulled  accepted  f80ad527-f84d-48da-9a8e-d3685f1e5054
pulled  accepted  3dca59af-1bf7-4e27-925d-180cc0063de5
pulled: 2 accepted; pushed: nothing
```

After adding a memory to `./laptop`, the next sync sends it:

```console
$ omp sync ./laptop http://127.0.0.1:8801 --token s3cret
pushed  accepted  be99a85d-d417-4292-89c0-667b7d6cae64
pulled: nothing; pushed: 1 accepted
```

| Option | Meaning |
|---|---|
| `--token TOKEN` | The bearer token to send. Default: the `OMP_TOKEN` environment variable. |
| `--dry-run` | Show the outcomes, store nothing on either side. |

When something goes wrong the message says what to check:

```console
$ omp sync ./laptop http://127.0.0.1:8801 --token wrong
omp: error: HTTP 401 unauthenticated: the token is not valid
$ omp sync ./laptop http://127.0.0.1:8809
omp: error: unreachable: GET http://127.0.0.1:8809/omp/changes?limit=100 failed: nothing is listening at 127.0.0.1:8809 (connection refused); check the host and port, and that the store is being served
```

## omp mcp

Serves a folder's `remember` and `recall` tools to MCP clients. Over stdio by default: it
prints nothing itself and runs until its stdin closes. An MCP client normally starts it.

```console
$ omp mcp ./memory
```

With `--port` it serves Streamable HTTP on `127.0.0.1` until interrupted:

```console
$ omp mcp ./memory --port 8802
serving ./memory at http://127.0.0.1:8802/mcp
```

| Option | Meaning |
|---|---|
| `--port PORT` | Serve HTTP at `http://127.0.0.1:PORT/mcp` instead of stdio. |
| `--by WHO` | The contributor of every write, for example `agent:claude-code`. |

See [MCP server](mcp.md) for client configuration and the tools.
