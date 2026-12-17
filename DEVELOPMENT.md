# Maintaining the knowledge-graph skill

This file is for whoever edits the skill (for example through skill-creator). It is deliberately **not linked from `SKILL.md`**: a model using the skill never needs it, and every line it would read costs context. Keep it that way. Runtime guidance belongs in `SKILL.md` and `references/`; how the code works and how to change it safely belongs here.

## Where the skill runs

The same skill runs in two hosts, with opposite constraints. Every change must work in both.

- **ChatGPT**: often has no internet access. Nothing may depend on the network at runtime. That is why `bootstrap.py` falls back to the wheel bundled in `vendor/wheels/` (checked against its SHA-256), and why nothing downloads at import or query time. Keep every new dependency installable offline, or do without it.
- **Claude**: has the network but is limited in compute and memory. **Peak memory must stay below 7 GB for every command, on the largest package the default limit allows (2 GiB), and less is better.** That is why import, export and inspect stream, and why batches are bounded in bytes as well as records. Measure before claiming a change is fine (see "Measuring"), and treat any new whole-package or whole-graph structure in memory as a regression unless it is proven to stay well under the budget.

Current watch items against the 7 GB budget: the RDF rebuild (`Store.bulk_extend`, about 1 GiB at 7.4 million quads, growing with the graph), and `diff`, which still holds both packages in memory.

## Decisions made by the user

Decisions the user took explicitly while this version was built (2026-10-17 and 2026-10-18). Do not reverse them silently; ask the user first.

| Decision | Where it lives |
|---|---|
| Default uncompressed package limit is **2 GiB** (2 × 1024³ bytes, not 2 GB), shared by import, inspect and export (previously 512 MiB). | `MAX_PACKAGE_BYTES` |
| Over the limit, **the user is asked** before every retry, and each approval **doubles the current limit** (2 → 4 → 8 GiB); never skip a step, pick a bigger value, or raise it unasked. The model asks; `kg.py` does not prompt on a terminal (it is normally run non-interactively). | `PackageTooLargeError.next_limit`, the bold rule in `SKILL.md` |
| Import streams large packages: validation and loading in **bounded batches (50,000 records)**, never materializing the package, with an **all-or-nothing guarantee by staging into a temporary graph and swapping it in**. | `_import_streamed`, `_stage_copy`, `_swap_in` |
| **Only large packages are staged**; packages within the batch limit keep the in-memory, single-transaction import, so small session-memory imports do not copy the graph. | `_PackageStream.large`, `import_package` |
| Bugs found while testing the real `woodpecker-history` package are fixed, with the code kept **simple and not bloated**; refactoring is allowed as long as no existing functionality is lost. | the probe, byte-bounded batches, streaming export and inspect, `quick_check` |
| All code may be **formatted**, and maintainer documentation lives here, **reachable by skill-creator but not by the skill at runtime**. | `ruff.toml`, this file |
| Peak memory **below 7 GB** in Claude; **offline fallbacks** for ChatGPT. | "Where the skill runs" above |
| (2026-12-17) Streamed imports **survive host execution timeouts**: a `--time-budget` stops cleanly at a step boundary (exit 3), and a kill mid-step resumes from the last committed step. | `_Clock`, `_resume_job`, `_run_job` |
| (2026-12-17) Resume is **automatic on a rerun** with the same package (size, mtime, manifest digest) and options while the graph is unchanged; anything else discards the job and starts over. No `--resume` flag. | `_resume_job` |
| (2026-12-17) Progress is reported as **JSON lines on stderr**, one per phase start/end and at most every 2 s; stdout keeps the one JSON result. No status file or status command. | `_Clock._emit`, `kg.progress_line` |
| (2026-12-17) All Python is **strictly typed** and checked by mypy (`--strict` for the scripts, test bodies type-checked too), next to ruff; code stays **KISS**, with **strict error handling** and maintainable structure. See "Coding rules". | `mypy.ini`, `ruff.toml`, "Coding rules" |
| (2026-12-17) `brief` keeps useful old notes: **pinned notes** (`pin`/`unpin`, `note --pin`) are always listed, and **older notes ranked by usage** (`used`) are listed beside the newest. | `KG.brief`, `KG.pin`, `_merge_pin` |

