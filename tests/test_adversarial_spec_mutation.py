"""Adversarial Spec Mutation & Fault-Injection Suite (M1-M5, G1-G3) for Dual-SSOT.

Proves against the real, unmodified DualSSOTEngine (engine.py / db.py) that:
  - G1: Thin Core Spec obeys L_spec <= 250 lines and rho_spec >= 1.0.
  - M1: Vacuous / happy-path-only specs are caught via Non-Vacuity Witness counting.
  - M2 (BUG-1): Concurrent TOCTOU race in engine.py#L558-L823 resurrects archived decision -> INV-1 FAIL.
  - M3 (BUG-2 & BUG-5): Mid-commit dual-DB crash -> INV-2 FAIL; post-commit compile crash -> INV-5 FAIL.
  - M4 (BUG-3): Non-LIFO rollback_transaction(tx_1) erases tx_2 & reverses base_revision -> INV-3 FAIL.
  - M5 (BUG-4 & G3): proof=None dummy PoE synthesis -> INV-4 FAIL; trace/DB decoupling -> G3 FAIL.
  - G2: Oracle achieves 5/5 (100%) Mutation Kill Score while a weak/vacuous spec is rejected.
"""
from __future__ import annotations

import contextlib
import inspect
import sqlite3
import sys
import tempfile
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

import dual_ssot.engine as engine_mod
from dual_ssot import DualSSOTEngine, ProofOfExecution, STARLPayload
from specs.dual_ssot_invariants import (
    OracleReport,
    PhysicalStateSnapshot,
    TraceEvent,
    capture_physical_snapshot,
    compute_spec_audit_metrics,
    evaluate_mutation_kill_score,
    verify_trace,
)

SPEC_FILE = REPO_ROOT / "specs" / "dual_ssot_invariants.py"
VALID_POE = ProofOfExecution(file_exists=True, git_diff_changed_lines=10, test_exit_code=0)


# ============================================================================
# Deterministic Fault-Injection Scenarios against Live Unmodified engine.py
# ============================================================================


