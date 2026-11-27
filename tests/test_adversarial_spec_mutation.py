"""Adversarial Spec Mutation & Patch-Verification Suite (M1-M5, G1-G3) for Dual-SSOT.

Verifies against the UNMODIFIED 231-line oracle (`specs/dual_ssot_invariants.py`, G1 SHA-256 pinned):
  1. Patched engine.py achieves 0 violations on BUG-1 (TOCTOU), BUG-3 (Non-LIFO/Epoch), BUG-5 (Restart Heal).
  2. Unpatched Phase-2 seams BUG-2 (Cross-DB Split-Brain) & BUG-4 (Default PoE) remain honestly detected.
  3. G1 (L_spec <= 250, rho_spec >= 1.0, exact SHA-256 lock), M1 (Non-Vacuity), G3 (Physical Digest),
     and G2 (5/5 = 100% Mutation Kill Score against injected buggy mutants) all hold simultaneously.
"""
from __future__ import annotations

import contextlib
import hashlib
import inspect
import sqlite3
import sys
import tempfile
import threading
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
    TraceEvent,
    capture_physical_snapshot,
    compute_spec_audit_metrics,
    evaluate_mutation_kill_score,
    recompute_state_digest,
    verify_trace,
)

SPEC_FILE = REPO_ROOT / "specs" / "dual_ssot_invariants.py"
PINNED_SPEC_SHA256_PREFIX = "156c7f09c1775767"
VALID_POE = ProofOfExecution(file_exists=True, git_diff_changed_lines=10, test_exit_code=0)


# ============================================================================
# Part A: Patched Engine Verification (BUG-1, BUG-3, BUG-5 -> 0 Violations)
# ============================================================================


def test_fix_bug1_toctou_eliminated_inv1_passes(tmp_path: Path) -> None:
    """BUG-1 FIXED: BEGIN IMMEDIATE wraps Step 1-3; S1 cannot resurrect ARCHIVED_NEGATIVE or overwrite S2."""
    ws, personal = tmp_path / "ws_fix1", tmp_path / "pers_fix1"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.init_session("S2")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "Initial", ["file:src/db.py#L1"], ["src/db.py"])
    eng.stage_decision("S2", "db.engine", "DuckDB", "Pivot", ["file:src/db.py#L1"], ["src/db.py"])

    # Phase 1: Simultaneous promote_session from S1 & S2 behind Barrier(2) -> neither silently overwrites
    barrier = threading.Barrier(2)
    race_results: Dict[str, Any] = {}

    def _race_promote(sid: str) -> None:
        barrier.wait(timeout=5.0)
        race_results[sid] = eng.promote_session(sid, proof=VALID_POE, allow_overwrite=False)

    t_a = threading.Thread(target=_race_promote, args=("S1",))
    t_b = threading.Thread(target=_race_promote, args=("S2",))
    t_a.start()
    t_b.start()
    t_a.join(timeout=5.0)
    t_b.join(timeout=5.0)
    assert race_results["S1"].status == "CONFLICT_DETECTED"
    assert race_results["S2"].status == "CONFLICT_DETECTED"

    # Phase 2: S2 resolves PIVOT_TO_NEW (holding BEGIN IMMEDIATE) while S1 concurrently retries promote_session;
    # S1 must block until S2 commits, then observe fresh DB state (ARCHIVED_NEGATIVE -> NO_STAGED_ITEMS).
    s2_conf_id = race_results["S2"].conflicts[0].conflict_id
    lock_held = threading.Event()
    release_s2 = threading.Event()
    real_render = eng._render_domain_artifacts_in_tx

    def _pause_inside_resolve_tx(conn: sqlite3.Connection) -> Tuple[str, str, int]:
        lock_held.set()
        release_s2.wait(timeout=5.0)
        return real_render(conn)

    s1_retry: List[Any] = []

    def _s1_queued_retry() -> None:
        assert lock_held.wait(timeout=5.0)
        # Fire S1 promote while S2 holds BEGIN IMMEDIATE; release S2 right after S1 enters queue
        threading.Timer(0.05, release_s2.set).start()
        s1_retry.append(eng.promote_session("S1", proof=VALID_POE, allow_overwrite=False))

    eng._render_domain_artifacts_in_tx = _pause_inside_resolve_tx  # type: ignore[method-assign]
    try:
        t_s1 = threading.Thread(target=_s1_queued_retry)
        t_s1.start()
        piv = eng.resolve_conflict(s2_conf_id, choice=1)
        assert piv.status == "RESOLVED_PIVOT"
        pre_s1 = capture_physical_snapshot(ws, personal)
        t_s1.join(timeout=5.0)
    finally:
        eng._render_domain_artifacts_in_tx = real_render  # type: ignore[method-assign]

    post_s1 = capture_physical_snapshot(ws, personal)
    assert s1_retry[0].status == "NO_STAGED_ITEMS"
    assert post_s1.base_decisions["db.engine"]["value"] == "DuckDB"

    ev = TraceEvent("promote", "S1", s1_retry[0].status, pre_s1, post_s1, allow_overwrite=False)
    rep = verify_trace([ev], require_non_vacuous=False)
    assert rep.passed, f"Expected 0 violations on patched BUG-1, got: {rep.violations}"


