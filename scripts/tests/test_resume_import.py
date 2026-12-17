"""Resumable staged import: time budget, kills at any unit, progress lines."""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_stream_import import (
    corpus,
    leftovers,
    link,
    package_of,
    snapshot,
    thing,
)

import kg as cli
import store
from store import KG

BATCH = 3


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    monkeypatch.setenv("KG_HOME", str(path))
    monkeypatch.setenv("KG_USAGE", "0")
    return path


@pytest.fixture(autouse=True)
def small_units(monkeypatch):
    # Several units per phase even on a tiny corpus.
    monkeypatch.setattr(store, "FTS_CHUNK_ROWS", 2)
    monkeypatch.setattr(store, "RDF_CHUNK_RECORDS", 4)
    monkeypatch.setattr(store, "BULK_INDEX_MIN", 2)


def state_files(home):
    return sorted(path.name for path in home.iterdir() if path.name.startswith("."))


def expected_after(package, base=()):
    with KG("plain", create=True) as plain:
        if base:
            plain.load(*base)
        plain.import_package(package)
        return snapshot(plain)


def run_until_done(name, package, **kwargs):
    """Rerun a budgeted import, one fresh process-like KG per run."""
    reports = []
    for _ in range(500):
        with KG(name, create=True) as graph:
            report = graph.import_package(package, batch_records=BATCH, **kwargs)
        reports.append(report)
        if report.get("status") != "incomplete":
            return reports
    raise AssertionError("import never finished")


def test_zero_budget_makes_one_unit_per_run_and_ends_with_the_same_graph(
    home, tmp_path
):
    package = package_of("src", corpus(count=12), tmp_path)
    base: tuple[list[dict[str, Any]], list[dict[str, Any]]] = (
        [thing("mine", marker="old")],
        [],
    )
    expected = expected_after(package, base)
    with KG("dst", create=True) as graph:
        graph.load(*base)
        before = snapshot(graph)
    reports = run_until_done("dst", package, time_budget=0)
    phases = [r["phase"] for r in reports[:-1]]
    for phase in ("scan", "probe", "merge", "index", "rdf", "compact"):
        assert phase in phases
    assert len(reports) > 10
    for report in reports[:-1]:
        assert report["resumable"] is True
        assert report["done"] <= report["total"]
    assert "status" not in reports[-1]
    with KG("dst") as graph:
        assert snapshot(graph) == expected
    assert leftovers(home) == []
    assert state_files(home) == []
    # Every unfinished run left the live graph exactly as it was.
    assert before != expected


def test_budgeted_import_into_a_graph_built_by_a_budgeted_import(home, tmp_path):
    first = package_of("a", corpus(count=8), tmp_path)
    second = package_of("b", corpus(count=16), tmp_path)
    with KG("plain", create=True) as plain:
        plain.import_package(first)
        plain.import_package(second)
        expected = snapshot(plain)
    run_until_done("dst", first, time_budget=0)
    reports = run_until_done("dst", second, time_budget=0)
    assert reports[-1]["created"] > 0
    with KG("dst") as graph:
        assert snapshot(graph) == expected
    assert leftovers(home) == []
    assert state_files(home) == []


def test_unfinished_runs_never_change_the_live_graph(home, tmp_path):
    package = package_of("src", corpus(count=12), tmp_path)
    with KG("dst", create=True) as graph:
        graph.load([thing("mine")], [])
        before = snapshot(graph)
    for _ in range(25):
        with KG("dst") as graph:
            report = graph.import_package(package, batch_records=BATCH, time_budget=0)
            assert report["status"] == "incomplete"
            assert snapshot(graph) == before


class Killed(BaseException):
    """A host timeout: nothing after it runs, committed state stays."""


KILL_POINTS = [
    ("_PackageIndex", "add", 7),
    ("KG", "_merge_records", 2),
    ("KG", "_fts_chunk", 2),
    ("KG", "_rdf_chunk", 3),
    ("KG", "_compact_after", 1),
    ("KG", "_quick_check", 1),
    ("KG", "_import_usage", 1),
]


