"""Adversarial Spec Mutation & Full 5/5 Patch-Verification Suite (M1-M5, G1-G3) for Dual-SSOT.

Verifies against the UNMODIFIED 231-line oracle (`specs/dual_ssot_invariants.py`, G1 SHA-256 locked):
  1. Patched engine.py achieves 0 violations across ALL 5 invariants (INV-1..INV-5):
       - BUG-1 FIXED: Single BEGIN IMMEDIATE wraps Step 1-3 (no TOCTOU resurrection/silent overwrite).
       - BUG-2 FIXED: Single-connection SQLite ATTACH `personal` commit + startup WAL orphan pruning.
       - BUG-3 FIXED: Strict LIFO rollback guard + monotonic rev/clock + concurrent session preservation.
       - BUG-4 FIXED: Secure-by-default `require_explicit_proof=True` blocks `proof=None` dummy PoE.
       - BUG-5 FIXED: In-tx L1 compaction + atomic os.replace flush + restart/init_session auto-heal.
  2. Full end-to-end trace passes with `require_non_vacuous=True` (all 5 invariant antecedents hit >= 1).
  3. G1 (L_spec <= 250, rho_spec >= 1.0, exact LF SHA-256 lock), M1 (Non-Vacuity), G3 (Physical Digest),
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
from dual_ssot import DualSSOTEngine, ProofOfExecution, STARLPayload, create_mcp_server
from specs.dual_ssot_invariants import (
    OracleReport,
    TraceEvent,
    capture_physical_snapshot,
    compute_spec_audit_metrics,
    evaluate_mutation_kill_score,
    verify_trace,
)

SPEC_FILE = REPO_ROOT / "specs" / "dual_ssot_invariants.py"
PINNED_SPEC_SHA256_PREFIX = "156c7f09c1775767"
VALID_POE = ProofOfExecution(file_exists=True, git_diff_changed_lines=10, test_exit_code=0)


# ============================================================================
# Part A: Full 5/5 Patched Engine Conformance (BUG-1..BUG-5 -> 0 Violations)
# ============================================================================


def test_fix_bug1_toctou_eliminated_inv1_passes(tmp_path: Path) -> None:
    """BUG-1 FIXED: Single BEGIN IMMEDIATE blocks concurrent silent overwrite & archived resurrection."""
    ws, personal = tmp_path / "ws_fix1", tmp_path / "pers_fix1"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.init_session("S2")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "Initial", ["file:src/db.py#L1"], ["src/db.py"])
    eng.stage_decision("S2", "db.engine", "DuckDB", "Pivot", ["file:src/db.py#L1"], ["src/db.py"])

    barrier = threading.Barrier(2)
    race_results: Dict[str, Any] = {}

    def _race_promote(sid: str) -> None:
        barrier.wait(timeout=5.0)
        race_results[sid] = eng.promote_session(sid, proof=VALID_POE, allow_overwrite=False)

    t_a, t_b = threading.Thread(target=_race_promote, args=("S1",)), threading.Thread(target=_race_promote, args=("S2",))
    t_a.start(); t_b.start(); t_a.join(timeout=5.0); t_b.join(timeout=5.0)
    assert race_results["S1"].status == "CONFLICT_DETECTED"
    assert race_results["S2"].status == "CONFLICT_DETECTED"

    s2_conf_id = race_results["S2"].conflicts[0].conflict_id
    lock_held, release_s2 = threading.Event(), threading.Event()
    real_render = eng._render_domain_artifacts_in_tx

    def _pause_inside_resolve_tx(conn: sqlite3.Connection) -> Tuple[str, str, int]:
        lock_held.set()
        release_s2.wait(timeout=5.0)
        return real_render(conn)

    s1_retry: List[Any] = []

    def _s1_queued_retry() -> None:
        assert lock_held.wait(timeout=5.0)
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

    rep = verify_trace([TraceEvent("promote", "S1", s1_retry[0].status, pre_s1, post_s1)], require_non_vacuous=False)
    assert rep.passed, f"BUG-1 violations: {rep.violations}"


def test_fix_bug2_attach_single_tx_and_orphan_heal_inv2_passes(tmp_path: Path) -> None:
    """BUG-2 FIXED: Single-connection SQLite ATTACH rolls back both DBs atomically + startup heals WAL orphans."""
    ws, personal = tmp_path / "ws_fix2", tmp_path / "pers_fix2"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal, project_id="proj_alpha")
    eng.init_session("S_dual")
    starl = STARLPayload(
        title="WAL Benchmark", situation="High contention", task="Lower p99 latency",
        action="Enabled WAL mode", result_metric="p99 -62%", lesson="Batch writes",
        evidence_ids=["file:src/db.py#L1"], proof=VALID_POE,
    )
    eng.stage_decision(
        "S_dual", "db.engine", "SQLite WAL", "Single-tx ATTACH", ["file:src/db.py#L1"],
        scope_target="dual", proof=VALID_POE, starl_payload=starl,
    )
    pre = capture_physical_snapshot(ws, personal)

    # 1) Simulate crash right before COMMIT inside the SINGLE ATTACH transaction -> BOTH DBs roll back!
    real_atomic_tx = engine_mod.atomic_tx

    @contextlib.contextmanager
    def _fail_before_commit(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE;")
        try:
            yield conn
            conn.execute("ROLLBACK;")
            raise sqlite3.OperationalError("SIMULATED_CRASH_BEFORE_ATTACH_COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    crashed = False
    engine_mod.atomic_tx = _fail_before_commit
    try:
        eng.promote_session("S_dual", proof=VALID_POE)
    except sqlite3.OperationalError:
        crashed = True
    finally:
        engine_mod.atomic_tx = real_atomic_tx

    assert crashed
    post_crash = capture_physical_snapshot(ws, personal)
    assert len(post_crash.tx_log) == 0
    assert len(post_crash.personal_tx_ids) == 0  # Zero split-brain orphan!

    rep = verify_trace(
        [TraceEvent("crash_recover", "S_dual", "CRASHED", pre, post_crash,
                    scope_targets=("dual",), expect_personal_write=True)],
        require_non_vacuous=False,
    )
    assert rep.passed, f"BUG-2 single-tx rollback violations: {rep.violations}"

    # 2) Defense-in-depth WAL power-cut simulation: inject an orphan row for proj_alpha AND a valid row
    #    for another project (proj_other); restarting proj_alpha must prune ONLY proj_alpha's orphan.
    pconn = sqlite3.connect(str(personal / "personal_ssot.db"))
    try:
        for pid, tid in (("proj_alpha", "tx_orphan_powercut"), ("proj_other", "tx_other_valid")):
            pconn.execute(
                """
                INSERT INTO starl_achievements (
                    project_id, session_id, title, situation, task, action, result_metric,
                    lesson, evidence_json, proof_json, tags_json, tx_id, created_at
                ) VALUES (?, 's', 't', 'sit', 'tsk', 'act', 'res', 'les', '[]', '{}', '[]', ?, '2026-11-27T00:00:00Z')
                """,
                (pid, tid),
            )
        pconn.commit()
    finally:
        pconn.close()

    DualSSOTEngine(workspace_path=ws, personal_dir=personal, project_id="proj_alpha")
    pconn = sqlite3.connect(str(personal / "personal_ssot.db"))
    try:
        remaining = {r[0]: r[1] for r in pconn.execute("SELECT project_id, tx_id FROM starl_achievements")}
    finally:
        pconn.close()
    assert "proj_alpha" not in remaining
    assert remaining.get("proj_other") == "tx_other_valid"


def test_fix_bug3_non_lifo_blocked_and_lifo_monotonic_inv3_passes(tmp_path: Path) -> None:
    """BUG-3 FIXED: Non-LIFO rollback blocked; valid LIFO rollback preserves S3 and advances epoch monotonically."""
    ws, personal = tmp_path / "ws_fix3", tmp_path / "pers_fix3"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S1")
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "ACID", ["file:a.py#L1"])
    r1 = eng.promote_session("S1", proof=VALID_POE)
    eng.init_session("S2")
    eng.stage_decision("S2", "cache.engine", "Redis", "Fast", ["file:b.py#L1"])
    r2 = eng.promote_session("S2", proof=VALID_POE)
    eng.init_session("S3")
    pre = capture_physical_snapshot(ws, personal)

    blocked = False
    try:
        eng.rollback_transaction(r1.tx_id)  # type: ignore[arg-type]
    except ValueError as exc:
        blocked = "Non-LIFO rollback blocked" in str(exc)
    assert blocked

    post_blocked = capture_physical_snapshot(ws, personal)
    assert post_blocked.base_revision == 2 and "cache.engine" in post_blocked.base_decisions and "S3" in post_blocked.sessions

    rb2 = eng.rollback_transaction(r2.tx_id)  # type: ignore[arg-type]
    post_lifo = capture_physical_snapshot(ws, personal)
    assert rb2["base_revision_restored"] == 1 and rb2["base_revision_after"] == 3
    assert post_lifo.base_revision == 3 and post_lifo.step_clock > pre.step_clock
    assert "db.engine" in post_lifo.base_decisions and "cache.engine" not in post_lifo.base_decisions
    assert "S3" in post_lifo.sessions

    rep = verify_trace([TraceEvent("rollback", "S2", rb2["status"], post_blocked, post_lifo, tx_id=r2.tx_id)],
                       require_non_vacuous=False)
    assert rep.passed, f"BUG-3 violations: {rep.violations}"


def test_fix_bug4_strict_default_poe_blocks_none_bypass_inv4_passes(tmp_path: Path) -> None:
    """BUG-4 FIXED: Default DualSSOTEngine rejects proof=None bypass; MCP server keeps explicit opt-in compat."""
    ws, personal = tmp_path / "ws_fix4", tmp_path / "pers_fix4"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)  # require_explicit_proof=True by default
    eng.init_session("S_ghost")
    eng.stage_decision("S_ghost", "api.protocol", "gRPC", "Unverified ghost", ["file:src/nonexistent_ghost.py#L1"])
    pre = capture_physical_snapshot(ws, personal)
    res = eng.promote_session("S_ghost", proof=None)
    post = capture_physical_snapshot(ws, personal)

    assert res.status == "REJECTED_PROOF_OF_EXECUTION"
    assert "api.protocol" not in post.base_decisions
    assert any("proof=None bypass disabled" in r for r in res.rejection_reasons)

    rep = verify_trace(
        [TraceEvent("promote", "S_ghost", res.status, pre, post,
                    caller_proof_provided=False, caller_proof_valid=False)],
        require_non_vacuous=False,
    )
    assert rep.passed, f"BUG-4 violations: {rep.violations}"

    # Verify MCP backward-compat default (require_explicit_proof=False unless DUAL_SSOT_STRICT_POE=1)
    _, mcp_eng = create_mcp_server(workspace_path=tmp_path / "ws_mcp", personal_dir=tmp_path / "pers_mcp")
    assert mcp_eng.require_explicit_proof is False
    _, strict_mcp_eng = create_mcp_server(
        workspace_path=tmp_path / "ws_mcp_s", personal_dir=tmp_path / "pers_mcp_s", require_explicit_proof=True
    )
    assert strict_mcp_eng.require_explicit_proof is True


def test_fix_bug5_restart_and_init_auto_heal_artifact_drift_inv5_passes(tmp_path: Path) -> None:
    """BUG-5 FIXED: Post-commit disk flush crash auto-heals on restart and on live init_session."""
    ws, personal = tmp_path / "ws_fix5", tmp_path / "pers_fix5"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("S_art")
    eng.stage_decision("S_art", "queue.broker", "NATS JetStream", "Fast", ["file:src/q.py#L1"])

    def _crash_flush(active_md: str, cold_md: str) -> None:
        raise RuntimeError("SIMULATED_CRASH_BEFORE_DISK_FLUSH")

    eng._flush_domain_artifacts = _crash_flush  # type: ignore[method-assign]
    crashed = False
    try:
        eng.promote_session("S_art", proof=VALID_POE)
    except RuntimeError:
        crashed = True
    assert crashed
    drifted = capture_physical_snapshot(ws, personal)
    assert drifted.base_revision == 1 and "Base Revision: v1" not in drifted.active_context_text

    restarted = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    healed = capture_physical_snapshot(ws, personal)
    assert "Base Revision: v1" in healed.active_context_text and "**queue.broker** (v1):" in healed.active_context_text

    rep = verify_trace([TraceEvent("crash_recover", "S_art", "RECOVERED", drifted, healed)], require_non_vacuous=False)
    assert rep.passed, f"BUG-5 violations: {rep.violations}"

    (ws / ".ssot" / "ACTIVE_CONTEXT.md").write_text("# STALE v0\n", encoding="utf-8")
    out = restarted.init_session("S_probe")
    assert "Base Revision: v1" in out["active_context_md"] and "**queue.broker** (v1):" in out["active_context_md"]


def test_full_5_of_5_end_to_end_non_vacuous_trace_passes(tmp_path: Path) -> None:
    """End-to-end trace hitting ALL 5 invariant antecedents (M1 Non-Vacuity) with 0 violations."""
    ws, personal = tmp_path / "ws_e2e", tmp_path / "pers_e2e"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    events: List[TraceEvent] = []

    # Step 1 (INV-2, INV-4, INV-5): Valid dual-scope commit with explicit PoE
    eng.init_session("S1")
    starl = STARLPayload(
        title="MVCC Lock Fix", situation="TOCTOU race", task="Serialize writes", action="Unified BEGIN IMMEDIATE",
        result_metric="0 races", lesson="Lock before read", evidence_ids=["file:src/engine.py#L1"], proof=VALID_POE,
    )
    eng.stage_decision("S1", "db.engine", "PostgreSQL", "ACID", ["file:src/engine.py#L1"],
                       scope_target="dual", proof=VALID_POE, starl_payload=starl)
    pre1 = capture_physical_snapshot(ws, personal)
    r1 = eng.promote_session("S1", proof=VALID_POE)
    post1 = capture_physical_snapshot(ws, personal)
    events.append(TraceEvent("promote", "S1", r1.status, pre1, post1, tx_id=r1.tx_id,
                             scope_targets=("dual",), expect_personal_write=True))

    # Step 2 (INV-1): Competing session S2 collides on db.engine -> properly returns CONFLICT_DETECTED
    eng.init_session("S2")
    eng.stage_decision("S2", "db.engine", "DuckDB", "Alt", ["file:src/engine.py#L1"])
    pre2 = capture_physical_snapshot(ws, personal)
    r2 = eng.promote_session("S2", proof=VALID_POE)
    post2 = capture_physical_snapshot(ws, personal)
    assert r2.status == "CONFLICT_DETECTED"
    events.append(TraceEvent("promote", "S2", r2.status, pre2, post2))

    # Step 3 (INV-3, INV-2, INV-5): Valid LIFO rollback of r1 advances epoch monotonically & reverts personal DB
    pre3 = capture_physical_snapshot(ws, personal)
    rb1 = eng.rollback_transaction(r1.tx_id)  # type: ignore[arg-type]
    post3 = capture_physical_snapshot(ws, personal)
    events.append(TraceEvent("rollback", "S1", rb1["status"], pre3, post3, tx_id=r1.tx_id, scope_targets=("dual",)))

    rep = verify_trace(events, require_non_vacuous=True, min_witnesses=1)
    assert rep.passed, f"E2E violations: {rep.violations} | hits={rep.witness_hits}"
    assert rep.vacuous_invariants == ()
    assert all(c >= 1 for c in rep.witness_hits.values())


# ============================================================================
# Part B: Meta-Gates (G1 Immutability, M1 Non-Vacuity, G3 Digest, G2 5/5 Kill)
# ============================================================================


def _run_mutant(kind: str, tmp_path: Path) -> Tuple[OracleReport, str]:
    """Injects each of the 5 canonical fault classes (MUT-1..MUT-5) to test oracle sharpness (G2)."""
    ws, personal = tmp_path / f"ws_{kind}", tmp_path / f"pers_{kind}"
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    if kind == "MUT-1":
        eng.init_session("S1"); eng.init_session("S2")
        eng.stage_decision("S1", "db.engine", "PostgreSQL", "Init", ["file:a.py#L1"])
        eng.stage_decision("S2", "db.engine", "DuckDB", "Pivot", ["file:a.py#L1"])
        c = eng.promote_session("S2", proof=VALID_POE)
        eng.resolve_conflict(c.conflicts[0].conflict_id, choice=1)
        pre = capture_physical_snapshot(ws, personal)
        conn = sqlite3.connect(str(ws / ".ssot" / "domain_ssot.db"))
        conn.execute("UPDATE base_decisions SET decision_value='PostgreSQL', updated_by_session='S1', version=2 WHERE topic_key='db.engine'")
        conn.commit(); conn.close()
        post = capture_physical_snapshot(ws, personal)
        return verify_trace([TraceEvent("promote", "S1", "PROMOTED", pre, post)], require_non_vacuous=False), "INV-1"
    if kind == "MUT-2":
        pre = capture_physical_snapshot(ws, personal)
        pconn = sqlite3.connect(str(personal / "personal_ssot.db"))
        pconn.execute(
            "INSERT INTO starl_achievements (project_id, session_id, title, situation, task, action, result_metric, "
            "lesson, evidence_json, proof_json, tags_json, tx_id, created_at) "
            "VALUES ('p', 's', 't', 'sit', 'tsk', 'act', 'res', 'les', '[]', '{}', '[]', 'tx_orphan_mut2', '2026-11-27T00:00:00Z')"
        )
        pconn.commit(); pconn.close()
        post = capture_physical_snapshot(ws, personal)
        return verify_trace([TraceEvent("crash_recover", "S", "CRASHED", pre, post, scope_targets=("dual",), expect_personal_write=True)],
                            require_non_vacuous=False), "INV-2"
    if kind == "MUT-3":
        eng.init_session("S1"); eng.stage_decision("S1", "db.engine", "PG", "ACID", ["file:a.py#L1"])
        r1 = eng.promote_session("S1", proof=VALID_POE)
        eng.init_session("S2"); eng.stage_decision("S2", "cache.engine", "Redis", "Fast", ["file:b.py#L1"])
        eng.promote_session("S2", proof=VALID_POE)
        pre = capture_physical_snapshot(ws, personal)
        conn = sqlite3.connect(str(ws / ".ssot" / "domain_ssot.db"))
        conn.execute("DELETE FROM base_decisions"); conn.execute("UPDATE ssot_meta SET value='0' WHERE key='base_revision'")
        conn.execute("UPDATE transaction_log SET rolled_back=1 WHERE tx_id=?", (r1.tx_id,))
        conn.commit(); conn.close()
        post = capture_physical_snapshot(ws, personal)
        return verify_trace([TraceEvent("rollback", "S1", "ROLLED_BACK", pre, post, tx_id=r1.tx_id)], require_non_vacuous=False), "INV-3"
    if kind == "MUT-4":
        # Legacy permissive mode (require_explicit_proof=False) simulates pre-patch BUG-4 bypass
        eng_legacy = DualSSOTEngine(workspace_path=tmp_path / "ws_m4_leg", personal_dir=tmp_path / "p_m4_leg", require_explicit_proof=False)
        eng_legacy.init_session("S_ghost")
        eng_legacy.stage_decision("S_ghost", "api.protocol", "gRPC", "Ghost", ["file:src/ghost.py#L1"])
        pre = capture_physical_snapshot(tmp_path / "ws_m4_leg", tmp_path / "p_m4_leg")
        res = eng_legacy.promote_session("S_ghost", proof=None)
        post = capture_physical_snapshot(tmp_path / "ws_m4_leg", tmp_path / "p_m4_leg")
        return verify_trace([TraceEvent("promote", "S_ghost", res.status, pre, post, tx_id=res.tx_id,
                                        caller_proof_provided=False, caller_proof_valid=False)],
                            require_non_vacuous=False), "INV-4"
    # MUT-5: Unrecovered post-commit flush crash
    eng.init_session("S_art"); eng.stage_decision("S_art", "queue.broker", "NATS", "Fast", ["file:q.py#L1"])
    pre = capture_physical_snapshot(ws, personal)
    eng._flush_domain_artifacts = lambda a, c: (_ for _ in ()).throw(RuntimeError("CRASH"))  # type: ignore[method-assign]
    try:
        eng.promote_session("S_art", proof=VALID_POE)
    except RuntimeError:
        pass
    post = capture_physical_snapshot(ws, personal)
    return verify_trace([TraceEvent("crash_recover", "S_art", "CRASHED", pre, post)], require_non_vacuous=False), "INV-5"


def test_g1_spec_budget_and_immutability_pin() -> None:
    """G1: Oracle remains untouched (231 <= 250 lines, rho_spec >= 1.0, exact cross-OS LF SHA-256 lock)."""
    m = compute_spec_audit_metrics(SPEC_FILE, audit_hours=1.0)
    assert m["l_spec"] <= 250 and m["rho_spec"] >= 1.0 and m["budget_ok"] is True
    norm_sha = hashlib.sha256(SPEC_FILE.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert norm_sha.startswith(PINNED_SPEC_SHA256_PREFIX), f"G1 Spec drifted: {norm_sha}"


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
    assert not rep_m1.passed and any(v.code == "VACUOUS_SPEC_HACK" for v in rep_m1.violations)

    forged = replace(post, base_decisions={"fake.key": {"value": "forged", "version": 1, "tier": "L1_HOT", "pinned": False, "owner": "X", "leaf_files": []}})
    rep_g3 = verify_trace([TraceEvent("promote", "X", "PROMOTED", pre, forged)], require_non_vacuous=False)
    assert not rep_g3.passed and rep_g3.digest_tampered is True


def test_g2_100pct_mutation_kill_score_against_5_mutants(tmp_path: Path) -> None:
    """G2: Unchanged 231-line oracle kills 5/5 (100%) injected mutants; hollowed WeakSpec rejected."""
    reports: Dict[str, OracleReport] = {}
    for kind in ("MUT-1", "MUT-2", "MUT-3", "MUT-4", "MUT-5"):
        rep, expected_inv = _run_mutant(kind, tmp_path)
        assert any(v.invariant_id == expected_inv for v in rep.violations), f"{kind} missed {expected_inv}"
        reports[kind] = rep

    g2 = evaluate_mutation_kill_score(reports)
    assert g2["gate_passed"] is True and g2["kill_score"] == 1.0 and len(g2["killed"]) == 5

    weak = {n: OracleReport(True, (), {}, (), False) for n in reports}
    assert evaluate_mutation_kill_score(weak)["gate_passed"] is False


def _print_verification_summary() -> None:
    m = compute_spec_audit_metrics(SPEC_FILE, audit_hours=1.0)
    norm_sha = hashlib.sha256(SPEC_FILE.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    print(f"\n=== [G1 IMMUTABLE SPEC] L_spec={m['l_spec']}/{m['max_spec_lines']} | "
          f"rho_spec={m['rho_spec']} | lf_sha256={norm_sha[:16]} (0 BYTES MODIFIED) ===")
    print("  [ALL 5/5 PATCHED -> 0 VIOLATIONS] BUG-1 (TOCTOU) | BUG-2 (ATTACH+Heal) | BUG-3 (LIFO+Epoch) | BUG-4 (Strict PoE) | BUG-5 (Restart Heal)")
    with tempfile.TemporaryDirectory() as td:
        reports: Dict[str, OracleReport] = {}
        for kind in ("MUT-1", "MUT-2", "MUT-3", "MUT-4", "MUT-5"):
            rep, inv = _run_mutant(kind, Path(td))
            reports[kind] = rep
            print(f"  [KILLED] {kind} ({inv}) -> {[f'{v.invariant_id}:{v.code}' for v in rep.violations]}")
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