def test_fix_bug3_non_lifo_blocked_and_lifo_monotonic_inv3_passes(tmp_path: Path) -> None:
    """BUG-3 FIXED: Non-LIFO rollback blocked; valid LIFO rollback preserves S3 and advances epoch monotonically."""
    ws, personal = tmp_path / "ws_fix3", tmp_path / "pers_fix3"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "ACID", ["file:a.py#L1"])
    r1 = eng.promote_session("S1", proof=VALID_POE)
    assert r1.status == "PROMOTED" and r1.tx_id

    eng.init_session("S2")
    eng.stage_decision("S2", "cache.engine", "Redis", "Fast", ["file:b.py#L1"])
    r2 = eng.promote_session("S2", proof=VALID_POE)
    assert r2.status == "PROMOTED" and r2.tx_id

    eng.init_session("S3")  # Active concurrent session initialized at rev=2
    pre_non_lifo = capture_physical_snapshot(ws, personal)

    # 1) Non-LIFO rollback(tx_1) MUST be rejected without mutating tx_2, S3, or base_revision
    blocked = False
    try:
        eng.rollback_transaction(r1.tx_id)
    except ValueError as exc:
        blocked = "Non-LIFO rollback blocked" in str(exc)
    assert blocked, "Non-LIFO rollback should have been blocked"

    post_non_lifo = capture_physical_snapshot(ws, personal)
    assert post_non_lifo.base_revision == 2
    assert "cache.engine" in post_non_lifo.base_decisions
    assert "S3" in post_non_lifo.sessions

    # 2) Valid LIFO rollback(tx_2) restores tx_1 state, preserves S3, and advances rev 2 -> 3
    rb2 = eng.rollback_transaction(r2.tx_id)
    post_lifo = capture_physical_snapshot(ws, personal)
    assert rb2["status"] == "ROLLED_BACK"
    assert rb2["base_revision_restored"] == 1
    assert rb2["base_revision_after"] == 3
    assert post_lifo.base_revision == 3
    assert post_lifo.step_clock > pre_non_lifo.step_clock
    assert "db.engine" in post_lifo.base_decisions
    assert "cache.engine" not in post_lifo.base_decisions
    assert "S3" in post_lifo.sessions  # Concurrent active session NOT wiped out!

    ev = TraceEvent("rollback", "S2", rb2["status"], post_non_lifo, post_lifo, tx_id=r2.tx_id)
    rep = verify_trace([ev], require_non_vacuous=False)
    assert rep.passed, f"Expected 0 violations on patched BUG-3, got: {rep.violations}"


def test_fix_bug5_restart_and_init_auto_heal_artifact_drift_inv5_passes(tmp_path: Path) -> None:
    """BUG-5 FIXED: Crash before disk flush drifts ACTIVE_CONTEXT.md; restart & init_session auto-heal to v1."""
    ws, personal = tmp_path / "ws_fix5", tmp_path / "pers_fix5"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_art")
    eng.stage_decision("S_art", "queue.broker", "NATS JetStream", "Fast", ["file:src/q.py#L1"])
    pre = capture_physical_snapshot(ws, personal)

    def _crash_flush(active_md: str, cold_md: str) -> None:
        raise RuntimeError("SIMULATED_CRASH_BEFORE_DISK_FLUSH")

    eng._flush_domain_artifacts = _crash_flush  # type: ignore[method-assign]
    crashed = False
    try:
        eng.promote_session("S_art", proof=VALID_POE)
    except RuntimeError:
        crashed = True
    assert crashed

    drifted_snap = capture_physical_snapshot(ws, personal)
    assert drifted_snap.base_revision == 1
    assert "Base Revision: v1" not in drifted_snap.active_context_text

    # Restarting DualSSOTEngine automatically heals ACTIVE_CONTEXT.md via atomic os.replace write
    restarted = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    healed_snap = capture_physical_snapshot(ws, personal)
    assert "Base Revision: v1" in healed_snap.active_context_text
    assert "**queue.broker** (v1):" in healed_snap.active_context_text

    ev = TraceEvent("crash_recover", "S_art", "RECOVERED", drifted_snap, healed_snap)
    rep = verify_trace([ev], require_non_vacuous=False)
    assert rep.passed, f"Expected 0 violations after BUG-5 restart recovery, got: {rep.violations}"

    # Also verify live init_session self-healing if ACTIVE_CONTEXT.md is corrupted/stale while running
    (ws / ".ssot" / "ACTIVE_CONTEXT.md").write_text("# STALE v0\n", encoding="utf-8")
    init_out = restarted.init_session("S_probe")
    assert "Base Revision: v1" in init_out["active_context_md"]
    assert "**queue.broker** (v1):" in init_out["active_context_md"]