Choices made while implementing those decisions, open to revision with good reason: the 64 MiB byte cap per batch (`IMPORT_BATCH_BYTES`), the rolled-back probe that answers dry runs and skips no-op imports, keeping failed stages as `.failed-` for diagnosis, and merging usage counters after the swap. From 2026-12-17: step sizes `FTS_CHUNK_ROWS` (20,000) and `RDF_CHUNK_RECORDS` (50,000); the throughput constants that estimate single steps; dry runs ignoring the budget; `brief` no longer counting its own listing as use (it ranks by use); `pinned` merging true-wins under the default conflict policy; exit status 3 for an incomplete import.

## Layout

| Path | Role |
|---|---|
| `SKILL.md` | Runtime instructions. Keep under about 320 lines; push detail to `references/`. |
| `references/operations.md` | Scale limits, package contract, streamed import, refresh, compaction, recovery. |
| `references/modeling.md` | Identities, relations, memory labels. |
| `references/verification.md` | How answers must be checked against sources. |
| `scripts/store.py` | Everything that touches data: the `KG` class, package reading and writing, validation. |
| `scripts/kg.py` | Thin CLI over `store.py`; argument parsing and output shaping only. |
| `scripts/ingest.py` | Turns local files into neutral records (Source, Document, Chunk, Artifact, mentions). |
| `scripts/bench.py` | Retrieval and structural probes against a question file. |
| `scripts/bootstrap.py` | Standard-library-only setup of the venv and pyoxigraph; must run on any Python 3. |
| `scripts/tests/` | pytest suite; `conftest.py` puts `scripts/` on the path. |
| `vendor/wheels/` | Offline pyoxigraph wheel, pinned by SHA-256 in `vendor/wheels.json`. |
| `ruff.toml` | Formatter and linter settings (not used at runtime). |
| `mypy.ini` | Type checker settings (not used at runtime): strict for the scripts, test bodies checked. |
| `DEVELOPMENT.md` | This file. |

`store.py` is ordered top-down: constants, JSON helpers, errors, blob handling, package reading (`_package_header`, `_PackageStream`, `_PackageIndex`, `_validate_stream`, `_scanned`), staging helpers, record validation, text helpers, then `KG`. Inside `KG`, comment banners mark the sections: usage, refresh, compaction, consistency, storage, write, transfer, streamed import, read, search, remove, stats.

## Setup and checks

```bash
python3 scripts/bootstrap.py --venv .venv-kg
.venv-kg/bin/pip install pytest ruff mypy
.venv-kg/bin/ruff format .            # format everything
.venv-kg/bin/ruff check .             # must print "All checks passed!"
.venv-kg/bin/mypy                     # must print "Success: no issues found"
.venv-kg/bin/python -m pytest -q scripts/tests
```

Run all four before handing an edit back. The baseline is clean: no lint or type findings, everything formatted, every test passing. mypy, ruff and pytest are maintainer tools only; nothing at runtime imports them. `ruff.toml` pins the settings, so results do not depend on the editor's global ruff config (one machine had a much broader global rule set; that is why it is pinned). Recent ruff versions enable more rules by default than the classic `E`/`F`; the pinned file accepts that default and adds import sorting.

`bootstrap.py` keeps its `sys.version_info < (3, 10)` check with `# noqa: UP036` on purpose: on an old Python it must print a clear message instead of failing on syntax.

### Forcing the streamed import path

Most existing tests use small packages and therefore the in-memory import path. Rerun the whole suite through the streamed path after any change to import or package code:

