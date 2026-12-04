"""Deterministic unit tests for Strategy 3C `graduate_canonical_keys` & CLI `graduate-keys`."""
from __future__ import annotations

import contextlib
import inspect
import io
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from dual_ssot import DualSSOTEngine, ProofOfExecution
from dual_ssot.cli import run_cli
from dual_ssot.models import MAX_AUTO_REGISTERED_KEYS
from specs.dual_ssot_invariants import capture_physical_snapshot


def _valid_proof() -> ProofOfExecution:
    return ProofOfExecution(
        file_exists=True,
        git_diff_changed_lines=10,
        test_exit_code=0,
        verified_files=["src/app.py"],
    )


def _seed_mixed_keys(ws: Path, personal: Path, max_auto_keys: int = MAX_AUTO_REGISTERED_KEYS) -> DualSSOTEngine:
    eng = DualSSOTEngine(
        workspace_path=ws,
        personal_dir=personal,
        max_auto_keys=max_auto_keys,
        require_explicit_proof=False,
    )
    # 1) Two promoted base_decisions keys
    eng.init_session("sess-promoted")
    eng.stage_decision(
        session_id="sess-promoted",
        topic_key="domain.promoted_one",
        decision_value="Adopted strict invariant one",
        rationale="Verified in unit suite",
        evidence_ids=["commit:aaa1111"],
    )
    eng.stage_decision(
        session_id="sess-promoted",
        topic_key="domain.promoted_two",
        decision_value="Adopted strict invariant two",
        rationale="Verified in integration suite",
        evidence_ids=["commit:bbb2222"],
    )
    res = eng.promote_session("sess-promoted", proof=_valid_proof())
    assert res.status == "PROMOTED"

    # 2) One negative_knowledge-only auto_broadcast key (staged then rejected without promoting to base_decisions)
    eng.init_session("sess-neg")
    eng.stage_decision(
        session_id="sess-neg",
        topic_key="domain.neg_only_key",
        decision_value="Temp staged value to broadcast key",
        rationale="Testing negative knowledge key tracking",
        evidence_ids=["commit:ccc3333"],
    )
    eng.record_rejected_hypothesis(
        session_id="sess-neg",
        topic_key="domain.neg_only_key",
        rejected_hypothesis="Unbounded retry loops are safe",
        rejection_reason="Causes cascading failure under backpressure",
        evidence_ids=["commit:ccc3333"],
        chosen_alternative="Bounded exponential backoff",
    )

    # 3) One unpromoted staged-only auto_broadcast key (never in base_decisions or negative_knowledge)
    eng.init_session("sess-unpromoted")
    eng.stage_decision(
        session_id="sess-unpromoted",
        topic_key="domain.unpromoted_only",
        decision_value="Draft brainstorm never promoted",
        rationale="Pending review",
        evidence_ids=["commit:ddd4444"],
    )
    return eng


def _get_origins(ws: Path) -> dict[str, str]:
    conn = sqlite3.connect(str(ws / ".ssot" / "domain_ssot.db"))
    try:
        return {
            str(k): str(o)
            for k, o in conn.execute("SELECT topic_key, origin FROM canonical_keys").fetchall()
        }
    finally:
        conn.close()


def test_graduate_keys_dry_run_default_makes_zero_db_mutations(tmp_path: Path) -> None:
    ws, personal = tmp_path / "ws_dry", tmp_path / "pers_dry"
    eng = _seed_mixed_keys(ws, personal)

    res = eng.graduate_canonical_keys()  # dry_run=True by default
    assert res["mode"] == "DRY_RUN"
    assert res["dry_run"] is True
    assert res["auto_count_before"] == 4
    assert res["auto_count_after"] == 1
    assert res["candidate_count"] == 3
    assert res["graduated_count"] == 0
    assert res["graduated_keys"] == []
    assert res["candidate_keys"] == [
        "domain.neg_only_key",
        "domain.promoted_one",
        "domain.promoted_two",
    ]
    assert res["retained_auto_keys"] == ["domain.unpromoted_only"]
    assert res["inv4_before_ok"] is True
    assert res["inv4_after_ok"] is True
    assert res["headroom_after"] == MAX_AUTO_REGISTERED_KEYS - 1
    assert res["integrity_ok"] is True
    assert res["foreign_key_violations"] == 0

    # Confirm zero mutations actually touched SQLite
    origins = _get_origins(ws)
    for k in (
        "domain.promoted_one",
        "domain.promoted_two",
        "domain.neg_only_key",
        "domain.unpromoted_only",
    ):
        assert origins[k] == "auto_broadcast"