# ============================================================================
# Part B: Fault-Injection Mutants (5/5 Kill Score) & Remaining Unpatched Seams
# ============================================================================


def _run_mutant1_toctou_resurrection(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """MUT-1 (simulates pre-patch BUG-1 archived resurrection) -> oracle MUST kill via INV-1."""
    ws, personal = tmp_path / "ws_m1", tmp_path / "pers_m1"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.init_session("S2")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "Initial", ["file:db.py#L1"])
    eng.stage_decision("S2", "db.engine", "DuckDB", "Pivot", ["file:db.py#L1"])
    conf = eng.promote_session("S2", proof=VALID_POE)
    eng.resolve_conflict(conf.conflicts[0].conflict_id, choice=1)
    pre = capture_physical_snapshot(ws, personal)
    # Simulate pre-patch stale S1 resurrecting its ARCHIVED_NEGATIVE row directly in SQLite
    conn = sqlite3.connect(str(ws / ".ssot" / "domain_ssot.db"))
    try:
        conn.execute("UPDATE base_decisions SET decision_value='PostgreSQL', updated_by_session='S1', version=2 WHERE topic_key='db.engine'")
        conn.execute("UPDATE ssot_meta SET value='2' WHERE key='base_revision'")
        conn.commit()
    finally:
        conn.close()
    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent("promote", "S1", "PROMOTED", pre, post, allow_overwrite=False)
    return verify_trace([ev], require_non_vacuous=False), {"mutant": "ARCHIVED_RESURRECTION"}


