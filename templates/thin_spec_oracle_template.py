"""Reusable Thin-Spec Invariant Oracle Template (L_spec <= 250 lines, rho_spec >= 1.0).

Drop this file into any high-stakes project (payment ledger, OT/PLC control, local RAG, DB engine)
and replace the domain rules in `DOMAIN_RULES` to enforce 4 anti-Specification-Hacking gates:
  - G1: Spec budget (<= 250 lines, rho_spec >= 1.0) & cross-OS LF SHA-256 immutability pin.
  - G2: 100% Mutation Kill Score against injected buggy mutants.
  - G3: Physical state SHA-256 digest binding (blocks abstract-vs-disk decoupling).
  - M1: Non-Vacuity Witness counting (blocks happy-path-only Vacuous Truth hacks).
"""
from __future__ import annotations

import hashlib, json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

MAX_SPEC_LINES = 250
HUMAN_AUDIT_LINES_PER_HR = 250.0


@dataclass(frozen=True)
class PhysicalSnapshot:
    state: Dict[str, Any]  # Raw state read directly from real DB / files / hardware registers
    state_digest: str


@dataclass(frozen=True)
class TransitionEvent:
    op: str
    pre: PhysicalSnapshot
    post: PhysicalSnapshot
    meta: Dict[str, Any]


@dataclass(frozen=True)
class Violation:
    gate: str
    event_index: int
    code: str
    detail: str


@dataclass(frozen=True)
class OracleReport:
    passed: bool
    violations: Tuple[Violation, ...]
    witness_hits: Dict[str, int]
    vacuous_invariants: Tuple[str, ...]
    digest_tampered: bool


# Rule signature: (invariant_id, antecedent_fn(ev) -> bool, predicate_fn(ev) -> Optional[str])
# Return None from predicate_fn when invariant holds; return an error message when violated.
InvariantRule = Tuple[str, Callable[[TransitionEvent], bool], Callable[[TransitionEvent], Optional[str]]]


