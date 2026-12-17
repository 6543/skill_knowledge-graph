#!/usr/bin/env python3
"""Persistent RDF topology plus SQLite FTS content for knowledge graphs."""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile
from collections import Counter, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, NoReturn, TypeAlias
from urllib.parse import quote, unquote

import pyoxigraph as ox

if TYPE_CHECKING:  # typing.Self needs Python 3.11; this import never runs
    from typing_extensions import Self

# JSON values and neutral records are JSON-shaped data whose fields are checked
# at runtime (`_validate_node`, `_validate_edge`, `_check_props`), so their
# contents are typed as Any; everything around them is typed precisely.
Json: TypeAlias = Any
Record: TypeAlias = dict[str, Any]
Props: TypeAlias = dict[str, Any]
Report: TypeAlias = dict[str, Any]
Job: TypeAlias = dict[str, Any]
NodeRef: TypeAlias = tuple[str, str]
EdgeIdentity: TypeAlias = tuple[str, str, str, str, str]
# (kind, key, property, stored value, incoming value); restored from JSON as lists.
Conflict: TypeAlias = tuple[Any, ...]
Removed: TypeAlias = list[tuple[str, Record]]
Changed: TypeAlias = list[tuple[str, Record | None, Record]]
Term: TypeAlias = ox.NamedNode | ox.BlankNode | ox.Literal | ox.Triple

DEFAULT_NS = os.environ.get("KG_NAMESPACE", "urn:kg:")
RDF_TYPE = ox.NamedNode("http://www.w3.org/1999/02/22-rdf-syntax-ns#type")
XSD = "http://www.w3.org/2001/XMLSchema#"
XSD_BOOLEAN = ox.NamedNode(XSD + "boolean")
XSD_INTEGER = ox.NamedNode(XSD + "integer")
XSD_DOUBLE = ox.NamedNode(XSD + "double")
SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
WORD = re.compile(r"[^\W_][\w.:-]*", re.UNICODE)
JSON_TYPE = ox.NamedNode("urn:graph-skill-db:json")

PACKAGE_SUFFIX = ".graph-skill-db"
PACKAGE_FORMAT = "graph-skill-db"
# Version 4 adds the optional usage.jsonl member. A package without usage rows
# is still written as version 3, so older readers keep accepting it.
PACKAGE_VERSION = 4
PACKAGE_MEMBERS = {"manifest.json", "nodes.jsonl", "edges.jsonl"}
USAGE_MEMBER = "usage.jsonl"
# Counters halve once this many events (or 10 per node, if more) were counted:
# TinyLFU-style aging, so counts favour recent use and rows of forgotten items
# reach zero and are dropped.
USAGE_HALVE_MIN = 10_000
USAGE_EVENTS_PER_NODE = 10
USAGE_ROW_KEYS = {"label", "id", "hits", "reads", "day"}
# Relations the bundled ingester derives; any other edge into a document or
# chunk is evidence or domain knowledge that refresh and compaction preserve.
INGESTER_RELS = frozenset({"CONTAINS", "HAS_CHUNK", "LINKS_TO", "MENTIONS_ENV"})
MENTION_LABELS = ("WebResource", "EnvironmentVariable")
# Compaction: what a read keeps protected, and how fast an unused item cools.
RECENT_READ_DAYS = 30
USAGE_DECAY_DAYS = 90
# Uncompressed bytes a package may hold, blobs included. Raising it is the
# user's call: `PackageTooLargeError` names the doubled limit to ask for.
MAX_PACKAGE_BYTES = 2 * 1024 * 1024 * 1024
# A package with more records than this is imported in batches of this many
# records, staged in a temporary copy of the graph and swapped in at the end.
IMPORT_BATCH_RECORDS = 50_000
# A batch also ends after this many raw bytes, so a few huge records cannot
# fill memory either; a package over it streams even with few records.
IMPORT_BATCH_BYTES = 64 * 1024 * 1024
# Conflicts a streamed import keeps for its report; the rest are only counted.
CONFLICTS_KEPT = 1000
STAGING_INFIX = ".import-"
FAILED_INFIX = ".failed-"
SCAN_INFIX = ".scan-"
# A streamed import's resume state: `.<graph>.resume.json` in KG_HOME.
RESUME_SUFFIX = ".resume.json"
RESUME_FORMAT = 1
# Committed steps of the full-text and RDF rebuilds: small enough to resume
# after a kill, large enough to stay fast. A whole-graph RDF bulk load peaked
# at twice the memory of these steps and could not resume.
FTS_CHUNK_ROWS = 20_000
RDF_CHUNK_RECORDS = 50_000
# Seconds between progress lines inside one phase.
PROGRESS_EVERY = 2.0
# Cautious throughputs for single-step phases, to judge whether one still fits
# a time budget before starting it.
VACUUM_BYTES_PER_SECOND = 20 * 1024 * 1024
CHECK_BYTES_PER_SECOND = 50 * 1024 * 1024
COPY_BYTES_PER_SECOND = 50 * 1024 * 1024
# Written to a staged graph's rdf_revision before its files are moved into
# place: if the move is cut short, the next open rebuilds the RDF index.
SWAP_PENDING = "swap-pending"
BLOB_PREFIX = "blobs/"
BLOB_NAME = re.compile(r"^[0-9a-f]{64}$")
LARGE_BLOB_BYTES = 100 * 1024 * 1024


def canonical(value: Json) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )


def same_json(a: Json, b: Json) -> bool:
    """`canonical(a) == canonical(b)` for JSON values, without serializing.

    Types must match exactly (True is not 1, 1 is not 1.0) and floats compare by
    their JSON text (-0.0 is not 0.0), as they do in canonical output.
    """
    if type(a) is not type(b):
        return False
    if type(a) is dict:
        return a.keys() == b.keys() and all(same_json(a[k], b[k]) for k in a)
    if type(a) is list:
        return len(a) == len(b) and all(map(same_json, a, b))
    if type(a) is float:
        return repr(a) == repr(b)
    return bool(a == b)


def strict_json(value: str | bytes) -> Json:
    def pairs(items: list[tuple[str, Json]]) -> dict[str, Json]:
        result = {}
        for key, item in items:
            if key in result:
                raise GraphValidationError(f"duplicate JSON key {key!r}")
            result[key] = item
        return result

    def invalid(value: str) -> NoReturn:
        raise GraphValidationError(f"non-finite JSON number {value}")

    return json.loads(value, object_pairs_hook=pairs, parse_constant=invalid)


# A term found in a path or heading is scarcer than the same term in a body, and it
# says what a file is *for* rather than what it happens to mention. Weighting it
# above body evidence is what stops a huge changelog or translation file from
# burying the one module that actually implements the thing being asked about.
PATH_WEIGHT = 1.5
# Below this share of a question's information mass, a hit is noise rather than evidence.
MIN_SCORE = 0.4

STOP_WORDS = {
    "a",
    "about",
    "after",
    "all",
    "also",
    "an",
    "and",
    "any",
    "are",
    "as",
    "at",
    "be",
    "because",
    "been",
    "being",
    "between",
    "both",
    "but",
    "by",
    "can",
    "could",
    "did",
    "do",
    "does",
    "each",
    "find",
    "for",
    "from",
    "get",
    "give",
    "had",
    "has",
    "have",
    "how",
    "i",
    "if",
    "in",
    "into",
    "is",
    "it",
    "its",
    "list",
    "make",
    "many",
    "me",
    "much",
    "must",
    "my",
    "no",
    "not",
    "of",
    "on",
    "one",
    "or",
    "our",
    "out",
    "over",
    "should",
    "show",
    "so",
    "some",
    "such",
    "than",
    "that",
    "the",
    "their",
    "them",
    "then",
    "there",
    "these",
    "they",
    "this",
    "those",
    "through",
    "to",
    "up",
    "use",
    "used",
    "using",
    "was",
    "we",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "who",
    "why",
    "will",
    "with",
    "would",
    "you",
    "your",
}


# Above this share of the graph, a bulk rebuild of the RDF index is cheaper than
# applying the change record by record. Measured on a mixed prose and code corpus.
RDF_DELTA_RATIO = 4
PAGE_SIZE = 16384