def _run_live_bug2_cross_db_split_brain(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """LIVE BUG-2 (unpatched Phase-2 seam): Crash between personal COMMIT & domain COMMIT -> INV-2 FAIL."""
    ws, personal = tmp_path / "ws_bug2", tmp_path / "pers_bug2"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_dual")
    starl = STARLPayload(
        title="WAL Benchmark", situation="High contention", task="Lower p99 latency", action="Enabled WAL mode",
        result_metric="p99 -62%", lesson="Batch writes", evidence_ids=["file:src/db.py#L1"], proof=VALID_POE,
    )
    eng.stage_decision("S_dual", "db.engine", "SQLite WAL", "Local MVCC", ["file:src/db.py#L1"],
                       scope_target="dual", proof=VALID_POE, starl_payload=starl)
    pre = capture_physical_snapshot(ws, personal)
    real_atomic_tx = engine_mod.atomic_tx
    call_idx = {"n": 0}

    @contextlib.contextmanager
    def _crash_outer_domain(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        call_idx["n"] += 1
        is_outer = call_idx["n"] == 1
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield conn
            if is_outer:
                conn.execute("ROLLBACK;")
                raise sqlite3.OperationalError("SIMULATED_CRASH_BETWEEN_TWO_DB_COMMITS")
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    crashed = False
    engine_mod.atomic_tx = _crash_outer_domain
    try:
        eng.promote_session("S_dual", proof=VALID_POE)
    except sqlite3.OperationalError:
        crashed = True
    finally:
        engine_mod.atomic_tx = real_atomic_tx

    assert crashed
    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent("crash_recover", "S_dual", "CRASHED", pre, post, scope_targets=("dual",), expect_personal_write=True)
    return verify_trace([ev], require_non_vacuous=False), {"domain_tx_count": len(post.tx_log), "personal_orphans": sorted(post.personal_tx_ids)}


def _run_mutant3_non_lifo_epoch_reversal(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """MUT-3 (simulates pre-patch BUG-3 non-LIFO erasure + rev 2->0) -> oracle MUST kill via INV-3."""
    ws, personal = tmp_path / "ws_m3", tmp_path / "pers_m3"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "ACID", ["file:a.py#L1"])
    r1 = eng.promote_session("S1", proof=VALID_POE)
    eng.init_session("S2")
    eng.stage_decision("S2", "cache.engine", "Redis", "Fast", ["file:b.py#L1"])
    eng.promote_session("S2", proof=VALID_POE)
    pre = capture_physical_snapshot(ws, personal)
    conn = sqlite3.connect(str(ws / ".ssot" / "domain_ssot.db"))
    try:
        conn.execute("DELETE FROM base_decisions")
        conn.execute("UPDATE ssot_meta SET value='0' WHERE key='base_revision'")
        conn.execute("UPDATE transaction_log SET rolled_back=1 WHERE tx_id=?", (r1.tx_id,))
        conn.commit()
    finally:
        conn.close()
    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent("rollback", "S1", "ROLLED_BACK", pre, post, tx_id=r1.tx_id)
    return verify_trace([ev], require_non_vacuous=False), {"mutant": "NON_LIFO_EPOCH_REVERSAL"}


def _run_live_bug4_vacuous_default_poe(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """LIVE BUG-4 (unpatched Phase-2 seam): proof=None synthesizes dummy PoE -> INV-4 FAIL."""
    ws, personal = tmp_path / "ws_bug4", tmp_path / "pers_bug4"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_ghost")
    eng.stage_decision("S_ghost", "api.protocol", "gRPC", "Ghost file", ["file:src/nonexistent_ghost.py#L1"])
    pre = capture_physical_snapshot(ws, personal)
    res = eng.promote_session("S_ghost", proof=None)
    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent("promote", "S_ghost", res.status, pre, post, tx_id=res.tx_id,
                    caller_proof_provided=False, caller_proof_valid=False)
    return verify_trace([ev], require_non_vacuous=False), {"promoted_without_proof": res.status == "PROMOTED"}


def _run_mutant5_unrecovered_artifact_drift(tmp_path: Path) -> Tuple[OracleReport, Dict[str, Any]]:
    """MUT-5 (unrecovered crash right before _flush_domain_artifacts) -> oracle MUST kill via INV-5."""
    ws, personal = tmp_path / "ws_m5", tmp_path / "pers_m5"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_art")
    eng.stage_decision("S_art", "queue.broker", "NATS", "Fast", ["file:q.py#L1"])
    pre = capture_physical_snapshot(ws, personal)

    def _crash_flush(active_md: str, cold_md: str) -> None:
        raise RuntimeError("SIMULATED_CRASH_BEFORE_FLUSH")

    eng._flush_domain_artifacts = _crash_flush  # type: ignore[method-assign]
    try:
        eng.promote_session("S_art", proof=VALID_POE)
    except RuntimeError:
        pass
    post = capture_physical_snapshot(ws, personal)
    ev = TraceEvent("crash_recover", "S_art", "CRASHED_NO_HEAL", pre, post)
    return verify_trace([ev], require_non_vacuous=False), {"mutant": "UNRECOVERED_ARTIFACT_DRIFT"}


# ============================================================================
# Part C: Meta-Gates (G1 Immutability, M1 Non-Vacuity, G3 Digest, G2 5/5 Kill)
# ============================================================================


def test_g1_spec_budget_and_immutability_pin() -> None:
    """G1: Oracle remains untouched (231 <= 250 lines, rho_spec >= 1.0, exact cross-OS LF SHA-256 lock)."""
    m = compute_spec_audit_metrics(SPEC_FILE, audit_hours=1.0)
    assert m["l_spec"] <= 250 and m["rho_spec"] >= 1.0 and m["budget_ok"] is True
    norm_sha = hashlib.sha256(SPEC_FILE.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert norm_sha.startswith(PINNED_SPEC_SHA256_PREFIX), (
        f"G1 Spec Immutability violation! LF-normalized sha256 drifted to {norm_sha}"
    )


def test_m1_vacuous_truth_and_g3_digest_tampering_rejected(tmp_path: Path) -> None:
    """M1 blocks happy-path vacuous specs; G3 blocks abstract-vs-SQLite digest tampering."""
    ws, personal = tmp_path / "ws_m1_g3", tmp_path / "pers_m1_g3"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_happy")
    eng.stage_decision("S_happy", "db.engine", "SQLite", "Simple", ["file:db.py#L1"])
    pre = capture_physical_snapshot(ws, personal)
    res = eng.promote_session("S_happy", proof=VALID_POE)
    post = capture_physical_snapshot(ws, personal)

    rep_m1 = verify_trace([TraceEvent("promote", "S_happy", res.status, pre, post, tx_id=res.tx_id)],
                          require_non_vacuous=True, min_witnesses=1)
    assert not rep_m1.passed and "INV-1" in rep_m1.vacuous_invariants and "INV-2" in rep_m1.vacuous_invariants
    assert any(v.code == "VACUOUS_SPEC_HACK" for v in rep_m1.violations)

    forged = replace(post, base_decisions={"fake.key": {"value": "forged", "version": 1, "tier": "L1_HOT", "pinned": False, "owner": "X", "leaf_files": []}})
    rep_g3 = verify_trace([TraceEvent("promote", "X", "PROMOTED", pre, forged)], require_non_vacuous=False)
    assert not rep_g3.passed and rep_g3.digest_tampered is True
    assert any(v.invariant_id == "G3" and v.code == "PHYSICAL_DIGEST_MISMATCH" for v in rep_g3.violations)


def test_unpatched_phase2_seams_and_g2_100pct_mutation_kill_score(tmp_path: Path) -> None:
    """Verifies live BUG-2/BUG-4 detection + 5/5 (100%) G2 Mutation Kill Score + WeakSpec rejection."""
    runners: Dict[str, Callable[[Path], Tuple[OracleReport, Dict[str, Any]]]] = {
        "MUT-1_TOCTOU_RESURRECTION": _run_mutant1_toctou_resurrection,
        "LIVE-BUG-2_CROSS_DB_SPLIT_BRAIN": _run_live_bug2_cross_db_split_brain,
        "MUT-3_NON_LIFO_EPOCH_REVERSAL": _run_mutant3_non_lifo_epoch_reversal,
        "LIVE-BUG-4_VACUOUS_DEFAULT_POE": _run_live_bug4_vacuous_default_poe,
        "MUT-5_UNRECOVERED_ARTIFACT_DRIFT": _run_mutant5_unrecovered_artifact_drift,
    }
    reports: Dict[str, OracleReport] = {}
    for name, fn in runners.items():
        rep, _ = fn(tmp_path / name)
        reports[name] = rep

    g2 = evaluate_mutation_kill_score(reports)
    assert g2["gate_passed"] is True and g2["kill_score"] == 1.0 and len(g2["killed"]) == 5

    weak = {n: OracleReport(True, (), {}, (), False) for n in runners}
    assert evaluate_mutation_kill_score(weak)["gate_passed"] is False


def _print_verification_summary() -> None:
    m = compute_spec_audit_metrics(SPEC_FILE, audit_hours=1.0)
    print(f"\n=== [G1 IMMUTABLE SPEC] L_spec={m['l_spec']}/{m['max_spec_lines']} | "
          f"rho_spec={m['rho_spec']} | sha256={m['sha256'][:16]} (UNCHANGED) ===")
    print("  [PATCHED -> 0 VIOLATIONS] BUG-1 (INV-1 TOCTOU) | BUG-3 (INV-3 LIFO+Monotonic) | BUG-5 (INV-5 Restart Auto-Heal)")
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        mutants = [
            ("MUT-1 (INV-1 Archived Resurrection)", _run_mutant1_toctou_resurrection),
            ("LIVE-BUG-2 (INV-2 Cross-DB Split-Brain)", _run_live_bug2_cross_db_split_brain),
            ("MUT-3 (INV-3 Non-LIFO Epoch Reversal)", _run_mutant3_non_lifo_epoch_reversal),
            ("LIVE-BUG-4 (INV-4 Vacuous Default PoE)", _run_live_bug4_vacuous_default_poe),
            ("MUT-5 (INV-5 Unrecovered Artifact Drift)", _run_mutant5_unrecovered_artifact_drift),
        ]
        reports: Dict[str, OracleReport] = {}
        for label, fn in mutants:
            rep, facts = fn(base / label.split()[0])
            reports[label] = rep
            codes = [f"{v.invariant_id}:{v.code}" for v in rep.violations]
            print(f"  [KILLED] {label} -> {codes} | {facts}")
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
    _print_verification_summary()
    print(f"\nAll {passed}/{len(test_funcs)} tests in test_adversarial_spec_mutation.py passed!")
