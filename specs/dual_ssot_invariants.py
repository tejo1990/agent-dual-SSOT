"""Thin Core Invariant Oracle (L_spec <= 250 lines, rho_spec >= 1.0) for Dual-SSOT.

Enforces INV-1..INV-5 against physical SQLite + ACTIVE_CONTEXT.md snapshots (G3),
Non-Vacuity Witnesses (M1), Spec Budget/SHA-256 Pinning (G1), and 100% Mutation Kill Score (G2).
"""
from __future__ import annotations

import hashlib, json, sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

MAX_SPEC_LINES = 250
HUMAN_AUDIT_LINES_PER_HR = 250.0
ALL_INVARIANTS: Tuple[str, ...] = ("INV-1", "INV-2", "INV-3", "INV-4", "INV-5")


@dataclass(frozen=True)
class PhysicalStateSnapshot:
    base_revision: int; step_clock: int; sessions: Dict[str, Dict[str, Any]]
    base_decisions: Dict[str, Dict[str, Any]]; staged_decisions: Tuple[Dict[str, Any], ...]
    tx_log: Dict[str, Dict[str, Any]]; auto_broadcast_key_count: int
    personal_tx_ids: FrozenSet[str]; active_context_text: str; state_digest: str


@dataclass(frozen=True)
class TraceEvent:
    op: str; session_id: str; result_status: str; pre: PhysicalStateSnapshot; post: PhysicalStateSnapshot
    tx_id: Optional[str] = None; allow_overwrite: bool = False; caller_proof_provided: bool = True
    caller_proof_valid: bool = True; scope_targets: Tuple[str, ...] = ("domain",); expect_personal_write: bool = False


@dataclass(frozen=True)
class InvariantViolation:
    invariant_id: str; event_index: int; op: str; code: str; detail: str


@dataclass(frozen=True)
class OracleReport:
    passed: bool; violations: Tuple[InvariantViolation, ...]; witness_hits: Dict[str, int]
    vacuous_invariants: Tuple[str, ...]; digest_tampered: bool


def compute_spec_audit_metrics(spec_path: Path, audit_hours: float = 1.0) -> Dict[str, Any]:
    """G1: Enforces de Bruijn spec budget L_spec <= 250 and rho_spec >= 1.0."""
    raw = spec_path.read_bytes()
    l_spec = len(raw.decode("utf-8").splitlines())
    rho = round((HUMAN_AUDIT_LINES_PER_HR * audit_hours) / max(1, l_spec), 4)
    return {"spec_path": str(spec_path), "l_spec": l_spec, "max_spec_lines": MAX_SPEC_LINES,
            "rho_spec": rho, "sha256": hashlib.sha256(raw).hexdigest(),
            "budget_ok": l_spec <= MAX_SPEC_LINES and rho >= 1.0}


def recompute_state_digest(snap: PhysicalStateSnapshot) -> str:
    """G3: Deterministic SHA-256 digest binding abstract trace to physical DB/files."""
    body = {"rev": snap.base_revision, "clock": snap.step_clock, "sessions": snap.sessions,
            "base": snap.base_decisions, "staged": list(snap.staged_decisions), "tx_log": snap.tx_log,
            "auto_keys": snap.auto_broadcast_key_count, "personal_txs": sorted(snap.personal_tx_ids),
            "active_md": snap.active_context_text}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def capture_physical_snapshot(workspace_path: Path, personal_dir: Path) -> PhysicalStateSnapshot:
    """Reads live SQLite tables and ACTIVE_CONTEXT.md directly without trusting mocks."""
    domain_db, personal_db = workspace_path / ".ssot" / "domain_ssot.db", personal_dir / "personal_ssot.db"
    active_md = workspace_path / ".ssot" / "ACTIVE_CONTEXT.md"
    conn = sqlite3.connect(str(domain_db))
    conn.row_factory = sqlite3.Row
    try:
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM ssot_meta")}
        sessions = {r["session_id"]: {"init_rev": int(r["base_revision_at_init"]), "status": r["status"]}
                    for r in conn.execute("SELECT session_id, base_revision_at_init, status FROM sessions")}
        base = {r["topic_key"]: {"value": r["decision_value"], "version": int(r["version"]), "tier": r["tier"],
                                 "pinned": bool(r["pinned"]), "owner": r["updated_by_session"],
                                 "leaf_files": sorted(json.loads(r["leaf_files_json"]))}
                for r in conn.execute("SELECT * FROM base_decisions")}
        staged = tuple({"session_id": r["session_id"], "topic_key": r["topic_key"], "value": r["decision_value"],
                        "status": r["status"], "scope_target": r["scope_target"],
                        "leaf_files": sorted(json.loads(r["leaf_files_json"]))}
                       for r in conn.execute("SELECT * FROM staged_decisions ORDER BY id ASC"))
        tx_log = {r["tx_id"]: {"op": r["operation"], "rolled_back": bool(r["rolled_back"]),
                               "session_id": r["session_id"], "rowid": int(r["rowid"])}
                  for r in conn.execute("SELECT rowid, tx_id, session_id, operation, rolled_back FROM transaction_log")}
        auto_cnt = int(conn.execute("SELECT COUNT(*) FROM canonical_keys WHERE origin='auto_broadcast'").fetchone()[0])
    finally:
        conn.close()
    p_txs: set[str] = set()
    if personal_db.exists():
        pconn = sqlite3.connect(str(personal_db))
        try:
            for tbl in ("starl_achievements", "coding_habits"):
                p_txs.update(r[0] for r in pconn.execute(f"SELECT DISTINCT tx_id FROM {tbl}"))
        finally:
            pconn.close()
    txt = active_md.read_text(encoding="utf-8") if active_md.exists() else ""
    draft = PhysicalStateSnapshot(int(meta.get("base_revision", 0)), int(meta.get("step_clock", 0)),
                                  sessions, base, staged, tx_log, auto_cnt, frozenset(p_txs), txt, "")
    return PhysicalStateSnapshot(**{**draft.__dict__, "state_digest": recompute_state_digest(draft)})