# Triggers keep the full-text indexes in step with single-row writes. A bulk
# load drops them inside its transaction and rebuilds the indexes once instead.
CHUNK_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS chunks_after_insert AFTER INSERT ON chunks BEGIN
        INSERT INTO chunks_fts(rowid, heading, text)
        VALUES (new.rowid, new.heading, new.text);
        INSERT INTO locations_fts(rowid, loc) VALUES (new.rowid, new.loc);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_after_delete AFTER DELETE ON chunks BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, heading, text)
        VALUES ('delete', old.rowid, old.heading, old.text);
        DELETE FROM locations_fts WHERE rowid = old.rowid;
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS chunks_after_update AFTER UPDATE ON chunks BEGIN
        INSERT INTO chunks_fts(chunks_fts, rowid, heading, text)
        VALUES ('delete', old.rowid, old.heading, old.text);
        INSERT INTO chunks_fts(rowid, heading, text)
        VALUES (new.rowid, new.heading, new.text);
        DELETE FROM locations_fts WHERE rowid = old.rowid;
        INSERT INTO locations_fts(rowid, loc) VALUES (new.rowid, new.loc);
    END;
    """,
)

NODE_TRIGGERS = (
    """
    CREATE TRIGGER IF NOT EXISTS node_index_ai AFTER INSERT ON node_index BEGIN
        INSERT INTO node_fts(rowid, name, text) VALUES (new.rowid, new.name, new.text);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS node_index_ad AFTER DELETE ON node_index BEGIN
        INSERT INTO node_fts(node_fts, rowid, name, text)
        VALUES ('delete', old.rowid, old.name, old.text);
    END;
    """,
    """
    CREATE TRIGGER IF NOT EXISTS node_index_au AFTER UPDATE ON node_index BEGIN
        INSERT INTO node_fts(node_fts, rowid, name, text)
        VALUES ('delete', old.rowid, old.name, old.text);
        INSERT INTO node_fts(rowid, name, text) VALUES (new.rowid, new.name, new.text);
    END;
    """,
)
FTS_TRIGGER_NAMES = tuple(
    re.findall(r"EXISTS (\w+)", sql)[0] for sql in CHUNK_TRIGGERS + NODE_TRIGGERS
)
# Below this many incoming nodes, per-row trigger indexing is cheap enough.
BULK_INDEX_MIN = 1000


class GraphValidationError(ValueError):
    """Neutral graph violates the interchange contract."""


class GraphStateError(GraphValidationError):
    """The two stores of a graph disagree in a way that would lose data if opened."""


class PackageTooLargeError(GraphValidationError):
    """A package is over its byte limit.

    The limit is only ever raised with the user's consent, one doubling at a
    time, so the error carries the exact value to ask for.
    """

    def __init__(self, size: int, limit: int, hint: str = "") -> None:
        self.size = size
        self.limit = limit
        self.next_limit = limit * 2
        super().__init__(
            f"package exceeds max_bytes: {size} bytes uncompressed, limit {limit}. "
            f"{hint}Ask the user before retrying with --max-bytes {self.next_limit} "
            "(double the current limit)."
        )


# The RDF index records which SQLite revision it reflects, in a named graph that
# default-graph queries never see. SQLite is authoritative and always commits
# first, so an index stamped ahead of SQLite means SQLite lost committed writes.
STATE_GRAPH = ox.NamedNode("urn:graph-skill-db:state")
STATE_REVISION = ox.NamedNode("urn:graph-skill-db:revision")


def usage_day() -> int:
    """Days since 1970-01-01 UTC; a counter row stores the last day it was used."""
    return int(time.time() // 86400)


def day_iso(day: int | None) -> str | None:
    return None if day is None else (date(1970, 1, 1) + timedelta(days=day)).isoformat()


def usage_key(label: str, identifier: str) -> int:
    """64-bit key of a node in the usage table; collisions are negligible
    (~3e-8 at a million nodes) and would only merge two approximate counters."""
    digest = hashlib.blake2b(f"{label}\0{identifier}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def graph_home() -> Path:
    return Path(os.environ.get("KG_HOME", ".kg"))


def _blob_candidates(relative: str, root: Path, source: Json = None) -> Iterator[Path]:
    """A record's path is relative to one ingest root, with or without its name.

    A root may also be a parent holding several sources, each in a directory
    named after its source.
    """
    yield root / relative
    head, _, tail = relative.partition("/")
    if tail and head == root.name:
        yield root / tail
    if isinstance(source, str) and source:
        yield root / source / relative


# Properties that record accumulated provenance rather than a single fact.
# Reading the same corpus from another checkout name adds a root; it does not
# contradict the earlier one, so these merge as sorted string sets.
SET_PROPERTIES = {("node", "Source", "roots")}


def _merge_set_prop(
    kind: str, record: Record, prop: str, current: Json, value: Json
) -> list[str] | None:
    """Union for set-valued provenance props; None means normal conflict rules."""
    if (kind, record.get("label"), prop) not in SET_PROPERTIES:
        return None
    lists = [v for v in (current, value) if v is not None]
    if not all(
        isinstance(v, list) and all(isinstance(i, str) for i in v) for v in lists
    ):
        return None
    return sorted({item for v in lists for item in v})


# `pinned: true` keeps a note in every `brief`, however many newer notes follow.
PIN_PROP = "pinned"


def _merge_pin(prop: str, current: Json, value: Json) -> bool | None:
    """A pin set on either side survives a merge; None means normal rules.

    Only an explicit correction (`on_conflict="incoming"`, as `unpin` does)
    clears it, so merging a fork never silently drops a note from `brief`.
    """
    if prop == PIN_PROP and type(current) is bool and type(value) is bool:
        return current or value
    return None


def resolve_blobs(
    nodes: Iterable[Record],
    roots: Iterable[str | Path],
    large_bytes: int = LARGE_BLOB_BYTES,
    include_large: bool = False,
    stores: Iterable[str | Path] = (),
) -> Report:
    """Locate the raw files behind Artifact records under the given roots.

    Matching is content addressed: a candidate path only counts when its
    sha256 equals the digest recorded at ingest, so a file edited since then
    is reported rather than silently exported as the original evidence.
    Content-addressed stores (a graph's own blob store, an import --blob-dir)
    are consulted first by digest. Artifacts larger than large_bytes are
    deferred until explicitly included.
    """
    roots = [Path(root) for root in roots]
    stores = [Path(store) for store in stores]
    blobs: dict[str, Path] = {}
    missing, changed, oversized = [], [], []
    for node in nodes:
        if node.get("label") != "Artifact":
            continue
        props = node.get("props") or {}
        digest, relative = props.get("sha256"), props.get("path")
        if not isinstance(digest, str) or not BLOB_NAME.match(digest):
            continue
        if not isinstance(relative, str) or not relative or digest in blobs:
            continue
        # Stores first, by digest; a store file with other bytes is just skipped,
        # while a root file with other bytes means the evidence changed.
        candidates = itertools.chain(
            ((store / digest[:2] / digest, False) for store in stores),
            (
                (candidate, True)
                for root in roots
                for candidate in _blob_candidates(relative, root, props.get("source"))
            ),
        )
        state, found, over = "missing", None, 0
        for candidate, from_root in candidates:
            if not candidate.is_file() or candidate.is_symlink():
                continue
            size = candidate.stat().st_size
            if size > large_bytes and not include_large:
                state, over = "oversized", size
                break
            if stream_sha256(candidate) == digest:
                state, found = "found", candidate
                break
            if from_root:
                state = "changed"
        if found is not None:
            blobs[digest] = found
        elif state == "oversized":
            oversized.append({"path": relative, "size_bytes": over})
        elif state == "changed":
            changed.append(relative)
        else:
            missing.append(relative)
    return {
        "blobs": blobs,
        "missing": sorted(missing),
        "changed": sorted(changed),
        "oversized": sorted(oversized, key=lambda item: item["path"]),
    }


def skipped_blobs(manifest: dict[str, Any]) -> Report:
    available = manifest.get("blobs") or {}
    return {"extracted": 0, "bytes": 0, "available": len(available)}


def _copy_verified(
    stream: IO[bytes], target_file: IO[bytes], digest: str, block: int = 1 << 20
) -> int:
    """Copy stream to target_file while hashing; raise if the digest differs."""
    hasher = hashlib.sha256()
    size = 0
    for piece in iter(lambda: stream.read(block), b""):
        hasher.update(piece)
        target_file.write(piece)
        size += len(piece)
    if hasher.hexdigest() != digest:
        raise GraphValidationError(f"blobs/{digest}: blob checksum mismatch")
    return size


def extract_blobs(package: str | Path, blob_dir: str | Path) -> Report:
    """Unpack the package's object store into a sharded content-addressed tree.

    Every member is verified against its own name before it lands on disk, so a
    tampered or truncated archive cannot install bytes under a trusted digest.
    Names come from the digest, never from the archive, so no member can escape
    the target directory. Members are streamed, so one large blob never has to
    fit in memory. Re-extracting is idempotent: `extracted` counts every blob
    now in the tree, `present` those that were already there before.
    """
    blob_dir = Path(blob_dir)
    written, total, present = 0, 0, 0
    with zipfile.ZipFile(package) as archive:
        names = [n for n in archive.namelist() if n.startswith(BLOB_PREFIX)]
        for name in sorted(names):
            digest = name[len(BLOB_PREFIX) :]
            if not BLOB_NAME.match(digest):
                raise GraphValidationError(f"{name}: not a sha256 blob name")
            target = blob_dir / digest[:2] / digest
            present += target.is_file()
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=digest + ".", dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as out, archive.open(name) as stream:
                    total += _copy_verified(stream, out, digest)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temporary, target)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            written += 1
    return {
        "extracted": written,
        "bytes": total,
        "present": present,
        "dir": str(blob_dir),
    }


PACKAGE_ERRORS = (
    ValueError,
    UnicodeError,
    zipfile.BadZipFile,
    RuntimeError,
    NotImplementedError,
)


def _package_error(path: str | Path, exc: BaseException) -> GraphValidationError:
    """A package problem as a validation error; validation errors pass through."""
    if isinstance(exc, GraphValidationError):
        return exc
    return GraphValidationError(f"{path}: invalid graph package: {exc}")


def _check_package_path(path: Path, max_bytes: int) -> None:
    if max_bytes <= 0:
        raise GraphValidationError("max_bytes must be positive")
    if not zipfile.is_zipfile(path):
        raise GraphValidationError(f"{path}: not a zip archive")


def _package_header(
    archive: zipfile.ZipFile, path: Path, max_bytes: int
) -> tuple[dict[str, Any], bool]:
    """Validate everything but the record members; returns (manifest, has_usage).

    Cheap: only the manifest is read. Member bytes are checked against it by
    `_check_member` once they have been read.
    """
    entries = archive.infolist()
    names = [entry.filename for entry in entries]
    missing = PACKAGE_MEMBERS - set(names)
    if missing:
        raise GraphValidationError(f"{path}: archive is missing {sorted(missing)}")
    blob_names = [name for name in names if name.startswith(BLOB_PREFIX)]
    if len(names) != len(set(names)) or set(names) - PACKAGE_MEMBERS - {
        USAGE_MEMBER
    } - set(blob_names):
        raise GraphValidationError("duplicate or unexpected archive members")
    if any(not BLOB_NAME.match(name[len(BLOB_PREFIX) :]) for name in blob_names):
        raise GraphValidationError("blob members must be named by their sha256 digest")
    size = sum(entry.file_size for entry in entries)
    if size > max_bytes:
        raise PackageTooLargeError(size, max_bytes)
    if archive.getinfo("manifest.json").file_size > 1024 * 1024:
        raise GraphValidationError("manifest exceeds 1 MiB")
    for entry in entries:
        mode = (entry.external_attr >> 16) & 0o170000
        if mode not in (0, 0o100000) or entry.flag_bits & 1:
            raise GraphValidationError("encrypted or non-regular archive member")
        if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise GraphValidationError("unsupported ZIP compression")
    manifest = strict_json(archive.read("manifest.json"))
    if not isinstance(manifest, dict) or manifest.get("format") != PACKAGE_FORMAT:
        raise GraphValidationError(f"{path}: not a {PACKAGE_FORMAT} archive")
    version = manifest.get("version")
    if type(version) is not int or not 1 <= version <= PACKAGE_VERSION:
        raise GraphValidationError("unsupported package version")
    declared = manifest.get("blobs") if version >= 3 else {}
    if not isinstance(declared, dict) or any(
        not isinstance(digest, str)
        or not BLOB_NAME.match(digest)
        or type(size) is not int
        or size < 0
        for digest, size in declared.items()
    ):
        raise GraphValidationError("invalid manifest blobs")
    if set(declared) != {name[len(BLOB_PREFIX) :] for name in blob_names}:
        raise GraphValidationError("manifest blob set mismatch")
    for name in blob_names:
        entry = archive.getinfo(name)
        if entry.file_size != declared[name[len(BLOB_PREFIX) :]]:
            raise GraphValidationError(f"{name}: byte count mismatch")
    counts = manifest.get("counts")
    if not isinstance(counts, dict) or any(
        type(counts.get(k)) is not int or counts[k] < 0 for k in ("nodes", "edges")
    ):
        raise GraphValidationError("invalid manifest counts")
    has_usage = USAGE_MEMBER in names
    if has_usage != (version >= 4 and "usage" in manifest):
        raise GraphValidationError(
            f"{USAGE_MEMBER} and the manifest usage entry must come together "
            "in a version 4 package"
        )
    if has_usage:
        _check_usage_entry(manifest["usage"])
    if version >= 2:
        members = {"nodes.jsonl", "edges.jsonl"} | (
            {USAGE_MEMBER} if has_usage else set()
        )
        checks = manifest.get("members")
        if not isinstance(checks, dict) or set(checks) != members:
            raise GraphValidationError("missing member checksums")
    return manifest, has_usage


def _check_member(manifest: dict[str, Any], name: str, size: int, digest: str) -> None:
    """Compare a member's byte count and SHA-256 with the manifest (version 2+)."""
    if manifest["version"] < 2:
        return
    check = manifest["members"][name]
    if (
        not isinstance(check, dict)
        or type(check.get("bytes")) is not int
        or check["bytes"] != size
    ):
        raise GraphValidationError(f"{name}: byte count mismatch")
    if check.get("sha256") != digest:
        raise GraphValidationError(f"{name}: checksum mismatch")


class _PackageStream:
    """A package read member by member and line by line, never whole.

    Lines split on newline bytes only: canonical JSON keeps U+2028 and the other
    separators that `str.splitlines` would cut a record at. Every full pass over
    a member re-checks its bytes against the manifest, so a file changed between
    passes is caught before anything is swapped in.
    """

    def __init__(self, path: str | Path, max_bytes: int) -> None:
        self.path = Path(path)
        _check_package_path(self.path, max_bytes)
        try:
            self.archive = zipfile.ZipFile(self.path)
        except PACKAGE_ERRORS as exc:
            raise _package_error(self.path, exc) from exc
        try:
            self.manifest, self.has_usage = _package_header(
                self.archive, self.path, max_bytes
            )
        except BaseException as exc:
            self.archive.close()
            if isinstance(exc, PACKAGE_ERRORS):
                raise _package_error(self.path, exc) from exc
            raise
        self.members = ("nodes.jsonl", "edges.jsonl") + (
            (USAGE_MEMBER,) if self.has_usage else ()
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.archive.close()

    def large(self, batch_records: int) -> bool:
        """Too many records, or too many bytes, to hold in one batch."""
        counts = self.manifest["counts"]
        size = sum(
            self.archive.getinfo(name).file_size
            for name in ("nodes.jsonl", "edges.jsonl")
        )
        return (
            counts["nodes"] + counts["edges"] > batch_records
            or size > IMPORT_BATCH_BYTES
        )

    def lines(self, name: str) -> Iterator[tuple[int, bytes]]:
        """Yield (line number, raw bytes); checks byte count and digest at the end."""
        digest = hashlib.sha256()
        size = 0
        with self.archive.open(name) as stream:
            for number, line in enumerate(stream, 1):
                digest.update(line)
                size += len(line)
                yield number, line
        _check_member(self.manifest, name, size, digest.hexdigest())

    def verify(self) -> None:
        """Check every record member's checksum before parsing any of them."""
        for name in self.members:
            for _ in self.lines(name):
                pass

    def _parsed(self, name: str, skip: int = 0) -> Iterator[tuple[Json, int]]:
        """Yield (record, raw line size) for every nonblank line.

        The first `skip` records are read and hashed but not parsed: a resumed
        pass continues after them and still checks the member's digest.
        """
        for number, line in self.lines(name):
            text = line.decode("utf-8")
            if not text.strip():
                continue
            if skip:
                skip -= 1
                continue
            try:
                yield strict_json(text), len(line)
            except ValueError as exc:
                raise GraphValidationError(f"{name}:{number}: {exc}") from exc

    def records(self, name: str, skip: int = 0) -> Iterator[Json]:
        return (record for record, _size in self._parsed(name, skip))

    def batches(
        self, name: str, records: int, max_bytes: int | None = None, skip: int = 0
    ) -> Iterator[list[Json]]:
        """Lists of records, each ending at `records` items or `max_bytes` raw bytes."""
        max_bytes = IMPORT_BATCH_BYTES if max_bytes is None else max_bytes
        batch, used = [], 0
        for record, size in self._parsed(name, skip):
            batch.append(record)
            used += size
            if len(batch) >= records or used >= max_bytes:
                yield batch
                batch, used = [], 0
        if batch:
            yield batch


# `canonical` without the per-call argument handling of json.dumps.
_CANONICAL = json.JSONEncoder(
    sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
).encode


def _props_digest(props: Props) -> bytes:
    """Equal digests exactly when `same_json` holds, short enough to keep on disk."""
    return hashlib.blake2b(_CANONICAL(props).encode(), digest_size=16).digest()


def _ends(edge: Record) -> tuple[tuple[str, str], tuple[str, str]]:
    """An edge's (source, destination) node references."""
    return (edge["src_label"], edge["src"]), (edge["dst_label"], edge["dst"])


def _mention_orphans(
    doomed: set[NodeRef], incident: dict[NodeRef, list[Record]]
) -> set[NodeRef]:
    """Mention nodes left with no edge to anything outside `doomed`."""
    return {
        end
        for member in doomed
        for edge in incident.get(member, [])
        for end in _ends(edge)
        if end[0] in MENTION_LABELS
        and all(any(e in doomed for e in _ends(x)) for x in incident.get(end, []))
    }


def _node_key(label: str, identifier: str) -> str:
    """A scratch-index node key; labels never contain NUL, so it is unambiguous."""
    return f"{label}\0{identifier}"


class _PackageIndex:
    """The keys of a streamed package, kept in a scratch database, not in memory.

    Duplicate and endpoint checks need every key seen so far; for a package of
    millions of records those keys alone outgrow a modest machine. A `durable`
    index belongs to a resumable import: it keeps a rollback journal, so a
    killed scan leaves the last committed state, and it can be reopened.
    """

    def __init__(self, path: Path, durable: bool = False) -> None:
        self.db = sqlite3.connect(path)
        self.db.executescript(
            f"""
            PRAGMA journal_mode={"DELETE" if durable else "OFF"};
            PRAGMA synchronous=OFF;
            CREATE TABLE IF NOT EXISTS nodes(
                key TEXT PRIMARY KEY, digest BLOB NOT NULL, memory INTEGER NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS edges(
                key TEXT PRIMARY KEY, digest BLOB NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS reached(key TEXT PRIMARY KEY) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS state(
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            ) WITHOUT ROWID;
            """
        )

    def close(self) -> None:
        self.db.close()

    def add(self, table: str, key: str, digest: bytes, *extra: object) -> bool:
        """Record a key; False if it was already there with other props."""
        values = (key, digest, *extra)
        marks = ",".join("?" * len(values))
        if self.db.execute(
            f"INSERT OR IGNORE INTO {table} VALUES ({marks})", values
        ).rowcount:
            return True
        stored = self.db.execute(
            f"SELECT digest FROM {table} WHERE key=?", (key,)
        ).fetchone()
        return bool(stored[0] == digest)

    def memory(self, key: str) -> bool | None:
        """Whether a package node is a memory note; None if it is not in the package."""
        row = self.db.execute("SELECT memory FROM nodes WHERE key=?", (key,)).fetchone()
        return None if row is None else bool(row[0])

    def reach(self, key: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO reached VALUES (?)", (key,))

    def selected(self, key: str) -> bool:
        """A node `memory_only` keeps: a memory note, or one a kept edge reaches."""
        return bool(self.memory(key)) or bool(
            self.db.execute("SELECT 1 FROM reached WHERE key=?", (key,)).fetchone()
        )

    def count(self, sql: str) -> int:
        return int(self.db.execute(sql).fetchone()[0])

    def saved(self) -> dict[str, Any] | None:
        row = self.db.execute("SELECT value FROM state WHERE name='scan'").fetchone()
        return json.loads(row[0]) if row else None

    def save(self, state: dict[str, Any]) -> None:
        """Commit the keys added so far together with the scan state."""
        self.db.execute(
            "INSERT OR REPLACE INTO state VALUES ('scan', ?)", (json.dumps(state),)
        )
        self.db.commit()


class _Validator:
    """Every package check, one record at a time against a key index on disk.

    Its counters can be saved and restored, so a resumable scan continues
    after the last committed record instead of starting over.
    """

    MEMBERS = ("nodes.jsonl", "edges.jsonl", USAGE_MEMBER)

    def __init__(
        self,
        package: _PackageStream,
        index: _PackageIndex,
        memory_only: bool = False,
        collect: bool = False,
        state: dict[str, Any] | None = None,
    ) -> None:
        self.package, self.index, self.memory_only = package, index, memory_only
        state = state or {}
        self.verified = state.get("verified", False)
        self.member = state.get("member", 0)  # position in MEMBERS
        self.done = state.get("done", 0)  # records of that member already checked
        self.nodes = state.get("nodes", 0)
        self.edges = state.get("edges", 0)
        self.selected_edges = state.get("selected_edges", 0)
        self.usage_rows = state.get("usage_rows", 0)
        self.labels = Counter(state.get("labels", {}))
        self.rels = Counter(state.get("rels", {}))
        self.sources = set(state.get("sources", ()))
        # Parsed (nodes, edges, usage rows), when the caller wants them back.
        self.kept: tuple[list[Json], list[Json], list[Json]] | None = (
            ([], [], []) if collect else None
        )

    def state(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "member": self.member,
            "done": self.done,
            "nodes": self.nodes,
            "edges": self.edges,
            "selected_edges": self.selected_edges,
            "usage_rows": self.usage_rows,
            "labels": dict(self.labels),
            "rels": dict(self.rels),
            "sources": sorted(self.sources),
        }

    def node(self, node: Json) -> None:
        if self.kept is not None:
            self.kept[0].append(node)
        label, identifier, props = _validate_node(self.nodes, node)
        if not self.index.add(
            "nodes",
            _node_key(label, identifier),
            _props_digest(props),
            label in MEMORY_LABELS,
        ):
            raise GraphValidationError(
                f"conflicting duplicate node {label}:{identifier}"
            )
        self.labels[label] += 1
        if label == "Source":
            self.sources.add(identifier)
        self.sources |= KG._owners({"props": props})
        self.nodes += 1

    def edge(self, edge: Json) -> None:
        if self.kept is not None:
            self.kept[1].append(edge)
        identity, props = _validate_edge(self.edges, edge)
        if not self.index.add("edges", _CANONICAL(identity), _props_digest(props)):
            raise GraphValidationError(f"conflicting duplicate edge {identity}")
        ends = (_node_key(*identity[1:3]), _node_key(*identity[3:5]))
        flags = [self.index.memory(key) for key in ends]
        for role, flag in zip(("source", "destination"), flags, strict=True):
            if flag is None:
                raise _missing_endpoint(self.edges, identity, role)
        if self.memory_only and any(flags):
            self.selected_edges += 1
            for key, flag in zip(ends, flags, strict=True):
                if not flag:
                    self.index.reach(key)
        self.rels[identity[0]] += 1
        self.edges += 1

    def usage(self, row: Json) -> None:
        _check_usage_row(row)
        self.usage_rows += 1
        if self.kept is not None:
            self.kept[2].append(row)

    def check_records(self) -> None:
        """Compare node and edge counts with the manifest, once both are read."""
        manifest = self.package.manifest
        counts = manifest["counts"]
        if self.nodes != counts["nodes"] or self.edges != counts["edges"]:
            raise GraphValidationError("manifest record count mismatch")
        if manifest["version"] >= 2 and manifest.get("sources") != sorted(self.sources):
            raise GraphValidationError("manifest sources mismatch")
        for field, actual in (("labels", self.labels), ("rels", self.rels)):
            if field in manifest and manifest[field] != dict(actual):
                raise GraphValidationError(f"manifest {field} mismatch")

    def check_usage(self) -> None:
        if (
            self.package.has_usage
            and self.usage_rows != self.package.manifest["usage"]["rows"]
        ):
            raise GraphValidationError(f"{USAGE_MEMBER}: row count mismatch")

    def handler(self, position: int) -> Callable[[Json], None]:
        return (self.node, self.edge, self.usage)[position]

    def result(self) -> Report:
        return {
            "nodes": self.nodes,
            "edges": self.edges,
            "selected_edges": self.selected_edges,
            "usage_rows": self.usage_rows,
            "records": self.kept,
        }


def _validate_stream(
    package: _PackageStream,
    index: _PackageIndex,
    memory_only: bool = False,
    collect: bool = False,
) -> Report:
    """Every package check, one record at a time against a key index on disk.

    Returns record counts; with `memory_only`, also fills the index with the
    nodes the selected edges reach. With `collect`, the parsed records come
    back too, under "records" as (nodes, edges, usage rows).
    """
    validator = _Validator(package, index, memory_only, collect)
    for position in (0, 1):
        for record in package.records(_Validator.MEMBERS[position]):
            validator.handler(position)(record)
    validator.check_records()
    if package.has_usage:
        for row in package.records(USAGE_MEMBER):
            validator.usage(row)
        validator.check_usage()
    index.db.commit()
    return validator.result()


def _scan_resumable(
    package: _PackageStream,
    index: _PackageIndex,
    memory_only: bool,
    batch: int,
    clock: _Clock,
) -> Report:
    """`_validate_stream` in committed steps of `batch` records under `clock`.

    The checksum pass and every step commit their state to the durable index,
    so a scan that ran out of time or was killed resumes after its last step.
    """
    validator = _Validator(package, index, memory_only, state=index.saved())
    counts = package.manifest["counts"]
    rows = package.manifest["usage"]["rows"] if package.has_usage else 0
    total = counts["nodes"] + counts["edges"] + rows
    done = validator.nodes + validator.edges + validator.usage_rows
    clock.begin("scan", total, done)
    if not validator.verified:
        with clock.unit():
            package.verify()
            validator.verified = True
            index.save(validator.state())
    members = 3 if package.has_usage else 2
    while validator.member < members:
        position = validator.member
        name = _Validator.MEMBERS[position]
        handle = validator.handler(position)
        for records in package.batches(name, batch, skip=validator.done):
            with clock.unit():
                for record in records:
                    handle(record)
                validator.done += len(records)
                index.save(validator.state())
            done += len(records)
            clock.advance(done)
        if position == 1:
            validator.check_records()
        elif position == 2:
            validator.check_usage()
        validator.member += 1
        validator.done = 0
        index.save(validator.state())
    clock.finish()
    return validator.result()


@contextlib.contextmanager
def _scanned(
    package: _PackageStream,
    memory_only: bool = False,
    collect: bool = False,
    directory: str | Path | None = None,
    prefix: str | None = None,
) -> Iterator[tuple[_PackageIndex, Report]]:
    """Verify and validate a package; yields (key index, scan) while both are live."""
    with tempfile.TemporaryDirectory(prefix=prefix, dir=directory) as work:
        index = _PackageIndex(Path(work) / "keys.sqlite3")
        try:
            try:
                package.verify()
                scan = _validate_stream(package, index, memory_only, collect)
            except PACKAGE_ERRORS as exc:
                raise _package_error(package.path, exc) from exc
            yield index, scan
        finally:
            index.close()


def _seal_chunks(nodes: Iterable[Record]) -> None:
    """Check and record each Chunk's text digest, in place."""
    for node in nodes:
        props = node.get("props") or {}
        if node["label"] == "Chunk" and "text" in props:
            digest = hashlib.sha256(props["text"].encode()).hexdigest()
            if "sha256" in props and props["sha256"] != digest:
                raise GraphValidationError(
                    f"Chunk {node['id']}: text checksum mismatch"
                )
            props["sha256"] = digest
            node["props"] = props


class _Conflicts:
    """The first `keep` conflicts and a count of all, so memory stays bounded."""

    def __init__(self, keep: int) -> None:
        self.keep = keep
        self.kept: list[Conflict] = []
        self.total = 0

    def append(self, conflict: Conflict) -> None:
        self.total += 1
        if len(self.kept) < self.keep:
            self.kept.append(conflict)

    def state(self) -> dict[str, Any]:
        return {"kept": [list(c) for c in self.kept], "total": self.total}

    def restore(self, state: dict[str, Any] | None) -> None:
        if state:
            self.kept = [tuple(c) for c in state["kept"]]
            self.total = state["total"]


class _OutOfTime(BaseException):
    """The time budget ends before the next resumable step.

    A BaseException, like the kill it stands in for: cleanup that undoes a
    failed import must keep a stopped one's committed steps.
    """

    def __init__(self, report: Report) -> None:
        super().__init__(report["phase"])
        self.report = report
        # Where a stopped probe got to; set by the probe that raised it.
        self.cursor: dict[str, Any] | None = None


class _Clock:
    """Time budget and progress lines for one import run.

    `unit` wraps one resumable step. With a budget, a step starts only while
    the time left still fits an estimate of it (the longest step seen in its
    phase, else in any phase), and the first step of a run always starts, so
    every run makes progress even when one step outlasts the budget.
    """

    def __init__(
        self,
        graph: str,
        budget: float | None = None,
        emit: Callable[[Report], None] | None = None,
    ) -> None:
        if budget is not None and (
            isinstance(budget, bool)
            or not isinstance(budget, (int, float))
            or not math.isfinite(budget)
            or budget < 0
        ):
            raise GraphValidationError("time budget must be a nonnegative number")
        self.graph, self.budget, self.emit = graph, budget, emit
        self.start = time.monotonic()
        self.steps = 0
        # The longest step per phase; None before the first `begin`.
        self.longest: dict[str | None, float] = {}
        self.phase: str | None = None
        self.done, self.total = 0, 0
        self.phase_start, self.phase_done, self.last = self.start, 0, 0.0

    def elapsed(self) -> float:
        return time.monotonic() - self.start

    def begin(self, phase: str, total: int, done: int = 0) -> None:
        self.phase, self.total, self.done = phase, total, done
        self.phase_start, self.phase_done = time.monotonic(), done
        self._emit(force=True)

    def advance(self, done: int) -> None:
        self.done = min(done, self.total)
        self._emit()

    def finish(self) -> None:
        self.done = self.total
        self._emit(force=True)

    @contextlib.contextmanager
    def unit(self, estimate: float | None = None) -> Iterator[None]:
        if self.budget is not None and self.steps:
            if estimate is None:
                estimate = self.longest.get(
                    self.phase, max(self.longest.values(), default=0.0)
                )
            if self.elapsed() + estimate > self.budget:
                raise _OutOfTime(self.report())
        began = time.monotonic()
        yield
        took = time.monotonic() - began
        self.longest[self.phase] = max(self.longest.get(self.phase, 0.0), took)
        self.steps += 1

    def report(self) -> Report:
        return {
            "progress": "import",
            "graph": self.graph,
            "phase": self.phase,
            "done": self.done,
            "total": self.total,
            "elapsed_s": round(self.elapsed(), 1),
        }

    def _emit(self, force: bool = False) -> None:
        if self.emit is None:
            return
        now = time.monotonic()
        if not force and now - self.last < PROGRESS_EVERY:
            return
        self.last = now
        event = self.report()
        moved, spent = self.done - self.phase_done, now - self.phase_start
        event["eta_s"] = (
            round((self.total - self.done) * spent / moved, 1)
            if moved > 0 and self.done < self.total
            else None
        )
        self.emit(event)


SQLITE_CORRUPT, SQLITE_NOTADB = 11, 26


def _is_corruption(exc: sqlite3.DatabaseError) -> bool:
    """Whether SQLite reports a damaged file rather than a failed operation.

    Python 3.11+ carries the result code; 3.10 does not, but there corruption
    is the one family raised as bare DatabaseError: busy, full, I/O, schema and
    constraint errors all arrive as subclasses.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (SQLITE_CORRUPT, SQLITE_NOTADB)
    return type(exc) is sqlite3.DatabaseError


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _swap_rdf(staged: Path, target: Path, token: str) -> None:
    """Move a staged RDF index into place, then delete the one it replaced.

    Two renames, not one: a directory cannot replace a non-empty one. If the
    second fails, the old index goes back; the caller already marked the new
    SQLite records as ahead of it, so the next open rebuilds the index.
    """
    old = target.with_name(f"{target.name}.old-{token}")
    if target.exists():
        os.rename(target, old)
    try:
        os.rename(staged, target)
    except BaseException:
        if old.exists() and not target.exists():
            os.rename(old, target)
        raise
    _fsync_dir(target.parent)
    shutil.rmtree(old, ignore_errors=True)


def _short(value: Json, width: int = 80) -> str:
    text = canonical(value)
    return text if len(text) <= width else text[: width - 3] + "..."


def conflict_message(
    conflicts: Sequence[Conflict], shown: int = 20, total: int | None = None
) -> str:
    """One readable error for every conflicting field in a rejected batch.

    `total` counts conflicts beyond the ones listed, when only some were kept.
    """
    total = len(conflicts) if total is None else total
    lines = [
        (
            f"{total} property conflict{'s' if total != 1 else ''}; "
            "nothing was written. Use versioned IDs or separate assertion nodes, or "
            "explicitly choose on_conflict='incoming' for an intended correction:"
        )
    ]
    for kind, key, prop, current, incoming in conflicts[:shown]:
        lines.append(
            f"  {kind} {key} field {prop!r}: stored {_short(current)}, "
            f"incoming {_short(incoming)}"
        )
    if total > shown:
        lines.append(f"  ... and {total - shown} more")
    return "\n".join(lines)


def stream_sha256(path: Path, block: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(block), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_records(path: str | Path) -> Iterator[Json]:
    """Read a JSON array or newline-delimited JSON records."""
    path = Path(path)
    if path.suffix.lower() == ".jsonl":
        with path.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        yield strict_json(line)
                    except json.JSONDecodeError as exc:
                        raise GraphValidationError(
                            f"{path}:{line_number}: {exc}"
                        ) from exc
        return
    value = strict_json(path.read_text(encoding="utf-8"))
    if not isinstance(value, list):
        raise GraphValidationError(f"{path}: expected a JSON array or .jsonl file")
    yield from value


def write_records(
    path: str | Path, records: Iterable[Json], jsonl: bool | None = None
) -> int:
    """Write neutral records. JSONL is chosen from the suffix unless forced."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if jsonl is None:
        jsonl = path.suffix.lower() == ".jsonl"
    count = 0
    if jsonl:
        with path.open("w", encoding="utf-8") as stream:
            for record in records:
                stream.write(
                    json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
                )
                count += 1
    else:
        records = list(records)
        count = len(records)
        path.write_text(
            json.dumps(records, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return count


_NAMES_OK: set[str] = set()


def _check_name(kind: str, value: object) -> str:
    # A batch repeats the same few labels, relations and property names many
    # thousands of times; remembering the valid ones skips the regex.
    if type(value) is str and value in _NAMES_OK:
        return value
    if (
        not isinstance(value, str)
        or not SAFE_NAME.fullmatch(value)
        or value.startswith("_")
    ):
        raise GraphValidationError(
            f"invalid {kind} {value!r}; use letters, digits, and underscores"
        )
    if len(_NAMES_OK) < 65536:
        _NAMES_OK.add(value)
    return value


def _check_props(owner: str, props: Json) -> Props:
    if props is None:
        return {}
    if not isinstance(props, dict):
        raise GraphValidationError(f"{owner}: props must be an object")
    for key in props:
        _check_name("property", key)
        if key == "id":
            raise GraphValidationError(
                f"{owner}: 'id' is reserved; rename the property"
            )

    def check(value: Json) -> None:
        kind = type(value)
        if kind is str:
            value.encode("utf-8")  # rejects lone surrogates
            return
        if value is None or kind is bool or kind is int:
            return
        if kind is float:
            if math.isfinite(value):
                return
        elif isinstance(value, list):
            for item in value:
                check(item)
            return
        elif isinstance(value, dict) and all(isinstance(k, str) for k in value):
            for key, item in value.items():
                check(key)
                check(item)
            return
        raise GraphValidationError(
            f"{owner}: properties must contain finite JSON values"
        )

    try:
        check(props)
    except (UnicodeError, RecursionError) as exc:
        raise GraphValidationError(f"{owner}: invalid JSON value") from exc
    return props


def _validate_node(index: int, node: Json) -> tuple[str, str, Props]:
    """Check one node on its own; returns its label, id and props."""
    if not isinstance(node, dict):
        raise GraphValidationError(f"node {index}: expected an object")
    label = _check_name("label", node.get("label"))
    identifier = node.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise GraphValidationError(f"node {index}: id must be a non-empty string")
    props = _check_props(f"node {label}:{identifier}", node.get("props"))
    if set(node) - {"label", "id", "props"}:
        raise GraphValidationError(
            f"node {index}: unknown fields; put metadata in props"
        )
    identifier.encode("utf-8")
    if label == "Chunk":
        for field in (
            "text",
            "path",
            "heading",
            "source",
            "repository",
            "document_id",
        ):
            if field in props and not isinstance(props[field], str):
                raise GraphValidationError(
                    f"Chunk {identifier}: {field} must be a string"
                )
        for field in ("start_line", "end_line"):
            if props.get(field) is not None and (
                type(props[field]) is not int or props[field] < 0
            ):
                raise GraphValidationError(
                    f"Chunk {identifier}: {field} must be a nonnegative integer"
                )
        if (
            props.get("start_line") is not None
            and props.get("end_line") is not None
            and props["end_line"] < props["start_line"]
        ):
            raise GraphValidationError(f"Chunk {identifier}: inverted line range")
    return label, identifier, props


def _validate_edge(index: int, edge: Json) -> tuple[EdgeIdentity, Props]:
    """Check one edge on its own; returns its identity and props."""
    if not isinstance(edge, dict):
        raise GraphValidationError(f"edge {index}: expected an object")
    _check_name("relation", edge.get("rel"))
    _check_name("label", edge.get("src_label"))
    _check_name("label", edge.get("dst_label"))
    if set(edge) - {"rel", "src_label", "src", "dst_label", "dst", "props"}:
        raise GraphValidationError(
            f"edge {index}: unknown fields; put metadata in props"
        )
    for field in ("src", "dst"):
        if not isinstance(edge.get(field), str) or not edge[field]:
            raise GraphValidationError(
                f"edge {index}: {field} must be a non-empty string"
            )
    identity = tuple(edge[k] for k in ("rel", "src_label", "src", "dst_label", "dst"))
    return identity, _check_props(f"edge {index}", edge.get("props"))


def _missing_endpoint(
    index: int, identity: EdgeIdentity, role: str
) -> GraphValidationError:
    label, identifier = identity[1:3] if role == "source" else identity[3:5]
    return GraphValidationError(
        f"edge {index} {identity[0]}: missing endpoint {role} {label}:{identifier}"
    )


def validate_graph(
    nodes: Iterable[Json],
    edges: Iterable[Json],
    resolve: Callable[[str, str], bool] | None = None,
) -> Report:
    """Validate names, duplicates, properties, and every edge endpoint.

    `resolve` lets a merge accept endpoints that already live in the store, so a
    later batch can attach to facts an earlier batch loaded.
    """
    known: dict[NodeRef, Props] = {}
    node_count = 0
    for index, node in enumerate(nodes):
        label, identifier, props = _validate_node(index, node)
        key = (label, identifier)
        # Serialize only on a repeated key: almost every node is unique, and a
        # JSON dump per node was a large share of the validation time.
        if key in known and not same_json(known[key], props):
            raise GraphValidationError(
                f"conflicting duplicate node {label}:{identifier}"
            )
        known[key] = props
        node_count += 1

    edge_count = 0
    resolved = 0
    edge_seen: dict[EdgeIdentity, Props] = {}
    for index, edge in enumerate(edges):
        identity, props = _validate_edge(index, edge)
        if identity in edge_seen and not same_json(edge_seen[identity], props):
            raise GraphValidationError(f"conflicting duplicate edge {identity}")
        edge_seen[identity] = props
        for role, endpoint in (
            ("source", identity[1:3]),
            ("destination", identity[3:5]),
        ):
            if endpoint in known:
                continue
            if resolve is not None and resolve(*endpoint):
                resolved += 1
                continue
            raise _missing_endpoint(index, identity, role)
        edge_count += 1
    result = {"nodes": node_count, "unique_nodes": len(known), "edges": edge_count}
    if resolve is not None:
        result["endpoints_resolved_in_store"] = resolved
    return result


def literal(value: Json) -> ox.Literal:
    if value is None or isinstance(value, (list, dict)):
        return ox.Literal(canonical(value), datatype=JSON_TYPE)
    if isinstance(value, bool):
        return ox.Literal("true" if value else "false", datatype=XSD_BOOLEAN)
    if isinstance(value, int):
        return ox.Literal(str(value), datatype=XSD_INTEGER)
    if isinstance(value, float):
        return ox.Literal(repr(value), datatype=XSD_DOUBLE)
    return ox.Literal(str(value))


def _term_value(term: Term | None) -> Json:
    if isinstance(term, ox.Literal) and term.datatype == JSON_TYPE:
        return json.loads(term.value)
    if term is None:
        return None
    if isinstance(term, ox.Triple):
        return str(term)  # RDF-star results have no single value
    value = term.value
    datatype = getattr(getattr(term, "datatype", None), "value", "") or ""
    if datatype.endswith("#boolean"):
        return value == "true"
    if datatype.endswith("#integer"):
        return int(value)
    if datatype.endswith("#double"):
        return float(value)
    return value


def tokenize(text: str) -> list[str]:
    """Split a question into candidate search terms, dropping question scaffolding."""
    terms: list[str] = []
    for token in WORD.findall(text or ""):
        token = token.strip(".:-")
        if len(token) < 2 or token.casefold() in STOP_WORDS:
            continue
        if token not in terms:
            terms.append(token)
    return terms


# Labels the bundled ingester creates. They are plentiful and mostly lexical,
# so node search leaves them out unless a caller asks for them by name.
INGEST_LABELS = frozenset(
    {"Source", "Document", "Artifact", "Chunk", "WebResource", "EnvironmentVariable"}
)
# Labels for knowledge that should outlive a session: what went wrong, what the
# user wants, what is still open. `brief` lists these first.
MEMORY_LABELS = (
    "Lesson",
    "Convention",
    "Preference",
    "Decision",
    "Pitfall",
    "SkillIssue",
    "OpenQuestion",
    "Finding",
    "Todo",
)
SUMMARY_PROPS = (
    "statement",
    "title",
    "summary",
    "problem",
    "question",
    "detail",
    "description",
    "subject",
    "note",
    "name",
)
DATE_PROPS = ("observed", "observed_at", "found", "date", "updated", "created")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
NODE_TEXT_LIMIT = 4000


def _strings(value: Json) -> Iterator[str]:
    if isinstance(value, str):
        yield value[:NODE_TEXT_LIMIT]
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)


def node_summary(props: Props, width: int = 200) -> str:
    for name in SUMMARY_PROPS:
        value = props.get(name)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            return text if len(text) <= width else text[: width - 3] + "..."
    return ""


def node_date(props: Props) -> str:
    for name in DATE_PROPS:
        value = props.get(name)
        if isinstance(value, str) and DATE.match(value):
            return value
    # Session sources are usually dated ("session-2026-09-24"); that date is
    # the best ordering hint for an undated note.
    for name in ("source", "repository"):
        found = re.search(r"\d{4}-\d{2}-\d{2}", str(props.get(name) or ""))
        if found:
            return found.group(0)
    return ""


def slug(text: str, words: int = 8) -> str:
    parts = re.findall(r"[a-z0-9]+", text.casefold())
    return "-".join(parts[:words]) or "note"


def parse_ref(ref: str) -> tuple[str, str]:
    label, sep, identifier = (ref or "").partition(":")
    if not sep or not identifier or not SAFE_NAME.match(label):
        raise GraphValidationError(f"reference {ref!r} must be LABEL:ID")
    return label, identifier


def note_records(
    label: str,
    text: str,
    identifier: str | None = None,
    source: str | None = None,
    props: Props | None = None,
    supported_by: Iterable[str] = (),
    about: Iterable[str] = (),
    links: Iterable[tuple[str, str]] = (),
    today: str | None = None,
) -> tuple[list[Record], list[Record]]:
    """Neutral records for one piece of session knowledge plus its links.

    `links` holds (REL, "LABEL:ID") pairs for any other relation.
    """
    _check_name("label", label)
    if not isinstance(text, str) or not text.strip():
        raise GraphValidationError("a note needs non-empty text")
    today = today or datetime.now(timezone.utc).date().isoformat()
    identifier = identifier or f"{label.lower()}:{slug(text)}"
    node_props = {
        "statement": text.strip(),
        "observed": today,
        "source": source or f"session-{today}",
        **(props or {}),
    }
    node = {"label": label, "id": identifier, "props": node_props}
    pairs = (
        [("SUPPORTED_BY", ref) for ref in supported_by]
        + [("ABOUT", ref) for ref in about]
        + list(links)
    )
    edges = []
    for rel, ref in pairs:
        _check_name("relation", rel)
        dst_label, dst = parse_ref(ref)
        edges.append(
            {
                "rel": rel,
                "src_label": label,
                "src": identifier,
                "dst_label": dst_label,
                "dst": dst,
            }
        )
    return [node], edges


def _check_usage_entry(declared: Json) -> None:
    if not isinstance(declared, dict) or any(
        type(declared.get(k)) is not int or declared[k] < 0
        for k in ("rows", "since", "generation")
    ):
        raise GraphValidationError("invalid manifest usage entry")


def _check_usage_row(row: Json) -> None:
    if (
        not isinstance(row, dict)
        or set(row) != USAGE_ROW_KEYS
        or not all(isinstance(row[k], str) and row[k] for k in ("label", "id"))
        or any(type(row[k]) is not int or row[k] < 0 for k in ("hits", "reads", "day"))
    ):
        raise GraphValidationError(f"{USAGE_MEMBER}: invalid row {row!r}"[:200])


def _usage_entry(manifest: dict[str, Any]) -> dict[str, int]:
    """The manifest's usage entry; a package without one counts as generation 0."""
    return manifest.get("usage") or {"generation": 0, "since": usage_day()}


def _write_member(
    archive: zipfile.ZipFile, name: str, lines: Iterable[str]
) -> tuple[int, int, str]:
    """Stream lines into a new archive member; returns (lines, bytes, sha256)."""
    digest = hashlib.sha256()
    count = size = 0
    with archive.open(name, "w", force_zip64=True) as member:
        for line in lines:
            data = (line + "\n").encode("utf-8")
            member.write(data)
            digest.update(data)
            size += len(data)
            count += 1
    return count, size, digest.hexdigest()


def diff_records(
    a_nodes: Iterable[Record],
    a_edges: Iterable[Record],
    b_nodes: Iterable[Record],
    b_edges: Iterable[Record],
    top: int = 20,
) -> Report:
    """Compare two record sets (packages or graphs) before merging them.

    Reports per-label/per-relation counts only in A, only in B, and differing;
    memory notes unique to each side or conflicting by ID; and paths that would
    have more than one current Document version after a union, the sign that
    one side refreshed a source and the other did not.
    """

    def index(
        nodes: Iterable[Record], edges: Iterable[Record]
    ) -> tuple[dict[NodeRef, Props], dict[EdgeIdentity, Props]]:
        return (
            {(n["label"], n["id"]): n.get("props") or {} for n in nodes},
            {
                (e["rel"], e["src_label"], e["src"], e["dst_label"], e["dst"]): e.get(
                    "props"
                )
                or {}
                for e in edges
            },
        )

    an, ae = index(a_nodes, a_edges)
    bn, be = index(b_nodes, b_edges)

    def counts(keys: Iterable[tuple[str, ...]]) -> dict[str, int]:
        return dict(sorted(Counter(key[0] for key in keys).items()))

    def memory(
        x: dict[NodeRef, Props], y: dict[NodeRef, Props]
    ) -> list[dict[str, str]]:
        found = [
            {
                "label": k[0],
                "id": k[1],
                "statement": str(p.get("statement") or "")[:160],
            }
            for k, p in sorted(x.items())
            if k[0] in MEMORY_LABELS and k not in y
        ]
        return found[:top]

    versions: dict[tuple[Json, Json], set[str]] = {}
    for side in (an, bn):
        for key, props in side.items():
            if key[0] == "Document" and not props.get("outdated"):
                versions.setdefault(
                    (props.get("source"), props.get("path")), set()
                ).add(key[1])
    duplicated = sorted(k for k, v in versions.items() if len(v) > 1 and k[1])
    return {
        "nodes": {
            "only_a": counts(k for k in an if k not in bn),
            "only_b": counts(k for k in bn if k not in an),
            "differ": counts(k for k in an if k in bn and not same_json(an[k], bn[k])),
        },
        "edges": {
            "only_a": counts(k for k in ae if k not in be),
            "only_b": counts(k for k in be if k not in ae),
            "differ": counts(k for k in ae if k in be and not same_json(ae[k], be[k])),
        },
        "memory": {
            "only_a": memory(an, bn),
            "only_b": memory(bn, an),
            "conflicting": [
                {"label": k[0], "id": k[1]}
                for k in sorted(an)
                if k[0] in MEMORY_LABELS and k in bn and not same_json(an[k], bn[k])
            ][:top],
        },
        "current_versions": {
            "paths": len(duplicated),
            "by_source": dict(Counter(str(k[0]) for k in duplicated)),
            "examples": [
                {"source": k[0], "path": k[1], "versions": len(versions[k])}
                for k in duplicated[:top]
            ],
        },
    }


def _load_mode(replace: bool, source: str | None) -> str:
    return "replace" if replace else "merge" if source is None else "replace_source"


class _DryRun(Exception):
    """Raised inside a transaction to roll a preview back; carries its report."""

    def __init__(self, report: Report) -> None:
        super().__init__("dry run")
        self.report = report


class KG:
    def __init__(
        self,
        name: str,
        ns: str | None = None,
        create: bool = False,
        clock: _Clock | None = None,
    ) -> None:
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name
        ):
            raise GraphValidationError("graph name must be a simple name, not a path")
        self.name = name
        self.home = graph_home()
        self.graph_path = self.home / "rdf" / f"{name}.oxi"
        self.content_path = self.home / "content" / f"{name}.sqlite3"
        # Raw artifact bytes that arrived in an imported package. Keeping them
        # beside the records is what lets the next export carry them on; without
        # it, one import/export round trip silently dropped every blob.
        self.blob_path = self.home / "blobs" / name
        self.file = self.graph_path
        if not create and not (self.graph_path.exists() or self.content_path.exists()):
            raise FileNotFoundError(f"no graph {name!r} at {self.home}")
        self.graph_path.parent.mkdir(parents=True, exist_ok=True)
        self.content_path.parent.mkdir(parents=True, exist_ok=True)
        self.track_usage = os.environ.get("KG_USAGE", "1") != "0"
        # A streamed import's clock, for steps reached through hooks tests patch.
        self._clock = clock
        self._store: ox.Store | None = None
        self._content: sqlite3.Connection | None = None
        self._open(ns)

    def _open(self, ns: str | None = None) -> None:
        """Open both stores; also reopens the graph after a swap replaced its files."""
        rdf_existed = self.graph_path.exists()
        # Acquire the exclusive graph lock before touching SQLite.
        self._store = ox.Store(str(self.graph_path))
        self._usage_buffer: dict[int, list[int]] = {}
        self._iri_cache: dict[NodeRef, ox.NamedNode] = {}
        self._term_cache: dict[str, ox.NamedNode] = {}
        try:
            stamp = self._state_stamp()
            if stamp is not None and not self.content_path.exists():
                raise self._state_error(None, stamp)
            self._content = sqlite3.connect(self.content_path)
            self._content.row_factory = sqlite3.Row
            self._prepare_content()
            # Keys are stored once: a rowid table with a (kind, key) primary key
            # kept every key twice, in the table and again in its index.
            self.content.executescript("""
                CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS records(
                    kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY(kind,key)) WITHOUT ROWID;
            """)
            self._check_state(stamp)
            self._prepare_usage()
            self._prepare_node_index()
            self.ns = self._resolve_namespace(ns)
            if not self._meta("revision"):
                nodes, edges = self._legacy_records()
                validate_graph(nodes, edges)
                with self.content:
                    self._set_meta("namespace", self.ns)
                    for kind, records in (("node", nodes), ("edge", edges)):
                        for record in records:
                            self._put(kind, record)
                            if kind == "node" and record["label"] == "Chunk":
                                self._write_chunk(record)
                    self._set_meta("revision", "1")
            migrated = self._migrate_chunk_text() | self._migrate_records_layout()
            if (
                migrated
                or self.content.execute("PRAGMA page_size").fetchone()[0] != PAGE_SIZE
            ):
                self.content.execute(f"PRAGMA page_size={PAGE_SIZE}")
                self.content.execute("VACUUM")
            if not rdf_existed:
                with self.content:
                    self._set_meta("rdf_revision", "0")
            self._ensure_rdf(self._clock)
        except BaseException:
            self.close()
            raise

    @property
    def content(self) -> sqlite3.Connection:
        """The SQLite store; using a closed graph is an error, not a None."""
        if self._content is None:
            raise GraphStateError(f"graph {self.name!r} is closed")
        return self._content

    @property
    def store(self) -> ox.Store:
        """The RDF index; using a closed graph is an error, not a None."""
        if self._store is None:
            raise GraphStateError(f"graph {self.name!r} is closed")
        return self._store

    def _resolve_namespace(self, ns: str | None) -> str:
        """The stored namespace, else the requested one, else one inferred from
        a legacy RDF-only graph, else the default; conflicts are errors."""
        saved = self._meta("namespace")
        if saved and ns is not None and saved != ns:
            raise GraphValidationError(f"namespace conflict: this graph uses {saved!r}")
        resolved = saved or self._new_namespace(ns)
        ox.NamedNode(resolved)
        if any(char.isspace() or char in "<>" for char in resolved):
            raise GraphValidationError("invalid namespace")
        return resolved

    def _new_namespace(self, ns: str | None) -> str:
        """The namespace of a graph that has none stored yet."""
        inferred = set()
        for subject, _, obj, _ in self.store.quads_for_pattern(None, RDF_TYPE, None):
            match = re.fullmatch(r"(.*[:/#])([A-Za-z][A-Za-z0-9_]*)", obj.value)
            if match and subject.value.startswith(obj.value + "/"):
                inferred.add(match.group(1))
        if len(inferred) > 1:
            raise GraphValidationError(
                "ambiguous legacy namespace; export with the original skill first"
            )
        if inferred and ns is not None and ns not in inferred:
            raise GraphValidationError("namespace conflict with legacy graph")
        if self._triple_count() and not inferred:
            raise GraphValidationError(
                "cannot identify legacy namespace; export with the original skill first"
            )
        return (
            ns
            or next(iter(inferred), None)
            or os.environ.get("KG_NAMESPACE", DEFAULT_NS)
        )

    def close(self) -> None:
        if self._content is not None:
            try:
                self._flush_usage()
            except sqlite3.Error as exc:
                # Counters are approximate by design; never fail a command on them.
                print(f"warning: usage counters not saved: {exc}", file=sys.stderr)
            self._content.close()
            self._content = None
        if self._store is not None:
            self._store.flush()
            self._store = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _meta(self, key: str) -> str | None:
        row = self.content.execute(
            "SELECT value FROM metadata WHERE key=?", (key,)
        ).fetchone()
        return row[0] if row else None

    def _meta_int(self, key: str, default: int | None = None) -> int:
        """An integer metadata value; a missing one without default is an error."""
        value = self._meta(key)
        if value is not None:
            return int(value)
        if default is None:
            raise GraphStateError(f"graph {self.name!r}: metadata {key!r} is missing")
        return default

    def _set_meta(self, key: str, value: object) -> None:
        self.content.execute(
            "INSERT OR REPLACE INTO metadata VALUES (?,?)", (key, str(value))
        )

    @staticmethod
    def _key(kind: str, record: Record) -> str:
        fields = (
            ("label", "id")
            if kind == "node"
            else ("rel", "src_label", "src", "dst_label", "dst")
        )
        return canonical([record[field] for field in fields])

    @staticmethod
    def _stored_form(kind: str, record: Record) -> Record:
        """The record as written to `records`.

        Chunk text lives once, in the `chunks` table that the full-text index
        reads. Keeping a second copy inside the record JSON roughly doubled the
        bytes a text-heavy graph needs. Every caller writes the chunk row in the
        same transaction (`_write_chunk`), and `_hydrate` puts the text back on read.
        """
        props = record.get("props") or {}
        if (
            kind == "node"
            and record["label"] == "Chunk"
            and isinstance(props.get("text"), str)
        ):
            record = {
                **record,
                "props": {k: v for k, v in props.items() if k != "text"},
            }
        return record

    def _hydrate(self, record: Record) -> Record:
        """Return a record with Chunk text restored from the `chunks` table."""
        if record.get("label") != "Chunk":
            return record
        props = record.get("props") or {}
        if "text" in props:
            # Written before text was stored once, and kept inline because the
            # two copies disagreed during migration: the record copy wins.
            return record
        row = self.content.execute(
            "SELECT text FROM chunks WHERE node_iri=?",
            (self.node_iri("Chunk", record["id"]).value,),
        ).fetchone()
        if row is not None:
            record["props"] = {**props, "text": row[0]}
        return record

    # ------------------------------------------------------------------ usage
    def _prepare_usage(self) -> None:
        """One row per used node: hits (returned by a command) and reads (opened).

        Never-used nodes have no row; `usage_since` says since when that holds.
        """
        with self.content:
            self.content.execute(
                "CREATE TABLE IF NOT EXISTS usage(h INTEGER PRIMARY KEY, "
                "hits INTEGER NOT NULL DEFAULT 0, reads INTEGER NOT NULL DEFAULT 0, "
                "day INTEGER NOT NULL)"
            )
            if self._meta("usage_since") is None:
                self._set_meta("usage_since", usage_day())

    def record_use(
        self, hits: Iterable[NodeRef] = (), reads: Iterable[NodeRef] = ()
    ) -> None:
        """Count (label, id) pairs a caller returned (hits) or opened (reads).

        Counts are buffered and written in one transaction when the graph closes,
        so a command pays one small write however many items it touched.
        """
        if not self.track_usage:
            return
        for column, items in ((0, hits), (1, reads)):
            for label, identifier in items:
                row = self._usage_buffer.setdefault(
                    usage_key(label, identifier), [0, 0]
                )
                row[column] += 1

    def _usage_halve_at(self) -> int:
        nodes = self.content.execute(
            "SELECT COUNT(*) FROM records WHERE kind='node'"
        ).fetchone()[0]
        return max(USAGE_HALVE_MIN, USAGE_EVENTS_PER_NODE * nodes)

    def _halve_usage(self, steps: int = 1) -> None:
        self.content.execute(
            "UPDATE usage SET hits = hits >> ?, reads = reads >> ?", (steps, steps)
        )
        self.content.execute("DELETE FROM usage WHERE hits = 0 AND reads = 0")

    def _flush_usage(self) -> None:
        if not self._usage_buffer:
            return
        day = usage_day()
        rows = [
            (key, hits, reads, day) for key, (hits, reads) in self._usage_buffer.items()
        ]
        events = sum(hits + reads for _, hits, reads, _ in rows)
        with self.content:
            self.content.executemany(
                "INSERT INTO usage(h, hits, reads, day) VALUES (?,?,?,?) "
                "ON CONFLICT(h) DO UPDATE SET hits = hits + excluded.hits, "
                "reads = reads + excluded.reads, day = excluded.day",
                rows,
            )
            total = self._meta_int("usage_events", 0) + events
            # The threshold is never below USAGE_HALVE_MIN, so the node count it
            # needs is only taken once that floor is reached.
            if total >= USAGE_HALVE_MIN and total >= self._usage_halve_at():
                self._halve_usage()
                generation = self._meta_int("usage_generation", 0) + 1
                self._set_meta("usage_generation", generation)
                total = 0
            self._set_meta("usage_events", total)
        self._usage_buffer.clear()

    def _node_keys(self) -> dict[int, tuple[str, str]]:
        keys = {}
        for (key,) in self.content.execute("SELECT key FROM records WHERE kind='node'"):
            label, identifier = json.loads(key)
            keys[usage_key(label, identifier)] = (label, identifier)
        return keys

    def usage_rows(self) -> list[Record]:
        """Counters of existing nodes as portable rows, sorted by label and ID."""
        keys = self._node_keys()
        rows = []
        for key, hits, reads, day in self.content.execute(
            "SELECT h, hits, reads, day FROM usage"
        ):
            if key in keys:
                label, identifier = keys[key]
                rows.append(
                    {
                        "label": label,
                        "id": identifier,
                        "hits": hits,
                        "reads": reads,
                        "day": day,
                    }
                )
        return sorted(rows, key=lambda row: (row["label"], row["id"]))

    def _usage_meta(self) -> dict[str, int]:
        return {
            "since": self._meta_int("usage_since"),
            "generation": self._meta_int("usage_generation", 0),
        }

    def _merge_usage(
        self, rows: Iterable[Record], incoming: dict[str, int], replace: bool = False
    ) -> int:
        """Merge counters by maximum, so re-importing a package never double counts.

        Two sessions that branched from one package can each lose the other's
        increments; that undercount is the price of idempotent merges.
        """
        with self.content:
            if replace:
                self.content.execute("DELETE FROM usage")
                self._set_meta("usage_generation", incoming["generation"])
                self._set_meta("usage_events", 0)
                self._set_meta("usage_since", incoming["since"])
            local = self._usage_meta()
            if incoming["generation"] > local["generation"]:
                self._halve_usage(incoming["generation"] - local["generation"])
                self._set_meta("usage_generation", incoming["generation"])
                local["generation"] = incoming["generation"]
            shift = local["generation"] - incoming["generation"]
            merged = []
            for row in rows:
                hits, reads = row["hits"] >> shift, row["reads"] >> shift
                if (hits or reads) and self.exists(row["label"], row["id"]):
                    merged.append(
                        (usage_key(row["label"], row["id"]), hits, reads, row["day"])
                    )
            self.content.executemany(
                "INSERT INTO usage(h, hits, reads, day) VALUES (?,?,?,?) "
                "ON CONFLICT(h) DO UPDATE SET hits = max(hits, excluded.hits), "
                "reads = max(reads, excluded.reads), day = max(day, excluded.day)",
                merged,
            )
            self._set_meta("usage_since", min(local["since"], incoming["since"]))
        return len(merged)

    def usage_report(self, top: int = 10) -> Report:
        """Where use concentrates and which stored text nobody touched.

        Reading the report is not use: it records nothing.
        """
        counters = {
            key: (hits, reads, day)
            for key, hits, reads, day in self.content.execute(
                "SELECT h, hits, reads, day FROM usage"
            )
        }
        keys = self._node_keys()
        labels: dict[str, dict[str, int]] = {}
        for key, (label, _) in keys.items():
            entry = labels.setdefault(
                label, {"nodes": 0, "used": 0, "hits": 0, "reads": 0}
            )
            entry["nodes"] += 1
            if key in counters:
                entry["used"] += 1
                entry["hits"] += counters[key][0]
                entry["reads"] += counters[key][1]
        text = {"bytes": 0, "used_bytes": 0, "cold_bytes": 0}
        sources: dict[str, dict[str, Any]] = {}
        documents: dict[str, dict[str, Any]] = {}
        for identifier, repository, path, document, size in self.content.execute(
            "SELECT id, repository, path, document_id, length(CAST(text AS BLOB)) "
            "FROM chunks"
        ):
            used = usage_key("Chunk", identifier) in counters
            text["bytes"] += size
            text["used_bytes" if used else "cold_bytes"] += size
            source = sources.setdefault(
                repository,
                {
                    "source": repository,
                    "chunks": 0,
                    "used_chunks": 0,
                    "text_bytes": 0,
                    "cold_bytes": 0,
                },
            )
            source["chunks"] += 1
            source["used_chunks"] += used
            source["text_bytes"] += size
            source["cold_bytes"] += 0 if used else size
            group = documents.setdefault(
                document,
                {
                    "path": path,
                    "source": repository,
                    "chunks": 0,
                    "text_bytes": 0,
                    "used": False,
                },
            )
            group["chunks"] += 1
            group["text_bytes"] += size
            group["used"] |= used
        hot = sorted(
            (
                {
                    "label": keys[key][0],
                    "id": keys[key][1],
                    "hits": hits,
                    "reads": reads,
                    "last_used": day_iso(day),
                }
                for key, (hits, reads, day) in counters.items()
                if key in keys
            ),
            key=lambda row: (
                -(4 * row["reads"] + row["hits"]),
                row["label"],
                row["id"],
            ),
        )
        cold = sorted(
            (dict(group) for group in documents.values() if not group["used"]),
            key=lambda group: (-group["text_bytes"], group["path"]),
        )
        for group in cold:
            group.pop("used")
        meta = self._usage_meta()
        return {
            "tracking": {
                "enabled": self.track_usage,
                "since": day_iso(meta["since"]),
                "generation": meta["generation"],
                "events_since_halving": self._meta_int("usage_events", 0),
                "halve_at": self._usage_halve_at(),
                "rows": len(counters),
            },
            "labels": dict(sorted(labels.items())),
            "chunk_text": text,
            "sources": sorted(
                sources.values(), key=lambda s: (-s["cold_bytes"], s["source"])
            )[:top],
            "cold_documents": cold[:top],
            "hot": hot[:top],
        }

    # ----------------------------------------------------------------- refresh
    def refresh_source(
        self,
        source: str,
        nodes: Iterable[Record],
        edges: Iterable[Record] = (),
        apply: bool = False,
        superseded_by: str | None = None,
        bookkeeping_rels: Iterable[str] = (),
        on_conflict: str = "incoming",
    ) -> Report:
        """Bring one source up to a fresh ingest without losing cited evidence.

        `load --source` drops everything the source owns, including versions
        that lessons and findings cite. Here a Document or Artifact the fresh
        batch no longer contains is stale: with its chunks it is deleted when no
        evidence edge touches it, and otherwise kept and marked `outdated`. A
        version that reappears loses its marks. Ingester relations and the given
        `bookkeeping_rels` (such as a snapshot's INCLUDES) are not evidence.
        Everything commits in one transaction; without `apply` it is a preview.
        The batch belongs to this one source, so by default its values win over
        stored ones (a newer ingester can move the locators of unchanged text);
        properties the batch does not supply, such as notes' marks, are kept.
        """
        if not isinstance(source, str) or not source:
            raise GraphValidationError("source must be a non-empty string")
        nodes, edges = list(nodes), list(edges)
        for record in nodes + edges:
            owners = self._owners(record)
            if (owners and owners != {source}) or (
                record.get("label") == "Source" and record["id"] != source
            ):
                raise GraphValidationError("refresh batch contains another source")
        ignore = INGESTER_RELS | set(bookkeeping_rels)
        today = day_iso(usage_day())
        stored = {
            (n["label"], n["id"]): n.get("props") or {}
            for n in self._records_raw("node")
        }
        stored_edges = list(self._records_raw("edge"))
        incident: dict[NodeRef, list[Record]] = {}
        chunks_of: dict[NodeRef, list[NodeRef]] = {}
        contained = set()
        for edge in stored_edges:
            src, dst = _ends(edge)
            incident.setdefault(src, []).append(edge)
            incident.setdefault(dst, []).append(edge)
            if edge["rel"] == "HAS_CHUNK":
                chunks_of.setdefault(src, []).append(dst)
            if edge["rel"] == "CONTAINS" and src == ("Source", source):
                contained.add(dst)
        versions = ("Document", "Artifact")
        current = {
            node
            for node, props in stored.items()
            if node[0] in versions
            and (node in contained or self._owners({"props": props}) == {source})
            and not props.get("outdated")
        }
        fresh = {(n["label"], n["id"]) for n in nodes if n["label"] in versions}
        stale = sorted(current - fresh)
        # A record the batch contains again loses its outdated marks.
        revived = sorted(
            (n["label"], n["id"])
            for n in nodes
            if stored.get((n["label"], n["id"]), {}).get("outdated")
        )
        # An unchanged document keeps its ID (it is derived from the file's
        # bytes), but re-chunking it (another extractor or chunk size) yields new
        # chunk IDs: the chunks the batch no longer attaches to it are stale too.
        fresh_chunks: dict[NodeRef, set[NodeRef]] = {}
        for edge in edges:
            if edge["rel"] == "HAS_CHUNK":
                src, dst = _ends(edge)
                fresh_chunks.setdefault(src, set()).add(dst)
        stale_chunks = sorted(
            chunk
            for doc in fresh & current
            for chunk in chunks_of.get(doc, [])
            if chunk not in fresh_chunks.get(doc, set())
            and not stored.get(chunk, {}).get("outdated")
        )
        marked, doomed = [], set()
        for group in [[doc, *chunks_of.get(doc, [])] for doc in stale] + [
            [chunk] for chunk in stale_chunks
        ]:
            if any(e["rel"] not in ignore for m in group for e in incident.get(m, [])):
                marked.extend(group)
            else:
                doomed.update(group)
        orphans = _mention_orphans(doomed, incident)
        doomed |= orphans
        evidence_before = sum(e["rel"] not in ignore for e in stored_edges)
        marks = {"outdated": True, "outdated_since": today}
        if superseded_by is not None:
            marks["superseded_by"] = superseded_by

        def prepare() -> tuple[Removed, Changed]:
            removed: Removed = []
            changed: Changed = []
            for member in sorted(doomed):
                record = self._record("node", list(member))
                if record:
                    self._unput("node", record)
                    removed.append(("node", record))
            for edge in stored_edges:
                if set(_ends(edge)) & doomed:
                    self._unput("edge", edge)
                    removed.append(("edge", edge))
            rewrites = [(member, True) for member in marked] + [
                (member, False) for member in revived
            ]
            for member, mark in rewrites:
                previous = self._record("node", list(member))
                if previous is None or (mark and previous["props"].get("outdated")):
                    continue  # keep the date it first went out of date
                props = {
                    k: v
                    for k, v in previous["props"].items()
                    if mark or k not in ("outdated", "outdated_since", "superseded_by")
                }
                if mark:
                    props.update(marks)
                current_record = {**previous, "props": props}
                if not same_json(current_record, previous):
                    self._put("node", current_record)
                    changed.append(("node", previous, current_record))
            return removed, changed

        result = self.load(
            nodes, edges, dry_run=not apply, on_conflict=on_conflict, _prepare=prepare
        )
        stored_keys = {self._key("edge", e) for e in stored_edges}
        evidence_after = (
            sum(e["rel"] not in ignore for e in self._records_raw("edge"))
            if apply
            else evidence_before
            + sum(
                e["rel"] not in ignore and self._key("edge", e) not in stored_keys
                for e in edges
            )
        )
        return {
            "dry_run": not apply,
            "source": source,
            "fresh": len(fresh),
            "added": len(fresh - set(stored)),
            "unchanged": len(fresh & current),
            "stale": len(stale),
            "stale_chunks": len(stale_chunks),
            "deleted_documents": sum(1 for d in doomed if d[0] in versions),
            "deleted_nodes": len(doomed),
            "marked_outdated": sum(1 for m in marked if m[0] in versions),
            "revived": sum(1 for r in revived if r[0] in versions),
            "orphans_removed": len(orphans),
            "evidence_edges_before": evidence_before,
            (
                "evidence_edges_after" if apply else "projected_evidence_edges_after"
            ): evidence_after,
            "created": result.get("created"),
            "updated": result.get("updated"),
            **({"conflicts": result["conflicts"]} if result.get("conflicts") else {}),
        }

    # -------------------------------------------------------------- compaction
    def store_bytes(self) -> int:
        size = sum(p.stat().st_size for p in self.graph_path.rglob("*") if p.is_file())
        return size + sum(
            p.stat().st_size
            for p in self.content_path.parent.glob(self.content_path.name + "*")
            if p.is_file()
        )

    def _text_overhead(self) -> float:
        """Stored bytes per byte of chunk text: table plus its full-text indexes."""
        text = self.content.execute(
            "SELECT COALESCE(SUM(length(CAST(text AS BLOB))), 0) FROM chunks"
        ).fetchone()[0]
        try:
            stored = self.content.execute(
                "SELECT COALESCE(SUM(pgsize), 0) FROM dbstat WHERE name = 'chunks' "
                "OR name LIKE 'chunks_fts%' OR name LIKE 'locations_fts%'"
            ).fetchone()[0]
        except sqlite3.Error:
            stored = 0
        return stored / text if text and stored else 1.3

    def _keep_value(
        self,
        counters: dict[int, tuple[int, int, int]],
        key: int,
        since: int,
        today: int,
    ) -> float:
        hits, reads, day = counters.get(key, (0, 0, since))
        return (1 + 4 * reads + hits) * math.exp(-(today - day) / USAGE_DECAY_DAYS)

    def _compaction_plan(self, today: int) -> Report:
        nodes = {
            (n["label"], n["id"]): n.get("props") or {}
            for n in self._records_raw("node")
        }
        edges = list(self._records_raw("edge"))
        counters = {
            key: (hits, reads, day)
            for key, hits, reads, day in self.content.execute(
                "SELECT h, hits, reads, day FROM usage"
            )
        }
        since = self._meta_int("usage_since", today)
        memory = {node for node in nodes if node[0] in MEMORY_LABELS}
        evidence = set()
        chunks_of: dict[NodeRef, list[NodeRef]] = {}
        incident: dict[NodeRef, list[Record]] = {}
        for edge in edges:
            src, dst = _ends(edge)
            incident.setdefault(src, []).append(edge)
            incident.setdefault(dst, []).append(edge)
            if edge["rel"] == "HAS_CHUNK" and src[0] == "Document":
                chunks_of.setdefault(src, []).append(dst)
            if edge["rel"] not in INGESTER_RELS:
                evidence |= {
                    end for end in (src, dst) if end[0] in ("Chunk", "Document")
                }
        recent = {
            node
            for node in nodes
            if node[0] in ("Chunk", "Document")
            and counters.get(usage_key(*node), (0, 0, 0))[1]
            and counters[usage_key(*node)][2] >= today - RECENT_READ_DAYS
        }
        protected = memory | evidence | recent
        sizes = {
            row[0]: row[1]
            for row in self.content.execute(
                "SELECT id, length(CAST(text AS BLOB)) FROM chunks"
            )
        }
        overhead = self._text_overhead()
        outdated = {
            node
            for node, props in nodes.items()
            if node[0] == "Document" and props.get("outdated")
        }
        in_outdated = {c for doc in outdated for c in chunks_of.get(doc, [])}
        level1: list[dict[str, Any]] = []
        for (label, identifier), props in nodes.items():
            node = (label, identifier)
            if label != "Chunk" or identifier not in sizes or node in protected:
                continue
            if node in in_outdated:
                continue  # superseded versions are level 2's, as a whole
            saving = sizes[identifier] * overhead
            value = self._keep_value(counters, usage_key(*node), since, today)
            level1.append(
                {
                    "node": node,
                    "bytes": sizes[identifier],
                    "saving": saving,
                    "rank": value / max(saving, 1),
                    "path": props.get("path"),
                    "source": props.get("source") or props.get("repository"),
                }
            )
        level1.sort(key=lambda item: (item["rank"], item["node"]))
        level2: list[dict[str, Any]] = []
        for doc in sorted(outdated):
            group = [doc, *chunks_of.get(doc, [])]
            if any(member in protected for member in group):
                continue
            text = sum(
                sizes.get(member[1], 0) for member in group if member[0] == "Chunk"
            )
            saving = text * overhead + sum(
                len(canonical(nodes.get(m, {}))) for m in group
            )
            value = sum(
                self._keep_value(counters, usage_key(*m), since, today) for m in group
            )
            level2.append(
                {
                    "group": group,
                    "saving": saving,
                    "rank": value / max(saving, 1),
                    "path": nodes[doc].get("path"),
                }
            )
        level2.sort(key=lambda item: (item["rank"], item["group"][0]))
        return {
            "level1": level1,
            "level2": level2,
            "incident": incident,
            "protected": {
                "memory": len(memory),
                "evidence": len(evidence - memory),
                "recent_reads": len(recent - evidence - memory),
            },
        }

    def _records_raw(self, kind: str) -> Iterator[Record]:
        """Records as stored (Chunk text not hydrated): cheap full scans."""
        for row in self.content.execute(
            "SELECT value FROM records WHERE kind=? ORDER BY key", (kind,)
        ):
            yield json.loads(row[0])

    def _lossless_compaction(self) -> None:
        with self.content:
            for table in ("chunks_fts", "node_fts"):
                self.content.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
        self.content.execute("VACUUM")

    def _evict_text(self, chosen: Iterable[Report], today: int) -> None:
        base = self._meta_int("revision")
        changed: Changed = []
        with self.content:
            for item in chosen:
                label, identifier = item["node"]
                previous = self._record("node", [label, identifier])
                if previous is None:
                    raise GraphStateError(
                        f"Chunk {identifier} vanished while compacting"
                    )
                props = {k: v for k, v in previous["props"].items() if k != "text"}
                props["evicted"] = day_iso(today)
                current = {**previous, "props": props}
                self._put("node", current)
                self.content.execute(
                    "DELETE FROM chunks WHERE node_iri=?",
                    (self.node_iri(label, identifier).value,),
                )
                changed.append(("node", previous, current))
            self._set_meta("revision", base + 1)
        self._apply_rdf_delta(base, [], changed)

    def compact(
        self,
        target_bytes: int | None = None,
        target_percent: float | None = None,
        apply: bool = False,
        checkpoint: bool | str | Path = True,
        lossless: bool = True,
        lossless_only: bool = False,
    ) -> Report:
        """Reduce stored size by at least a target; only ever on explicit request.

        Level 0 is lossless (VACUUM, full-text index merge). Level 1 evicts the
        text of the coldest unprotected chunks and keeps a stub with digest and
        locator, so re-ingesting the source restores it. Level 2 drops cold
        superseded (`outdated`) document versions nobody cites. Memory nodes,
        evidence cited by any non-ingester edge, and items read in the last
        RECENT_READ_DAYS are never touched. Items go in order of the least kept
        value per byte saved, and selection stops once the target is reached.
        Without `apply` nothing changes; with it, a checkpoint package is
        exported before the first lossy step unless `checkpoint` is False.
        """
        if (target_bytes is None) == (target_percent is None):
            raise GraphValidationError(
                "compact needs exactly one target: target_bytes or target_percent"
            )
        if (target_bytes is not None and target_bytes <= 0) or (
            target_percent is not None and not 0 < target_percent <= 100
        ):
            raise GraphValidationError(
                "compact target must be positive (percent <= 100)"
            )
        self._flush_usage()
        today = usage_day()
        before = self.store_bytes()
        if target_percent is not None:
            goal = math.ceil(before * target_percent / 100)
        elif target_bytes is not None:
            goal = target_bytes
        page_size = self.content.execute("PRAGMA page_size").fetchone()[0]
        free = self.content.execute("PRAGMA freelist_count").fetchone()[0] * page_size
        levels: list[dict[str, Any]] = [
            {
                "level": 0,
                "action": "vacuum and merge full-text indexes",
                "lossless": True,
                "projected_bytes": free if lossless else 0,
            }
        ]
        remaining = goal
        if lossless:
            if apply:
                self._lossless_compaction()
                levels[0]["saved_bytes"] = before - self.store_bytes()
                remaining -= levels[0]["saved_bytes"]
            else:
                remaining -= free
        plan = None if lossless_only else self._compaction_plan(today)
        chosen1, chosen2 = [], []
        if plan:
            for item in plan["level1"]:
                if remaining <= 0:
                    break
                chosen1.append(item)
                remaining -= item["saving"]
            for item in plan["level2"]:
                if remaining <= 0:
                    break
                chosen2.append(item)
                remaining -= item["saving"]
            sources = Counter(item["source"] or "" for item in chosen1)
            levels.append(
                {
                    "level": 1,
                    "action": "evict text of cold chunks, keep stub",
                    "lossless": False,
                    "chunks": len(chosen1),
                    "text_bytes": sum(item["bytes"] for item in chosen1),
                    "projected_bytes": round(sum(item["saving"] for item in chosen1)),
                    "by_source": dict(sources.most_common(10)),
                    "examples": [
                        item["path"] or item["node"][1] for item in chosen1[:10]
                    ],
                }
            )
            levels.append(
                {
                    "level": 2,
                    "action": "drop cold superseded document versions",
                    "lossless": False,
                    "documents": len(chosen2),
                    "chunks": sum(len(item["group"]) - 1 for item in chosen2),
                    "projected_bytes": round(sum(item["saving"] for item in chosen2)),
                    "examples": [
                        item["path"] or item["group"][0][1] for item in chosen2[:10]
                    ],
                }
            )
        saved_checkpoint = None
        if apply and (chosen1 or chosen2):
            if checkpoint is not False:
                target = (
                    Path(checkpoint)
                    if not isinstance(checkpoint, bool)
                    else self.home
                    / "checkpoints"
                    / (
                        f"{self.name}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
                        + PACKAGE_SUFFIX
                    )
                )
                exported = self.export_package(target)
                saved_checkpoint = {
                    "package": exported["package"],
                    "bytes": exported["bytes"],
                }
            if chosen1:
                self._evict_text(chosen1, today)
            if chosen2 and plan:
                doomed = {member for item in chosen2 for member in item["group"]}
                orphans = _mention_orphans(doomed, plan["incident"])
                self.delete(nodes=sorted(doomed | orphans))
            self.content.execute("VACUUM")
        after = self.store_bytes() if apply else before - (goal - remaining)
        return {
            "dry_run": not apply,
            "before_bytes": before,
            ("after_bytes" if apply else "projected_after_bytes"): after,
            "target_bytes": goal,
            "target_met": before - after >= goal,
            "levels": levels,
            "protected": plan["protected"] if plan else None,
            # Few days of counters means the ranking is mostly by size: say so.
            "usage_days": today - self._meta_int("usage_since", today),
            "checkpoint": saved_checkpoint,
        }

    # ------------------------------------------------------------ consistency
    def _state_stamp(self) -> int | None:
        for quad in self.store.quads_for_pattern(
            None, STATE_REVISION, None, STATE_GRAPH
        ):
            if isinstance(quad.object, ox.Literal):
                return int(quad.object.value)
        return None

    def _stamp_state(self, revision: int | str) -> None:
        self._clear_state_stamp(flush=False)
        self.store.add(
            ox.Quad(STATE_GRAPH, STATE_REVISION, ox.Literal(int(revision)), STATE_GRAPH)
        )

    def _clear_state_stamp(self, flush: bool = True) -> None:
        for quad in list(
            self.store.quads_for_pattern(None, STATE_REVISION, None, STATE_GRAPH)
        ):
            self.store.remove(quad)
        if flush:
            self.store.flush()

    def _state_error(self, revision: str | None, stamp: int | str) -> GraphStateError:
        return GraphStateError(
            f"graph {self.name!r}: its SQLite content (revision {revision or 'none'}) "
            f"is older than its RDF index (revision {stamp}). The content file "
            f"{self.content_path} or its write-ahead log was lost or replaced after a "
            "committed write. Nothing was changed. Move rdf/"
            f"{self.name}.oxi and content/{self.name}.sqlite3* aside and import the "
            "newest exported package; do not rebuild from the index, which has no "
            "chunk text."
        )

    def _check_state(self, stamp: int | None) -> None:
        """Refuse to open a graph whose SQLite store went backwards.

        Opening it anyway would show an empty or partial graph and, on the next
        write, clear the RDF index to match: the one place the facts survived.
        """
        revision = self._meta("revision")
        if stamp is not None and (revision is None or int(revision) < stamp):
            raise self._state_error(revision, stamp)
        if (
            stamp is None
            and revision is not None
            and self._meta("rdf_revision") == revision
            and len(self.store)
            and not self.content.execute("SELECT 1 FROM records LIMIT 1").fetchone()
        ):
            raise self._state_error(revision, "populated, unstamped")

    def _compact_after(self, changed: int) -> None:
        """VACUUM after a write that rewrote a large share of the graph.

        Bulk inserts in key order leave pages part-filled, and deletions leave
        free pages; on the measured corpora a VACUUM after import saved ~5%.
        It is lossless and skipped for the small deltas of everyday work.
        """
        total = self.content.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        if changed >= 1000 and changed * 4 >= total:
            self.content.execute("VACUUM")

    def _triple_count(self) -> int:
        return len(self.store) - (self._state_stamp() is not None)

    def _migrate_records_layout(self) -> bool:
        """Rebuild `records` without a rowid so each key is stored once."""
        sql = self.content.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='records'"
        ).fetchone()[0]
        if "WITHOUT ROWID" in sql.upper():
            return False
        with self.content:
            self.content.executescript(
                """
                CREATE TABLE records_migrated(
                    kind TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                    PRIMARY KEY(kind,key)) WITHOUT ROWID;
                INSERT INTO records_migrated SELECT kind, key, value FROM records;
                DROP TABLE records;
                ALTER TABLE records_migrated RENAME TO records;
                """
            )
        return True

    def _migrate_chunk_text(self) -> bool:
        """Drop the inline copy of Chunk text that earlier versions also stored.

        Only a copy identical to the indexed text is dropped; a disagreeing copy
        stays inline and keeps precedence. The caller VACUUMs once afterwards.
        """
        if self._meta("chunk_text_store") == "chunks":
            return False
        stripped = 0
        with self.content:
            rows = self.content.execute(
                "SELECT key, value FROM records WHERE kind='node' "
                "AND json_extract(value, '$.label')='Chunk' "
                "AND json_type(value, '$.props.text') = 'text'"
            ).fetchall()
            for key, value in rows:
                record = json.loads(value)
                indexed = self.content.execute(
                    "SELECT text FROM chunks WHERE node_iri=?",
                    (self.node_iri("Chunk", record["id"]).value,),
                ).fetchone()
                if indexed is None or indexed[0] != record["props"]["text"]:
                    continue
                self.content.execute(
                    "UPDATE records SET value=? WHERE kind='node' AND key=?",
                    (canonical(self._stored_form("node", record)), key),
                )
                stripped += 1
            self._set_meta("chunk_text_store", "chunks")
        return bool(stripped)

    def _put(self, kind: str, record: Record, key: str | None = None) -> None:
        key = key or self._key(kind, record)
        self.content.execute(
            "INSERT OR REPLACE INTO records VALUES (?,?,?)",
            (kind, key, canonical(self._stored_form(kind, record))),
        )
        if kind == "node":
            self._index_node(key, record)

    def _unput(self, kind: str, record: Record) -> None:
        key = self._key(kind, record)
        self.content.execute("DELETE FROM records WHERE kind=? AND key=?", (kind, key))
        if kind == "node":
            self.content.execute("DELETE FROM node_index WHERE key=?", (key,))
            if record["label"] == "Chunk":
                self.content.execute(
                    "DELETE FROM chunks WHERE node_iri=?",
                    (self.node_iri("Chunk", record["id"]).value,),
                )

    def _prepare_node_index(self) -> None:
        """Full-text index over non-Chunk node properties.

        Chunk text answers "what do the sources say"; lessons, conventions and
        findings live in node properties, and without this index a search could
        never surface them.
        """
        existed = self.content.execute(
            "SELECT 1 FROM sqlite_master WHERE name='node_index'"
        ).fetchone()
        self.content.executescript(
            """
            CREATE TABLE IF NOT EXISTS node_index (
                rowid INTEGER PRIMARY KEY,
                key TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL,
                id TEXT NOT NULL,
                name TEXT NOT NULL,
                text TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS node_index_label ON node_index(label);
            CREATE VIRTUAL TABLE IF NOT EXISTS node_fts USING fts5(
                name, text, content='node_index', content_rowid='rowid',
                tokenize='unicode61'
            );
            """
            + "".join(NODE_TRIGGERS)
        )
        if not existed:
            with self.content:
                for row in self.content.execute(
                    "SELECT key, value FROM records WHERE kind='node'"
                ).fetchall():
                    self._index_node(row[0], json.loads(row[1]))
        self.content.commit()

    def _index_node(self, key: str, record: Record) -> None:
        # The label is part of the key, so a Chunk key never has an index row.
        if record["label"] == "Chunk":
            return
        name = re.sub(r"[^\w]+", " ", f"{record['label']} {record['id']}").strip()
        text = "\n".join(_strings(record.get("props") or {}))
        # One upsert instead of DELETE + INSERT: the update trigger keeps the
        # full-text index in step, and a DELETE probe per node was slow.
        self.content.execute(
            "INSERT INTO node_index(key, label, id, name, text) VALUES (?,?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET name=excluded.name, text=excluded.text",
            (key, record["label"], record["id"], name, text),
        )

    def _label_rows(self, label: str, column: str) -> sqlite3.Cursor:
        """`column` of every node with this label, in key order.

        A node key is the canonical JSON of [label, id], and labels are safe
        names, so every key of a label starts with `["Label",`: a primary-key
        range scan instead of parsing the JSON of every record.
        """
        return self.content.execute(
            f"SELECT {column} FROM records WHERE kind='node' AND key > ? AND key < ? "
            "ORDER BY key",
            (f'["{label}",', f'["{label}"-'),
        )

    def _record(self, kind: str, key: list[str]) -> Record | None:
        row = self.content.execute(
            "SELECT value FROM records WHERE kind=? AND key=?", (kind, canonical(key))
        ).fetchone()
        return self._hydrate(json.loads(row[0])) if row else None

    def _records(self, kind: str) -> Iterator[Record]:
        return map(self._hydrate, self._records_raw(kind))

    def _ensure_rdf(self, clock: _Clock | None = None) -> None:
        """Rebuild the RDF index from SQLite unless it reflects the revision.

        SQLite records are authoritative. The rebuild bulk-loads
        RDF_CHUNK_RECORDS records per step, in key order, and commits a cursor
        to SQLite after each step: an interrupted rebuild resumes there on the
        next open, before a query can observe it. Adding a quad twice is
        harmless, so a step cut short is simply repeated.
        """
        revision = str(self._meta_int("revision"))
        if self._meta("rdf_revision") == revision:
            return
        clock = clock or _Clock(self.name)
        cursor = json.loads(self._meta("rdf_cursor") or "null")
        if not cursor or cursor.get("revision") != revision:
            self.store.clear()
            self.store.flush()
            cursor = {"revision": revision, "kind": "node", "key": ""}
            with self.content:
                self._set_meta("rdf_cursor", json.dumps(cursor))
        count = "SELECT COUNT(*) FROM records WHERE kind=? AND key<=?"
        done = self.content.execute(count, ("node", cursor["key"])).fetchone()[0]
        if cursor["kind"] == "edge":
            done = self.content.execute(
                "SELECT COUNT(*) FROM records WHERE kind='node'"
            ).fetchone()[0]
            done += self.content.execute(count, ("edge", cursor["key"])).fetchone()[0]
        total = self.content.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        clock.begin("rdf", total, done)
        for kind in ("node", "edge"):
            if kind == "node" and cursor["kind"] == "edge":
                continue
            last = cursor["key"] if cursor["kind"] == kind else ""
            while True:
                rows = self.content.execute(
                    "SELECT key, value FROM records WHERE kind=? AND key>? "
                    "ORDER BY key LIMIT ?",
                    (kind, last, RDF_CHUNK_RECORDS),
                ).fetchall()
                if not rows:
                    break
                with clock.unit():
                    self._rdf_chunk(kind, rows)
                    last = rows[-1][0]
                    with self.content:
                        self._set_meta(
                            "rdf_cursor",
                            json.dumps(
                                {"revision": revision, "kind": kind, "key": last}
                            ),
                        )
                done += len(rows)
                clock.advance(done)
        self._stamp_state(revision)
        self.store.flush()
        with self.content:
            self._set_meta("rdf_revision", revision)
            self.content.execute("DELETE FROM metadata WHERE key='rdf_cursor'")
        clock.finish()

    def _rdf_chunk(self, kind: str, rows: Iterable[tuple[str, str]]) -> None:
        """Bulk-load the quads of stored (key, value) rows and make them durable."""
        self.store.bulk_extend(
            quad
            for _key, value in rows
            for quad in self._record_quads(kind, json.loads(value))
        )
        self.store.flush()

    def _term(self, name: str) -> ox.NamedNode:
        """`ns + name` as an IRI; the few distinct names repeat on every record."""
        term = self._term_cache.get(name)
        if term is None:
            term = self._term_cache[name] = ox.NamedNode(self.ns + name)
        return term

    def _record_quads(self, kind: str, record: Record) -> Iterator[ox.Quad]:
        """The quads one neutral record contributes. Distinct records never share a
        quad, which is what makes removing a record's quads safe on its own."""
        if kind == "node":
            subject = self.node_iri(record["label"], record["id"])
            yield ox.Quad(subject, RDF_TYPE, self._term(record["label"]))
            yield ox.Quad(subject, self._term("id"), ox.Literal(record["id"]))
            for prop, value in record.get("props", {}).items():
                if record["label"] == "Chunk" and prop == "text":
                    continue
                yield ox.Quad(subject, self._term(prop), literal(value))
            return
        subject = self.node_iri(record["src_label"], record["src"])
        predicate = self._term(record["rel"])
        obj = self.node_iri(record["dst_label"], record["dst"])
        yield ox.Quad(subject, predicate, obj)
        if record.get("props"):
            fact = self.edge_iri(record)
            for key, value in (
                ("_subject", subject),
                ("_predicate", predicate),
                ("_object", obj),
            ):
                yield ox.Quad(fact, self._term(key), value)
            for prop, value in record["props"].items():
                yield ox.Quad(fact, self._term("_edge_prop_" + prop), literal(value))

    def _apply_rdf_delta(
        self, base_revision: int, removed: Removed, changed: Changed
    ) -> None:
        """Bring the RDF index forward by the records this write actually touched.

        A full rebuild after every write makes the cost of adding one fact
        proportional to the whole graph, which is what turns "note what I just
        learned" into an unusable operation on a large corpus. The rebuild stays
        as the recovery path: if the index was already behind, or this delta does
        not complete, `rdf_revision` is left stale and the next open rebuilds.
        """
        if self._meta("rdf_revision") != str(base_revision):
            return self._ensure_rdf()
        total = self.content.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        # Removing and adding quads one record at a time beats a rebuild only while
        # the change is small. Past that, the bulk load is cheaper, so a large
        # ingest still pays rebuild cost once instead of paying delta cost per record.
        if (len(removed) + len(changed)) * RDF_DELTA_RATIO > total:
            return self._ensure_rdf()
        self._apply_quads(removed, changed)
        self._stamp_state(self._meta_int("revision"))
        self.store.flush()
        with self.content:
            self._set_meta("rdf_revision", self._meta("revision"))

    def _apply_quads(self, removed: Removed, changed: Changed) -> None:
        """Replace the quads of removed and changed records; stamps nothing."""
        for kind, record in removed:
            for quad in self._record_quads(kind, record):
                self.store.remove(quad)
        for kind, previous, incoming in changed:
            if previous is not None:
                for quad in self._record_quads(kind, previous):
                    self.store.remove(quad)
            self.store.extend(list(self._record_quads(kind, incoming)))

    # ----------------------------------------------------------------- storage
    @property
    def prefixes(self) -> str:
        return (
            f"PREFIX kg: <{self.ns}>\n"
            "PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>\n"
            "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>\n"
        )

    def _prepare_content(self) -> None:
        self.content.executescript(
            """
            -- A rollback journal, not WAL: one process holds the graph at a time,
            -- so WAL buys no concurrency, and with WAL a committed write lived
            -- only in the -wal file until a checkpoint. A killed process plus a
            -- lost -wal file reopened the graph empty (reported twice).
            PRAGMA journal_mode=DELETE;
            -- Record rows run to ~1 KB; at 4 KiB pages a key-ordered table spills
            -- them to half-empty overflow pages. Applies to new files; existing
            -- ones adopt it at their next migration VACUUM.
            PRAGMA page_size=16384;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS chunks (
                rowid INTEGER PRIMARY KEY,
                node_iri TEXT NOT NULL UNIQUE,
                id TEXT NOT NULL,
                repository TEXT NOT NULL DEFAULT '',
                path TEXT NOT NULL DEFAULT '',
                document_id TEXT NOT NULL,
                heading TEXT NOT NULL DEFAULT '',
                text TEXT NOT NULL,
                start_line INTEGER,
                end_line INTEGER,
                sha256 TEXT NOT NULL,
                loc TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS chunks_document ON chunks(document_id);
            CREATE INDEX IF NOT EXISTS chunks_repository ON chunks(repository);
            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                heading, text, content='chunks', content_rowid='rowid', tokenize='unicode61'
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS locations_fts USING fts5(
                loc, tokenize='unicode61'
            );
            """
        )
        self._migrate_content()
        # Triggers keep both indexes in step with single-row writes. Without them
        # every merge had to rebuild the whole index, which turns "add one fact to
        # the graph" into work proportional to the entire corpus.
        self.content.executescript("".join(CHUNK_TRIGGERS))
        self.content.commit()

    def _migrate_content(self) -> None:
        """Bring a graph written by an earlier version up to the current schema."""
        columns = {
            row["name"] for row in self.content.execute("PRAGMA table_info(chunks)")
        }
        if "loc" in columns:
            return
        with self.content:
            self.content.execute(
                "ALTER TABLE chunks ADD COLUMN loc TEXT NOT NULL DEFAULT ''"
            )
            self.content.executemany(
                "UPDATE chunks SET loc = ? WHERE rowid = ?",
                [
                    (self._location_text(row["path"], row["heading"]), row["rowid"])
                    for row in self.content.execute(
                        "SELECT rowid, path, heading FROM chunks"
                    )
                ],
            )
            self.content.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            self.content.execute("DELETE FROM locations_fts")
            self.content.executemany(
                "INSERT INTO locations_fts(rowid, loc) VALUES (?,?)",
                [
                    (row["rowid"], row["loc"])
                    for row in self.content.execute("SELECT rowid, loc FROM chunks")
                ],
            )

    def node_iri(self, label: str, identifier: str) -> ox.NamedNode:
        # Edges name their endpoints again and again; percent-encoding each
        # occurrence anew was a visible share of an import.
        cache = self._iri_cache
        key = (label, identifier)
        iri = cache.get(key)
        if iri is None:
            if len(cache) >= 1 << 18:
                cache.clear()
            iri = cache[key] = ox.NamedNode(
                f"{self.ns}{label}/{quote(str(identifier), safe='')}"
            )
        return iri

    def edge_iri(self, edge: Record) -> ox.NamedNode:
        identity = {
            key: edge[key] for key in ("rel", "src_label", "src", "dst_label", "dst")
        }
        digest = hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return ox.NamedNode(f"{self.ns}_edge/{digest}")

    def iri(self, label: str, identifier: str) -> str:
        return f"<{self.node_iri(label, identifier).value}>"

    def decode(self, iri: ox.NamedNode | str) -> str:
        value = iri.value if hasattr(iri, "value") else str(iri).strip("<>")
        return unquote(value.rsplit("/", 1)[-1])

    def exists(self, label: str, identifier: str) -> bool:
        return (
            self.content.execute(
                "SELECT 1 FROM records WHERE kind='node' AND key=?",
                (canonical([label, identifier]),),
            ).fetchone()
            is not None
        )

    # ------------------------------------------------------------------- write
    @staticmethod
    def _owners(record: Record) -> set[str]:
        props = record.get("props", {})
        return {
            props[k]
            for k in ("source", "repository")
            if isinstance(props.get(k), str) and props[k]
        }

    def clear(self) -> Report:
        return self.load([], [], replace=True)

    def _drop_source(self, source: str) -> Report:
        removed = set()
        removed_records = []
        # Removed records only feed the RDF delta, which never needs chunk text.
        for node in list(self._records_raw("node")):
            if self._owners(node) == {source} or (
                node["label"] == "Source" and node["id"] == source
            ):
                removed.add((node["label"], node["id"]))
                removed_records.append(("node", node))
                self._unput("node", node)
        edges_removed = facts_removed = 0
        for edge in list(self._records_raw("edge")):
            if set(_ends(edge)) & removed or self._owners(edge) == {source}:
                self._unput("edge", edge)
                removed_records.append(("edge", edge))
                edges_removed += 1
                facts_removed += bool(edge.get("props"))
        return {
            "source": source,
            "subjects_removed": len(removed),
            "edges_removed": edges_removed,
            "edge_facts_removed": facts_removed,
            "removed_records": removed_records,
        }

    @staticmethod
    def _report(result: Report) -> Report:
        return {key: value for key, value in result.items() if key != "removed_records"}

    def drop_source(self, source: str) -> Report:
        if not isinstance(source, str) or not source:
            raise GraphValidationError("source must be a non-empty string")
        base = self._meta_int("revision")
        with self.content:
            result = self._drop_source(source)
            self._set_meta("revision", base + 1)
        self._apply_rdf_delta(base, result["removed_records"], [])
        self._compact_after(len(result["removed_records"]))
        return self._report(result)

    def load(
        self,
        nodes: Iterable[Json],
        edges: Iterable[Json],
        replace: bool = False,
        source: str | None = None,
        on_conflict: str = "error",
        dry_run: bool = False,
        _prepare: Callable[[], tuple[Removed, Changed]] | None = None,
    ) -> Report:
        """Commit a complete additive batch; conflicting fields require an explicit policy.

        Source refresh and replacement are explicit destructive operations. The
        records and FTS changes commit together; RDF is a recoverable derived index.
        With dry_run, the whole batch runs inside the transaction and is rolled
        back: the report says what would be created or updated and lists every
        conflict instead of raising.
        """
        if on_conflict not in {"error", "incoming"}:
            raise GraphValidationError("on_conflict must be error or incoming")
        if replace and source is not None:
            raise GraphValidationError("replace and source are mutually exclusive")
        if source is not None and (not isinstance(source, str) or not source):
            raise GraphValidationError("source must be a non-empty string")
        nodes, edges = list(nodes), list(edges)
        # Validate all field types before destructive operations. When a source
        # deletion or `_prepare` changes the store first, endpoints are checked
        # again inside the same rollbackable transaction.
        validation = validate_graph(
            nodes, edges, resolve=self.exists if not replace else None
        )
        # Private copies, normalized once. Canonical output has no duplicate
        # keys or non-finite numbers, so the fast parser is enough here.
        nodes = json.loads(canonical(nodes))
        edges = json.loads(canonical(edges))
        _seal_chunks(nodes)
        if source is not None:
            for record in nodes + edges:
                owners = self._owners(record)
                if owners and owners != {source}:
                    raise GraphValidationError(
                        "source refresh batch contains another source"
                    )
                if record.get("label") == "Source" and record["id"] != source:
                    raise GraphValidationError(
                        "source refresh batch contains another Source"
                    )
        base_revision = self._meta_int("revision")
        try:
            report = self._load_transaction(
                nodes,
                edges,
                replace,
                source,
                on_conflict,
                dry_run,
                _prepare,
                validation,
            )
        except _DryRun as preview:
            return preview.report
        (
            written,
            changed,
            created,
            updated,
            removed_records,
            changed_records,
            validation,
        ) = report
        if replace:
            # Everything is new, so a bulk rebuild beats a quad-by-quad delta.
            self._ensure_rdf()
        elif changed:
            self._apply_rdf_delta(base_revision, removed_records, changed_records)
        self._compact_after(changed)
        return self._summary(
            validation, _load_mode(replace, source), created, updated, written
        )

    def _load_transaction(
        self,
        nodes: list[Record],
        edges: list[Record],
        replace: bool,
        source: str | None,
        on_conflict: str,
        dry_run: bool,
        prepare: Callable[[], tuple[Removed, Changed]] | None = None,
        validation: Report | None = None,
    ) -> tuple[int, int, int, int, Removed, Changed, Report]:
        written = changed = created = updated = 0
        removed_records = []
        changed_records = []
        base_revision = self._meta_int("revision")
        with self.content:
            if replace:
                changed += self.content.execute(
                    "SELECT COUNT(*) FROM records"
                ).fetchone()[0]
                self.content.execute("DELETE FROM records")
                self.content.execute("DELETE FROM chunks")
                self.content.execute("DELETE FROM node_index")
            elif source is not None:
                dropped = self._drop_source(source)
                removed_records = dropped["removed_records"]
                changed += dropped["subjects_removed"] + dropped["edges_removed"]
            if prepare is not None:
                # Runs inside this transaction, so its removals and rewrites
                # commit (or roll back, or preview) together with the batch.
                extra_removed, extra_changed = prepare()
                removed_records = [*removed_records, *extra_removed]
                changed_records.extend(extra_changed)
                changed += len(extra_removed) + len(extra_changed)
            if validation is None or source is not None or prepare is not None:
                validation = validate_graph(
                    nodes, edges, resolve=self.exists if not replace else None
                )
            bulk = self._bulk_index_begin(len(nodes), replace)
            changed_before = changed
            conflicts: list[Conflict] = []
            for kind, records in (("node", nodes), ("edge", edges)):
                made, renewed, chunks = self._merge_records(
                    kind, records, on_conflict, conflicts, changed_records
                )
                created += made
                updated += renewed
                written += chunks
                changed += made + renewed
            if dry_run:
                raise _DryRun(
                    {
                        **validation,
                        "dry_run": True,
                        "mode": _load_mode(replace, source),
                        "created": created,
                        "updated": updated,
                        "removed": len(removed_records),
                        "conflicts": [
                            {
                                "kind": kind,
                                "key": key,
                                "field": prop,
                                "stored": current,
                                "incoming": value,
                            }
                            for kind, key, prop, current, value in conflicts
                        ],
                    }
                )
            if conflicts:
                raise GraphValidationError(conflict_message(conflicts))
            if bulk:
                self._bulk_index_end(rebuild=changed > changed_before)
            if changed:
                self._set_meta("revision", base_revision + 1)
        return (
            written,
            changed,
            created,
            updated,
            removed_records,
            changed_records,
            validation,
        )

    def _merge_records(
        self,
        kind: str,
        records: Iterable[Record],
        on_conflict: str,
        conflicts: list[Conflict] | _Conflicts,
        changed_records: Changed | None,
    ) -> tuple[int, int, int]:
        """Merge records of one kind inside the caller's open transaction.

        Conflicting fields are appended to `conflicts` and left as stored; the
        caller decides whether to raise. `changed_records` collects
        (kind, previous, incoming) for the RDF delta unless it is None.
        Returns (created, updated, chunks written).
        """
        created = updated = written = 0
        for incoming in records:
            key = self._key(kind, incoming)
            row = self.content.execute(
                "SELECT value FROM records WHERE kind=? AND key=?", (kind, key)
            ).fetchone()
            previous = self._hydrate(json.loads(row[0])) if row else None
            props = dict(previous.get("props", {})) if previous else {}
            for prop, value in (incoming.get("props") or {}).items():
                merged: Json = _merge_set_prop(
                    kind, incoming, prop, props.get(prop), value
                )
                if merged is None and on_conflict == "error":
                    merged = _merge_pin(prop, props.get(prop), value)
                if merged is not None:
                    props[prop] = merged
                    continue
                if (
                    prop in props
                    and not same_json(props[prop], value)
                    and on_conflict == "error"
                ):
                    # Collect every conflict before aborting: fixing a
                    # large merge one field per attempt is hopeless.
                    conflicts.append((kind, key, prop, props[prop], value))
                    continue
                props[prop] = value
            if (
                kind == "node"
                and incoming["label"] == "Chunk"
                and "text" in (incoming.get("props") or {})
                and "evicted" not in (incoming.get("props") or {})
            ):
                # Re-ingesting the text restores a chunk `compact` evicted.
                props.pop("evicted", None)
            if props or kind == "node" or "props" in incoming:
                incoming["props"] = props
            if previous and same_json(previous, incoming):
                continue
            created += previous is None
            updated += previous is not None
            self._put(kind, incoming, key)
            if changed_records is not None:
                changed_records.append((kind, previous, incoming))
            if kind == "node" and incoming["label"] == "Chunk":
                self._write_chunk(incoming)
                written += 1
        return created, updated, written

    def _bulk_index_begin(self, incoming: int, replace: bool) -> bool:
        """Drop the full-text triggers for a large write; see `_bulk_index_end`.

        Indexing row by row costs about four times a single rebuild per chunk,
        so a batch that is large next to the graph rebuilds once instead. The
        DROP runs inside the caller's transaction: a rollback, a conflict or a
        dry run brings the triggers back with everything else.
        """
        if not replace:
            if incoming < BULK_INDEX_MIN:
                return False
            existing = self.content.execute(
                "SELECT COUNT(*) FROM records WHERE kind='node'"
            ).fetchone()[0]
            if incoming * RDF_DELTA_RATIO <= existing:
                return False
        if not self.content.in_transaction:
            self.content.execute("BEGIN")
        for name in FTS_TRIGGER_NAMES:
            self.content.execute(f"DROP TRIGGER IF EXISTS {name}")
        return True

    def _bulk_index_end(self, rebuild: bool = True) -> None:
        """Rebuild all full-text indexes from their tables, then restore triggers.

        Without writes since `_bulk_index_begin` the indexes are still current.
        """
        if rebuild:
            self.content.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            self.content.execute("DELETE FROM locations_fts")
            self.content.execute(
                "INSERT INTO locations_fts(rowid, loc) SELECT rowid, loc FROM chunks"
            )
            self.content.execute("INSERT INTO node_fts(node_fts) VALUES('rebuild')")
        for sql in CHUNK_TRIGGERS + NODE_TRIGGERS:
            self.content.execute(sql)

    def _rebuild_fts(self, clock: _Clock) -> None:
        """`_bulk_index_end`'s rebuild in committed steps, for a staged import.

        Each step indexes FTS_CHUNK_ROWS rows by rowid and commits its cursor
        with them, so a killed or stopped rebuild resumes after the last step.
        Measured as fast as one 'rebuild'. Only for a disposable stage: a load
        must index inside its own single transaction.
        """
        cursor = json.loads(self._meta("fts_cursor") or "null")
        if cursor is None:
            with self.content:
                self.content.execute(
                    "INSERT INTO chunks_fts(chunks_fts) VALUES('delete-all')"
                )
                self.content.execute("DELETE FROM locations_fts")
                self.content.execute(
                    "INSERT INTO node_fts(node_fts) VALUES('delete-all')"
                )
                cursor = {"table": "chunks", "rowid": 0}
                self._set_meta("fts_cursor", json.dumps(cursor))
        tables = ("chunks", "node_index")
        counts = {
            table: self.content.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in tables
        }
        position = tables.index(cursor["table"])
        done = sum(counts[table] for table in tables[:position])
        done += self.content.execute(
            f"SELECT COUNT(*) FROM {cursor['table']} WHERE rowid<=?",
            (cursor["rowid"],),
        ).fetchone()[0]
        clock.begin("index", sum(counts.values()), done)
        for table in tables[position:]:
            last = cursor["rowid"] if table == cursor["table"] else 0
            while True:
                upper, rows = self.content.execute(
                    f"SELECT MAX(rowid), COUNT(*) FROM (SELECT rowid FROM {table} "
                    "WHERE rowid>? ORDER BY rowid LIMIT ?)",
                    (last, FTS_CHUNK_ROWS),
                ).fetchone()
                if not rows:
                    break
                with clock.unit(), self.content:
                    self._fts_chunk(table, last, upper)
                    self._set_meta(
                        "fts_cursor", json.dumps({"table": table, "rowid": upper})
                    )
                last = upper
                done += rows
                clock.advance(done)
        clock.finish()

    def _fts_chunk(self, table: str, low: int, high: int) -> None:
        """Index rows low < rowid <= high of `table` in the caller's transaction."""
        span = (low, high)
        if table == "chunks":
            self.content.execute(
                "INSERT INTO chunks_fts(rowid, heading, text) SELECT rowid, heading, "
                "text FROM chunks WHERE rowid>? AND rowid<=?",
                span,
            )
            self.content.execute(
                "INSERT INTO locations_fts(rowid, loc) SELECT rowid, loc FROM chunks "
                "WHERE rowid>? AND rowid<=?",
                span,
            )
        else:
            self.content.execute(
                "INSERT INTO node_fts(rowid, name, text) SELECT rowid, name, text "
                "FROM node_index WHERE rowid>? AND rowid<=?",
                span,
            )

    def _write_chunk(self, node: Record) -> None:
        props = node.get("props", {})
        subject = self.node_iri("Chunk", node["id"]).value
        self.content.execute("DELETE FROM chunks WHERE node_iri=?", (subject,))
        if "text" not in props:
            return
        text = props["text"]
        repository = props.get("repository") or props.get("source") or ""
        path = props.get("path") or node["id"]
        # Sources, documents and revisions are independent identity dimensions.
        document_id = canonical(
            [
                repository,
                props.get("source"),
                props.get("document_id") or path,
                props.get("revision"),
                props.get("document_sha256"),
            ]
        )
        self.content.execute(
            """INSERT INTO chunks
            (node_iri,id,repository,path,document_id,heading,text,start_line,end_line,sha256,loc)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                subject,
                node["id"],
                repository,
                path,
                document_id,
                props.get("heading", ""),
                text,
                props.get("start_line"),
                props.get("end_line"),
                hashlib.sha256(text.encode()).hexdigest(),
                self._location_text(path, props.get("heading", "")),
            ),
        )

    @staticmethod
    def _location_text(path: str, heading: str) -> str:
        return re.sub(r"[^\w]+", " ", f"{path or ''} {heading or ''}").strip()

    # ---------------------------------------------------------------- transfer
    def _legacy_records(self) -> tuple[list[Record], list[Record]]:
        """Rebuild the neutral node and edge records from the two stores."""
        types: dict[str, str] = {}
        for subject, _, obj, _ in self.store.quads_for_pattern(None, RDF_TYPE, None):
            if obj.value.startswith(self.ns):
                types[subject.value] = obj.value.removeprefix(self.ns)

        nodes: dict[str, Record] = {}
        edges: dict[tuple[str, str, str], Record] = {}
        fact_props: dict[str, Props] = {}
        fact_parts: dict[str, dict[str, str]] = {}
        edge_prefix = self.ns + "_edge_prop_"

        for subject, predicate, obj, _ in self.store.quads_for_pattern(
            None, None, None
        ):
            if predicate == RDF_TYPE or not predicate.value.startswith(self.ns):
                continue
            name = predicate.value.removeprefix(self.ns)
            if subject.value.startswith(self.ns + "_edge/"):
                if name in {"_subject", "_predicate", "_object"}:
                    fact_parts.setdefault(subject.value, {})[name] = obj.value
                elif predicate.value.startswith(edge_prefix):
                    fact_props.setdefault(subject.value, {})[
                        predicate.value.removeprefix(edge_prefix)
                    ] = _term_value(obj)
                continue
            label = types.get(subject.value)
            if label is None:
                continue
            if isinstance(obj, ox.NamedNode):
                other = types.get(obj.value)
                if other is None:
                    continue
                edges[(name, subject.value, obj.value)] = {
                    "rel": name,
                    "src_label": label,
                    "src": self.decode(subject),
                    "dst_label": other,
                    "dst": self.decode(obj),
                }
                continue
            record = nodes.setdefault(
                subject.value, {"label": label, "id": self.decode(subject), "props": {}}
            )
            if name != "id":
                record["props"][name] = _term_value(obj)

        for subject, label in types.items():
            nodes.setdefault(
                subject, {"label": label, "id": self.decode(subject), "props": {}}
            )
        for row in self.content.execute("SELECT node_iri, text FROM chunks"):
            if row["node_iri"] in nodes:
                nodes[row["node_iri"]]["props"]["text"] = row["text"]

        for fact, parts in fact_parts.items():
            props = fact_props.get(fact)
            if not props or len(parts) != 3:
                continue
            key = (
                parts["_predicate"].removeprefix(self.ns),
                parts["_subject"],
                parts["_object"],
            )
            if key in edges:
                edges[key]["props"] = props

        node_list = sorted(nodes.values(), key=lambda r: (r["label"], r["id"]))
        edge_list = sorted(
            edges.values(),
            key=lambda r: (
                r["rel"],
                r["src_label"],
                r["src"],
                r["dst_label"],
                r["dst"],
            ),
        )
        return node_list, edge_list

    def export_records(self) -> tuple[list[Record], list[Record]]:
        return list(self._records("node")), list(self._records("edge"))

    def _record_lines(self, kind: str) -> Iterator[str]:
        """Canonical JSON of every record, as `export_records` would serialize it.

        Stored rows already are that canonical text. Only a Chunk whose text
        lives in the chunks table is parsed and gets its text back, by one
        indexed lookup, so export holds one record at a time, not every text.
        """
        for key, value in self.content.execute(
            "SELECT key, value FROM records WHERE kind=? ORDER BY key", (kind,)
        ):
            if kind == "node" and key.startswith('["Chunk",'):
                record = json.loads(value)
                if "text" not in (record.get("props") or {}):
                    value = canonical(self._hydrate(record))
            yield value

    def export_package(
        self,
        path: str | Path,
        max_bytes: int = MAX_PACKAGE_BYTES,
        raw_roots: Iterable[str | Path] = (),
        blobs: bool = True,
        large_bytes: int = LARGE_BLOB_BYTES,
        include_large: bool = False,
        usage: bool = True,
    ) -> Report:
        """Atomically export portable neutral records in a ZIP container.

        Referenced raw files are carried alongside the records as a
        content-addressed object store under blobs/, so an import can restore
        the evidence that Artifact records only point at. Records stream into
        the archive; the manifest, which needs their counts and digests, comes
        last.
        """
        path = Path(path)
        if not path.name.endswith(PACKAGE_SUFFIX):
            path = path.with_name(path.name + PACKAGE_SUFFIX)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Only Artifact records point at raw bytes.
        artifacts = [json.loads(v) for (v,) in self._label_rows("Artifact", "value")]
        found = (
            resolve_blobs(
                artifacts,
                raw_roots,
                large_bytes=large_bytes,
                include_large=include_large,
                stores=[self.blob_path],
            )
            if blobs
            else {"blobs": {}, "missing": [], "changed": [], "oversized": []}
        )
        # Sizes only: bytes are streamed into the archive one blob at a time.
        stored = {
            digest: source.stat().st_size
            for digest, source in sorted(found["blobs"].items())
        }
        self._flush_usage()  # this process's own use belongs in the package too
        usage_rows = self.usage_rows() if usage else []
        members = {
            "nodes.jsonl": self._record_lines("node"),
            "edges.jsonl": self._record_lines("edge"),
        }
        if usage_rows:
            members[USAGE_MEMBER] = map(canonical, usage_rows)

        def counted(
            kind: str,
        ) -> dict[str, int]:  # the first key element is the label or relation
            rows = self.content.execute(
                "SELECT json_extract(key, '$[0]'), COUNT(*) FROM records "
                "WHERE kind=? GROUP BY 1",
                (kind,),
            )
            return dict(sorted((name, count) for name, count in rows))

        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "w+b") as stream:
                with zipfile.ZipFile(
                    stream, "w", zipfile.ZIP_DEFLATED, compresslevel=6
                ) as archive:
                    written = {
                        name: _write_member(archive, name, lines)
                        for name, lines in members.items()
                    }
                    manifest = {
                        "format": PACKAGE_FORMAT,
                        "version": PACKAGE_VERSION if usage_rows else 3,
                        "graph": self.name,
                        "namespace": self.ns,
                        "exported_at": datetime.now(timezone.utc).isoformat(
                            timespec="seconds"
                        ),
                        "counts": {
                            "nodes": written["nodes.jsonl"][0],
                            "edges": written["edges.jsonl"][0],
                        },
                        "labels": counted("node"),
                        "rels": counted("edge"),
                        "sources": self.sources(),
                        "members": {
                            name: {"bytes": size, "sha256": digest}
                            for name, (_lines, size, digest) in written.items()
                        },
                        "blobs": dict(stored),
                    }
                    if usage_rows:
                        manifest["usage"] = {
                            **self._usage_meta(),
                            "rows": len(usage_rows),
                        }
                    data = canonical(manifest).encode("utf-8")
                    size = (
                        len(data)
                        + sum(size for _n, size, _d in written.values())
                        + sum(stored.values())
                    )
                    if size > max_bytes:
                        raise PackageTooLargeError(
                            size,
                            max_bytes,
                            hint="Shard the corpus or drop blobs with --no-blobs; "
                            "otherwise ",
                        )
                    archive.writestr("manifest.json", data)
                    for digest, source in sorted(found["blobs"].items()):
                        with (
                            source.open("rb") as raw,
                            archive.open(
                                BLOB_PREFIX + digest, "w", force_zip64=True
                            ) as member,
                        ):
                            # Re-hash while copying: a file edited after it was
                            # resolved must not be packed under the old digest.
                            _copy_verified(raw, member, digest)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return {
            **manifest,
            "package": str(path),
            "bytes": path.stat().st_size,
            "blobs": {
                "stored": len(stored),
                "bytes": sum(stored.values()),
                "missing": found["missing"],
                "changed": found["changed"],
                "oversized": found["oversized"],
            },
        }

    @staticmethod
    def read_package(
        path: str | Path, max_bytes: int = MAX_PACKAGE_BYTES
    ) -> tuple[dict[str, Any], list[Record], list[Record]]:
        """Validate a package and load it into memory.

        Returns (manifest, nodes, edges); `check_package` validates without
        holding the records.
        """
        manifest, nodes, edges, _usage_rows = KG._read_package(path, max_bytes)
        return manifest, nodes, edges

    @staticmethod
    def _read_package(
        path: str | Path, max_bytes: int
    ) -> tuple[dict[str, Any], list[Record], list[Record], list[Record]]:
        """`read_package` plus the usage rows."""
        with (
            _PackageStream(path, max_bytes) as package,
            _scanned(package, collect=True) as (_index, scan),
        ):
            nodes, edges, usage_rows = scan["records"]
            return package.manifest, nodes, edges, usage_rows

    @staticmethod
    def check_package(
        path: str | Path, max_bytes: int = MAX_PACKAGE_BYTES
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Validate a package in bounded memory; returns (manifest, record counts)."""
        with _PackageStream(path, max_bytes) as package, _scanned(package) as (_, scan):
            counts = {key: scan[key] for key in ("nodes", "edges", "usage_rows")}
            return package.manifest, counts

    def _summary(
        self, validation: Report, mode: str, created: int, updated: int, written: int
    ) -> Report:
        """The report of a committed load or import."""
        return {
            **validation,
            "mode": mode,
            "created": created,
            "updated": updated,
            "triples": self._triple_count(),
            "chunks_written": written,
            "chunks_total": self.content.execute(
                "SELECT COUNT(*) FROM chunks"
            ).fetchone()[0],
            "graph_store": str(self.graph_path),
            "content_store": str(self.content_path),
        }

    def _import_report(
        self,
        result: Report,
        path: str | Path,
        manifest: dict[str, Any],
        kept: Report,
        blob_dir: str | Path | None,
        usage: dict[str, int],
        **extra: Any,
    ) -> Report:
        blobs = extract_blobs(path, blob_dir) if blob_dir else skipped_blobs(manifest)
        blobs["kept"] = kept["extracted"]
        # The graph's own blob store is created by the first blob it keeps.
        blobs["store"] = kept["dir"] if Path(kept["dir"]).is_dir() else None
        return {
            **result,
            "package": str(path),
            "manifest": manifest,
            "integrity": "sha256"
            if manifest["version"] >= 2
            else "legacy-no-checksums",
            "blobs": blobs,
            "usage": usage,
            **{key: value for key, value in extra.items() if value},
        }

    def import_package(
        self,
        path: str | Path,
        replace: bool = False,
        on_conflict: str = "error",
        max_bytes: int = MAX_PACKAGE_BYTES,
        blob_dir: str | Path | None = None,
        dry_run: bool = False,
        usage: bool = True,
        memory_only: bool = False,
        batch_records: int | None = None,
        time_budget: float | None = None,
        progress: Callable[[Report], None] | None = None,
    ) -> Report:
        """Merge a package. With `memory_only`, take only the memory notes and the
        nodes their edges reach: the way to merge a fork's lessons without bringing
        back source versions this graph has already refreshed or pruned.

        A package with more than `batch_records` records (IMPORT_BATCH_RECORDS by
        default) or more than IMPORT_BATCH_BYTES of records is streamed; see
        `_import_streamed`. Smaller packages load in memory, in one transaction.

        A streamed import calls `progress` with one dict per progress line and
        stops at a step boundary once `time_budget` seconds would be exceeded,
        returning a report with "status": "incomplete". Calling it again with
        the same package and options continues where it stopped, and so does a
        call after a kill. Small packages and dry runs ignore the budget.
        """
        batch = IMPORT_BATCH_RECORDS if batch_records is None else batch_records
        if type(batch) is not int or batch <= 0:
            raise GraphValidationError("batch_records must be a positive integer")
        clock = _Clock(self.name, time_budget, progress)
        with _PackageStream(path, max_bytes) as package:
            if package.large(batch):
                return self._import_streamed(
                    package,
                    replace=replace,
                    on_conflict=on_conflict,
                    blob_dir=blob_dir,
                    dry_run=dry_run,
                    usage=usage,
                    memory_only=memory_only,
                    batch=batch,
                    clock=clock,
                )
        manifest, nodes, edges, usage_rows = self._read_package(path, max_bytes)
        selection = None
        if memory_only:
            memory = {
                (n["label"], n["id"]) for n in nodes if n["label"] in MEMORY_LABELS
            }
            edges = [e for e in edges if set(_ends(e)) & memory]
            reached = {end for e in edges for end in _ends(e)} - memory
            nodes = [n for n in nodes if (n["label"], n["id"]) in memory | reached]
            selection = {
                "memory_nodes": len(memory),
                "evidence_nodes": len(reached),
                "edges": len(edges),
            }
        if dry_run:
            return {
                **self.load(
                    nodes, edges, replace=replace, on_conflict=on_conflict, dry_run=True
                ),
                "package": str(path),
                "manifest": manifest,
                **({"memory_only": selection} if selection else {}),
            }
        # Blobs are verified and kept before any record changes: a package whose
        # bytes do not match their digests is rejected as a whole, and the bytes
        # that do arrive stay with the graph for its next export.
        kept = extract_blobs(path, self.blob_path)
        result = self.load(nodes, edges, replace=replace, on_conflict=on_conflict)
        merged = 0
        if usage and (usage_rows or replace):
            merged = self._merge_usage(
                usage_rows, _usage_entry(manifest), replace=replace
            )
        return self._import_report(
            result,
            path,
            manifest,
            kept,
            blob_dir,
            {"rows": len(usage_rows), "merged": merged},
            memory_only=selection,
        )

    # --------------------------------------------------------- streamed import
    def _import_streamed(
        self,
        package: _PackageStream,
        replace: bool,
        on_conflict: str,
        blob_dir: str | Path | None,
        dry_run: bool,
        usage: bool,
        memory_only: bool,
        batch: int,
        clock: _Clock,
    ) -> Report:
        """Import a large package in bounded memory, all or nothing, resumably.

        The scan checks member checksums, then validates every record against a
        key index on disk. A probe then merges into this graph inside a
        transaction that is always rolled back: conflicts are rejected by it,
        and an import that would change nothing ends with it, without copying
        the graph. Only a real change is merged into a staged copy, checked, and
        swapped in.

        Every step commits its progress (`_resume_job`), so the import stops
        cleanly when the clock's budget runs out and a later call with the same
        package and options, or one after a kill, continues from there. The
        live graph changes only at the swap.
        """
        if on_conflict not in {"error", "incoming"}:
            raise GraphValidationError("on_conflict must be error or incoming")
        merge = {
            "replace": replace,
            "on_conflict": on_conflict,
            "memory_only": memory_only,
            "batch": batch,
        }
        if dry_run:
            return self._dry_run_streamed(package, merge, clock)
        options = {**merge, "batch_bytes": IMPORT_BATCH_BYTES, "usage": usage}
        job = self._resume_job(package, options)
        try:
            return self._run_job(package, job, merge, blob_dir, usage, clock)
        except _OutOfTime as stop:
            return {
                "status": "incomplete",
                "resumable": True,
                **{
                    key: stop.report[key] for key in ("graph", "phase", "done", "total")
                },
                "elapsed_s": stop.report["elapsed_s"],
                "package": str(package.path),
                "next": "run the same import again to continue",
            }
        except Exception:
            # A failed import leaves nothing to resume: the next one starts over.
            self._drop_job(job)
            raise

    def _dry_run_streamed(
        self, package: _PackageStream, merge: dict[str, Any], clock: _Clock
    ) -> Report:
        """Report what a streamed import would change, from one rolled-back probe.

        A dry run cannot be split across runs, so it ignores the time budget,
        and it leaves any pending resumable import alone.
        """
        clock = _Clock(self.name, None, clock.emit)
        with _scanned(
            package,
            merge["memory_only"],
            directory=self.home,
            prefix=f".{self._staging_prefix()}{SCAN_INFIX}",
        ) as (index, scan):
            selection = self._selection(index, scan) if merge["memory_only"] else None
            report = self._merge_package(
                package, index, scan, probe=True, clock=clock, **merge
            )
        return {
            **report["validation"],
            "dry_run": True,
            "mode": _load_mode(merge["replace"], None),
            "created": report["created"],
            "updated": report["updated"],
            "removed": 0,
            "conflicts": report["conflicts"],
            "conflicts_total": report["conflicts_total"],
            "package": str(package.path),
            "manifest": package.manifest,
            "streamed": {"batch_records": merge["batch"], "batches": report["batches"]},
            **({"memory_only": selection} if selection else {}),
        }

    @staticmethod
    def _selection(index: _PackageIndex, scan: Report) -> dict[str, int]:
        return {
            "memory_nodes": index.count("SELECT COUNT(*) FROM nodes WHERE memory=1"),
            "evidence_nodes": index.count("SELECT COUNT(*) FROM reached"),
            "edges": scan["selected_edges"],
        }

    def _run_job(
        self,
        package: _PackageStream,
        job: Job,
        merge: dict[str, Any],
        blob_dir: str | Path | None,
        usage: bool,
        clock: _Clock,
    ) -> Report:
        """Carry a resumable import forward from wherever its job stands."""
        swapped = self._meta("import_job") == job["token"]
        work = self._scan_dir(job["token"])
        work.mkdir(parents=True, exist_ok=True)
        index = _PackageIndex(work / "keys.sqlite3", durable=True)
        try:
            if job["scan"] is None:
                try:
                    scan = _scan_resumable(
                        package, index, merge["memory_only"], merge["batch"], clock
                    )
                except PACKAGE_ERRORS as exc:
                    raise _package_error(package.path, exc) from exc
                scan.pop("records")
                job["scan"] = scan
                self._write_job(job)
            scan = job["scan"]
            selection = self._selection(index, scan) if merge["memory_only"] else None
            if swapped:
                report = job["report"]
            else:
                report = None
                probed = job["staged"] or job.get("changes")
                if not probed and not merge["replace"]:
                    report = self._probe_job(package, index, scan, job, merge, clock)
                    if report["changed"]:
                        job["changes"] = True  # so a stop before staging keeps it
                        self._write_job(job)
                if job.get("blobs") is None:
                    job["blobs"] = extract_blobs(package.path, self.blob_path)
                    self._write_job(job)
                if report is None or report["changed"]:
                    report = self._stage_and_swap(
                        package, index, scan, job, clock, **merge
                    )
            merged = 0
            if usage and (scan["usage_rows"] or merge["replace"]):
                clock.begin("usage", scan["usage_rows"])
                merged = self._import_usage(package, merge["replace"], merge["batch"])
                clock.finish()
        finally:
            index.close()
        kept = job["blobs"]
        self._drop_job(job)
        result = self._summary(
            report["validation"],
            _load_mode(merge["replace"], None),
            report["created"],
            report["updated"],
            report["written"],
        )
        return self._import_report(
            result,
            package.path,
            package.manifest,
            kept,
            blob_dir,
            {"rows": scan["usage_rows"], "merged": merged},
            streamed={"batch_records": merge["batch"], "batches": report["batches"]},
            memory_only=selection,
        )

    def _probe_job(
        self,
        package: _PackageStream,
        index: _PackageIndex,
        scan: Report,
        job: Job,
        merge: dict[str, Any],
        clock: _Clock,
    ) -> Report:
        """The probe of a resumable import; rejects conflicts, saves its cursor."""
        try:
            report = self._merge_package(
                package,
                index,
                scan,
                probe=True,
                stop_early=True,
                clock=clock,
                resume=job["probe"],
                **merge,
            )
        except _OutOfTime as stop:
            job["probe"] = stop.cursor
            self._write_job(job)
            raise
        if report["conflicts_total"]:
            conflicts = report["_conflicts"]
            raise GraphValidationError(
                conflict_message(conflicts.kept, total=conflicts.total)
            )
        return report

    # ------------------------------------------------------------ resume state
    def _resume_path(self) -> Path:
        return self.home / f".{self._staging_prefix()}{RESUME_SUFFIX}"

    def _scan_dir(self, token: str) -> Path:
        return self.home / f".{self._staging_prefix()}{SCAN_INFIX}{token}"

    def _stage_name(self, token: str) -> str:
        return f"{self._staging_prefix()}{STAGING_INFIX}{token}"

    @staticmethod
    def _package_fingerprint(package: _PackageStream) -> dict[str, Any]:
        """What must match for a stopped import to continue with this package.

        Size and modification time catch a rewritten file; the manifest digest
        pins the member checksums every pass is verified against.
        """
        stat = package.path.stat()
        return {
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "manifest_sha256": hashlib.sha256(
                package.archive.read("manifest.json")
            ).hexdigest(),
        }

    def _read_job(self) -> Job | None:
        try:
            job = json.loads(self._resume_path().read_text())
        except (OSError, ValueError):
            return None
        return job if isinstance(job, dict) else None

    def _write_job(self, job: Job) -> None:
        path = self._resume_path()
        temporary = path.with_name(path.name + ".tmp")
        with open(temporary, "w") as out:
            json.dump(job, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        _fsync_dir(self.home)

    def _drop_job(self, job: Job) -> None:
        """Delete a job's scan, stage and state; a `.failed-` stage stays."""
        shutil.rmtree(self._scan_dir(job["token"]), ignore_errors=True)
        self._remove_graph_files(self._stage_name(job["token"]))
        self._resume_path().unlink(missing_ok=True)

    def _resume_job(self, package: _PackageStream, options: dict[str, Any]) -> Job:
        """The pending job for this package and these options, or a new one.

        A pending job continues only while the graph is as it was when the job
        began (or the job already swapped its stage in): a write between two
        runs would otherwise be lost at the swap. Anything else discards it.
        """
        fingerprint = self._package_fingerprint(package)
        job = self._read_job()
        if job is not None:
            matches = (
                job.get("format") == RESUME_FORMAT
                and job.get("package") == fingerprint
                and job.get("options") == options
            )
            current = job.get("token") is not None and (
                self._meta("import_job") == job["token"]
                or self._meta("revision") == job.get("base")
            )
            if matches and current:
                self._clear_stale_staging(keep=job["token"])
                return job
            if job.get("token"):
                self._drop_job(job)
        self._clear_stale_staging()
        job = {
            "format": RESUME_FORMAT,
            "token": secrets.token_hex(6),
            "package": fingerprint,
            "options": options,
            "base": self._meta("revision"),
            "scan": None,
            "probe": None,
            "staged": False,
            "blobs": None,
        }
        self._write_job(job)
        return job

    # ----------------------------------------------------------------- staging
    def _staging_prefix(self) -> str:
        """Name stem of this graph's staged copies; long names are hashed to fit."""
        if len(self.name) <= 108:
            return self.name
        return hashlib.blake2b(self.name.encode(), digest_size=8).hexdigest()

    def _remove_graph_files(self, name: str) -> None:
        shutil.rmtree(self.home / "rdf" / f"{name}.oxi", ignore_errors=True)
        for path in (self.home / "content").glob(f"{name}.sqlite3*"):
            path.unlink(missing_ok=True)
        shutil.rmtree(self.home / "blobs" / name, ignore_errors=True)

    def _clear_stale_staging(self, keep: str | None = None) -> None:
        """Delete what a killed or abandoned import of this graph left behind.

        `keep` is the token of the pending job whose scan and stage continue.
        Safe while this graph is open: its RDF lock keeps every other process
        from importing into it, so no live stage can match these names.
        """
        stem = re.escape(self._staging_prefix())
        stage = rf"{stem}{re.escape(STAGING_INFIX)}[0-9a-f]{{12}}"
        patterns = (
            (self.home / "rdf", rf"{stage}\.oxi"),
            (
                self.home / "rdf",
                rf"{re.escape(self.graph_path.name)}\.old-[0-9a-f]{{12}}",
            ),
            (self.home / "content", rf"{stage}\.sqlite3(-journal|-wal|-shm)?"),
            (self.home / "blobs", stage),
            (self.home, rf"\.{stem}{re.escape(SCAN_INFIX)}\w+"),
            (self.home, rf"\.{stem}{re.escape(RESUME_SUFFIX)}\.tmp"),
        )
        kept = (f"{STAGING_INFIX}{keep}", f"{SCAN_INFIX}{keep}") if keep else ()
        for directory, pattern in patterns:
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if not re.fullmatch(pattern, entry.name):
                    continue
                if any(mark in entry.name for mark in kept):
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)

    def _seconds(self, rate: int) -> float:
        """Estimated seconds to pass over this graph's SQLite file at `rate`."""
        return self.content_path.stat().st_size / rate

    def _stage_open(self, job: Job, clock: _Clock) -> KG:
        """The job's stage: reopened if an earlier run made it, else copied."""
        name = self._stage_name(job["token"])
        if job["staged"]:
            content = self.home / "content" / f"{name}.sqlite3"
            if content.exists() and (self.home / "rdf" / f"{name}.oxi").exists():
                return KG(name, clock=clock)
            # Deleted by hand: the live graph is unchanged, so copy it afresh.
            job["staged"] = False
        clock.begin("stage", 1)
        with clock.unit(self._seconds(COPY_BYTES_PER_SECOND)):
            staging = self._stage_copy(name)
            with staging.content:
                # A graph built by an earlier streamed import still carries that
                # stage's finished cursor and phase; this job must not inherit them.
                staging.content.execute(
                    "DELETE FROM metadata WHERE key IN ('import_cursor','import_phase')"
                )
                staging._set_meta("import_job", job["token"])
            job["staged"] = True
            self._write_job(job)
        clock.finish()
        return staging

    def _stage_copy(self, name: str | None = None) -> KG:
        """Open a private copy of this graph to stage an import in.

        SQLite is copied with its backup API; the RDF index is checkpointed,
        which hard-links its files instead of copying them.
        """
        name = name or self._stage_name(secrets.token_hex(6))
        self._flush_usage()  # counted use belongs in the copy, or the swap loses it
        if self.content.in_transaction:
            self.content.commit()
        try:
            self._remove_graph_files(name)  # a copy cut short by a kill
            copy = sqlite3.connect(self.home / "content" / f"{name}.sqlite3")
            try:
                with copy:
                    self.content.backup(copy)
            finally:
                copy.close()
            self.store.flush()
            self.store.backup(str(self.home / "rdf" / f"{name}.oxi"))
            return KG(name)
        except BaseException:
            self._remove_graph_files(name)
            raise

    def _stage_finish(self, staged: Report) -> None:
        """Reject a conflicting stage, else index it and bring RDF up to date.

        Both rebuilds run in committed steps under the import's clock; the
        stage's `import_phase` records that indexing is done.
        """
        conflicts = staged["_conflicts"]
        if conflicts.total:
            raise GraphValidationError(
                conflict_message(conflicts.kept, total=conflicts.total)
            )
        clock = self._clock or _Clock(self.name)
        changed = staged["changed"]
        if self._meta("import_phase") is None:
            if staged["bulk"] and changed > staged["cleared"]:
                self._rebuild_fts(clock)
            with self.content:
                if staged["bulk"]:
                    self._bulk_index_end(rebuild=False)
                if changed:
                    self._set_meta("revision", staged["base"] + 1)
                self._set_meta("import_phase", "indexed")
                self.content.execute("DELETE FROM metadata WHERE key='fts_cursor'")
        if not changed:
            return
        if staged["live"]:
            # SQLite committed first, so the stamp is never ahead of it.
            self._stamp_state(staged["base"] + 1)
            self.store.flush()
            with self.content:
                self._set_meta("rdf_revision", staged["base"] + 1)
        else:
            self._ensure_rdf(clock)

    def _swap_in(self, staging: KG) -> None:
        """Replace this graph's files with a finished stage, then reopen.

        Usage counted in this graph since the stage was copied (between two
        runs of a resumed import) is merged into the stage by maximum first.
        SQLite moves first: it is authoritative, and its revision is ahead of
        the old RDF stamp. It also carries SWAP_PENDING as its RDF revision, so
        if the RDF move is cut short the next open rebuilds the index instead
        of trusting the old one. Only after both moves, and only if the staged
        index was current, is the marker cleared.
        """
        self._flush_usage()
        if self.content.in_transaction:
            self.content.commit()
        revision = str(staging._meta_int("revision"))
        current = (
            staging._state_stamp() == int(revision)
            and staging._meta("rdf_revision") == revision
        )
        staging.content.execute("ATTACH DATABASE ? AS live", (str(self.content_path),))
        try:
            with staging.content:
                staging.content.execute(
                    "INSERT INTO usage(h, hits, reads, day) "
                    "SELECT h, hits, reads, day FROM live.usage WHERE true "
                    "ON CONFLICT(h) DO UPDATE SET hits = max(hits, excluded.hits), "
                    "reads = max(reads, excluded.reads), day = max(day, excluded.day)"
                )
                staging._set_meta("rdf_revision", SWAP_PENDING)
        finally:
            staging.content.execute("DETACH DATABASE live")
        staged_content, staged_rdf = staging.content_path, staging.graph_path
        token = staging.name.rsplit("-", 1)[-1]
        staging.close()
        self.close()
        try:
            os.replace(staged_content, self.content_path)
            _fsync_dir(self.content_path.parent)
            _swap_rdf(staged_rdf, self.graph_path, token)
            if not current:
                return  # the reopen below rebuilds the index
            content = sqlite3.connect(self.content_path)
            try:
                with content:
                    content.execute(
                        "UPDATE metadata SET value=? WHERE key='rdf_revision'",
                        (revision,),
                    )
            finally:
                content.close()
        finally:
            self._open()

    def _package_batches(
        self,
        package: _PackageStream,
        index: _PackageIndex,
        memory_only: bool,
        batch: int,
        skip: dict[str, int],
    ) -> Iterator[tuple[str, list[Record], int]]:
        """(kind, records, position) in package order and bounded batches,
        re-checked as they are read, with `memory_only` applied. `position` is
        how many records of that kind the batch reaches; `skip` holds where an
        earlier run stopped."""
        for kind, member in (("node", "nodes.jsonl"), ("edge", "edges.jsonl")):
            number = skip[kind]
            for records in package.batches(member, batch, skip=number):
                wanted = []
                for record in records:
                    if kind == "node":
                        label, identifier, _ = _validate_node(number, record)
                        keep = not memory_only or index.selected(
                            _node_key(label, identifier)
                        )
                    else:
                        identity, _ = _validate_edge(number, record)
                        keep = not memory_only or any(
                            index.memory(_node_key(*end))
                            for end in (identity[1:3], identity[3:5])
                        )
                    number += 1
                    if keep:
                        wanted.append(record)
                if wanted:
                    yield kind, wanted, number

    def _merge_package(
        self,
        package: _PackageStream,
        index: _PackageIndex,
        scan: Report,
        replace: bool,
        on_conflict: str,
        memory_only: bool,
        batch: int,
        probe: bool = False,
        stop_early: bool = False,
        clock: _Clock | None = None,
        resume: dict[str, Any] | None = None,
    ) -> Report:
        """Merge the package into this graph, one bounded batch at a time.

        As a probe, everything runs in one transaction that is rolled back at
        the end. With `stop_early` the probe ends at the first batch that would
        change something, unless it found conflicts: those are all collected.
        A probe stopped by the clock leaves its cursor on the `_OutOfTime` it
        raises, and `resume` continues from it: every batch before the cursor
        changed nothing, or only produced conflicts, so skipping it is exact.

        Otherwise (a staged copy) each batch commits on its own, together with
        the stage's cursor in its metadata: the stage is disposable, small
        transactions keep the rollback journal small, and a stopped or killed
        merge continues after the last committed batch. A merge that finished
        returns its saved report without reading the package again. The
        full-text triggers stay off for a large load, and the RDF index follows
        batch by batch only while the change stays small next to the graph and
        the merge was never interrupted.
        """
        clock = clock or _Clock(self.name)
        saved = None if probe else json.loads(self._meta("import_cursor") or "null")
        cursor = saved or resume or {}
        conflicts = _Conflicts(CONFLICTS_KEPT)
        conflicts.restore(cursor.get("conflicts"))
        base = cursor.get("base", self._meta_int("revision"))
        created = cursor.get("created", 0)
        updated = cursor.get("updated", 0)
        written = cursor.get("written", 0)
        changed = cursor.get("changed", 0)
        batches = cursor.get("batches", 0)
        loaded = dict(cursor.get("loaded", {"node": 0, "edge": 0}))
        position = dict(cursor.get("position", {"node": 0, "edge": 0}))
        live = (
            not saved
            and not probe
            and not replace
            and self._meta("rdf_revision") == str(base)
        )
        incoming = (
            index.count("SELECT COUNT(*) FROM nodes WHERE memory=1")
            + index.count("SELECT COUNT(*) FROM reached")
            if memory_only
            else scan["nodes"]
        )
        bulk = cursor.get("bulk", False)
        cleared = cursor.get("cleared", 0)
        finished = cursor.get("finished", False)

        def state() -> dict[str, Any]:
            return {
                "base": base,
                "bulk": bulk,
                "cleared": cleared,
                "created": created,
                "updated": updated,
                "written": written,
                "changed": changed,
                "batches": batches,
                "loaded": dict(loaded),
                "position": dict(position),
                "conflicts": conflicts.state(),
                "finished": finished,
            }

        step = contextlib.nullcontext() if probe else self.content
        if probe and not self.content.in_transaction:
            self.content.execute("BEGIN")
        clock.begin(
            "probe" if probe else "merge",
            scan["nodes"] + scan["edges"],
            position["node"] + position["edge"],
        )
        try:
            if not saved:
                with step:
                    if replace:
                        changed = self.content.execute(
                            "SELECT COUNT(*) FROM records"
                        ).fetchone()[0]
                        self.content.execute("DELETE FROM records")
                        self.content.execute("DELETE FROM chunks")
                        self.content.execute("DELETE FROM node_index")
                    bulk = self._bulk_index_begin(incoming, replace)
                    if not resume:
                        cleared = changed
                    if not probe:
                        self._set_meta("import_cursor", json.dumps(state()))
            batched: Iterable[tuple[str, list[Record], int]] = ()
            if not finished:
                batched = self._package_batches(
                    package, index, memory_only, batch, position
                )
            for kind, records, reached in batched:
                with clock.unit():
                    if kind == "node":
                        _seal_chunks(records)
                    delta: Changed = []
                    with step:
                        made, renewed, chunks = self._merge_records(
                            kind,
                            records,
                            on_conflict,
                            conflicts,
                            delta if live else None,
                        )
                        created += made
                        updated += renewed
                        written += chunks
                        changed += made + renewed
                        loaded[kind] += len(records)
                        position[kind] = reached
                        batches += 1
                        if not probe:
                            self._set_meta("import_cursor", json.dumps(state()))
                    if live:
                        total = self.content.execute(
                            "SELECT COUNT(*) FROM records"
                        ).fetchone()[0]
                        if (changed - cleared) * RDF_DELTA_RATIO > total:
                            live = False  # cheaper to rebuild once at the end
                        else:
                            self._apply_quads([], delta)
                clock.advance(position["node"] + position["edge"])
                if stop_early and changed > cleared and not conflicts.total:
                    break
            else:
                if not finished and not probe:
                    finished = True
                    with self.content:
                        self._set_meta("import_cursor", json.dumps(state()))
        except _OutOfTime as stop:
            stop.cursor = state()
            raise
        finally:
            if probe:
                self.content.rollback()
        clock.finish()
        validation = {
            "nodes": loaded["node"],
            "unique_nodes": incoming
            if memory_only
            else index.count("SELECT COUNT(*) FROM nodes"),
            "edges": loaded["edge"],
        }
        if not replace:
            # Packages are self-contained, so no endpoint comes from the store.
            validation["endpoints_resolved_in_store"] = 0
        return {
            "base": base,
            "bulk": bulk,
            "live": live,
            "cleared": cleared,
            "changed": changed,
            "created": created,
            "updated": updated,
            "written": written,
            "batches": batches,
            "validation": validation,
            "conflicts": [
                {
                    "kind": kind,
                    "key": key,
                    "field": prop,
                    "stored": current,
                    "incoming": value,
                }
                for kind, key, prop, current, value in conflicts.kept
            ],
            "conflicts_total": conflicts.total,
            "_conflicts": conflicts,
        }

    def _quick_check(self) -> str:
        return str(self.content.execute("PRAGMA quick_check").fetchone()[0])

    def _stage_and_swap(
        self,
        package: _PackageStream,
        index: _PackageIndex,
        scan: Report,
        job: Job,
        clock: _Clock,
        **merge: Any,
    ) -> Report:
        """Merge into the job's stage, check it, swap it in; returns the merge report.

        Every step but the last commits its progress in the stage, so a run that
        stops or is killed keeps the stage for the next run. The quick_check and
        the swap form one step: a check is only worth what the swap right after
        it trusts.

        A corrupt stage is never swapped in: one that fails SQLite's
        quick_check, or one whose merge, indexing or VACUUM SQLite reports as
        malformed. Its files are kept under a `.failed-` name, which stale-stage
        cleanup leaves alone, because a store that broke during VACUUM is
        evidence. Any other error removes the stage as before.
        """
        staging = self._stage_open(job, clock)
        staging._clock = clock
        failed = cause = None
        keep = swapping = False
        step = "merge"
        try:
            try:
                report = staging._merge_package(
                    package, index, scan, clock=clock, **merge
                )
                step = "index"
                staging._stage_finish(report)
                step = "VACUUM"
                if staging._meta("import_phase") != "compacted":
                    clock.begin("compact", 1)
                    with clock.unit(staging._seconds(VACUUM_BYTES_PER_SECOND)):
                        staging._compact_after(report["changed"])
                        with staging.content:
                            staging._set_meta("import_phase", "compacted")
                    clock.finish()
                step = "quick_check"
                clock.begin("check", 1)
                with clock.unit(staging._seconds(CHECK_BYTES_PER_SECOND)):
                    verdict = staging._quick_check()
                    if verdict == "ok":
                        clock.finish()
                        job["report"] = {
                            key: report[key]
                            for key in (
                                "validation",
                                "created",
                                "updated",
                                "written",
                                "batches",
                            )
                        }
                        self._write_job(job)
                        clock.begin("swap", 1)
                        swapping = True
                        self._swap_in(staging)
                        clock.finish()
            except sqlite3.DatabaseError as exc:
                if swapping or not _is_corruption(exc):
                    raise
                failed, cause = f"{step}: {exc}", exc
            else:
                if verdict != "ok":
                    failed = f"quick_check: {verdict}"
        except BaseException as exc:
            # A stop or a kill keeps the stage for the next run; an error does not.
            keep = not isinstance(exc, Exception)
            raise
        finally:
            staging.close()
            if failed is None and not keep:
                self._remove_graph_files(staging.name)
        if failed is not None:
            kept = []
            journal = staging.content_path.with_name(
                staging.content_path.name + "-journal"
            )
            for path in (staging.content_path, journal, staging.graph_path):
                if path is journal and not path.exists():
                    continue
                target = path.with_name(
                    path.name.replace(STAGING_INFIX, FAILED_INFIX, 1)
                )
                os.rename(path, target)
                kept.append(str(target))
            raise GraphStateError(
                f"staged import is corrupt ({failed}); graph "
                f"{self.name!r} is unchanged. The stage is kept for diagnosis: "
                + ", ".join(kept)
            ) from cause
        return report

    def _import_usage(self, package: _PackageStream, replace: bool, batch: int) -> int:
        """Merge the package's usage counters into this graph in bounded batches."""
        incoming = _usage_entry(package.manifest)
        rows = package.batches(USAGE_MEMBER, batch) if package.has_usage else ()
        merged = 0
        first = True
        for chunk in rows:
            for row in chunk:
                _check_usage_row(row)
            merged += self._merge_usage(chunk, incoming, replace=replace and first)
            first = False
        if first:
            merged += self._merge_usage([], incoming, replace=replace)
        return merged

    # -------------------------------------------------------------------- read
    def q(self, sparql: str) -> bool | list[Any]:
        self._ensure_rdf()
        result = self.store.query(self.prefixes + sparql)
        if isinstance(result, ox.QueryBoolean):
            return bool(result)
        rows = []
        for row in result:
            values = [_term_value(value) for value in row]
            rows.append(values[0] if len(values) == 1 else values)
        return rows

    def select(self, sparql: str) -> list[Any]:
        """Rows of a SELECT (or CONSTRUCT) query; an ASK query is an error here."""
        rows = self.q(sparql)
        if not isinstance(rows, list):
            raise GraphValidationError("expected a SELECT query, got an ASK query")
        return rows

    def props(self, label: str, identifier: str) -> Props:
        record = self._record("node", [label, identifier])
        return {"id": identifier, **record.get("props", {})} if record else {}

    def edge_props(
        self, rel: str, src_label: str, src: str, dst_label: str, dst: str
    ) -> Props:
        record = self._record("edge", [rel, src_label, src, dst_label, dst])
        return record.get("props", {}) if record else {}

    def neighbors(
        self,
        label: str,
        identifier: str,
        rels: Collection[str] = (),
        inbound: bool = False,
    ) -> list[dict[str, Any]]:
        self._ensure_rdf()
        target = self.node_iri(label, identifier)
        pattern = (None, None, target) if inbound else (target, None, None)
        result = []
        internal = {"_subject", "_predicate", "_object"}
        for subject, predicate, obj, _ in self.store.quads_for_pattern(*pattern):
            rel = predicate.value.removeprefix(self.ns)
            other = subject if inbound else obj
            if (
                predicate == RDF_TYPE
                or not isinstance(other, ox.NamedNode)
                or rel in internal
            ):
                continue
            if rels and rel not in rels:
                continue
            other_type = next(
                (
                    value.value.removeprefix(self.ns)
                    for _, _, value, _ in self.store.quads_for_pattern(
                        other, RDF_TYPE, None
                    )
                ),
                None,
            )
            result.append({"rel": rel, "label": other_type, "id": self.decode(other)})
        return sorted(
            result, key=lambda row: (row["rel"], row["label"] or "", row["id"])
        )

    def reach(
        self,
        label: str,
        identifier: str,
        rels: Sequence[str],
        node_label: str | None = None,
    ) -> list[str]:
        if not rels:
            raise ValueError("reach requires at least one relation")
        for rel in rels:
            _check_name("relation", rel)
        relation_path = "|".join(f"kg:{rel}" for rel in rels)
        label_pattern = (
            f"?target a kg:{_check_name('label', node_label)} ." if node_label else ""
        )
        rows = self.select(
            f"""SELECT DISTINCT ?id WHERE {{
            {self.iri(label, identifier)} ({relation_path})+ ?target .
            {label_pattern}
            ?target kg:id ?id .
            }} ORDER BY ?id"""
        )
        return [str(row) for row in rows]

    def path(
        self,
        start_label: str,
        start_id: str,
        end_label: str,
        end_id: str,
        rels: Sequence[str],
        max_hops: int = 12,
    ) -> list[str]:
        if not rels:
            raise ValueError("path requires at least one relation")
        if max_hops < 0:
            raise ValueError("max_hops must be nonnegative")
        for rel in rels:
            _check_name("relation", rel)
        start, end = (start_label, start_id), (end_label, end_id)
        if not self.exists(*start) or not self.exists(*end):
            return []
        queue = deque([(start, [start_id])])
        seen = {start}
        while queue:
            current, chain = queue.popleft()
            if current == end:
                return chain
            if len(chain) - 1 >= max_hops:
                continue
            for item in self.neighbors(*current, rels=rels):
                target = (item["label"], item["id"])
                if target not in seen:
                    seen.add(target)
                    queue.append((target, chain + [item["id"]]))
        return []

    # ------------------------------------------------------------------ search
    @staticmethod
    def _fts_phrase(term: str) -> str:
        return '"' + term.replace('"', '""') + '"'

    def document_frequency(
        self, term: str, table: str = "text", source: str | None = None
    ) -> int:
        index = "chunks_fts" if table == "text" else "locations_fts"
        phrase = self._fts_phrase(term) + ("*" if table == "location" else "")
        predicate, params = (
            (" AND c.repository = ?", [phrase, source])
            if source is not None
            else ("", [phrase])
        )
        return int(
            self.content.execute(
                f"SELECT COUNT(*) FROM {index} JOIN chunks c ON c.rowid={index}.rowid "
                f"WHERE {index} MATCH ?{predicate}",
                params,
            ).fetchone()[0]
        )

    def _hits(
        self,
        term: str,
        table: str,
        source: str | None = None,
        candidate_limit: int = 20000,
    ) -> list[sqlite3.Row]:
        index = "chunks_fts" if table == "text" else "locations_fts"
        phrase = self._fts_phrase(term) + ("*" if table == "location" else "")
        predicate, params = (
            (" AND c.repository = ?", [phrase, source])
            if source is not None
            else ("", [phrase])
        )
        return self.content.execute(
            f"SELECT c.*, bm25({index}) AS rank FROM {index} JOIN chunks c ON c.rowid={index}.rowid "
            f"WHERE {index} MATCH ?{predicate} ORDER BY rank, c.node_iri LIMIT ?",
            [*params, candidate_limit],
        ).fetchall()

    def _evidence(self, row: sqlite3.Row, terms: Sequence[str]) -> dict[str, Any]:
        text = row["text"]
        offsets = [text.casefold().find(term.casefold()) for term in terms]
        first = min((position for position in offsets if position >= 0), default=0)
        start = max(0, first - 240) if len(text) > 1200 else 0
        start = min(start, max(0, len(text) - 1200))
        props = self.props("Chunk", row["id"])
        return {
            **props,
            "id": row["id"],
            "heading": row["heading"],
            "start_line": row["start_line"],
            "end_line": row["end_line"],
            "text": text[start : start + 1200],
            "truncated": len(text) > 1200,
            "snippet_start_char": start,
            "snippet_end_char": min(len(text), start + 1200),
            "line_range_basis": "whole_chunk",
        }

    def search(
        self,
        terms: Iterable[str] | None,
        limit: int = 10,
        scope: str = "file",
        require_all: bool = False,
        min_score: float = MIN_SCORE,
        source: str | None = None,
        candidate_limit: int = 20000,
        nodes: int = 5,
    ) -> Report:
        """Rank lexical evidence; an unmatched term is not proof of factual absence.

        Up to `nodes` matching knowledge nodes (lessons, findings, domain nodes)
        are returned beside the chunk results; 0 turns that off.
        """
        if (
            scope not in {"file", "chunk"}
            or limit < 0
            or candidate_limit <= 0
            or not math.isfinite(min_score)
        ):
            raise GraphValidationError(
                "invalid search scope, limit, candidate limit or score"
            )
        terms = [t for t in dict.fromkeys((t or "").strip() for t in terms or []) if t]

        def answer(
            unmatched: list[str],
            results: list[Report],
            capped: list[str],
            node_hits: list[Report],
        ) -> Report:
            # One shape for every outcome, so callers never probe for keys.
            return {
                "terms": terms,
                "unmatched": unmatched,
                "results": results,
                "candidate_limit": candidate_limit,
                "capped_terms": capped,
                "nodes": node_hits,
            }

        if not terms:
            return answer([], [], [], [])
        node_hits = (
            self.find(terms, limit=nodes, require_all=require_all, source=source)
            if nodes > 0
            else []
        )

        text_df = {
            term: self.document_frequency(term, "text", source) for term in terms
        }
        location_df = {
            term: self.document_frequency(term, "location", source) for term in terms
        }
        # A term that only ever appears in a path still identifies a file, so it
        # counts as matched; only a term found nowhere at all is absent.
        matched = [term for term in terms if text_df[term] or location_df[term]]
        unmatched = [term for term in terms if not (text_df[term] or location_df[term])]
        if not matched or (require_all and unmatched):
            return answer(unmatched, [], [], node_hits)

        total_chunks = (
            self.content.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] or 1
        )
        idf = {
            term: math.log(1 + total_chunks / (text_df[term] or location_df[term]))
            for term in matched
        }
        weight = sum(idf.values()) or 1.0
        text_hits = {
            term: self._hits(term, "text", source, candidate_limit)
            if text_df[term]
            else []
            for term in matched
        }
        location_hits = {
            term: self._hits(term, "location", source, candidate_limit)
            if location_df[term]
            else []
            for term in matched
        }
        capped = [
            term
            for term in matched
            if text_df[term] > len(text_hits[term])
            or location_df[term] > len(location_hits[term])
        ]
        buckets: dict[str, dict[str, Any]] = {}

        def bucket_for(row: sqlite3.Row) -> dict[str, Any]:
            key = row["node_iri"] if scope == "chunk" else row["document_id"]
            return buckets.setdefault(
                key,
                {
                    "repository": row["repository"],
                    "path": row["path"],
                    "terms": set(),
                    "location_terms": set(),
                    "best": 0.0,
                    "hits": {},
                },
            )

        for term in matched:
            for row in text_hits[term]:
                if source and row["repository"] != source:
                    continue
                bucket = bucket_for(row)
                bucket["terms"].add(term)
                bucket["best"] = min(bucket["best"], float(row["rank"]))
                bucket["hits"][row["node_iri"]] = row
            for row in location_hits[term]:
                if source and row["repository"] != source:
                    continue
                bucket = bucket_for(row)
                bucket["location_terms"].add(term)
                bucket["hits"][row["node_iri"]] = row

        scored = []
        for bucket in buckets.values():
            if require_all and len(bucket["terms"] | bucket["location_terms"]) != len(
                matched
            ):
                continue
            covered = sum(idf[t] for t in bucket["terms"]) / weight
            located = sum(idf[t] for t in bucket["location_terms"]) / weight
            score = covered + PATH_WEIGHT * located
            if not require_all and score < min_score:
                continue
            scored.append((score, covered, bucket))
        scored.sort(
            key=lambda item: (
                -round(item[0], 4),
                item[2]["best"],
                item[2]["repository"],
                item[2]["path"],
            )
        )

        results = []
        for score, covered, bucket in scored[:limit]:
            hits = sorted(
                bucket["hits"].values(),
                key=lambda hit: (
                    -sum(term.casefold() in hit["text"].casefold() for term in matched),
                    hit["start_line"] or 0,
                    hit["id"],
                ),
            )
            evidence = [self._evidence(row, matched) for row in hits[:8]]
            results.append(
                {
                    "repository": bucket["repository"],
                    "path": bucket["path"],
                    "score": round(score, 3),
                    "coverage": round(covered, 3),
                    "matched_terms": sorted(bucket["terms"] | bucket["location_terms"]),
                    "evidence": evidence,
                    "evidence_truncated": len(hits) > 8,
                    # The Document node ID; the grouping key stays internal.
                    "document_id": evidence[0].get("document_id") if evidence else None,
                }
            )
        return answer(unmatched, results, capped, node_hits)

    def find(
        self,
        query: str | Iterable[str] | None,
        labels: Sequence[str] | None = None,
        limit: int = 10,
        require_all: bool = False,
        source: str | None = None,
        width: int = 300,
    ) -> list[Report]:
        """Rank non-Chunk nodes by their label, ID and string properties.

        `query` is a question (tokenized) or a list of exact phrases. Labels the
        ingester makes are skipped unless named in `labels`, so lessons and
        findings are not drowned by thousands of URL and variable mentions.
        """
        terms = tokenize(query) if isinstance(query, str) else list(query or [])
        terms = [t for t in dict.fromkeys(t.strip() for t in terms if t) if t]
        if not terms or limit <= 0:
            return []
        match = (" AND " if require_all else " OR ").join(
            self._fts_phrase(term) for term in terms
        )
        predicates, params = ["node_fts MATCH ?"], [match]
        if labels:
            for label in labels:
                _check_name("label", label)
            predicates.append(f"n.label IN ({','.join('?' * len(labels))})")
            params.extend(labels)
        else:
            predicates.append(f"n.label NOT IN ({','.join('?' * len(INGEST_LABELS))})")
            params.extend(sorted(INGEST_LABELS))
        rows = self.content.execute(
            "SELECT n.key, n.label, n.id, n.name, n.text, "
            "bm25(node_fts, 2.0, 1.0) AS rank FROM node_fts "
            "JOIN node_index n ON n.rowid = node_fts.rowid "
            f"WHERE {' AND '.join(predicates)} ORDER BY rank, n.key LIMIT ?",
            [*params, max(limit * 5, 50)],
        ).fetchall()
        hits = []
        for row in rows:
            record = self._record("node", [row["label"], row["id"]]) or {}
            props = record.get("props") or {}
            if source is not None and source not in self._owners(record):
                continue
            haystack = f"{row['name']}\n{row['text']}".casefold()
            matched = [t for t in terms if t.casefold() in haystack]
            hits.append(
                {
                    "label": row["label"],
                    "id": row["id"],
                    "score": round(len(matched) / len(terms), 3),
                    "matched_terms": matched,
                    "props": {
                        key: (
                            value
                            if not isinstance(value, str) or len(value) <= width
                            else value[: width - 3] + "..."
                        )
                        for key, value in props.items()
                    },
                    "_rank": row["rank"],
                }
            )
        # Coverage first, then BM25: a node naming every term beats one that
        # repeats a single term many times.
        hits.sort(
            key=lambda hit: (-hit["score"], hit["_rank"], hit["label"], hit["id"])
        )
        for hit in hits:
            del hit["_rank"]
        return hits[:limit]

    def brief(
        self,
        labels: Iterable[str] | None = None,
        per_label: int = 10,
        width: int = 200,
        used: int = 5,
    ) -> Report:
        """Session-start digest of memory notes; other labels are counted.

        Pinned notes come first and always, whatever their age. Then each label
        lists its `per_label` newest notes, and up to `used` older ones that
        commands returned or opened most (`hits` and `reads`), so a note that
        keeps proving useful does not drop out once newer notes pile up.
        """
        counts = Counter(
            {
                row[0]: row[1]
                for row in self.content.execute(
                    "SELECT json_extract(value, '$.label'), COUNT(*) FROM records "
                    "WHERE kind='node' GROUP BY 1"
                )
            }
        )
        wanted = list(labels) if labels else [l for l in MEMORY_LABELS if counts[l]]
        memory, pinned = {}, []
        for label in wanted:
            _check_name("label", label)
            items = []
            for (value,) in self._label_rows(label, "value"):
                record = self._hydrate(json.loads(value))
                props = record.get("props") or {}
                item = {
                    "id": record["id"],
                    "date": node_date(props),
                    "summary": node_summary(props, width),
                    "source": props.get("source") or props.get("repository") or "",
                }
                if props.get(PIN_PROP) is True:
                    pinned.append({"label": label, **item})
                else:
                    items.append(item)
            items.sort(key=lambda item: (item["date"], item["id"]), reverse=True)
            older = items[per_label:]
            use = self._use_counts([(label, item["id"]) for item in older])
            ranked = sorted(
                (
                    {**item, "hits": hits, "reads": reads}
                    for item in older
                    for hits, reads in [use.get(item["id"], (0, 0))]
                    if hits or reads
                ),
                key=lambda item: (item["reads"] + item["hits"], item["date"]),
                reverse=True,
            )
            memory[label] = {
                "count": len(items) + sum(1 for p in pinned if p["label"] == label),
                "items": items[:per_label],
                "used": ranked[:used],
            }
        pinned.sort(key=lambda item: (item["date"], item["id"]), reverse=True)
        return {
            "graph": self.name,
            "nodes": sum(counts.values()),
            "sources": len(self.sources()),
            "pinned": pinned,
            "memory": memory,
            "other_labels": {
                label: count
                for label, count in sorted(counts.items())
                if label not in memory
            },
        }

    def _use_counts(self, nodes: Iterable[NodeRef]) -> dict[str, tuple[int, int]]:
        """(hits, reads) by ID for (label, id) pairs of one label; unused omitted."""
        keys = {usage_key(label, identifier): identifier for label, identifier in nodes}
        found = {}
        pending = list(keys)
        while pending:
            part, pending = pending[:500], pending[500:]
            marks = ",".join("?" * len(part))
            for h, hits, reads in self.content.execute(
                f"SELECT h, hits, reads FROM usage WHERE h IN ({marks})", part
            ):
                found[keys[h]] = (hits, reads)
        return found

    def pin(self, nodes: Iterable[NodeRef], pinned: bool = True) -> Report:
        """Pin (or unpin) existing nodes so `brief` always lists them.

        Unpinning stores `pinned: false` as an explicit correction; pinning
        merges normally and wins over an unpinned copy in any later merge.
        """
        nodes = list(nodes)
        for label, identifier in nodes:
            if not self.exists(label, identifier):
                close = self.suggest(label, identifier)
                hint = f"; did you mean {', '.join(close)}?" if close else ""
                raise GraphValidationError(f"no node {label}:{identifier}{hint}")
        result = self.load(
            [
                {"label": label, "id": identifier, "props": {PIN_PROP: pinned}}
                for label, identifier in nodes
            ],
            (),
            on_conflict="error" if pinned else "incoming",
        )
        return {
            "pinned" if pinned else "unpinned": [f"{l}:{i}" for l, i in nodes],
            "updated": result["updated"],
        }

    def suggest(self, label: str, identifier: str, limit: int = 5) -> list[str]:
        """Nearby node references for a lookup that found nothing."""
        import difflib

        rows = self.content.execute(
            "SELECT label, id FROM node_index WHERE label = ? OR id = ?",
            (label, identifier),
        ).fetchall()
        exact = [f"{row[0]}:{row[1]}" for row in rows if row[1] == identifier]
        same = [row[1] for row in rows if row[0] == label]
        close = [i for i in same if identifier.casefold() in i.casefold()]
        close += difflib.get_close_matches(identifier, same, n=limit, cutoff=0.6)
        return list(dict.fromkeys(exact + [f"{label}:{i}" for i in sorted(close)]))[
            :limit
        ]

    # ------------------------------------------------------------------ remove
    def orphans(self, labels: Iterable[str]) -> list[NodeRef]:
        """Nodes of the given labels with no incident edge at all."""
        for label in labels:
            _check_name("label", label)
        linked: set[NodeRef] = set()
        for row in self.content.execute("SELECT value FROM records WHERE kind='edge'"):
            linked.update(_ends(json.loads(row[0])))
        found = []
        for label in labels:
            for row in self._label_rows(label, "json_extract(value, '$.id')"):
                if (label, row[0]) not in linked:
                    found.append((label, row[0]))
        return found

    def delete(
        self,
        nodes: Iterable[NodeRef] = (),
        edges: Iterable[Record] = (),
        dry_run: bool = False,
    ) -> Report:
        """Explicitly remove nodes (with every incident edge) and edges.

        `nodes` holds (label, id) pairs, `edges` neutral edge identities. Unknown
        references are reported, not fatal. Destructive: preview with dry_run.
        """
        targets = {(label, identifier) for label, identifier in nodes}
        edge_keys = {self._key("edge", edge) for edge in edges}
        missing = sorted(
            f"{label}:{identifier}"
            for label, identifier in targets
            if not self.exists(label, identifier)
        )
        removed = []
        for label, identifier in sorted(targets):
            record = self._record("node", [label, identifier])
            if record:
                removed.append(("node", record))
        for row in self.content.execute(
            "SELECT key, value FROM records WHERE kind='edge'"
        ).fetchall():
            edge = json.loads(row[1])
            if row[0] in edge_keys or set(_ends(edge)) & targets:
                removed.append(("edge", edge))
        report = {
            "dry_run": dry_run,
            "nodes_removed": sum(kind == "node" for kind, _ in removed),
            "edges_removed": sum(kind == "edge" for kind, _ in removed),
            "missing": missing,
        }
        if dry_run or not removed:
            return report
        base = self._meta_int("revision")
        with self.content:
            for kind, record in removed:
                self._unput(kind, record)
            self._set_meta("revision", base + 1)
        self._apply_rdf_delta(base, removed, [])
        self._compact_after(len(removed))
        return report

    def search_keywords(
        self,
        keywords: Iterable[str],
        limit: int = 10,
        scope: str = "file",
        require_all: bool = True,
        source: str | None = None,
    ) -> list[Report]:
        results: list[Report] = self.search(
            keywords, limit=limit, scope=scope, require_all=require_all, source=source
        )["results"]
        return results

    def search_question(
        self, question: str, limit: int = 10, source: str | None = None
    ) -> list[Report]:
        results: list[Report] = self.search(
            tokenize(question), limit=limit, scope="file", source=source
        )["results"]
        return results

    # ------------------------------------------------------------------- stats
    def sources(self) -> list[str]:
        """Source names exactly as a package manifest lists them: Source node
        IDs plus every node's string `source`/`repository` owner tag."""
        names = {
            name
            for row in self.content.execute(
                """SELECT
                   CASE WHEN json_type(value, '$.props.source') = 'text'
                        THEN json_extract(value, '$.props.source') END,
                   CASE WHEN json_type(value, '$.props.repository') = 'text'
                        THEN json_extract(value, '$.props.repository') END
                   FROM records WHERE kind='node'"""
            )
            for name in row
        }
        names.update(
            row[0] for row in self._label_rows("Source", "json_extract(value, '$.id')")
        )
        return sorted(name for name in names if name)

    def stats(self) -> Report:
        self._ensure_rdf()
        labels: Counter[str] = Counter()
        for _, _, obj, _ in self.store.quads_for_pattern(None, RDF_TYPE, None):
            if obj.value.startswith(self.ns):
                labels[obj.value.removeprefix(self.ns)] += 1
        rels: Counter[str] = Counter()
        for _, predicate, obj, _ in self.store.quads_for_pattern(None, None, None):
            rel = predicate.value.removeprefix(self.ns)
            if (
                isinstance(obj, ox.NamedNode)
                and predicate != RDF_TYPE
                and predicate.value.startswith(self.ns)
                and not rel.startswith("_")
            ):
                rels[rel] += 1
        chunks = self.content.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        sources = self.sources()
        size = sum(p.stat().st_size for p in self.graph_path.rglob("*") if p.is_file())
        size += sum(
            p.stat().st_size
            for p in self.content_path.parent.glob(self.content_path.name + "*")
            if p.is_file()
        )
        return {
            "triples": self._triple_count(),
            "nodes": sum(labels.values()),
            "chunks": chunks,
            "sources": sources,
            "labels": dict(sorted(labels.items())),
            "rels": dict(sorted(rels.items())),
            "graph_store": str(self.graph_path),
            "content_store": str(self.content_path),
            "bytes": size,
        }