def test_graduate_keys_apply_selectively_promotes_and_is_idempotent(tmp_path: Path) -> None:
    ws, personal = tmp_path / "ws_apply", tmp_path / "pers_apply"
    eng = _seed_mixed_keys(ws, personal)

    res = eng.graduate_canonical_keys(dry_run=False)
    assert res["mode"] == "APPLIED"
    assert res["dry_run"] is False
    assert res["graduated_count"] == 3
    assert res["auto_count_before"] == 4
    assert res["auto_count_after"] == 1
    assert res["retained_auto_keys"] == ["domain.unpromoted_only"]
    assert res["origin_counts_after"] == {
        "auto_broadcast": 1,
        "core_template": 30,
        "manual": 3,
    }
    assert res["inv4_after_ok"] is True
    assert res["integrity_ok"] is True
    assert res["foreign_key_violations"] == 0

    origins = _get_origins(ws)
    assert origins["domain.promoted_one"] == "manual"
    assert origins["domain.promoted_two"] == "manual"
    assert origins["domain.neg_only_key"] == "manual"
    assert origins["domain.unpromoted_only"] == "auto_broadcast"
    assert origins["arch.execution_mode"] == "core_template"

    # Second apply must be a clean idempotent NOOP
    res2 = eng.graduate_canonical_keys(dry_run=False)
    assert res2["mode"] == "NOOP_ALREADY_CLEAN"
    assert res2["graduated_count"] == 0
    assert res2["auto_count_after"] == 1


def test_graduate_keys_exclude_negative_knowledge_flag(tmp_path: Path) -> None:
    ws, personal = tmp_path / "ws_excl", tmp_path / "pers_excl"
    eng = _seed_mixed_keys(ws, personal)

    res = eng.graduate_canonical_keys(dry_run=False, include_negative_knowledge=False)
    assert res["mode"] == "APPLIED"
    assert res["graduated_count"] == 2
    assert res["graduated_keys"] == ["domain.promoted_one", "domain.promoted_two"]
    assert res["retained_auto_keys"] == ["domain.neg_only_key", "domain.unpromoted_only"]
    origins = _get_origins(ws)
    assert origins["domain.neg_only_key"] == "auto_broadcast"
    assert origins["domain.promoted_one"] == "manual"


def test_graduate_keys_recovers_strategy_3c_killswitch_and_satisfies_inv4(tmp_path: Path) -> None:
    ws, personal = tmp_path / "ws_ks", tmp_path / "pers_ks"
    eng = DualSSOTEngine(
        workspace_path=ws,
        personal_dir=personal,
        max_auto_keys=3,
        require_explicit_proof=False,
    )
    eng.init_session("sess-fill")
    for idx in range(1, 4):
        eng.stage_decision(
            session_id="sess-fill",
            topic_key=f"custom.key_{idx}",
            decision_value=f"Verified decision {idx}",
            rationale="Fill auto_broadcast quota to cap",
            evidence_ids=[f"commit:fill00{idx}"],
        )
    assert eng.promote_session("sess-fill", proof=_valid_proof()).status == "PROMOTED"

    # 4th new auto_broadcast key MUST trigger Strategy 3C Kill-Switch
    eng.init_session("sess-blocked")
    blocked = False
    try:
        eng.stage_decision(
            session_id="sess-blocked",
            topic_key="custom.key_4",
            decision_value="Blocked by cap",
            rationale="Should raise Strategy 3C kill-switch",
            evidence_ids=["commit:blk004"],
        )
    except ValueError as exc:
        blocked = "Strategy 3C Kill-Switch triggered" in str(exc)
    assert blocked, "Expected Strategy 3C Kill-Switch to block 4th key at cap=3"

    # Graduate promoted keys -> restores full headroom (0/3)
    grad = eng.graduate_canonical_keys(dry_run=False)
    assert grad["mode"] == "APPLIED"
    assert grad["graduated_count"] == 3
    assert grad["auto_count_after"] == 0
    assert grad["headroom_after"] == 3
    assert grad["inv4_after_ok"] is True

    snap_after_grad = capture_physical_snapshot(ws, personal)
    assert snap_after_grad.auto_broadcast_key_count == 0

    # Now 4th key stages & promotes cleanly without touching max_auto_keys=3
    staged = eng.stage_decision(
        session_id="sess-blocked",
        topic_key="custom.key_4",
        decision_value="Recovered after key graduation",
        rationale="Verify live Strategy 3C unblocking",
        evidence_ids=["commit:ok0004"],
    )
    assert staged["newly_broadcast_key"] is True
    prom = eng.promote_session("sess-blocked", proof=_valid_proof())
    assert prom.status == "PROMOTED"
    snap_final = capture_physical_snapshot(ws, personal)
    assert snap_final.auto_broadcast_key_count == 1 <= 3


