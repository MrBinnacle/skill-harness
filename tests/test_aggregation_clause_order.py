"""The engine must assign the same bootstrap draws to the same clauses (#896)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from skill_harness.aggregation import aggregate_skill
from skill_harness.aggregation.fit import ClauseObservations, fit_skill
from skill_harness.aggregation.status import FAIL_PROB_THRESHOLD, PASS_PROB_THRESHOLD
from skill_harness.storage.migrations import open_evidence, open_evidence_readonly, open_runtime
from skill_harness.storage.repositories.evidence import (
    clauses,
    frozen_cases,
    metric_versions,
    oracle_verdicts,
    runs,
    samples,
    skills,
)
from skill_harness.storage.transaction import writer_transaction
from tests.test_audit_mutation import _verdict
from tests.test_repo_roundtrip import (
    _make_clause,
    _make_metric_version,
    _make_run,
    _make_sample,
    _make_skill,
)

# Synthetic (wins, trials). With unordered fit inputs clause-02 straddled the
# pass threshold at hash seeds 0 and 4. Equal counts alone missed this defect.
_UNEQUAL = [
    (11, 36),
    (8, 24),
    (13, 16),
    (1, 20),
    (6, 12),
    (29, 36),
    (3, 20),
    (23, 28),
    (4, 32),
    (11, 40),
    (14, 20),
    (22, 24),
]
_EQUAL = [(w, 20) for w in (2, 3, 4, 5, 6, 8, 12, 14, 15, 16, 17, 18)]
_TS = "2026-06-06T12:00:00.000Z"


def _seed(path: Path, inputs: list[ClauseObservations]) -> None:
    with closing(open_evidence(path)) as ev, writer_transaction(ev):
        skills.insert_skill(ev, _make_skill())
        metric_versions.insert_metric_version(ev, _make_metric_version("verbosity"))
        config = json.dumps({"family_size": len(inputs)})
        run = _make_run().model_copy(update={"config_json": config})
        runs.insert_run(ev, run)
        for index, obs in enumerate(inputs):
            cid = obs.clause_id
            clause = _make_clause(cid).model_copy(
                update={
                    "clause_index": index,
                    "rendering_index": index,
                    "axis": "verbosity",
                    "comparator": "decrease",
                }
            )
            clauses.insert_clause(ev, clause)
            for i in range(obs.n):
                vid = f"{cid}-{i:02d}"
                full = _make_sample(f"full-{vid}", clause_id=cid, sample_index=i)
                ablated = full.model_copy(
                    update={"sample_id": f"ablated-{vid}", "condition": "ablated"}
                )
                samples.insert_sample(ev, full)
                samples.insert_sample(ev, ablated)
                verdict = _verdict(vid, clause_id=cid).model_copy(
                    update={
                        "axis": clause.axis,
                        "metric_id": "verbosity",
                        "sample_a_id": full.sample_id,
                        "sample_b_id": ablated.sample_id,
                        "observation": float(i < obs.w),
                    }
                )
                oracle_verdicts.insert_oracle_verdict(ev, verdict)
        runs.complete_run(ev, run.run_id, _TS)
        for obs in inputs:
            frozen_cases.freeze_verdict(ev, f"{obs.clause_id}-{obs.n - 1:02d}", "mechanical")


def _report(path: Path) -> dict[str, list[object]]:
    with closing(open_evidence_readonly(path)) as ev, closing(open_runtime(":memory:")) as rt:
        report = aggregate_skill(
            "skill-1",
            evidence_conn_ro=ev,
            runtime_conn=rt,
            harness_version="test",
            generated_at_utc=_TS,
        )
    assert report.aggregation_method == "ebmom_hierarchical"
    return {
        c.clause_id: [
            c.status,
            c.sub_reason,
            c.p_win_gt_threshold,
            c.posterior_mean,
            c.credible_interval_95,
        ]
        for c in report.clauses
    }


@pytest.mark.parametrize("pairs", [_UNEQUAL, _EQUAL], ids=["unequal-n", "equal-n"])
def test_bootstrap_by_clause_is_stable(tmp_path: Path, pairs: list[tuple[int, int]]) -> None:
    inputs = [
        ClauseObservations.bernoulli(f"clause-{i:02d}", float(w), n)
        for i, (w, n) in enumerate(pairs)
    ]
    forward, reverse = tmp_path / "forward.db", tmp_path / "reverse.db"
    _seed(forward, inputs)
    _seed(reverse, inputs[::-1])

    # A direct fit in clause ID order checks the mapping independently of the engine.
    expected = {}
    for p in fit_skill(inputs).posteriors:
        status = "UNMEASURED"
        if p.p_win_gt_threshold >= PASS_PROB_THRESHOLD:
            status = "PASSED"
        elif p.p_win_gt_threshold <= FAIL_PROB_THRESHOLD:
            status = "FAILED"
        expected[p.clause_id] = [
            status,
            "underpowered" if status == "UNMEASURED" else None,
            p.p_win_gt_threshold,
            p.posterior_mean,
            [p.credible_interval_lo, p.credible_interval_hi],
        ]

    for seed in ("0", "4"):
        output = subprocess.check_output(
            [sys.executable, "-m", __name__, str(forward), str(reverse)],
            env={**os.environ, "PYTHONHASHSEED": seed},
            timeout=60,
        )
        for path, actual in zip((forward, reverse), json.loads(output), strict=True):
            context = f"{path.name}, PYTHONHASHSEED={seed}"
            assert {k: v[0] for k, v in actual.items()} == {k: v[0] for k, v in expected.items()}, (
                context
            )
            assert actual == expected, context


if __name__ == "__main__":
    print(json.dumps([_report(Path(path)) for path in sys.argv[1:]]))
