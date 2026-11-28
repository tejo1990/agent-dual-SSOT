"""Deterministic tests for CLI `record-test` & `post-commit-hook v2` (Case A/B/C & anti-forgery)."""
from __future__ import annotations

import inspect
import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from dual_ssot import DualSSOTEngine, ProofOfExecution, STARLPayload
from dual_ssot.cli import (
    inspect_latest_git_commit,
    record_test_receipt,
    run_cli,
    run_post_commit_enrichment,
)
from specs.dual_ssot_invariants import TraceEvent, capture_physical_snapshot, verify_trace


def _git(ws: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(ws),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _init_git_repo(ws: Path) -> None:
    ws.mkdir(parents=True, exist_ok=True)
    _git(ws, "init")
    _git(ws, "config", "user.email", "test@dual-ssot.local")
    _git(ws, "config", "user.name", "DualSSOT Tester")


def test_case_ab_uuid_session_auto_match_and_commit_leaf_enrichment(tmp_path: Path) -> None:
    """Case A/B: Auto-detects pending UUID session and enriches missing commit:<sha> & leaf_files."""
    ws, personal = tmp_path / "repo_ab", tmp_path / "pers_ab"
    _init_git_repo(ws)
    (ws / "src" / "payment").mkdir(parents=True)
    (ws / "src" / "payment" / "retry.py").write_text("RETRY_MAX = 5\n", encoding="utf-8")
    _git(ws, "add", "src/payment/retry.py")
    _git(ws, "commit", "-m", "feat(payment): add bounded exponential backoff")

    # LLM staged under a UUID session (NOT 'git_hook_session') and forgot file_scope + commit:<sha>
    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)
    eng.init_session("conv-uuid-88a1")
    eng.stage_decision(
        session_id="conv-uuid-88a1",
        topic_key="queue.retry_policy",
        decision_value="Exponential backoff capped at 5 attempts",
        rationale="Avoid webhook retry storm",
        evidence_ids=["adr:payment-backoff-v1"],
        file_scope=[],
    )

    pre = capture_physical_snapshot(ws, personal)
    out = run_post_commit_enrichment(ws, personal_dir=personal)
    post = capture_physical_snapshot(ws, personal)

    assert out["mode"] == "ENRICHED_PENDING_SESSION"
    assert out["session_id"] == "conv-uuid-88a1"
    assert out["status"] == "PROMOTED"
    assert out["test_exit_code"] is None  # Honest: no fake test_exit_code=0!

    rule = post.base_decisions["queue.retry_policy"]
    assert rule["leaf_files"] == ["src/payment/retry.py"]
    git_info = inspect_latest_git_commit(ws)
    snap = eng.init_session("probe")
    evs = snap["active_rules"]["queue.retry_policy"]["evidence_ids"]
    assert f"commit:{git_info['commit_sha']}" in evs
    assert "file:src/payment/retry.py" in evs

    rep = verify_trace(
        [TraceEvent("promote", "conv-uuid-88a1", out["status"], pre, post,
                    caller_proof_provided=True, caller_proof_valid=True)],
        require_non_vacuous=False,
    )
    assert rep.passed, f"Oracle violations on Case A/B: {rep.violations}"