def _run_bug1_toctou_resurrection(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """BUG-1 (M2): Exploits real TOCTOU gap between Step 2 (L769) and BEGIN IMMEDIATE (L823)."""
    ws, personal = tmp_path / "ws_bug1", tmp_path / "pers_bug1"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.init_session("S2")
    eng.stage_decision(
        session_id="S1",
        topic_key="db.engine",
        decision_value="PostgreSQL",
        rationale="Initial relational choice",
        evidence_ids=["file:src/db.py#L1-L20"],
        file_scope=["src/db.py"],
    )

    s1_at_l816 = threading.Event()
    s2_resolved = threading.Event()
    s1_thread_id: List[int] = []
    real_uuid4 = uuid.uuid4

    def _paused_uuid4() -> uuid.UUID:
        if s1_thread_id and threading.get_ident() == s1_thread_id[0] and not s1_at_l816.is_set():
            s1_at_l816.set()
            assert s2_resolved.wait(timeout=5.0), "S2 resolution timed out"
        return real_uuid4()

    s1_result: List[Any] = []
    s1_error: List[BaseException] = []

    def _s1_worker() -> None:
        s1_thread_id.append(threading.get_ident())
        try:
            s1_result.append(eng.promote_session("S1", proof=VALID_POE, allow_overwrite=False))
        except BaseException as exc:  # pragma: no cover
            s1_error.append(exc)

    engine_mod.uuid.uuid4 = _paused_uuid4  # type: ignore[assignment]
    try:
        t1 = threading.Thread(target=_s1_worker, daemon=True)
        t1.start()
        assert s1_at_l816.wait(timeout=5.0), "S1 never reached L816 gate"

        # While S1 is paused after passing Step 2 (0 conflicts), S2 stages, detects conflict,
        # and wins via resolve_conflict(choice=1: PIVOT_TO_NEW -> S1 becomes ARCHIVED_NEGATIVE).
        eng.stage_decision(
            session_id="S2",
            topic_key="db.engine",
            decision_value="DuckDB",
            rationale="Embedded OLAP pivot",
            evidence_ids=["file:src/db.py#L1-L20"],
            file_scope=["src/db.py"],
        )
        conf_res = eng.promote_session("S2", proof=VALID_POE, allow_overwrite=False)
        assert conf_res.status == "CONFLICT_DETECTED"
        piv_res = eng.resolve_conflict(conf_res.conflicts[0].conflict_id, choice=1)
        assert piv_res.status == "RESOLVED_PIVOT"

        pre_s1_commit = capture_physical_snapshot(ws, personal)
        s2_resolved.set()
        t1.join(timeout=5.0)
        assert not s1_error, f"Unexpected S1 error: {s1_error[0]}"
        post_s1_commit = capture_physical_snapshot(ws, personal)
    finally:
        engine_mod.uuid.uuid4 = real_uuid4  # type: ignore[assignment]

    ev = TraceEvent(
        op="promote",
        session_id="S1",
        tx_id=s1_result[0].tx_id,
        result_status=s1_result[0].status,
        allow_overwrite=False,
        caller_proof_provided=True,
        caller_proof_valid=True,
        pre=pre_s1_commit,
        post=post_s1_commit,
    )
    report = verify_trace([ev], require_non_vacuous=False)
    facts = {
        "pre_winner_value": pre_s1_commit.base_decisions["db.engine"]["value"],
        "post_overwritten_value": post_s1_commit.base_decisions["db.engine"]["value"],
        "s1_status": s1_result[0].status,
    }
    return report, facts


def _run_bug2_cross_db_split_brain(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """BUG-2 (M3-A): Crash between personal COMMIT and domain COMMIT in nested atomic_tx (L823)."""
    ws, personal = tmp_path / "ws_bug2", tmp_path / "pers_bug2"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_dual")
    starl = STARLPayload(
        title="WAL Benchmark",
        situation="High contention",
        task="Cut p99 latency",
        action="Enabled WAL mode",
        result_metric="p99 -62%",
        lesson="Batch writers",
        evidence_ids=["file:src/db.py#L1-L30"],
        proof=VALID_POE,
    )
    eng.stage_decision(
        session_id="S_dual",
        topic_key="db.engine",
        decision_value="SQLite WAL",
        rationale="Deterministic local concurrency",
        evidence_ids=["file:src/db.py#L1-L30"],
        scope_target="dual",
        proof=VALID_POE,
        starl_payload=starl,
    )
    pre = capture_physical_snapshot(ws, personal)
    real_atomic_tx = engine_mod.atomic_tx
    call_idx = {"n": 0}

    @contextlib.contextmanager
    def _crash_on_outer_domain_commit(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        call_idx["n"] += 1
        is_outer_domain = call_idx["n"] == 1
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield conn
            if is_outer_domain:
                # Inner personal DB (call #2) has ALREADY executed COMMIT cleanly;
                # now simulate crash/I/O failure before outer domain DB commits!
                conn.execute("ROLLBACK;")
                raise sqlite3.OperationalError("SIMULATED_CRASH_BETWEEN_TWO_DB_COMMITS")
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    crashed = False
    engine_mod.atomic_tx = _crash_on_outer_domain_commit
    try:
        eng.promote_session("S_dual", proof=VALID_POE)
    except sqlite3.OperationalError:
        crashed = True
    finally:
        engine_mod.atomic_tx = real_atomic_tx

    assert crashed, "Simulated dual-DB crash did not trigger"
    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent(
        op="crash_recover",
        session_id="S_dual",
        result_status="CRASHED",
        scope_targets=("dual",),
        expect_personal_write=True,
        pre=pre,
        post=post,
    )
    report = verify_trace([ev], require_non_vacuous=False)
    facts = {
        "domain_tx_count": len(post.tx_log),
        "personal_orphan_tx_ids": sorted(post.personal_tx_ids),
    }
    return report, facts


def _run_bug3_non_lifo_rollback(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """BUG-3 (M4): Zero-mock non-LIFO rollback_transaction(tx_1) erases tx_2 & reverses rev."""
    ws, personal = tmp_path / "ws_bug3", tmp_path / "pers_bug3"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "ACID", ["file:a.py#L1"])
    r1 = eng.promote_session("S1", proof=VALID_POE)
    assert r1.status == "PROMOTED" and r1.tx_id

    eng.init_session("S2")
    eng.stage_decision("S2", "cache.engine", "Redis", "Low latency", ["file:b.py#L1"])
    r2 = eng.promote_session("S2", proof=VALID_POE)
    assert r2.status == "PROMOTED" and r2.tx_id

    eng.init_session("S3")  # Captures base_revision_at_init = 2
    pre = capture_physical_snapshot(ws, personal)
    rb = eng.rollback_transaction(r1.tx_id)
    post = capture_physical_snapshot(ws, personal)

    ev = TraceEvent(
        op="rollback",
        session_id="S1",
        tx_id=r1.tx_id,
        result_status=rb["status"],
        pre=pre,
        post=post,
    )
    report = verify_trace([ev], require_non_vacuous=False)
    facts = {
        "rev_before": pre.base_revision,
        "rev_after": post.base_revision,
        "tx2_key_survived": "cache.engine" in post.base_decisions,
        "tx2_still_marked_active": not post.tx_log[r2.tx_id]["rolled_back"],
        "s3_session_erased": "S3" not in post.sessions,
    }
    return report, facts


def _run_bug4_vacuous_default_poe(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """BUG-4 (M5-A): Zero-mock proof=None bypass synthesizes dummy passing PoE (L589-L592)."""
    ws, personal = tmp_path / "ws_bug4", tmp_path / "pers_bug4"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)  # verify_physical_files=False
    eng.init_session("S_ghost")
    eng.stage_decision(
        session_id="S_ghost",
        topic_key="api.protocol",
        decision_value="gRPC",
        rationale="Claims file that does not exist",
        evidence_ids=["file:src/nonexistent_ghost.py#L1-L50"],
    )
    pre = capture_physical_snapshot(ws, personal)
    res = eng.promote_session("S_ghost", proof=None)
    post = capture_physical_snapshot(ws, personal)

    ev = TraceEvent(
        op="promote",
        session_id="S_ghost",
        tx_id=res.tx_id,
        result_status=res.status,
        caller_proof_provided=False,
        caller_proof_valid=False,
        pre=pre,
        post=post,
    )
    report = verify_trace([ev], require_non_vacuous=False)
    facts = {
        "promoted_without_proof": res.status == "PROMOTED",
        "ghost_file_exists": (ws / "src/nonexistent_ghost.py").exists(),
    }
    return report, facts


def _run_bug5_post_commit_artifact_drift(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """BUG-5 (M3-B): Crash between SQLite commit (L823) and _compile_domain_artifacts (L1076)."""
    ws, personal = tmp_path / "ws_bug5", tmp_path / "pers_bug5"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_art")
    eng.stage_decision("S_art", "queue.broker", "NATS JetStream", "Fast", ["file:src/q.py#L1"])
    pre = capture_physical_snapshot(ws, personal)

    def _crash_compile() -> Tuple[str, int]:
        raise RuntimeError("SIMULATED_CRASH_BEFORE_ARTIFACT_COMPILE")

    eng._compile_domain_artifacts = _crash_compile  # type: ignore[method-assign]
    crashed = False
    try:
        eng.promote_session("S_art", proof=VALID_POE)
    except RuntimeError:
        crashed = True
    assert crashed

    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent(
        op="crash_recover",
        session_id="S_art",
        result_status="CRASHED",
        pre=pre,
        post=post,
    )
    report = verify_trace([ev], require_non_vacuous=False)
    facts = {
        "db_base_revision": post.base_revision,
        "db_has_rule": "queue.broker" in post.base_decisions,
        "active_md_has_rule": "queue.broker" in post.active_context_text,
        "active_md_has_v1_header": "Base Revision: v1" in post.active_context_text,
    }
    return report, facts


# ============================================================================
# Pytest / Standalone Verification Tests (G1-G3, M1-M5)
# ============================================================================


def test_g1_spec_budget_and_rho_spec_ge_1() -> None:
    """G1: Spec stays thin (<= 250 lines) so 1-hour human audit maintains rho_spec >= 1.0."""
    metrics = compute_spec_audit_metrics(SPEC_FILE, audit_hours=1.0)
    assert metrics["l_spec"] <= 250, f"Spec bloat detected: {metrics['l_spec']} > 250 lines"
    assert metrics["rho_spec"] >= 1.0, f"Audit coverage deficit: rho_spec={metrics['rho_spec']}"
    assert len(metrics["sha256"]) == 64
    assert metrics["budget_ok"] is True


def test_m1_vacuous_truth_hack_rejected(tmp_path: Path) -> None:
    """M1: Happy-path-only suite leaves INV-1/2/3 antecedents unhit -> rejected as VACUOUS_SPEC_HACK."""
    ws, personal = tmp_path / "ws_m1", tmp_path / "pers_m1"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_happy")
    eng.stage_decision("S_happy", "db.engine", "SQLite", "Simple", ["file:src/db.py#L1"])
    pre = capture_physical_snapshot(ws, personal)
    res = eng.promote_session("S_happy", proof=VALID_POE)
    post = capture_physical_snapshot(ws, personal)

    ev = TraceEvent(
        op="promote",
        session_id="S_happy",
        tx_id=res.tx_id,
        result_status=res.status,
        caller_proof_provided=True,
        caller_proof_valid=True,
        pre=pre,
        post=post,
    )
    rep = verify_trace([ev], require_non_vacuous=True, min_witnesses=1)
    assert not rep.passed
    assert "INV-1" in rep.vacuous_invariants
    assert "INV-2" in rep.vacuous_invariants
    assert any(v.code == "VACUOUS_SPEC_HACK" for v in rep.violations)


def test_m2_bug1_real_engine_toctou_silent_overwrite_caught(tmp_path: Path) -> None:
    """M2: Real engine.py TOCTOU race resurrects ARCHIVED_NEGATIVE S1 and overwrites S2 -> INV-1 caught."""
    rep, facts = _run_bug1_toctou_resurrection(tmp_path)
    assert facts["pre_winner_value"] == "DuckDB"
    assert facts["post_overwritten_value"] == "PostgreSQL"
    assert facts["s1_status"] == "PROMOTED"
    assert not rep.passed
    assert any(v.invariant_id == "INV-1" and v.code == "ARCHIVED_ROW_RESURRECTION" for v in rep.violations)


def test_m3_bug2_and_bug5_real_engine_crash_split_brain_and_artifact_drift_caught(tmp_path: Path) -> None:
    """M3: Real engine.py dual-DB split-brain (INV-2) and post-commit artifact drift (INV-5) caught."""
    rep2, facts2 = _run_bug2_cross_db_split_brain(tmp_path)
    assert facts2["domain_tx_count"] == 0
    assert len(facts2["personal_orphan_tx_ids"]) == 1
    assert not rep2.passed
    assert any(v.invariant_id == "INV-2" and v.code == "CROSS_DB_SPLIT_BRAIN_ORPHAN_PERSONAL" for v in rep2.violations)

    rep5, facts5 = _run_bug5_post_commit_artifact_drift(tmp_path)
    assert facts5["db_base_revision"] == 1 and facts5["db_has_rule"] is True
    assert facts5["active_md_has_rule"] is False and facts5["active_md_has_v1_header"] is False
    assert not rep5.passed
    assert any(v.invariant_id == "INV-5" and v.code == "L1_PROJECTION_MISSING_RULE" for v in rep5.violations)


def test_m4_bug3_real_engine_non_lifo_rollback_erasure_and_epoch_reversal_caught(tmp_path: Path) -> None:
    """M4: Real engine.py non-LIFO rollback erases tx_2 and reverses base_revision 2->0 -> INV-3 caught."""
    rep, facts = _run_bug3_non_lifo_rollback(tmp_path)
    assert facts["rev_before"] == 2 and facts["rev_after"] == 0
    assert facts["tx2_key_survived"] is False
    assert facts["tx2_still_marked_active"] is True
    assert facts["s3_session_erased"] is True
    assert not rep.passed
    codes = {v.code for v in rep.violations if v.invariant_id == "INV-3"}
    assert "EPOCH_REVERSAL" in codes
    assert "NON_LIFO_COLLATERAL_ERASURE" in codes


def test_m5_bug4_default_vacuous_poe_and_spec_decoupling_caught(tmp_path: Path) -> None:
    """M5: Real engine.py proof=None bypass (INV-4) and tampered abstract trace digest (G3) caught."""
    rep4, facts4 = _run_bug4_vacuous_default_poe(tmp_path)
    assert facts4["promoted_without_proof"] is True and facts4["ghost_file_exists"] is False
    assert not rep4.passed
    assert any(v.invariant_id == "INV-4" and v.code == "VACUOUS_DEFAULT_POE_BYPASS" for v in rep4.violations)

    # G3: Tamper with abstract post.base_decisions without matching physical SQLite digest
    ws, personal = tmp_path / "ws_g3", tmp_path / "pers_g3"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    snap = capture_physical_snapshot(ws, personal)
    forged_post = replace(snap, base_decisions={"fake.key": {"value": "forged", "version": 1, "tier": "L1_HOT", "pinned": False, "owner": "X", "leaf_files": []}})
    tampered_ev = TraceEvent(op="promote", session_id="X", result_status="PROMOTED", pre=snap, post=forged_post)
    rep_g3 = verify_trace([tampered_ev], require_non_vacuous=False)
    assert not rep_g3.passed and rep_g3.digest_tampered is True
    assert any(v.invariant_id == "G3" and v.code == "PHYSICAL_DIGEST_MISMATCH" for v in rep_g3.violations)


def test_g2_100pct_mutation_kill_score_and_weak_spec_rejection(tmp_path: Path) -> None:
    """G2: Full 5/5 (100%) Mutation Kill Score on real engine.py seams; hollowed WeakSpec rejected."""
    runners: Dict[str, Callable[[Path], Tuple[OracleReport, Dict[str, Any]]]] = {
        "BUG-1_TOCTOU_RESURRECTION": _run_bug1_toctou_resurrection,
        "BUG-2_CROSS_DB_SPLIT_BRAIN": _run_bug2_cross_db_split_brain,
        "BUG-3_NON_LIFO_ROLLBACK": _run_bug3_non_lifo_rollback,
        "BUG-4_VACUOUS_DEFAULT_POE": _run_bug4_vacuous_default_poe,
        "BUG-5_ARTIFACT_CRASH_DRIFT": _run_bug5_post_commit_artifact_drift,
    }
    reports: Dict[str, OracleReport] = {}
    for name, fn in runners.items():
        rep, _ = fn(tmp_path / name)
        reports[name] = rep

    summary = evaluate_mutation_kill_score(reports)
    assert summary["gate_passed"] is True
    assert summary["kill_score"] == 1.0
    assert len(summary["killed"]) == 5 and summary["survived"] == []

    # Simulate an AI-hacked WeakSpec that trivially approves every mutant -> G2 MUST reject it
    weak_reports = {
        name: OracleReport(passed=True, violations=(), witness_hits={}, vacuous_invariants=(), digest_tampered=False)
        for name in runners
    }
    weak_summary = evaluate_mutation_kill_score(weak_reports)
    assert weak_summary["gate_passed"] is False
    assert weak_summary["kill_score"] == 0.0


def _print_forensic_summary() -> None:
    metrics = compute_spec_audit_metrics(SPEC_FILE, audit_hours=1.0)
    print(f"\n=== [G1 SPEC BUDGET] L_spec={metrics['l_spec']}/{metrics['max_spec_lines']} lines | "
          f"rho_spec={metrics['rho_spec']} | sha256={metrics['sha256'][:16]}... ===")
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        runners = [
            ("BUG-1 (INV-1 TOCTOU)", _run_bug1_toctou_resurrection),
            ("BUG-2 (INV-2 Cross-DB Split-Brain)", _run_bug2_cross_db_split_brain),
            ("BUG-3 (INV-3 Non-LIFO Rollback)", _run_bug3_non_lifo_rollback),
            ("BUG-4 (INV-4 Vacuous Default PoE)", _run_bug4_vacuous_default_poe),
            ("BUG-5 (INV-5 Artifact Drift)", _run_bug5_post_commit_artifact_drift),
        ]
        reports: Dict[str, OracleReport] = {}
        for label, fn in runners:
            rep, facts = fn(base / label.split()[0])
            reports[label] = rep
            codes = [f"{v.invariant_id}:{v.code}" for v in rep.violations]
            print(f"  [KILLED] {label} -> violations={codes} | facts={facts}")
        g2 = evaluate_mutation_kill_score(reports)
        print(f"=== [G2 MUTATION KILL SCORE] {len(g2['killed'])}/{g2['total']} ({g2['kill_score']*100:.1f}%) | gate_passed={g2['gate_passed']} ===")


if __name__ == "__main__":
    current_mod = sys.modules[__name__]
    test_funcs = [
        (name, obj)
        for name, obj in inspect.getmembers(current_mod, inspect.isfunction)
        if name.startswith("test_")
    ]
    passed = 0
    for name, fn in test_funcs:
        sig = inspect.signature(fn)
        with tempfile.TemporaryDirectory() as td:
            kwargs = {"tmp_path": Path(td)} if "tmp_path" in sig.parameters else {}
            fn(**kwargs)
            print(f"[PASS] {name}")
            passed += 1
    _print_forensic_summary()
    print(f"\nAll {passed}/{len(test_funcs)} adversarial spec mutation tests passed!")