```bash
cp -r . /tmp/kg-forced && cd /tmp/kg-forced
printf '\nimport store\nstore.IMPORT_BATCH_RECORDS = 1\n' >> scripts/tests/conftest.py
.venv-kg/bin/python -m pytest -q scripts/tests      # adjust the venv path
# then the same with: store.IMPORT_BATCH_BYTES = 200
```

Expected failures under forcing are only the tests that assert the in-memory path or exact batch sizes: `test_streamed_import_matches_the_in_memory_import`, `test_small_packages_keep_the_in_memory_path`, `test_in_memory_import_keeps_records_with_unicode_line_separators`, `test_small_packages_ignore_the_budget`, and with the byte cap also `test_streamed_import_never_materializes_the_package`. Anything else failing is a real regression.

## Coding rules

These hold for every change, new code and touched code alike.

- **Strict typing.** Every function in `scripts/*.py` is fully annotated and `mypy` passes in strict mode (`mypy.ini` lists the scripts; add a new script there). Types are documentation that a tool checks, and they catch real bugs: the first strict pass found an IRI cache shared by two key types and `int(None)` paths behind missing metadata. Test bodies are type-checked too; tests and fixtures need no annotations. JSON-shaped data is `Json`/`Record`/`Props` (`Any` inside, validated at runtime by `_validate_node`, `_validate_edge`, `_check_props`); everything around it is typed precisely. No `# type: ignore` and no `cast` in the scripts: restructure until the types are honest. `typing_extensions` is imported only under `TYPE_CHECKING`, so it is never a runtime dependency.
- **Linters are the gate.** `ruff format`, `ruff check` and `mypy` must be clean before a patch is done; do not loosen `ruff.toml` or `mypy.ini` to get there.
- **KISS.** The simplest code that keeps every invariant. Prefer one helper over repeated expressions (`_ends`, `_mention_orphans`, `_meta_int`), one loop over two near-identical ones, a function that returns its result over one that prints it (`execute` returns, `run` prints). No speculative options or layers. Delete dead code; if something looks dead, check the history first: it may be a call that a refactor lost.
- **Strict error handling.** Fail loudly and early with a specific error: `GraphValidationError` for bad input, `GraphStateError` for an inconsistent or closed graph. Never let `None` or a missing key surface later as a `TypeError` or `AttributeError` (`content`/`store` raise on a closed graph; `_meta_int` raises on missing metadata unless a default is given). Catch only the exceptions you can handle, and never swallow one silently; the one deliberate exception is usage counters in `close`, which warn on stderr.
- **Maintainable code.** Small functions with one job and a docstring that says why; names that say what a value is; module order and section banners kept (see "Layout"). A fix brings its regression test (see "Testing conventions"), and docs change in the same patch as behaviour.

## Architecture

### Two stores, one authority

- **SQLite** (`KG_HOME/content/NAME.sqlite3`) is authoritative: `records` (canonical JSON per node and edge, `WITHOUT ROWID`), `chunks` (chunk text, stored once), FTS5 indexes (`chunks_fts`, `locations_fts`, `node_fts`), `node_index`, `usage`, `metadata`. Rollback journal (`journal_mode=DELETE`), `synchronous=FULL`, 16 KiB pages. WAL was removed after a lost `-wal` file reopened a graph empty.
- **Oxigraph** (`KG_HOME/rdf/NAME.oxi`, a RocksDB directory) is a derived, rebuildable index for SPARQL, traversal and counts. Chunk text never becomes a quad.
- `metadata.revision` counts committed SQLite writes; `metadata.rdf_revision` says which revision the RDF index reflects. The RDF store also carries a stamp of that revision in the named graph `urn:graph-skill-db:state`. **SQLite always commits first.** A stamp ahead of SQLite means SQLite lost writes, and `_check_state` refuses to open the graph (`GraphStateError`) rather than show a partial graph.
- After a write, `_apply_rdf_delta` updates quads record by record while the change is small (`RDF_DELTA_RATIO`), otherwise `_ensure_rdf` rebuilds the index from SQLite.
- The ox.Store holds an exclusive lock: one process per graph. Several later invariants rely on it.