def _check_inv1(ev: TraceEvent, i: int, hits: Dict[str, int]) -> List[InvariantViolation]:
    """INV-1: MVCC Snapshot Isolation & No Silent Overwrite / Archived Resurrection."""
    out: List[InvariantViolation] = []
    if ev.op != "promote" or ev.allow_overwrite:
        return out
    own = [s for s in ev.pre.staged_decisions if s["session_id"] == ev.session_id]
    active, archived = [s for s in own if s["status"] == "STAGED"], [s for s in own if s["status"] != "STAGED"]
    if ev.result_status == "PROMOTED" and not active and archived:
        hits["INV-1"] += 1
        out.append(InvariantViolation("INV-1", i, ev.op, "ARCHIVED_ROW_RESURRECTION",
            f"Session {ev.session_id} resurrected archived/rejected staged decision via TOCTOU race."))
    for s in active:
        b = ev.pre.base_decisions.get(s["topic_key"])
        hit_b = bool(b and b["owner"] != ev.session_id and b["value"] != s["value"])
        hit_s = any(o["session_id"] != ev.session_id and o["status"] == "STAGED" and o["value"] != s["value"]
                    and (o["topic_key"] == s["topic_key"] or bool(set(o["leaf_files"]) & set(s["leaf_files"])))
                    for o in ev.pre.staged_decisions)
        if hit_b or hit_s:
            hits["INV-1"] += 1
            if ev.result_status == "PROMOTED":
                out.append(InvariantViolation("INV-1", i, ev.op, "SILENT_OVERWRITE",
                    f"Session {ev.session_id} overwrote competing decision on '{s['topic_key']}'."))
    return out


def _check_inv2(ev: TraceEvent, i: int, hits: Dict[str, int]) -> List[InvariantViolation]:
    """INV-2: Cross-DB Dual-Scope Atomicity (Domain transaction_log <-> Personal DB)."""
    out: List[InvariantViolation] = []
    if ev.op not in ("promote", "rollback", "crash_recover"):
        return out
    touches = ev.expect_personal_write or bool(ev.post.personal_tx_ids) or any(
        t in ("dual", "personal_starl", "personal_habit") for t in ev.scope_targets)
    if not touches:
        return out
    hits["INV-2"] += 1
    active_txs = {t for t, m in ev.post.tx_log.items() if not m["rolled_back"]}
    orphans = sorted(ev.post.personal_tx_ids - active_txs)
    if orphans:
        out.append(InvariantViolation("INV-2", i, ev.op, "CROSS_DB_SPLIT_BRAIN_ORPHAN_PERSONAL",
            f"Personal DB persisted tx_id(s) {orphans} absent/rolled-back in domain transaction_log."))
    if ev.expect_personal_write and ev.result_status == "PROMOTED" and ev.tx_id and ev.tx_id not in ev.post.personal_tx_ids:
        out.append(InvariantViolation("INV-2", i, ev.op, "CROSS_DB_MISSING_PERSONAL_WRITE",
            f"Committed dual-scope tx {ev.tx_id} missing from personal_ssot.db."))
    return out


def _check_inv3(ev: TraceEvent, i: int, hits: Dict[str, int]) -> List[InvariantViolation]:
    """INV-3: Strict Monotonic Revision Epoch & Non-Destructive Rollback (No Collateral Undo)."""
    out: List[InvariantViolation] = []
    if ev.op not in ("promote", "resolve", "rollback"):
        return out
    hits["INV-3"] += 1
    if ev.post.base_revision < ev.pre.base_revision or ev.post.step_clock < ev.pre.step_clock:
        out.append(InvariantViolation("INV-3", i, ev.op, "EPOCH_REVERSAL",
            f"rev {ev.pre.base_revision}->{ev.post.base_revision}, clock {ev.pre.step_clock}->{ev.post.step_clock}."))
    if ev.op == "rollback" and ev.tx_id and ev.tx_id in ev.pre.tx_log:
        rid = ev.pre.tx_log[ev.tx_id]["rowid"]
        later = [t for t, m in ev.pre.tx_log.items() if m["rowid"] > rid and not m["rolled_back"]]
        erased = sorted(set(ev.pre.base_decisions) - set(ev.post.base_decisions))
        ghosts = [t for t in later if t in ev.post.tx_log and not ev.post.tx_log[t]["rolled_back"]]
        if later and erased and ghosts:
            out.append(InvariantViolation("INV-3", i, ev.op, "NON_LIFO_COLLATERAL_ERASURE",
                f"Rollback {ev.tx_id} erased keys {erased} while later tx(s) {ghosts} remain active."))
    return out