def test_tree_sha_test_receipt_blocks_stale_starl_and_promotes_matching_starl(tmp_path: Path) -> None:
    """Anti-forgery: Missing or stale tree_sha receipt blocks STAR+L; exact tree_sha receipt promotes."""
    ws, personal = tmp_path / "repo_starl", tmp_path / "pers_starl"
    _init_git_repo(ws)
    (ws / "src").mkdir(parents=True)
    mod_file = ws / "src" / "wal_tune.py"
    mod_file.write_text("WAL_SYNC = 'NORMAL'\n", encoding="utf-8")
    _git(ws, "add", "src/wal_tune.py")
    _git(ws, "commit", "-m", "feat(db): enable WAL normal sync")

    def _stage_starl(eng: DualSSOTEngine, sid: str) -> None:
        eng.init_session(sid)
        starl = STARLPayload(
            title="SQLite WAL Sync Tuning",
            situation="High commit latency under concurrent readers",
            task="Reduce fsync stalls safely",
            action="Enabled WAL mode with NORMAL sync",
            result_metric="p99 -55%",
            lesson="Verify tree_sha before promoting STAR+L",
            evidence_ids=["file:src/wal_tune.py#L1"],
            proof=ProofOfExecution(file_exists=True, git_diff_changed_lines=1, test_exit_code=0),
        )
        eng.stage_decision(
            session_id=sid,
            topic_key="db.transaction_isolation",
            decision_value="WAL + NORMAL sync",
            rationale="Balanced durability and throughput",
            evidence_ids=["file:src/wal_tune.py#L1"],
            scope_target="dual",
            starl_payload=starl,
        )

    eng = DualSSOTEngine(workspace_path=ws, personal_dir=personal)

    # A) No test receipt at all -> test_exit_code=None -> STAR+L MUST be rejected (no fake 0!)
    _stage_starl(eng, "conv-starl-no-receipt")
    out_none = run_post_commit_enrichment(ws, personal_dir=personal)
    assert out_none["status"] == "REJECTED_PROOF_OF_EXECUTION"
    assert out_none["test_exit_code"] is None
    assert len(eng.export_personal_pack()["starl_achievements"]) == 0

    # B) Stale receipt: run record-test on v1, then edit file to v2 BEFORE committing -> tree_sha mismatch!
    mod_file.write_text("WAL_SYNC = 'NORMAL'\nBUSY_MS = 5000\n", encoding="utf-8")
    _git(ws, "add", "src/wal_tune.py")
    rc = run_cli(["--workspace", str(ws), "record-test", "--", sys.executable, "-c", "import sys; sys.exit(0)"])
    assert rc == 0
    # Mutate after testing -> staged/committed tree_sha changes!
    mod_file.write_text("WAL_SYNC = 'OFF'  # untested dangerous edit\n", encoding="utf-8")
    _git(ws, "add", "src/wal_tune.py")
    _git(ws, "commit", "-m", "feat(db): untested mutation after test")

    _stage_starl(eng, "conv-starl-stale")
    out_stale = run_post_commit_enrichment(ws, personal_dir=personal)
    assert out_stale["status"] == "REJECTED_PROOF_OF_EXECUTION"
    assert out_stale["test_exit_code"] is None
    assert len(eng.export_personal_pack()["starl_achievements"]) == 0

    # C) Exact tree_sha match: stage clean code -> record-test -> commit unchanged -> PROMOTED!
    mod_file.write_text("WAL_SYNC = 'NORMAL'\nBUSY_MS = 5000\n", encoding="utf-8")
    _git(ws, "add", "src/wal_tune.py")
    rec = record_test_receipt(ws, [sys.executable, "-c", "import sys; sys.exit(0)"])
    assert rec["exit_code"] == 0 and rec["tree_sha"]
    _git(ws, "commit", "-m", "feat(db): verified WAL busy timeout")

    _stage_starl(eng, "conv-starl-verified")
    pre = capture_physical_snapshot(ws, personal)
    out_ok = run_post_commit_enrichment(ws, personal_dir=personal)
    post = capture_physical_snapshot(ws, personal)

    assert out_ok["status"] == "PROMOTED"
    assert out_ok["test_exit_code"] == 0
    assert len(eng.export_personal_pack()["starl_achievements"]) == 1

    rep = verify_trace(
        [TraceEvent("promote", "conv-starl-verified", out_ok["status"], pre, post,
                    scope_targets=("dual",), expect_personal_write=True)],
        require_non_vacuous=False,
    )
    assert rep.passed, f"Oracle violations on verified STAR+L hook: {rep.violations}"


def test_case_c_llm_forgot_stage_auto_anchor_filters_noise_and_protects_150_key_cap(tmp_path: Path) -> None:
    """Case C: Zero staged rows -> skips chore/docs noise, auto-anchors feat/fix without key explosion."""
    ws, personal = tmp_path / "repo_c", tmp_path / "pers_c"
    _init_git_repo(ws)
    (ws / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(ws, "add", "README.md")
    _git(ws, "commit", "-m", "chore: initial formatting")

    # 1) Non-architectural commit ('chore') is skipped -> zero L1 noise
    out_chore = run_post_commit_enrichment(ws, personal_dir=personal)
    assert out_chore["mode"] == "SKIPPED_NON_ARCHITECTURAL_COMMIT"

    # 2) Architectural commits with 0 pending staged rows -> bounded auto-anchor on single key
    (ws / "src").mkdir(parents=True)
    for i in range(1, 5):
        p = ws / "src" / f"mod_{i}.py"
        p.write_text(f"VAL = {i}\n", encoding="utf-8")
        _git(ws, "add", f"src/mod_{i}.py")
        _git(ws, "commit", "-m", f"feat(core): add module {i}\n\nDeterministic module {i} rationale.")
        out_feat = run_post_commit_enrichment(ws, personal_dir=personal, session_id="git_anchor_bot")
        assert out_feat["mode"] == "AUTO_COMMIT_ANCHOR"
        assert out_feat["status"] == "PROMOTED"
        assert out_feat["topic_key"] == "git.commit_anchor"

    snap = capture_physical_snapshot(ws, personal)
    assert snap.auto_broadcast_key_count == 1  # Never explodes toward 150-key kill-switch!
    assert snap.base_decisions["git.commit_anchor"]["pinned"] is False
    assert "[AUTO-COMMIT" in snap.base_decisions["git.commit_anchor"]["value"]
    assert "add module 4" in snap.active_context_text


def test_empty_commit_and_non_git_workspace_safe_noop(tmp_path: Path) -> None:
    """Non-git dirs and empty git commits (0 diff lines) never forge fake PoE."""
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    out_plain = run_post_commit_enrichment(non_git, personal_dir=tmp_path / "p1")
    assert out_plain["mode"] == "SKIPPED_NOT_GIT_REPO"

    ws = tmp_path / "empty_git"
    _init_git_repo(ws)
    _git(ws, "commit", "--allow-empty", "-m", "feat(core): empty marker commit")
    git_info = inspect_latest_git_commit(ws)
    assert git_info["git_diff_changed_lines"] == 0  # No fake max(1, 0) forgery!
    out_empty = run_post_commit_enrichment(ws, personal_dir=tmp_path / "p2")
    assert out_empty["mode"] == "SKIPPED_EMPTY_DIFF"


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
    print(f"\nAll {passed}/{len(test_funcs)} tests in test_post_commit_enrichment.py passed!")