### Writes

`load` validates, normalizes, then `_load_transaction` runs one SQLite transaction; the per-record merge lives in `_merge_records` and is shared with the streamed import. A batch of at least `BULK_INDEX_MIN` nodes that is large next to the graph drops the FTS triggers inside the transaction and rebuilds the indexes once (`_bulk_index_begin` / `_bulk_index_end`); a rollback brings the triggers back.

### Packages

`.graph-skill-db` is a ZIP of `manifest.json`, `nodes.jsonl`, `edges.jsonl`, optional `usage.jsonl`, optional `blobs/<sha256>`. The full contract is in `references/operations.md`; the reader is the reference implementation.

- **Reading.** `_PackageStream` opens the zip, runs `_package_header` (members, sizes, manifest, blob set, the `--max-bytes` limit), and then reads members line by line, re-checking byte count and SHA-256 at the end of every full pass. `_scanned` verifies checksums, then runs `_validate_stream` against a scratch SQLite key index (`_PackageIndex`), so duplicate and endpoint checks never need every key in memory. `read_package` is that same scan with `collect=True`; `check_package` (CLI `inspect`) holds no records.
- **Export.** `export_package` streams `_record_lines` straight into zip members via `_write_member` (hashing and counting) and writes the manifest last. The size limit is checked once the records are written; the temporary file is deleted on any failure.
- **Limit.** `MAX_PACKAGE_BYTES` (2 GiB uncompressed, blobs included). Over it, `PackageTooLargeError` carries `next_limit = limit * 2`. `SKILL.md` makes the model ask the user before each doubling; keep the error text and that rule in sync.

### Import paths

`import_package` picks a path with `_PackageStream.large(batch)`:

1. **In memory** (at most `IMPORT_BATCH_RECORDS` records and at most `IMPORT_BATCH_BYTES` of `nodes.jsonl` plus `edges.jsonl`): `read_package`, then `load` in one transaction, then usage. Unchanged behaviour from before streaming existed.
2. **Streamed** (`_import_streamed`). A dry run takes `_dry_run_streamed` (temporary scan, full rolled-back probe, no job, no budget). A real import runs as a resumable job (`_resume_job`, `_run_job`, see "Resumable import" below):
   1. `_scan_resumable`: checksums, then record validation (`_Validator`) against the durable key index `KG_HOME/.NAME.scan-<token>/keys.sqlite3`, committing the validator state every batch.
   2. Probe (`_probe_job`): `_merge_package(probe=True)` merges into the live graph inside one transaction that is always rolled back. It stops at the first batch that would change something, unless it found conflicts, which it then collects completely and rejects. No change at all ends the import here, without a copy. `--replace` skips the probe, because a replacement always changes the graph and the probe's `DELETE` would journal the whole database.
   3. Stage: `_stage_open` copies SQLite with the backup API and checkpoints RDF (`Store.backup`, hard links) to `NAME.import-<token>`, or reopens it on a resumed run. `_merge_package` merges batches (records or bytes, whichever ends first) committing each batch with `import_cursor`; `_stage_finish` raises on conflicts, rebuilds FTS in steps (`_rebuild_fts`), bumps the revision, stamps or rebuilds RDF in steps (`_ensure_rdf`).
   4. Check: `PRAGMA quick_check` on the stage. A stage that fails it, or on which any step (merge, index, `_compact_after`'s VACUUM) raises a corruption error (`_is_corruption`: `SQLITE_CORRUPT`/`SQLITE_NOTADB`), is renamed with its journal to `NAME.failed-<hex>.*` and reported; never swapped in. Other errors (disk full, conflicts) still remove the stage. Cleanup never touches `.failed-` names, because a store that broke (for example during VACUUM in a synchronized folder) is evidence.
   5. Swap (`_swap_in`): stage marked `rdf_revision = SWAP_PENDING`; SQLite file replaced first; RDF directory swapped with two renames (`_swap_rdf`, which restores the old directory if the second rename fails); marker cleared only if the staged index was current; the `KG` object reopens itself.
   6. Usage counters merge into the live graph afterwards, in batches (`_import_usage`), as in the in-memory path.
3. `_clear_stale_staging` deletes leftovers of abandoned imports of the same graph when a job starts or resumes, except the pending job's own scan and stage. Safe only because the graph's RDF lock is held.

### Resumable import

The job state lives in three places, each committed atomically with the work it describes:

- `.NAME.resume.json` (`_write_job`: temp file, fsync, rename): token, package fingerprint, options, base revision, scan result, probe cursor, `changes` (probe found a change), `staged`, blob report, and the merge report written just before the swap.
- The scan index (`_PackageIndex(durable=True)`: rollback journal, `state` table) holds the `_Validator` counters and position.
- The stage's metadata: `import_job` (token), `import_cursor` (merge position, counters, conflicts, `finished`), `fts_cursor`, `rdf_cursor` (also used by every `_ensure_rdf`, not only imports), `import_phase` (`indexed`, `compacted`).

`_Clock.unit()` wraps every step. With a budget it raises `_OutOfTime` (a `BaseException`, like a kill) before a step that would not fit; the first step of a run always runs. `_import_streamed` turns `_OutOfTime` into the incomplete report; an `Exception` drops the job; any other `BaseException` keeps it. The rule that keeps runs from livelocking: **every step's outcome must be persisted before the next step can be refused**. The probe's "would change" verdict (`job["changes"]`) and the quick_check (one step with the swap) exist because of it.

A resumed job is valid only while the live graph's revision equals the job's base (no write in between) or the live graph carries the job's `import_job` mark (the swap happened, so only usage and cleanup remain). Usage counted between runs does not bump the revision; `_swap_in` merges the live usage table into the stage by maximum before moving files.

`_package_batches` and `_PackageStream.batches(skip=)` skip already-merged records by count: skipped lines are still hashed, so the member checksum is still verified at the end of every completed pass. The fingerprint includes mtime so a rewritten file cannot mix two versions across runs.

## Invariants that must survive any edit

- SQLite commits before RDF is stamped; RDF can always be rebuilt from SQLite, never the reverse.
- An import is all or nothing for records: no partial batch ever becomes visible in the live graph, however many runs it takes.
- Every resumable step commits its progress together with its work, and its outcome is persisted before the next step can be refused by the budget.
- A crash at any point of the swap leaves either the old graph or the new records with an RDF index that is current or marked for rebuild. Never new records with a stale index trusted as current.
- Streamed import, export and inspect hold at most one batch of records (plus the RDF rebuild), not the package.
- Package members are split on `\n` only, never `str.splitlines()`: canonical JSON leaves U+2028, U+2029 and U+0085 unescaped.
- Validation is identical on both import paths: every error the in-memory reader raises, the streamed reader raises too (possibly in a different order).
- Conflicts are listed completely in one error, never one per attempt.
- The byte limit is raised only with the user's consent, one doubling at a time.
- `_merge_usage` merges by maximum, so re-importing never double counts.
- Export of an imported package reproduces `nodes.jsonl`, `edges.jsonl` and `usage.jsonl` byte for byte.

## Pitfalls already hit

- **`str.splitlines`** broke packages containing U+2028 in any property; fixed in the reader, covered by tests on both paths.
- **Materializing export/inspect** used 5.5 GiB and 4.5 GiB for a 952 MB package; a package at the 2 GiB limit would not fit an 8 GiB machine. Keep both streaming.
- **Record-count-only batches**: 50k records of a few KB each already took about 900 MiB; a few huge chunks could take gigabytes. Batches end at records or bytes.
- **No-op re-import copied the whole graph** (1.8 GB, 130 s). The probe avoids it.
- **No integrity check before swap**: a stage corrupted by VACUUM would have replaced a healthy graph.
- **Corruption raised, not reported**: `VACUUM` in `_compact_after` raised `database disk image is malformed` before `quick_check` ran; the stage was deleted and the raw `sqlite3` error escaped. Corruption errors from any stage step now count as a failed check.
- **Stage metadata survived the swap**: the live graph kept the stage's finished `import_cursor` and `import_phase`, so the next streamed import's stage skipped the merge and indexing and reported the previous package's counts with exit 0. `_stage_open` now drops both keys from a fresh copy (`import_job` stays: resume detection needs it). Covered by a second streamed import into a graph built by one, with and without a budget.
- `with self.content:` commits on exit. In probe mode `_merge_package` uses `contextlib.nullcontext()` instead and rolls back in `finally`; do not add a `with self.content:` inside the probe.
- `sqlite3` opens transactions implicitly before DML; `_bulk_index_begin` issues `BEGIN` only when none is open.
- A RocksDB directory cannot replace a non-empty directory in one rename; see `_swap_rdf`.
- `Store.backup` needs a target directory that does not exist yet.
- Graph names may be 128 characters; staging names hash long names (`_staging_prefix`) to stay under the limit, and the cleanup patterns depend on that prefix.
- Python's `tracemalloc` does not see SQLite's or RocksDB's memory. The streaming tests use it to prove that no Python-side copy of the package exists; they say nothing about native memory.
- Avoid nested-loop `break` gymnastics: `_package_batches` flattens (kind, records) so `_merge_package` has one loop.

## Testing conventions

- Write the failing test first, see it fail for the expected reason, then fix. Mutation-check new tests where cheap (break the fix, confirm the test fails).
- Isolate every graph: `monkeypatch.setenv("KG_HOME", tmp_path / "home")` and `KG_USAGE=0` unless usage is under test.
- Force the streamed path in a test with `batch_records=` on `import_package`, or by monkeypatching `store.IMPORT_BATCH_RECORDS` / `store.IMPORT_BATCH_BYTES` (both read at call time).
- Prove "never materializes" by monkeypatching `KG.read_package` to raise, and by spying on `KG._merge_records` batch sizes.
- Simulate crashes by monkeypatching `store._swap_rdf` (or another step) to raise `KeyboardInterrupt`, then reopen the graph and compare a snapshot.
- Test resumption with `time_budget=0` (exactly one step per run) and by raising a `BaseException` subclass from a step (`test_resume_import.py`: `_PackageIndex.add`, `_merge_records`, `_fts_chunk`, `_rdf_chunk`, `_compact_after`, `_quick_check`, `_import_usage`); the final snapshot must equal a plain import. Patch `FTS_CHUNK_ROWS`, `RDF_CHUNK_RECORDS` and `BULK_INDEX_MIN` down so a tiny corpus has several steps per phase.
- Simulate a corrupt stage by monkeypatching `KG._quick_check`, or for real with `corrupt_sqlite` in `test_stream_import.py` (needs at least 1,000 changed records so `_compact_after` runs VACUUM).
- Compare paths by snapshot (records, triple count, SPARQL count, search and find results), not by internal tables.
- Test behaviour, contracts, regressions and edge cases; do not test declarations or third-party behaviour.

`scripts/tests/test_resume_import.py` covers the budget, kills at every kind of step, job invalidation, progress lines and the CLI exit status. `scripts/tests/test_stream_import.py` covers the byte limit, both import paths, the probe, staging, swap safety, stale and failed stages, streaming export and inspect, and the U+2028 regression.

## Measuring

Run the CLI as a child process and read its peak memory afterwards; `/usr/bin/time` is often missing in sandboxes:

```python
import resource, subprocess, sys, time

start = time.time()
# argv: .venv-kg/bin/python scripts/kg.py import g --file p.graph-skill-db
code = subprocess.call(sys.argv[1:])
peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024
print(
    f"exit={code} wall={time.time() - start:.1f}s maxrss={peak:.0f}MiB", file=sys.stderr
)
```

Reference numbers, `woodpecker-history.graph-skill-db` (314,794 nodes, 656,457 edges, 952 MB uncompressed), 2 CPUs, 8 GiB RAM, 2026-10-18:

| Command | Wall | Peak RSS |
|---|---|---|
| `import` into an empty graph (28 batches) | 240 s | 1245 MiB |
| Unchanged re-import (probe only) | 114 s | 520 MiB |
| `import --dry-run` | 124 s | 521 MiB |
| `inspect` | 62 s | 37 MiB |
| `export` | 44 s | 148 MiB |

Synthetic package, 2026-12-17 (202,001 nodes, 351,997 edges, 237 MB uncompressed; `scripts/tests` does not build it: 4,000 generated markdown files through `ingest.py` plus 150,000 `Entity` nodes and 300,000 random edges), 2 CPUs, 8 GiB RAM, same machine and session:

| Command | Before | After |
|---|---|---|
| `import` into an empty graph | 72 s, 1,493 MiB | 77 s, 811 MiB |
| Unchanged re-import | 32 s, 316 MiB | 31 s, 316 MiB |
| `import --time-budget 20`, rerun until exit 0 | n/a | 7 runs, 111 s, each at most 20.3 s |

Phase times after the change (one run, empty graph): scan 15 s, probe 2 s, merge 16 s, full-text rebuild 13 s, RDF rebuild 26 s, VACUUM 4 s, quick_check 2 s. Wall times vary by about 10% between identical runs on this machine.

The import peak is mostly the RDF rebuild (`Store.bulk_extend` over 7.4 million quads), not the package. A result far above these numbers on similar data is a regression.

## Known limitations and backlog

- `diff` holds both packages in memory (`read_package` plus `diff_records`).
- The RDF rebuild now runs in steps of `RDF_CHUNK_RECORDS`: on the synthetic package below it peaked at 701 MiB instead of 1,403 MiB, but took about 25% longer (several `bulk_extend` calls ingest overlapping SST files). One step at 200,000 records was 1,242 MiB and barely faster.
- A resumed run re-reads the package from the start to reach its position (hashing, not parsing); about 10% of a full pass per run.
- `--time-budget` budgets steps only; the usage merge and re-reading up to the resume point are not budgeted.
- `inspect` is about twice as slow as the old in-memory reader because of the on-disk key index.
- Usage counters commit after the records, not in the same transaction (both import paths). On the in-memory path a crash in between loses only the counter merge; a streamed import redoes it on the next run.
- An unchanged re-import still scans and probes the whole package: no copy, but about two minutes on the reference package.
- `IMPORT_BATCH_BYTES` counts raw line bytes; parsed Python objects take several times that.
- The in-memory import path and `diff` still materialize; they are bounded by the streaming thresholds and by the inputs `diff` is given.

## Editing checklist

1. Read "Where the skill runs", "Decisions made by the user" and the section for the code you touch; preserve the invariants and stay under the 7 GB peak.
2. Tests first; then code; then the forced streamed-path runs if import or package code changed.
3. `ruff format .`, `ruff check .`, `mypy`, full pytest: all clean (see "Coding rules").
4. Update `SKILL.md` only for what a model using the skill must do differently; put details in `references/operations.md`; update this file for anything a maintainer must know.
5. House style for docs: plain sentences, no em dashes, imperative mood in `SKILL.md`.
6. Package with skill-creator (`python -m scripts.package_skill <skill-dir> <out-dir>`); remove `.pytest_cache`, `.ruff_cache`, `.mypy_cache` and `__pycache__` first, because the packager includes them.