def _check_inv4(ev: TraceEvent, i: int, hits: Dict[str, int], max_keys: int) -> List[InvariantViolation]:
    """INV-4: Non-Vacuous Explicit PoE Gate & Strategy 3C Auto-Key Hard Cap."""
    out: List[InvariantViolation] = []
    if ev.op in ("stage", "promote"):
        hits["INV-4"] += 1
    if ev.post.auto_broadcast_key_count > max_keys:
        out.append(InvariantViolation("INV-4", i, ev.op, "AUTO_KEY_CAP_EXCEEDED",
            f"auto_broadcast keys {ev.post.auto_broadcast_key_count} > {max_keys}."))
    if ev.op == "promote" and ev.result_status == "PROMOTED" and (not ev.caller_proof_provided or not ev.caller_proof_valid):
        out.append(InvariantViolation("INV-4", i, ev.op, "VACUOUS_DEFAULT_POE_BYPASS",
            f"Session {ev.session_id} promoted without valid caller-verified PoE."))
    return out


def _check_inv5(ev: TraceEvent, i: int, hits: Dict[str, int], max_lines: int) -> List[InvariantViolation]:
    """INV-5: SQLite Base SSOT <-> Compiled ACTIVE_CONTEXT.md Crash Equivalence."""
    out: List[InvariantViolation] = []
    if ev.op not in ("promote", "resolve", "rollback", "crash_recover"):
        return out
    hits["INV-5"] += 1
    md = ev.post.active_context_text
    if f"Base Revision: v{ev.post.base_revision}" not in md:
        out.append(InvariantViolation("INV-5", i, ev.op, "ARTIFACT_REVISION_DRIFT",
            f"ACTIVE_CONTEXT.md missing 'Base Revision: v{ev.post.base_revision}'."))
    for k, row in ev.post.base_decisions.items():
        if row["pinned"] and row["tier"] != "L1_HOT":
            out.append(InvariantViolation("INV-5", i, ev.op, "PINNED_RULE_DEMOTED", f"Pinned '{k}' demoted."))
        if row["tier"] == "L1_HOT" and f"**{k}** (v{row['version']}):" not in md:
            out.append(InvariantViolation("INV-5", i, ev.op, "L1_PROJECTION_MISSING_RULE",
                f"L1_HOT '{k}' (v{row['version']}) absent from ACTIVE_CONTEXT.md."))
    if len(md.splitlines()) > max_lines:
        out.append(InvariantViolation("INV-5", i, ev.op, "L1_LINE_CAP_EXCEEDED",
            f"ACTIVE_CONTEXT.md has {len(md.splitlines())} > {max_lines} lines."))
    return out


def verify_trace(
    events: Sequence[TraceEvent], *, require_non_vacuous: bool = True,
    min_witnesses: int = 1, max_auto_keys: int = 150, max_active_lines: int = 100,
) -> OracleReport:
    """Executes INV-1..INV-5, G3 physical digest check, and M1 non-vacuity audit."""
    hits, violations, tampered = {k: 0 for k in ALL_INVARIANTS}, [], False
    for idx, ev in enumerate(events):
        if recompute_state_digest(ev.pre) != ev.pre.state_digest or recompute_state_digest(ev.post) != ev.post.state_digest:
            tampered = True
            violations.append(InvariantViolation("G3", idx, ev.op, "PHYSICAL_DIGEST_MISMATCH",
                "Trace snapshot diverged from physical SQLite/artifact SHA-256 digest."))
        violations.extend(_check_inv1(ev, idx, hits) + _check_inv2(ev, idx, hits)
                          + _check_inv3(ev, idx, hits) + _check_inv4(ev, idx, hits, max_auto_keys)
                          + _check_inv5(ev, idx, hits, max_active_lines))
    vacuous = tuple(k for k in ALL_INVARIANTS if hits[k] < min_witnesses)
    if require_non_vacuous and vacuous:
        violations.append(InvariantViolation("M1", len(events), "audit", "VACUOUS_SPEC_HACK",
            f"Antecedent unhit (<{min_witnesses}) for invariants: {list(vacuous)}."))
    return OracleReport(not violations, tuple(violations), hits, vacuous, tampered)


def evaluate_mutation_kill_score(mutant_reports: Dict[str, OracleReport]) -> Dict[str, Any]:
    """G2: Requires 100% Mutation Kill Score across all injected fault scenarios."""
    killed = sorted(n for n, r in mutant_reports.items() if not r.passed)
    survived = sorted(n for n, r in mutant_reports.items() if r.passed)
    total = len(mutant_reports)
    return {"total": total, "killed": killed, "survived": survived,
            "kill_score": round(len(killed) / total, 4) if total else 0.0,
            "gate_passed": total > 0 and not survived}
