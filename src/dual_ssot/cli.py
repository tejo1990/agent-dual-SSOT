"""CLI & Non-intrusive Git Hook Bridge to overcome the Probabilistic Caller Paradox."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from dual_ssot.db import atomic_tx
from dual_ssot.engine import DualSSOTEngine
from dual_ssot.models import ProofOfExecution, extract_leaf_files

_CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-zA-Z]+)(?:\((?P<scope>[^)]+)\))?!?:\s*(?P<desc>.+)$"
)
_ARCHITECTURAL_COMMIT_TYPES = frozenset({"feat", "fix", "refactor", "perf"})
_TEST_RECEIPT_FILENAME = "last_test_receipt.json"
_FALLBACK_ANCHOR_KEY = "git.commit_anchor"
_CORE_FALLBACK_KEY = "build.ci_pipeline"


def _git_out(workspace_path: Path, args: List[str]) -> str:
    return subprocess.check_output(
        ["git", *args],
        cwd=str(workspace_path),
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
    ).strip()


def inspect_latest_git_commit(workspace_path: Path) -> Dict[str, Any]:
    """Extracts HEAD sha, tree_sha, Conventional Commit metadata, real diff lines, and existing files."""
    try:
        sha = _git_out(workspace_path, ["rev-parse", "--short", "HEAD"])
        tree_sha = _git_out(workspace_path, ["rev-parse", "HEAD^{tree}"])
        subject = _git_out(workspace_path, ["log", "-1", "--pretty=%s"])
        body = _git_out(workspace_path, ["log", "-1", "--pretty=%b"])
        files_out = _git_out(
            workspace_path, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", "HEAD"]
        )
        files = [f.strip() for f in files_out.splitlines() if f.strip()]
        numstat_out = _git_out(workspace_path, ["show", "--numstat", "--format=", "HEAD"])
        changed_lines = 0
        for line in numstat_out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                changed_lines += int(parts[0]) + int(parts[1])

        existing_files = [f for f in files if (workspace_path / f).exists()]
        m = _CONVENTIONAL_RE.match(subject)
        commit_type = m.group("type").lower() if m else ""
        commit_scope = m.group("scope").strip().lower() if (m and m.group("scope")) else ""
        commit_desc = m.group("desc").strip() if m else subject

        return {
            "is_git_repo": True,
            "commit_sha": sha,
            "tree_sha": tree_sha,
            "subject": subject,
            "body": body,
            "commit_type": commit_type,
            "commit_scope": commit_scope,
            "commit_desc": commit_desc,
            "changed_files": files,
            "existing_files": existing_files,
            "file_exists": bool(existing_files),
            "leaf_files": extract_leaf_files(files),
            "git_diff_changed_lines": changed_lines,
        }
    except Exception:
        return {
            "is_git_repo": False,
            "commit_sha": None,
            "tree_sha": None,
            "subject": "",
            "body": "",
            "commit_type": "",
            "commit_scope": "",
            "commit_desc": "",
            "changed_files": [],
            "existing_files": [],
            "file_exists": False,
            "leaf_files": [],
            "git_diff_changed_lines": 0,
        }


def record_test_receipt(workspace_path: Path, command: List[str]) -> Dict[str, Any]:
    """Runs a real test command and binds its exit code to the current Git tree_sha."""
    if not command:
        raise ValueError("record-test requires a non-empty command.")
    proc = subprocess.run(command, cwd=str(workspace_path))

    tree_sha: Optional[str] = None
    head_tree_sha: Optional[str] = None
    try:
        tree_sha = _git_out(workspace_path, ["write-tree"])
    except Exception:
        pass
    try:
        head_tree_sha = _git_out(workspace_path, ["rev-parse", "HEAD^{tree}"])
    except Exception:
        pass

    receipt = {
        "tree_sha": tree_sha,
        "head_tree_sha": head_tree_sha,
        "exit_code": int(proc.returncode),
        "command": command,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    ssot_dir = workspace_path / ".ssot"
    ssot_dir.mkdir(parents=True, exist_ok=True)
    target = ssot_dir / _TEST_RECEIPT_FILENAME
    tmp = ssot_dir / f".{_TEST_RECEIPT_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(receipt, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, target)
    return receipt


def load_verified_test_exit_code(
    workspace_path: Path,
    head_tree_sha: Optional[str],
    test_cmd: Optional[str] = None,
) -> Optional[int]:
    """Returns real test exit code via --test-cmd or a tree_sha-matched receipt; else None."""
    if test_cmd and test_cmd.strip():
        proc = subprocess.run(shlex.split(test_cmd), cwd=str(workspace_path))
        return int(proc.returncode)

    if not head_tree_sha:
        return None
    receipt_path = workspace_path / ".ssot" / _TEST_RECEIPT_FILENAME
    if not receipt_path.exists():
        return None
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
        if head_tree_sha in (data.get("tree_sha"), data.get("head_tree_sha")):
            return int(data["exit_code"])
    except Exception:
        return None
    return None


def _select_and_enrich_pending_session(
    engine: DualSSOTEngine,
    git_info: Dict[str, Any],
    preferred_session_id: Optional[str],
) -> Optional[str]:
    """Case A/B: Finds matching STAGED session (UUID-aware) and enriches missing commit/leaf anchors."""
    commit_sha = git_info["commit_sha"]
    changed_files: List[str] = git_info["changed_files"]
    existing_files: List[str] = git_info["existing_files"]
    commit_leafs = set(git_info["leaf_files"])

    conn = engine._domain_conn()
    try:
        with atomic_tx(conn):
            rows = conn.execute(
                "SELECT * FROM staged_decisions WHERE status = 'STAGED' ORDER BY stage_order DESC"
            ).fetchall()
            if not rows:
                return None

            target_session: Optional[str] = None
            if preferred_session_id and any(r["session_id"] == preferred_session_id for r in rows):
                target_session = preferred_session_id
            elif commit_leafs:
                for r in rows:
                    row_leafs = set(json.loads(r["leaf_files_json"]))
                    if row_leafs & commit_leafs:
                        target_session = r["session_id"]
                        break
            if not target_session:
                target_session = rows[0]["session_id"]

            # Case B enrichment: union commit:<sha> + real changed/leaf files into pending rows
            session_rows = [r for r in rows if r["session_id"] == target_session]
            leaf_existing = [f for f in existing_files if f in commit_leafs] or existing_files
            extra_evs = ([f"commit:{commit_sha}"] if commit_sha else []) + [
                f"file:{f}" for f in leaf_existing[:5]
            ]

            for r in session_rows:
                cur_evs: List[str] = json.loads(r["evidence_json"])
                merged_evs = list(dict.fromkeys(cur_evs + extra_evs))
                cur_scope: List[str] = json.loads(r["file_scope_json"])
                merged_scope = list(dict.fromkeys(cur_scope + changed_files))
                merged_leafs = extract_leaf_files(merged_scope)
                conn.execute(
                    """
                    UPDATE staged_decisions
                    SET evidence_json = ?, file_scope_json = ?, leaf_files_json = ?
                    WHERE id = ?
                    """,
                    (
                        json.dumps(merged_evs, ensure_ascii=False),
                        json.dumps(merged_scope, ensure_ascii=False),
                        json.dumps(merged_leafs, ensure_ascii=False),
                        r["id"],
                    ),
                )
            return target_session
    finally:
        conn.close()


def _resolve_anchor_topic_key(engine: DualSSOTEngine, git_info: Dict[str, Any]) -> str:
    """Case C key resolver protecting the 150-key Strategy 3C kill-switch from commit explosion."""
    commit_leafs = set(git_info["leaf_files"])
    scope = git_info["commit_scope"]
    conn = engine._domain_conn()
    try:
        if commit_leafs:
            for r in conn.execute(
                "SELECT topic_key, leaf_files_json FROM base_decisions ORDER BY step_order DESC"
            ).fetchall():
                if set(json.loads(r["leaf_files_json"])) & commit_leafs:
                    return str(r["topic_key"])

        all_keys = [
            str(r["topic_key"])
            for r in conn.execute("SELECT topic_key FROM canonical_keys ORDER BY topic_key ASC").fetchall()
        ]
        if scope:
            exact = [k for k in all_keys if k.startswith(f"{scope}.") or k.endswith(f".{scope}")]
            if len(exact) == 1:
                return exact[0]

        if _FALLBACK_ANCHOR_KEY in all_keys:
            return _FALLBACK_ANCHOR_KEY
        auto_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM canonical_keys WHERE origin = 'auto_broadcast'"
            ).fetchone()[0]
        )
        return _FALLBACK_ANCHOR_KEY if auto_cnt < engine.max_auto_keys else _CORE_FALLBACK_KEY
    finally:
        conn.close()


def run_post_commit_enrichment(
    workspace_path: Path,
    personal_dir: Optional[str | Path] = None,
    session_id: Optional[str] = None,
    test_cmd: Optional[str] = None,
    all_commits: bool = False,
) -> Dict[str, Any]:
    """Deterministic post-commit-hook v2 (Case A/B enrichment + Case C commit anchor, zero fake PoE)."""
    git_info = inspect_latest_git_commit(workspace_path)
    if not git_info["is_git_repo"]:
        return {
            "mode": "SKIPPED_NOT_GIT_REPO",
            "receipt": "[SSOT Hook] Not a git repository (no HEAD commit); skipped.",
        }

    engine = DualSSOTEngine(
        workspace_path=workspace_path,
        personal_dir=personal_dir,
        verify_physical_files=True,
        require_explicit_proof=True,
    )

    verified_exit = load_verified_test_exit_code(workspace_path, git_info["tree_sha"], test_cmd=test_cmd)
    proof = ProofOfExecution(
        file_exists=bool(git_info["file_exists"]),
        git_diff_changed_lines=int(git_info["git_diff_changed_lines"]),
        test_exit_code=verified_exit,
        verified_files=list(git_info["existing_files"]),
    )

    target_session = _select_and_enrich_pending_session(engine, git_info, session_id)
    if target_session:
        res = engine.promote_session(session_id=target_session, proof=proof, allow_overwrite=False)
        return {
            "mode": "ENRICHED_PENDING_SESSION",
            "session_id": target_session,
            "status": res.status,
            "test_exit_code": verified_exit,
            "receipt": res.receipt,
        }

    # Case C: 0 pending STAGED rows -> synthesize bounded Commit Anchor for architectural commits
    ctype = git_info["commit_type"]
    if not all_commits and ctype not in _ARCHITECTURAL_COMMIT_TYPES:
        return {
            "mode": "SKIPPED_NON_ARCHITECTURAL_COMMIT",
            "commit_type": ctype or "untyped",
            "receipt": f"[SSOT Hook] Skipped non-architectural commit '{git_info['subject']}' (type={ctype or 'none'}).",
        }

    if not proof.is_valid_for_project_ssot():
        return {
            "mode": "SKIPPED_EMPTY_DIFF",
            "receipt": "[SSOT Hook] Commit has no existing modified files or 0 changed lines; skipped.",
        }

    sha = git_info["commit_sha"]
    anchor_session = session_id or f"git_hook_{sha}"
    topic_key = _resolve_anchor_topic_key(engine, git_info)
    existing_leafs = [f for f in git_info["existing_files"] if f in set(git_info["leaf_files"])]
    ev_files = existing_leafs or git_info["existing_files"]
    evidence_ids = [f"commit:{sha}"] + [f"file:{f}" for f in ev_files[:5]]
    body_clean = " ".join(git_info["body"].split())[:240]
    rationale = body_clean if len(body_clean) >= 3 else f"Auto-anchored from git commit {sha}"
    decision_value = (
        f"[AUTO-COMMIT {sha}] {git_info['subject']} "
        f"(+{git_info['git_diff_changed_lines']} lines, {len(git_info['leaf_files'])} leaf files)"
    )

    engine.stage_decision(
        session_id=anchor_session,
        topic_key=topic_key,
        decision_value=decision_value,
        rationale=rationale,
        evidence_ids=evidence_ids,
        file_scope=git_info["changed_files"],
        pinned=False,
    )
    res = engine.promote_session(session_id=anchor_session, proof=proof, allow_overwrite=False)
    return {
        "mode": "AUTO_COMMIT_ANCHOR",
        "session_id": anchor_session,
        "topic_key": topic_key,
        "status": res.status,
        "test_exit_code": verified_exit,
        "receipt": res.receipt,
    }


def run_cli(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="dual-ssot",
        description="Dual-Scope & Session-Isolated Context Compiler CLI & Git Hook Bridge",
    )
    parser.add_argument("--workspace", default=".", help="Path to the project workspace directory")
    parser.add_argument("--personal-dir", default=None, help="Optional override path for Global Personal SSOT")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show current Base SSOT revision and L1 ACTIVE_CONTEXT.md")

    rec_p = sub.add_parser(
        "record-test",
        help="Run a test command and record a tree_sha-bound exit-code receipt in .ssot/last_test_receipt.json",
    )
    rec_p.add_argument("test_command", nargs=argparse.REMAINDER, help="Command to execute (after --)")

    hook_p = sub.add_parser(
        "post-commit-hook",
        help="Git post-commit hook: enriches/promotes pending session or records bounded commit anchor",
    )
    hook_p.add_argument("--session-id", default=None, help="Optional preferred session_id (auto-detects UUID if omitted)")
    hook_p.add_argument("--test-cmd", default=None, help="Optional explicit test command to verify HEAD")
    hook_p.add_argument("--all-commits", action="store_true", help="Anchor even non-feat/fix/refactor/perf commits")

    exp_p = sub.add_parser("export-personal", help="Export Global Personal SSOT Pack")
    exp_p.add_argument("--output-dir", default=None)

    rb_p = sub.add_parser("rollback", help="Atomically roll back a transaction")
    rb_p.add_argument("--tx-id", required=True)

    grad_p = sub.add_parser(
        "graduate-keys",
        help="Graduate promoted auto_broadcast canonical_keys to origin='manual' (dry-run by default) with INV-4 verification",
    )
    grad_p.add_argument(
        "--apply",
        action="store_true",
        help="Persist graduation to domain_ssot.db (defaults to dry-run preview when omitted)",
    )
    grad_p.add_argument(
        "--exclude-negative-knowledge",
        action="store_true",
        help="Only graduate keys present in base_decisions (exclude negative_knowledge-only keys)",
    )
    grad_p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit full structured JSON report",
    )

    args = parser.parse_args(argv)
    ws = Path(args.workspace).resolve()

    if args.command == "record-test":
        cmd = list(args.test_command)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        receipt = record_test_receipt(ws, cmd)
        print(json.dumps(receipt, indent=2, ensure_ascii=False))
        return int(receipt["exit_code"])

    if args.command == "post-commit-hook":
        test_cmd = args.test_cmd or os.environ.get("DUAL_SSOT_TEST_CMD")
        out = run_post_commit_enrichment(
            workspace_path=ws,
            personal_dir=args.personal_dir,
            session_id=args.session_id,
            test_cmd=test_cmd,
            all_commits=bool(args.all_commits),
        )
        print(out["receipt"])
        return 0

    engine = DualSSOTEngine(workspace_path=ws, personal_dir=args.personal_dir)

    if args.command == "status":
        snap = engine.init_session("cli_status_probe")
        print(
            json.dumps(
                {
                    "project_id": snap["project_id"],
                    "current_base_revision": snap["current_base_revision"],
                    "active_rules_count": len(snap["active_rules"]),
                    "canonical_keys_count": len(snap["canonical_keys"]),
                    "negative_knowledge_count": snap["negative_knowledge_count"],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if args.command == "export-personal":
        pack = engine.export_personal_pack(output_dir=args.output_dir)
        print(f"Exported Personal SSOT Pack to: {pack['markdown_path']}")
        return 0

    if args.command == "rollback":
        res = engine.rollback_transaction(args.tx_id)
        print(f"Rolled back tx_id={res['tx_id']} -> Base Revision v{res['base_revision_restored']}")
        return 0

    if args.command == "graduate-keys":
        res = engine.graduate_canonical_keys(
            dry_run=not bool(args.apply),
            include_negative_knowledge=not bool(args.exclude_negative_knowledge),
        )
        if args.as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            inv4_label = "PASS" if res["inv4_after_ok"] else "FAIL"
            action_summary = (
                f"candidates={res['candidate_count']} (dry-run; pass --apply to persist)"
                if res["dry_run"]
                else f"graduated={res['graduated_count']}"
            )
            print(
                f"[SSOT Graduate-Keys: {res['mode']}] "
                f"auto_broadcast: {res['auto_count_before']} -> {res['auto_count_after']}/{res['max_auto_keys']} "
                f"(headroom={res['headroom_after']}, INV-4={inv4_label}) | "
                f"{action_summary} | retained_unpromoted={len(res['retained_auto_keys'])} | "
                f"integrity={'ok' if res['integrity_ok'] else 'FAILED'} fk_err={res['foreign_key_violations']}"
            )
        ok = bool(res["inv4_after_ok"] and res["integrity_ok"] and res["foreign_key_violations"] == 0)
        return 0 if ok else 2

    return 1


def main() -> None:  # pragma: no cover
    sys.exit(run_cli())
