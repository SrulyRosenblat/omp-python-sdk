# omp documentation

Guides for `omp`, the Python SDK for the Open Memory Protocol. Each page covers one job.

Experimental. Nothing here is an adopted OMP standard, and neither are the specs the SDK
follows.

| Page | What it covers |
|---|---|
| [Quickstart](quickstart.md) | Install the SDK and get a working store in a few minutes. |
| [Memories](memories.md) | The `Memory` object, its markdown and JSON forms, `load`, `loads` and `check`. |
| [Stores](stores.md) | Folder stores, the store methods, export and import, and writing your own store. |
| [Remote stores and sync](remote-and-sync.md) | Serving a store over HTTP, connecting to one, syncing, tokens and OAuth. |
| [MCP server](mcp.md) | Giving an agent the `remember` and `recall` tools over MCP or directly. |
| [Command line](cli.md) | Every `omp` subcommand with an example and its output. |
| [Errors](errors.md) | The exceptions you can hit, what each means and what to do. |
| [Spec coverage](spec-coverage.md) | What the SDK implements, what it leaves out, and which proposed rules it follows. |

The scripts in [`../examples`](../examples) each run on their own and print what they do.

## The code in these pages runs

`tests/test_docs.py` runs every Python block in these pages. The blocks of one page run in
order as one script, so a later block uses the names an earlier one defined. To try a page
yourself, paste its blocks into one file in an empty folder.

## Install this skill

[`../skills/omp-python-sdk`](../skills/omp-python-sdk/SKILL.md) is an agent skill: a short
cheat sheet that teaches an AI coding agent to use this library. Claude Code loads skills from
`~/.claude/skills/` (every project) and from a project's `.claude/skills/` folder. Copy or
symlink the skill folder into either one.

From a clone of this repository, for every project:

```bash
mkdir -p ~/.claude/skills
ln -s "$(pwd)/skills/omp-python-sdk" ~/.claude/skills/omp-python-sdk
```

For one project, copy it instead. Run this from the project's root:

```bash
mkdir -p .claude/skills
cp -R /path/to/omp-python-sdk/skills/omp-python-sdk .claude/skills/
```

The skill links to these pages with relative paths. A symlink keeps those links working. A
copy does not carry the docs with it, so the agent then has only the cheat sheet.