@pytest.mark.parametrize(("owner", "method", "nth"), KILL_POINTS)
def test_kill_at_any_unit_resumes_to_the_same_graph(
    home, tmp_path, monkeypatch, owner, method, nth
):
    package = package_of(
        "src", corpus(count=40), tmp_path, use=[("Thing", "t1"), ("Lesson", "l1")]
    )
    base: tuple[list[dict[str, Any]], list[dict[str, Any]]] = ([thing("mine")], [])
    expected = expected_after(package, base)
    target = getattr(store, owner)
    original = getattr(target, method)
    calls = {"n": 0}

    def dies(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == nth:
            raise Killed
        return original(*args, **kwargs)

    with KG("dst", create=True) as graph:
        graph.load(*base)
        before = snapshot(graph)
    monkeypatch.setattr(target, method, dies)
    graph = KG("dst")
    with pytest.raises(Killed):
        graph.import_package(package, batch_records=BATCH)
    graph.close()
    monkeypatch.setattr(target, method, original)
    if method != "_import_usage":
        with KG("dst") as graph:
            assert snapshot(graph) == before
    with KG("dst") as graph:
        graph.import_package(package, batch_records=BATCH)
        assert snapshot(graph) == expected
    with KG("plain") as plain, KG("dst") as graph:
        assert graph.usage_rows() == plain.usage_rows()
    assert leftovers(home) == []


def test_resume_skips_batches_already_merged_into_the_stage(
    home, tmp_path, monkeypatch
):
    package = package_of("src", corpus(count=40), tmp_path)
    merged = []
    original = KG._merge_records
    armed = [True]

    def spy(self, kind, records, *args, **kwargs):
        if store.STAGING_INFIX in self.name:
            merged.append(len(records))
            if armed[0] and len(merged) == 6:
                armed[0] = False
                raise Killed
        return original(self, kind, records, *args, **kwargs)

    monkeypatch.setattr(KG, "_merge_records", spy)
    graph = KG("dst", create=True)
    with pytest.raises(Killed):
        graph.import_package(package, batch_records=BATCH)
    graph.close()
    first = list(merged)
    merged.clear()
    with KG("dst") as graph:
        graph.import_package(package, batch_records=BATCH)
    nodes, edges = corpus(count=40)
    assert sum(first[:-1]) + sum(merged) == len(nodes) + len(edges)


def test_stage_copy_happens_once_across_runs(home, tmp_path, monkeypatch):
    package = package_of("src", corpus(count=12), tmp_path)
    copies = []
    original = KG._stage_copy

    def counted(self, *args, **kwargs):
        copies.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(KG, "_stage_copy", counted)
    run_until_done("dst", package, time_budget=0)
    assert len(copies) == 1


def test_another_package_or_options_discard_the_pending_stage(home, tmp_path):
    first = package_of("src", corpus(count=12), tmp_path)
    second = package_of("other", corpus(count=12, marker="v2"), tmp_path)
    with KG("dst", create=True) as graph:
        for _ in range(12):
            report = graph.import_package(first, batch_records=BATCH, time_budget=0)
        assert report["status"] == "incomplete"
    expected = expected_after(second)
    with KG("dst") as graph:
        graph.import_package(second, batch_records=BATCH)
        assert snapshot(graph) == expected
    assert leftovers(home) == []
    # Same package, other options: a fresh start as well.
    with KG("dst2", create=True) as graph:
        for _ in range(12):
            graph.import_package(first, batch_records=BATCH, time_budget=0)
        report = graph.import_package(first, batch_records=4, replace=True)
        assert "status" not in report


def test_a_write_between_runs_is_never_lost(home, tmp_path):
    package = package_of("src", corpus(count=12), tmp_path)
    with KG("dst", create=True) as graph:
        for _ in range(15):
            report = graph.import_package(package, batch_records=BATCH, time_budget=0)
        assert report["status"] == "incomplete"
        graph.load([thing("written-between-runs")], [])
    reports = run_until_done("dst", package, time_budget=0)
    assert "status" not in reports[-1]
    with KG("dst") as graph:
        assert graph.exists("Thing", "written-between-runs")
        assert graph.exists("Thing", "t11")


def test_conflicts_found_across_runs_are_reported_completely(home, tmp_path):
    nodes, edges = corpus(count=12)
    package = package_of("src", (nodes, edges), tmp_path)
    clashing = [thing(f"t{i}", n=-i, marker="v1") for i in (1, 6, 11)]
    with KG("dst", create=True) as graph:
        graph.load(clashing, [])
        before = snapshot(graph)
    with pytest.raises(store.GraphValidationError) as caught:
        run_until_done("dst", package, time_budget=0)
    assert str(caught.value).startswith("3 property conflicts")
    for key in ('["Thing","t1"]', '["Thing","t6"]', '["Thing","t11"]'):
        assert key in str(caught.value)
    with KG("dst") as graph:
        assert snapshot(graph) == before
    assert leftovers(home) == []
    assert state_files(home) == []


def test_dry_run_ignores_the_budget_and_keeps_a_pending_job(home, tmp_path):
    package = package_of("src", corpus(count=12), tmp_path)
    with KG("dst", create=True) as graph:
        for _ in range(12):
            graph.import_package(package, batch_records=BATCH, time_budget=0)
        pending = state_files(home) + leftovers(home)
        assert any(name.endswith(store.RESUME_SUFFIX) for name in pending)
        report = graph.import_package(
            package, batch_records=BATCH, time_budget=0, dry_run=True
        )
        assert report["dry_run"] is True and "status" not in report
        assert state_files(home) + leftovers(home) == pending
    reports = run_until_done("dst", package, time_budget=0)
    assert "status" not in reports[-1]


def test_progress_lines_cover_every_phase(home, tmp_path):
    package = package_of("src", corpus(count=40), tmp_path)
    events: list[dict[str, Any]] = []
    with KG("dst", create=True) as graph:
        graph.load([thing("mine")], [])
        graph.import_package(package, batch_records=BATCH, progress=events.append)
    phases = []
    for event in events:
        assert event["progress"] == "import" and event["graph"] == "dst"
        assert 0 <= event["done"] <= event["total"]
        assert event["elapsed_s"] >= 0
        if event["phase"] not in phases:
            phases.append(event["phase"])
    assert phases == [
        "scan",
        "probe",
        "stage",
        "merge",
        "index",
        "rdf",
        "compact",
        "check",
        "swap",
    ]
    last = {}
    for event in events:
        last[event["phase"]] = event
    assert all(event["done"] == event["total"] for event in last.values())


def test_cli_time_budget_exits_3_and_prints_progress_on_stderr(
    home, tmp_path, capsys, monkeypatch
):
    package = package_of("src", corpus(count=12), tmp_path)
    monkeypatch.setattr(store, "IMPORT_BATCH_RECORDS", BATCH)
    args = cli.build_parser().parse_args(
        ["import", "dst", "--file", package, "--time-budget", "0"]
    )
    runs = 0
    while True:
        runs += 1
        assert runs < 200
        with KG("dst", create=True) as graph:
            code: str | int | None = 0
            try:
                cli.run(args, graph)
            except SystemExit as exit_:
                code = exit_.code
        captured = capsys.readouterr()
        report = json.loads(captured.out)
        lines = [json.loads(line) for line in captured.err.splitlines() if line]
        assert lines and all(line["progress"] == "import" for line in lines)
        if code == 0:
            break
        assert code == 3
        assert report["status"] == "incomplete" and report["resumable"] is True
    assert runs > 1
    assert "status" not in report and report["created"] > 0


def test_rdf_rebuild_resumes_after_a_kill_on_open(home, tmp_path, monkeypatch):
    nodes, edges = corpus(count=30)
    with KG("dst", create=True) as graph:
        graph.load(nodes, edges)
        expected = snapshot(graph)
        with graph.content:
            graph._set_meta("rdf_revision", "0")
    chunks = []
    original = KG._rdf_chunk

    def dies(self, *args, **kwargs):
        chunks.append(1)
        if len(chunks) == 4:
            raise Killed
        return original(self, *args, **kwargs)

    monkeypatch.setattr(KG, "_rdf_chunk", dies)
    with pytest.raises(Killed):
        KG("dst")
    first = len(chunks) - 1
    chunks.clear()
    monkeypatch.setattr(KG, "_rdf_chunk", original)
    counted = []

    def count(self, *args, **kwargs):
        counted.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(KG, "_rdf_chunk", count)
    with KG("dst") as graph:
        assert snapshot(graph) == expected
    total = -(-len(nodes) // store.RDF_CHUNK_RECORDS) + -(
        -len(edges) // store.RDF_CHUNK_RECORDS
    )
    assert first + len(counted) == total


def test_small_packages_ignore_the_budget(home, tmp_path):
    package = package_of("src", corpus(), tmp_path)
    with KG("dst", create=True) as graph:
        report = graph.import_package(package, time_budget=0)
    assert "status" not in report


def test_edges_only_delta_with_budget(home, tmp_path):
    nodes, edges = corpus(count=12)
    package = package_of(
        "src", (nodes, edges + [link("t0", "t5", rel="SKIP")]), tmp_path
    )
    expected = expected_after(package, (nodes, edges))
    with KG("dst", create=True) as graph:
        graph.load(nodes, edges)
    run_until_done("dst", package, time_budget=0)
    with KG("dst") as graph:
        assert snapshot(graph) == expected
