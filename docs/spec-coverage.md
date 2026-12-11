# Spec coverage

What the SDK implements, what it leaves out, and where it follows a rule that is only
proposed.

Nothing here is an adopted OMP standard, and neither are the specs the SDK follows.

## What is implemented

The SDK targets the editors' working spec v0.6
([`SPEC.md`](https://github.com/The-AI-Disclosures-Project/Open-Memory-Protocol/blob/main/SPEC.md))
for the memory object and exchange, and the draft sync binding for the change feed and the
receiving rules.

- **The memory object.** Every field of the 1.3 table as an attribute, plus `origin`; any other
  field, including proposed and dot-prefixed extension fields, is kept in `memory.extra` in order
  and written back. Timestamps are never reformatted.
- **Front matter.** A YAML-subset reader and writer of its own (never PyYAML), which reads spec
  Appendices A and B verbatim, plus `<file>.meta.yaml` sidecars (front matter wins).
- **Stores.** `remember`, `recall`, `get`, `revise`, `delete`, `forget`, `branches`, every
  revision stamped with a fresh `version`, `supersedes` links, `ancestors`, `updated_at`,
  `checksum`, `body_checksum` and, when `by=` is given, a provenance entry. Without `by=` no entry
  is added (3.1.5: never guess).
- **Receiving.** `store.apply(delta)` is the one code path for imports and for sync. Outcomes:
  `accepted`, `unchanged`, `stale`, `branched`, `transformed`, `conflict`, `rejected` (reasons
  `forgotten`, `invalid`, `unsupported`). Concurrent revisions are all kept; `revise` supersedes
  every one of them and so resolves a branch. A delete against a concurrent edit is a branch.
- **Forget.** Erases the body of every revision held, including branches, keeps a tombstone
  forever, sends it in every export and feed, and rejects any later copy of the memory.
- **Export and import.** A JSON snapshot file with a manifest. Imports keep `origin` and
  `identifier`, never fail on a dangling link or evidence reference, and are idempotent.
- **The change feed.** `store.changes(since, limit, exclude_source)`, `store.head` and
  `store.wait(cursor, timeout)`, in the sync binding's wire shape. A cursor from another feed
  raises `omp.CursorExpired`.
- **Folder store.** `omp.open(path)`: one file per memory, state in `.omp/state.json`. Bare
  files are read as memories and never rewritten just because they were read. A hand edit to a
  versioned file becomes exactly one new revision.
- **Remote stores and sync.** Both ends of the sync binding's HTTP wire: `omp.serve()`,
  `omp.connect()` and `store.sync()`. See [Remote stores and sync](remote-and-sync.md).
- **MCP server.** The `remember` and `recall` tools over stdio and Streamable HTTP. See
  [MCP server](mcp.md).

## What is not implemented

- Profiles (minimal, audit, access-controlled, markdown loading): out of scope by decision. No
  profile checks, no profile names in manifests.
- Full-history exports (U-6), hash chains (`previous_checksum`, U-5) and undo windows.
- Merging by rule (sync spec 6.2): concurrent revisions always stay a branch, never `merged`.
- Re-graining, staging imported memories, and `pending` review of incoming revisions.
- `store.apply()` and file imports ignore acknowledgements and `withdrawn` entries and reject
  `body_omitted` as `unsupported`. `store.sync()` handles all three (see
  [Remote stores and sync](remote-and-sync.md#what-the-remote-side-leaves-out)).
- A file removed from a folder by hand simply disappears from the store; it is not turned into a
  delete revision.
- Recall is a plain keyword scan. Ranking is left to implementations.

The remote side and the MCP server have their own lists:
[what the remote side leaves out](remote-and-sync.md#what-the-remote-side-leaves-out) and
[what the MCP server leaves out](mcp.md#what-it-leaves-out).

## Where the SDK follows a proposed rule

Most of what the SDK does rests on v0.6 proposals that the group has not yet accepted:

| Rule | Where it shows |
|---|---|
| I-4 scalar `version` | `version` is a scalar on the object; the older `{value, comparator}` object is unwrapped on read |
| I-8 identifier kept on import | imports keep `origin` + `identifier`; a per-memory `origin` travels on export |
| I-17 string body, `body_encoding` | checksums hash base64-decoded bytes when `body_encoding: base64` |
| I-21 extension fields | unknown fields are preserved in `extra` |
| I-23b `use_constraints` | memories carrying `no_export` are left out of every export |
| U-1 `checksum`, `body_checksum` | both set on every revision the SDK writes |
| U-10 tombstone as a memory object | how forgets appear in export files |
| U-11 `scope` from a tool | a `scope` argument to `store.call()` is ignored |
| U-12 runtime projection | `to_runtime()` never carries `checksum`, `scope`, `origin`, `version` or lineage |
| U-14 retry identity, `conflict` | re-imports are `unchanged`; same version with a different body is `conflict` |
| U-15 bare files and sidecars | how the folder store and `omp.load` read files without front matter |

The versioning, lineage, branch, delete and feed rules come from the sync binding draft, whose
comparator is `ancestry`: a revision is later than another when the other's version is in its
`ancestors` or `supersedes` links. For records from other systems with integer versions and no
lineage, the larger integer is later.

Two deliberate departures:

- **No `imported` provenance entry.** Proposal I-22 asks a receiver to add one. The SDK follows
  sync spec 7.1 instead: an incoming record is never modified, and what the store learns about
  where it came from stays in its own state and in the receipt.
- **Received `checksum` values are kept, not verified.** U-1 is only proposed and other systems
  hash differently. A wrong `body_checksum` is rejected as `invalid`.
