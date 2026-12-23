"""JSONL readers split records on LF only (MRB-351, comment d5f9707d).

``str.splitlines()`` also breaks on U+0085 (NEL), U+2028 (LINE SEPARATOR) and
U+2029 (PARAGRAPH SEPARATOR). JSON permits all three unescaped inside a string,
and ``json.dumps(row, ensure_ascii=False)`` writes them raw. A reader that splits
with ``splitlines()`` therefore cuts one valid record into two fragments: a
strict reader raises on a valid file, and a tolerant reader drops the record and
counts two malformed lines.

Each reader below is exercised with a record written by
``json.dumps(row, ensure_ascii=False)`` for all three codepoints. The controls
pin the behaviour that must not change: LF and CRLF terminators, blank lines, a
missing final newline, escaped (``ensure_ascii=True``) codepoints, and genuinely
malformed rows, including the line number a strict reader reports.

The fifth call site, the Pi ``events.jsonl`` stream inside ``parse_epoch``, needs
the epoch fixtures and is tested in ``tests/test_subject_pi.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from skill_harness.extractor.clause_evidence import _scan_jsonl
from skill_harness.extractor.corpus_census import _load_jsonl as _census_load_jsonl
from skill_harness.extractor.corpus_coverage import _skill_clauses_by_slug
from skill_harness.extractor.vacuity_policy import _ADJUDICATED_KINDS, load_adjudication_records
from skill_harness.oracles.calibration.jsonl_parser import parse_pair_set
from skill_harness.sitegen import _JoinRow, _read_join_rows
from skill_harness.subject.pi import CaptureIncompleteError
from skill_harness.subject.pi.parser import _load_session_entries

SEPARATORS = pytest.mark.parametrize(
    "codepoint",
    ["\u0085", "\u2028", "\u2029"],
    ids=["U+0085", "U+2028", "U+2029"],
)

SHA = "a" * 64


def _raw(row: dict[str, Any]) -> str:
    """The record exactly as a UTF-8 JSONL writer emits it: codepoints unescaped."""
    return json.dumps(row, ensure_ascii=False)


def _write(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


def test_the_codepoints_break_splitlines_but_not_json() -> None:
    """Guards the premise: without it every case below would pass vacuously."""
    for codepoint in ("\u0085", "\u2028", "\u2029"):
        row = {"text": f"a{codepoint}b"}
        line = _raw(row) + "\n"
        assert codepoint in line, "ensure_ascii=False must leave the codepoint raw"
        assert len(line.splitlines()) == 2
        assert [json.loads(x) for x in line.split("\n") if x] == [row]


# ---------------------------------------------------------------------------
# subject/pi/parser.py: native session JSONL (strict)
# ---------------------------------------------------------------------------


def _header() -> dict[str, Any]:
    return {"type": "session", "version": 3, "id": "s-1", "cwd": "/work"}


@SEPARATORS
def test_session_jsonl_keeps_a_record_holding_a_separator(tmp_path: Path, codepoint: str) -> None:
    entry = {"type": "message", "text": f"before{codepoint}after"}
    path = _write(tmp_path / "s.jsonl", _raw(_header()) + "\n" + _raw(entry) + "\n")

    header, entries = _load_session_entries(path)

    assert header == _header()
    assert entries == [entry]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_session_jsonl_controls_unchanged(tmp_path: Path, newline: str) -> None:
    entries = [{"type": "message", "n": 1}, {"type": "message", "text": "\u2028 escaped"}]
    body = newline.join(
        [json.dumps(_header()), "", json.dumps(entries[0]), "   ", json.dumps(entries[1])]
    )
    path = _write(tmp_path / "s.jsonl", body)  # no final newline

    header, got = _load_session_entries(path)

    assert header == _header()
    assert got == entries


def test_session_jsonl_still_refuses_a_malformed_row_at_its_line(tmp_path: Path) -> None:
    body = "\n".join([json.dumps(_header()), "", "{not json", json.dumps({"type": "m"})]) + "\n"
    path = _write(tmp_path / "s.jsonl", body)

    with pytest.raises(CaptureIncompleteError, match=r"malformed session JSONL .* line 3"):
        _load_session_entries(path)


# ---------------------------------------------------------------------------
# extractor/clause_evidence.py: extraction JSONL (tolerant, counts fragments)
# ---------------------------------------------------------------------------


@SEPARATORS
def test_clause_evidence_scan_keeps_a_record_holding_a_separator(
    tmp_path: Path, codepoint: str
) -> None:
    row = {"name": "s", "source_sha256": SHA, "clause": f"one{codepoint}two"}
    path = _write(tmp_path / "x.jsonl", _raw(row) + "\n")

    assert _scan_jsonl(path) == ([row], 0)


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_clause_evidence_scan_controls_unchanged(tmp_path: Path, newline: str) -> None:
    good = [{"name": "a", "n": 1}, {"name": "b", "clause": "\u2029 escaped"}]
    body = newline.join([json.dumps(good[0]), "", "{not json", "[1, 2]", "  ", json.dumps(good[1])])
    path = _write(tmp_path / "x.jsonl", body)  # no final newline

    # The malformed row and the non-object row are each counted once.
    assert _scan_jsonl(path) == (good, 2)


# ---------------------------------------------------------------------------
# sitegen/__init__.py: extraction join rows (tolerant, silent)
# ---------------------------------------------------------------------------


@SEPARATORS
def test_sitegen_join_keeps_a_record_holding_a_separator(tmp_path: Path, codepoint: str) -> None:
    row = {"name": "skill-a", "source_sha256": SHA, "clause": f"one{codepoint}two"}
    path = _write(tmp_path / "x.jsonl", _raw(row) + "\n")

    assert _read_join_rows(path) == (_JoinRow(skill_name="skill-a", source_sha256=SHA),)


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_sitegen_join_controls_unchanged(tmp_path: Path, newline: str) -> None:
    body = newline.join(
        [
            json.dumps({"name": "a", "source_sha256": SHA}),
            "",
            "{not json",
            json.dumps({"name": "no-sha"}),
            json.dumps({"name": "b", "source_sha256": SHA, "clause": "\u0085 escaped"}),
        ]
    )
    path = _write(tmp_path / "x.jsonl", body)  # no final newline

    assert _read_join_rows(path) == (
        _JoinRow(skill_name="a", source_sha256=SHA),
        _JoinRow(skill_name="b", source_sha256=SHA),
    )


# ---------------------------------------------------------------------------
# oracles/calibration/jsonl_parser.py: calibration pair set (strict)
# ---------------------------------------------------------------------------


def _pair(pair_id: str = "p1", prompt: str = "Is this correct?") -> dict[str, Any]:
    return {
        "pair_id": pair_id,
        "axis": "citation_support",
        "prompt": prompt,
        "response_a": "Yes, because X.",
        "response_b": "No, because Y.",
        "human_preference": "A",
        "labeler_id": "labeler-001",
        "labeled_at": "2026-01-01T00:00:00Z",
    }


@SEPARATORS
def test_calibration_pair_set_keeps_a_record_holding_a_separator(
    tmp_path: Path, codepoint: str
) -> None:
    pair = _pair(prompt=f"Is this{codepoint}correct?")
    path = _write(tmp_path / "pairs.jsonl", _raw(pair) + "\n")

    pairs = parse_pair_set(path)

    assert [p.model_dump() for p in pairs] == [pair]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_calibration_pair_set_controls_unchanged(tmp_path: Path, newline: str) -> None:
    pairs = [_pair("p1"), _pair("p2", prompt="\u2028 escaped")]
    body = newline.join([json.dumps(pairs[0]), "", json.dumps(pairs[1])])
    path = _write(tmp_path / "pairs.jsonl", body)  # no final newline

    assert [p.model_dump() for p in parse_pair_set(path)] == pairs


def test_calibration_pair_set_still_refuses_a_malformed_row_at_its_line(tmp_path: Path) -> None:
    body = "\n".join([json.dumps(_pair("p1")), "", "{not json"]) + "\n"
    path = _write(tmp_path / "pairs.jsonl", body)

    with pytest.raises(ValueError, match=r"^line 3: invalid JSON"):
        parse_pair_set(path)


# ---------------------------------------------------------------------------
# extractor/corpus_census.py: census input rows (strict) -- #960
# ---------------------------------------------------------------------------


@SEPARATORS
def test_census_loader_keeps_a_record_holding_a_separator(tmp_path: Path, codepoint: str) -> None:
    row = {"slug": "s", "ok": True, "note": f"a{codepoint}b"}
    path = _write(tmp_path / "census.jsonl", _raw(row) + "\n")

    assert _census_load_jsonl(path) == [row]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_census_loader_controls_unchanged(tmp_path: Path, newline: str) -> None:
    rows = [{"slug": "a"}, {"slug": "b", "note": "\u2028 escaped"}]
    body = newline.join([json.dumps(rows[0]), "", json.dumps(rows[1])])
    path = _write(tmp_path / "census.jsonl", body)  # no final newline

    assert _census_load_jsonl(path) == rows


def test_census_loader_still_refuses_a_malformed_row_at_its_line(tmp_path: Path) -> None:
    body = "\n".join([json.dumps({"slug": "a"}), "", "{not json"]) + "\n"
    path = _write(tmp_path / "census.jsonl", body)

    with pytest.raises(ValueError, match=r"line 3: invalid JSON"):
        _census_load_jsonl(path)


# ---------------------------------------------------------------------------
# extractor/corpus_coverage.py: clauses by slug (strict, json.loads raises) -- #960
# ---------------------------------------------------------------------------


@SEPARATORS
def test_coverage_reader_keeps_a_record_holding_a_separator(tmp_path: Path, codepoint: str) -> None:
    clause = {"case": "c1", "text": f"must{codepoint}not split"}
    row = {"slug": "s", "ok": True, "clauses": [clause]}
    path = _write(tmp_path / "extract.jsonl", _raw(row) + "\n")

    assert _skill_clauses_by_slug(path) == {"s": [clause]}


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_coverage_reader_controls_unchanged(tmp_path: Path, newline: str) -> None:
    rows = [
        {"record_type": "header", "extractor_model": "m"},
        {"slug": "a", "ok": True, "clauses": [{"text": "\u2029 escaped"}]},
        {"slug": "b", "ok": False, "clauses": [{"text": "x"}]},
    ]
    body = newline.join([json.dumps(rows[0]), "", json.dumps(rows[1]), json.dumps(rows[2])])
    path = _write(tmp_path / "extract.jsonl", body)  # no final newline

    assert _skill_clauses_by_slug(path) == {"a": [{"text": "\u2029 escaped"}]}


def test_coverage_reader_still_refuses_a_malformed_row(tmp_path: Path) -> None:
    body = "\n".join([json.dumps({"slug": "a", "clauses": []}), "{not json"]) + "\n"
    path = _write(tmp_path / "extract.jsonl", body)

    with pytest.raises(json.JSONDecodeError):
        _skill_clauses_by_slug(path)


# ---------------------------------------------------------------------------
# extractor/vacuity_policy.py: adjudication records (strict, path:lineno) -- #960
# ---------------------------------------------------------------------------


def _adjudication(ctx: str = "b" * 64, receipt: str = "docs/receipt.md") -> dict[str, Any]:
    return {
        "source_sha256": SHA,
        "clause_context_sha256": ctx,
        "adjudicated_vacuity_kind": sorted(_ADJUDICATED_KINDS)[0],
        "adjudication_receipt": receipt,
    }


@SEPARATORS
def test_adjudication_loader_keeps_a_record_holding_a_separator(
    tmp_path: Path, codepoint: str
) -> None:
    record = _adjudication(receipt=f"docs/a{codepoint}b.md")
    path = _write(tmp_path / "adj.jsonl", _raw(record) + "\n")

    loaded = load_adjudication_records(path)

    assert [r.adjudication_receipt for r in loaded.values()] == [record["adjudication_receipt"]]


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["LF", "CRLF"])
def test_adjudication_loader_controls_unchanged(tmp_path: Path, newline: str) -> None:
    records = [_adjudication(), _adjudication(ctx="c" * 64, receipt="docs/\u0085.md")]
    body = newline.join([json.dumps(records[0]), "", json.dumps(records[1])])
    path = _write(tmp_path / "adj.jsonl", body)  # no final newline

    assert sorted(load_adjudication_records(path)) == [(SHA, "b" * 64), (SHA, "c" * 64)]


def test_adjudication_loader_still_refuses_a_bad_row_at_its_line(tmp_path: Path) -> None:
    bad = _adjudication(ctx="c" * 64)
    bad["adjudicated_vacuity_kind"] = "not-a-kind"
    body = "\n".join([json.dumps(_adjudication()), "", json.dumps(bad)]) + "\n"
    path = _write(tmp_path / "adj.jsonl", body)

    with pytest.raises(ValueError, match=r":3: adjudicated_vacuity_kind invalid"):
        load_adjudication_records(path)