def test_cli_graduate_keys_dry_run_default_apply_and_json(tmp_path: Path) -> None:
    ws, personal = tmp_path / "ws_cli", tmp_path / "pers_cli"
    _seed_mixed_keys(ws, personal)

    # 1) Default CLI call is DRY_RUN -> exit 0, zero DB mutation
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_cli(["--workspace", str(ws), "--personal-dir", str(personal), "graduate-keys", "--json"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["mode"] == "DRY_RUN"
    assert payload["candidate_count"] == 3
    assert payload["graduated_count"] == 0
    assert _get_origins(ws)["domain.promoted_one"] == "auto_broadcast"

    # 2) Explicit --apply persists graduation -> exit 0
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        rc2 = run_cli(
            ["--workspace", str(ws), "--personal-dir", str(personal), "graduate-keys", "--apply", "--json"]
        )
    assert rc2 == 0
    payload2 = json.loads(buf2.getvalue())
    assert payload2["mode"] == "APPLIED"
    assert payload2["graduated_count"] == 3
    assert payload2["inv4_after_ok"] is True
    assert _get_origins(ws)["domain.promoted_one"] == "manual"
    assert _get_origins(ws)["domain.unpromoted_only"] == "auto_broadcast"

    # 3) Human-readable summary after apply
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        rc3 = run_cli(["--workspace", str(ws), "--personal-dir", str(personal), "graduate-keys"])
    assert rc3 == 0
    out3 = buf3.getvalue()
    assert "DRY_RUN" in out3
    assert "INV-4=PASS" in out3


def test_cli_graduate_keys_fails_closed_when_unpromoted_sprawl_violates_inv4(tmp_path: Path) -> None:
    ws, personal = tmp_path / "ws_sprawl", tmp_path / "pers_sprawl"
    DualSSOTEngine(workspace_path=ws, personal_dir=personal)

    # Inject MAX_AUTO_REGISTERED_KEYS + 2 unpromoted keys directly to simulate runaway unpromoted sprawl
    conn = sqlite3.connect(str(ws / ".ssot" / "domain_ssot.db"))
    try:
        with conn:
            for i in range(MAX_AUTO_REGISTERED_KEYS + 2):
                conn.execute(
                    """
                    INSERT INTO canonical_keys (topic_key, origin, created_by_session, created_at)
                    VALUES (?, 'auto_broadcast', 'sprawl_sess', '2026-12-04T00:00:00+00:00')
                    """,
                    (f"sprawl.unpromoted_{i:03d}",),
                )
    finally:
        conn.close()

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = run_cli(
            ["--workspace", str(ws), "--personal-dir", str(personal), "graduate-keys", "--apply", "--json"]
        )
    assert rc == 2, f"Expected exit code 2 on INV-4 breach, got {rc}"
    payload = json.loads(buf.getvalue())
    assert payload["graduated_count"] == 0
    assert payload["inv4_after_ok"] is False
    assert payload["auto_count_after"] == MAX_AUTO_REGISTERED_KEYS + 2
    assert payload["headroom_after"] == -2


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
    print(f"\nAll {passed}/{len(test_funcs)} tests in test_graduate_keys.py passed!")