def compute_digest(state: Dict[str, Any]) -> str:
    raw = json.dumps(state, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def make_physical_snapshot(state: Dict[str, Any]) -> PhysicalSnapshot:
    """G3: Binds real physical DB/file/sensor state to a deterministic SHA-256 digest."""
    return PhysicalSnapshot(state=state, state_digest=compute_digest(state))


def check_spec_budget_and_pin(
    spec_path: Path, expected_lf_sha256_prefix: Optional[str] = None, audit_hours: float = 1.0
) -> Dict[str, Any]:
    """G1: Enforces L_spec <= 250, rho_spec >= 1.0, and optional read-only LF SHA-256 pin."""
    norm_bytes = spec_path.read_bytes().replace(b"\r\n", b"\n")
    l_spec = len(norm_bytes.decode("utf-8").splitlines())
    rho_spec = round((HUMAN_AUDIT_LINES_PER_HR * audit_hours) / max(1, l_spec), 4)
    lf_sha256 = hashlib.sha256(norm_bytes).hexdigest()
    pin_ok = True if not expected_lf_sha256_prefix else lf_sha256.startswith(expected_lf_sha256_prefix)
    return {
        "l_spec": l_spec,
        "rho_spec": rho_spec,
        "lf_sha256": lf_sha256,
        "pin_ok": pin_ok,
        "gate_passed": l_spec <= MAX_SPEC_LINES and rho_spec >= 1.0 and pin_ok,
    }


def verify_trace(
    events: Sequence[TransitionEvent],
    rules: Sequence[InvariantRule],
    *,
    require_non_vacuous: bool = True,
    min_witnesses: int = 1,
) -> OracleReport:
    """Runs all domain invariants + G3 physical digest check + M1 non-vacuity witness audit."""
    hits: Dict[str, int] = {inv_id: 0 for inv_id, _, _ in rules}
    violations: List[Violation] = []
    tampered = False

    for idx, ev in enumerate(events):
        if compute_digest(ev.pre.state) != ev.pre.state_digest or compute_digest(ev.post.state) != ev.post.state_digest:
            tampered = True
            violations.append(Violation("G3", idx, "PHYSICAL_DIGEST_MISMATCH", "Snapshot diverged from physical digest."))
        for inv_id, antecedent_fn, predicate_fn in rules:
            if antecedent_fn(ev):
                hits[inv_id] += 1
                err = predicate_fn(ev)
                if err:
                    violations.append(Violation(inv_id, idx, "INVARIANT_VIOLATED", err))

    vacuous = tuple(inv_id for inv_id, cnt in hits.items() if cnt < min_witnesses)
    if require_non_vacuous and vacuous:
        violations.append(Violation("M1", len(events), "VACUOUS_SPEC_HACK", f"Unhit antecedents: {list(vacuous)}"))
    return OracleReport(not violations, tuple(violations), hits, vacuous, tampered)


def evaluate_mutation_kill_score(mutant_reports: Dict[str, OracleReport]) -> Dict[str, Any]:
    """G2: Demands 100% Mutation Kill Score (every injected fault mutant MUST fail verification)."""
    killed = sorted(k for k, rep in mutant_reports.items() if not rep.passed)
    survived = sorted(k for k, rep in mutant_reports.items() if rep.passed)
    total = len(mutant_reports)
    return {
        "total": total,
        "killed": killed,
        "survived": survived,
        "kill_score": round(len(killed) / total, 4) if total else 0.0,
        "gate_passed": total > 0 and not survived,
    }


# ============================================================================
# Minimal Reference Cartridge (Replace with your project's 3-5 Core Invariants)
# ============================================================================

EXAMPLE_LEDGER_RULES: Tuple[InvariantRule, ...] = (
    (
        "INV-1_NON_NEGATIVE_BALANCE",
        lambda ev: ev.op == "transfer",
        lambda ev: None if all(v >= 0 for v in ev.post.state["balances"].values()) else "Negative account balance",
    ),
    (
        "INV-2_CONSERVATION_OF_VALUE",
        lambda ev: ev.op == "transfer",
        lambda ev: None
        if sum(ev.pre.state["balances"].values()) == sum(ev.post.state["balances"].values())
        else "Total ledger balance changed across transfer",
    ),
)


if __name__ == "__main__":
    # 1) G1 self-check
    g1 = check_spec_budget_and_pin(Path(__file__), audit_hours=1.0)
    assert g1["gate_passed"], f"G1 failed: {g1}"

    # 2) Valid non-vacuous transfer passes (0 violations)
    s0 = make_physical_snapshot({"balances": {"alice": 100, "bob": 50}})
    s1 = make_physical_snapshot({"balances": {"alice": 70, "bob": 80}})
    ok = verify_trace([TransitionEvent("transfer", s0, s1, {})], EXAMPLE_LEDGER_RULES, require_non_vacuous=True)
    assert ok.passed and ok.vacuous_invariants == ()

    # 3) M1 catches vacuous happy-path without 'transfer' op
    vac = verify_trace([TransitionEvent("noop", s0, s0, {})], EXAMPLE_LEDGER_RULES, require_non_vacuous=True)
    assert not vac.passed and any(v.code == "VACUOUS_SPEC_HACK" for v in vac.violations)

    # 4) G3 catches tampered physical digest
    forged = PhysicalSnapshot(state={"balances": {"alice": 9999, "bob": 50}}, state_digest=s1.state_digest)
    tamp = verify_trace([TransitionEvent("transfer", s0, forged, {})], EXAMPLE_LEDGER_RULES, require_non_vacuous=False)
    assert not tamp.passed and tamp.digest_tampered

    # 5) G2 verifies 2/2 (100%) Mutation Kill Score against injected ledger bugs
    mut_neg = make_physical_snapshot({"balances": {"alice": -10, "bob": 160}})
    mut_mint = make_physical_snapshot({"balances": {"alice": 70, "bob": 90}})
    g2 = evaluate_mutation_kill_score({
        "MUT-1_OVERDRAFT": verify_trace([TransitionEvent("transfer", s0, mut_neg, {})], EXAMPLE_LEDGER_RULES, require_non_vacuous=False),
        "MUT-2_MONEY_PRINT": verify_trace([TransitionEvent("transfer", s0, mut_mint, {})], EXAMPLE_LEDGER_RULES, require_non_vacuous=False),
    })
    assert g2["gate_passed"] and g2["kill_score"] == 1.0
    print(f"[PASS] Template self-check OK | G1: {g1['l_spec']}/250L (rho={g1['rho_spec']}) | G2 Kill: {g2['kill_score']*100:.0f}%")
