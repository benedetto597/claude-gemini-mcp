"""Tests for MCP Resources (cgm://config, cgm://tasks/{id}/log, cgm://tasks/{id}/diff)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session
from pydantic import AnyUrl

from claude_gemini_mcp import git_ops as g
from claude_gemini_mcp.config import load_settings
from claude_gemini_mcp.orchestrator import Orchestrator, ToolError
from claude_gemini_mcp.server import build_server
from claude_gemini_mcp.store import TaskStore
from conftest import FAKE_AGY, git


def _tool_text(res) -> str:
    return "".join(c.text for c in res.content if getattr(c, "type", "") == "text")


def _res_text(res) -> str:
    return "".join(c.text for c in res.contents)


def _toml_str(value: str) -> str:
    return json.dumps(value)


def test_config_path_resolved_and_rejected_as_toml_key(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CGM_CONFIG", raising=False)
    s = load_settings()
    assert s.config_path == tmp_path / "config.toml"

    custom = tmp_path / "custom.toml"
    monkeypatch.setenv("CGM_CONFIG", str(custom))
    assert load_settings().config_path == custom

    custom.write_text('config_path = "/tmp/other.toml"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="config_path"):
        load_settings()


def test_config_resource_missing_file_returns_toml_comment(tmp_path, monkeypatch):
    monkeypatch.setenv("CGM_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("CGM_CONFIG", raising=False)
    s = load_settings()
    orch = Orchestrator(s, TaskStore(s.db_path))
    server = build_server(orch)

    async def fn():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            return await client.read_resource(AnyUrl("cgm://config"))

    try:
        res = anyio.run(fn)
        txt = _res_text(res)
        assert txt.lstrip().startswith("#")
        assert "config.toml" in txt
    finally:
        orch.shutdown()


def test_log_resource_numeric_order_and_utf8_replace(fake_agy, git_repo):
    settings, _, _ = fake_agy
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = orch.create_task(
            str(git_repo), "logs", "spec",
            [{"id": "AC-1", "description": "d", "type": "review"}],
        ).split()[0]
        run_dir = settings.runs_dir / tid
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "r10-i1.log").write_text("LOG_R10_I1\n", encoding="utf-8")
        (run_dir / "r2-i10.log").write_text("LOG_R2_I10\n", encoding="utf-8")
        (run_dir / "r2-i2.log").write_bytes(b"LOG_R2_I2 \xff\xfe bad\n")
        (run_dir / "r1-i1.log").write_text("LOG_R1_I1\n", encoding="utf-8")
        (run_dir / "ignored.txt").write_text("SHOULD_NOT_APPEAR\n", encoding="utf-8")

        out = orch.read_task_log(tid)
        assert "SHOULD_NOT_APPEAR" not in out
        p1 = out.index("===== ronda 1 · iter 1 =====")
        p2 = out.index("===== ronda 2 · iter 2 =====")
        p3 = out.index("===== ronda 2 · iter 10 =====")
        p4 = out.index("===== ronda 10 · iter 1 =====")
        assert p1 < p2 < p3 < p4
        assert "\ufffd" in out
    finally:
        orch.shutdown()


def test_snapshot_failure_does_not_break_finish_task_and_missing_snapshot_errors(fake_agy, git_repo, monkeypatch):
    settings, set_calls, _ = fake_agy
    set_calls([{"writes": {"a.txt": "hello\n"}}])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = orch.create_task(
            str(git_repo), "snap", "spec",
            [{"id": "AC-1", "description": "d", "type": "command", "command": "true"}],
        ).split()[0]
        rep = orch.run_task(tid, wait_seconds=60)
        assert "checks_passed" in rep

        # Force snapshot write to fail during finish_task(keep)
        def fail_full_diff(*args, **kwargs):
            raise g.GitError("snapshot boom")

        monkeypatch.setattr(g, "full_diff", fail_full_diff)
        out = orch.finish_task(tid, "keep")
        assert "kept" in out
        assert not (settings.runs_dir / tid / "final.diff").exists()

        # Without worktree nor final.diff, read_task_diff gives a clear ToolError
        with pytest.raises(ToolError, match="final.diff"):
            orch.read_task_diff(tid)
    finally:
        orch.shutdown()


def test_resources_and_metrics_over_real_stdio(git_repo, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    scenario = tmp_path / "scenario.json"
    # Create a secret file outside runs_dir to verify traversal cannot read it
    (tmp_path / "secret.txt").write_text("TOP_SECRET_VALUE\n", encoding="utf-8")

    # Build a large file (>250 lines and >15,000 chars) so diff exceeds get_diff's 200-line & 12,000-char caps
    big_lines = [f"line-{i:04d}-" + ("A" * 60) for i in range(260)]
    big_content = "\n".join(big_lines) + "\n"
    assert len(big_content) > 15_000

    scenario.write_text(
        json.dumps({
            "calls": [
                {
                    "writes": {"big.txt": big_content},
                    "stdout": "FAKE_AGY_UNIQUE_LOG_MARKER_1\n```json\n{\"summary\": \"wrote big\", \"ac_self_report\": {}, \"open_questions\": []}\n```\n",
                    "sleep_s": 0.15,
                },
                {
                    "writes": {"discarded.txt": "alpha\nbeta\n"},
                    "stdout": "FAKE_AGY_UNIQUE_LOG_MARKER_2\n```json\n{\"summary\": \"wrote discarded\", \"ac_self_report\": {}, \"open_questions\": []}\n```\n",
                },
            ]
        }),
        encoding="utf-8",
    )

    cfg_path = data_dir / "config.toml"
    cfg_v1 = (
        f"agy_path = {_toml_str(sys.executable)}\n"
        f"agy_args = [{_toml_str(str(FAKE_AGY))}, \"{{prompt_file}}\"]\n"
        "agy_timeout_s = 30\n"
    )
    cfg_path.write_text(cfg_v1, encoding="utf-8", newline="\n")

    env = dict(os.environ)
    env.pop("CGM_CONFIG", None)
    env["CGM_DATA_DIR"] = str(data_dir)
    env["FAKE_AGY_SCENARIO"] = str(scenario)

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "claude_gemini_mcp"],
        env=env,
    )

    async def main():
        with anyio.fail_after(120):
            async with stdio_client(params) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()

                    resources = await s.list_resources()
                    templates = await s.list_resource_templates()
                    assert any(str(res.uri) == "cgm://config" for res in resources.resources)
                    tmpl_uris = {t.uriTemplate for t in templates.resourceTemplates}
                    assert "cgm://tasks/{task_id}/log" in tmpl_uris
                    assert "cgm://tasks/{task_id}/diff" in tmpl_uris
                    assert "cgm://tasks/{task_id}/artifacts" in tmpl_uris

                    # 1. cgm://config matches file, and reflects live edits on disk
                    cfg_read_1 = _res_text(await s.read_resource(AnyUrl("cgm://config")))
                    assert cfg_read_1 == cfg_v1
                    cfg_v2 = cfg_v1 + "# updated comment\n"
                    cfg_path.write_text(cfg_v2, encoding="utf-8", newline="\n")
                    cfg_read_2 = _res_text(await s.read_resource(AnyUrl("cgm://config")))
                    assert cfg_read_2 == cfg_v2

                    # 2. create_task + run_task
                    created = _tool_text(await s.call_tool("create_task", {
                        "repo_path": str(git_repo),
                        "title": "Stdio resources & metrics",
                        "spec": "Write big.txt",
                        "acceptance_criteria": [
                            {"id": "AC-1", "description": "big exists", "type": "command", "command": "test -f big.txt"},
                        ],
                    }))
                    tid1 = created.split()[0]
                    report1 = _tool_text(await s.call_tool("run_task", {"task_id": tid1, "wait_seconds": 60}))
                    assert "checks_passed" in report1
                    last_line = report1.splitlines()[-1]
                    assert last_line.startswith("Métricas: 1 iter · 1 rondas · ")
                    assert last_line.endswith("· 1 archivos (+260 −0)")

                    # 3. cgm://tasks/{id}/log contains fake_agy output & header
                    log_text = _res_text(await s.read_resource(AnyUrl(f"cgm://tasks/{tid1}/log")))
                    assert "===== ronda 1 · iter 1 =====" in log_text
                    assert "FAKE_AGY_UNIQUE_LOG_MARKER_1" in log_text

                    # 4. cgm://tasks/{id}/diff is complete (>200 lines & >12000 chars); get_diff is capped
                    diff_full = _res_text(await s.read_resource(AnyUrl(f"cgm://tasks/{tid1}/diff")))
                    assert len(diff_full) > 12_000
                    assert len(diff_full.splitlines()) > 200
                    assert big_lines[0] in diff_full and big_lines[-1] in diff_full
                    tool_diff = _tool_text(await s.call_tool("get_diff", {"task_id": tid1}))
                    assert len(tool_diff) <= 12_100 and "truncado" in tool_diff

                    # 5. Unknown task id and traversal attempts fail cleanly without reading files
                    for bad_uri in (
                        "cgm://tasks/T-9999/log",
                        "cgm://tasks/T-9999/diff",
                        "cgm://tasks/T-9999/artifacts",
                        "cgm://tasks/../log",
                        "cgm://tasks/..%2Fsecret.txt/diff",
                        "cgm://tasks/../../secret.txt/log",
                        "cgm://tasks/..%2Fsecret.txt/artifacts",
                    ):
                        with pytest.raises(McpError) as exc_info:
                            await s.read_resource(AnyUrl(bad_uri))
                        assert "TOP_SECRET_VALUE" not in str(exc_info.value)

                    # 6. Merge after an unrelated commit on main: final.diff must NOT include unrelated commit
                    (git_repo / "unrelated.txt").write_text("MAIN_UNRELATED_CHANGE\n", encoding="utf-8")
                    git(git_repo, "add", "unrelated.txt")
                    git(git_repo, "commit", "-q", "-m", "unrelated on main")

                    approve_out = _tool_text(await s.call_tool("submit_review", {"task_id": tid1, "verdict": "approve"}))
                    assert "approved" in approve_out
                    merge_out = _tool_text(await s.call_tool("finish_task", {"task_id": tid1, "action": "merge"}))
                    assert "merged" in merge_out

                    diff_after_merge = _res_text(await s.read_resource(AnyUrl(f"cgm://tasks/{tid1}/diff")))
                    assert diff_after_merge == diff_full
                    assert "MAIN_UNRELATED_CHANGE" not in diff_after_merge
                    log_after_merge = _res_text(await s.read_resource(AnyUrl(f"cgm://tasks/{tid1}/log")))
                    assert "FAKE_AGY_UNIQUE_LOG_MARKER_1" in log_after_merge

                    # 7. Second task: discard -> diff & log still readable from final.diff / runs_dir
                    created2 = _tool_text(await s.call_tool("create_task", {
                        "repo_path": str(git_repo),
                        "title": "Discard task",
                        "spec": "Write discarded.txt",
                        "acceptance_criteria": [
                            {"id": "AC-1", "description": "ok", "type": "command", "command": "test -f discarded.txt"},
                        ],
                    }))
                    tid2 = created2.split()[0]
                    await s.call_tool("run_task", {"task_id": tid2, "wait_seconds": 60})
                    discard_out = _tool_text(await s.call_tool("finish_task", {"task_id": tid2, "action": "discard"}))
                    assert "discarded" in discard_out

                    diff_after_discard = _res_text(await s.read_resource(AnyUrl(f"cgm://tasks/{tid2}/diff")))
                    assert "+alpha" in diff_after_discard and "+beta" in diff_after_discard
                    log_after_discard = _res_text(await s.read_resource(AnyUrl(f"cgm://tasks/{tid2}/log")))
                    assert "FAKE_AGY_UNIQUE_LOG_MARKER_2" in log_after_discard

                    return tid1, tid2

    tid1, tid2 = anyio.run(main)

    # 8. Verify persisted metrics in SQLite state.db
    store = TaskStore(data_dir / "state.db")
    t1 = store.get(tid1)
    assert t1.metrics.iterations_used == 1
    assert t1.metrics.rounds_used == 1
    assert t1.metrics.duration_s >= 0.15
    assert (t1.metrics.files_changed_count, t1.metrics.lines_added, t1.metrics.lines_deleted) == (1, 260, 0)
    assert t1.history[0].duration_s == t1.metrics.duration_s
    assert t1.history[0].started_at == t1.metrics.started_at
    assert t1.history[0].finished_at == t1.metrics.finished_at
    assert not Path(t1.worktree_path).exists()
    assert (data_dir / "runs" / tid1 / "final.diff").is_file()

    t2 = store.get(tid2)
    assert t2.metrics.iterations_used == 1
    assert (t2.metrics.files_changed_count, t2.metrics.lines_added, t2.metrics.lines_deleted) == (1, 2, 0)
    assert not Path(t2.worktree_path).exists()
    assert (data_dir / "runs" / tid2 / "final.diff").is_file()


def test_read_config_and_log_preserve_crlf_literally(tmp_path, monkeypatch, git_repo):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = data_dir / "config.toml"
    raw_cfg = b'agy_timeout_s = 42\r\nmodel = "gemini-2.5-pro"\r\n'
    cfg_path.write_bytes(raw_cfg)

    monkeypatch.setenv("CGM_DATA_DIR", str(data_dir))
    monkeypatch.delenv("CGM_CONFIG", raising=False)
    s = load_settings()
    orch = Orchestrator(s, TaskStore(s.db_path))
    server = build_server(orch)

    async def read_cfg_mcp():
        async with create_connected_server_and_client_session(server._mcp_server) as client:
            return _res_text(await client.read_resource(AnyUrl("cgm://config")))

    try:
        expected_cfg = raw_cfg.decode("utf-8")
        assert "\r\n" in expected_cfg
        assert orch.read_config() == expected_cfg
        assert anyio.run(read_cfg_mcp) == expected_cfg

        tid = orch.create_task(
            str(git_repo), "crlf log", "spec",
            [{"id": "AC-1", "description": "d", "type": "review"}],
        ).split()[0]
        run_dir = s.runs_dir / tid
        run_dir.mkdir(parents=True, exist_ok=True)
        raw_log = b"line1\r\nline2\r\n"
        (run_dir / "r1-i1.log").write_bytes(raw_log)
        log_out = orch.read_task_log(tid)
        assert log_out == "===== ronda 1 · iter 1 =====\nline1\r\nline2\r\n"
    finally:
        orch.shutdown()


def test_conflict_revise_approve_merge_excludes_unrelated_main_changes(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    set_calls([
        {"writes": {"src/app.py": "BRANCH\n", "feat.txt": "f1\nf2\n"}},
        {"writes": {"src/app.py": "RESOLVED\n"}},
    ])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = orch.create_task(
            str(git_repo), "conflict net diff", "spec",
            [{"id": "AC-1", "description": "no conflict markers", "type": "command", "command": "! grep -q '<<<<<<<' src/app.py"}],
        ).split()[0]
        rep = orch.run_task(tid, wait_seconds=60)
        assert "checks_passed" in rep
        orch.submit_review(tid, "approve")

        # Main advances with a conflicting edit AND an unrelated file
        (git_repo / "src" / "app.py").write_text("MAIN\n", encoding="utf-8")
        (git_repo / "main_only.txt").write_text("from main 1\nfrom main 2\n", encoding="utf-8")
        git(git_repo, "add", "src/app.py", "main_only.txt")
        git(git_repo, "commit", "-q", "-m", "main moved with unrelated file")

        conflict_out = orch.finish_task(tid, "merge", auto_resolve_conflicts=False)
        assert "conflict" in conflict_out and "src/app.py" in conflict_out

        # Revise resolves conflict and merges main into task branch
        orch.submit_review(tid, "revise", feedback=[{"comment": "resuelve"}], wait_seconds=60)

        # Resource diff and Task.metrics before merge must exclude main_only.txt
        diff_before_merge = orch.read_task_diff(tid)
        assert "main_only.txt" not in diff_before_merge
        assert "from main" not in diff_before_merge
        assert "feat.txt" in diff_before_merge
        assert "+RESOLVED" in diff_before_merge

        t = orch.store.get(tid)
        # Net vs main: feat.txt (+2 -0) and src/app.py (+1 -1 replacing MAIN with RESOLVED) => 2 files, +3 -1
        assert (t.metrics.files_changed_count, t.metrics.lines_added, t.metrics.lines_deleted) == (2, 3, 1)

        # Approve and merge -> final.diff and resource diff after merge also exclude main_only.txt
        orch.submit_review(tid, "approve")
        merge_out = orch.finish_task(tid, "merge")
        assert "merged" in merge_out

        final_diff_path = settings.runs_dir / tid / "final.diff"
        assert final_diff_path.is_file()
        with final_diff_path.open("r", encoding="utf-8", newline="") as fh:
            final_diff_text = fh.read()
        diff_after_merge = orch.read_task_diff(tid)
        assert diff_after_merge == final_diff_text
        assert "main_only.txt" not in final_diff_text
        assert "from main" not in final_diff_text
        assert "feat.txt" in final_diff_text
        assert "+RESOLVED" in final_diff_text
    finally:
        orch.shutdown()


def test_squash_merge_retry_after_base_integrated_excludes_unrelated_main_changes(fake_agy, git_repo, monkeypatch):
    settings, set_calls, _ = fake_agy
    set_calls([{"writes": {"feat.txt": "hello\n"}}])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = orch.create_task(
            str(git_repo), "retry squash", "spec",
            [{"id": "AC-1", "description": "ok", "type": "command", "command": "test -f feat.txt"}],
        ).split()[0]
        rep = orch.run_task(tid, wait_seconds=60)
        assert "checks_passed" in rep
        orch.submit_review(tid, "approve")

        # Main advances with an unrelated file (clean merge into worktree)
        (git_repo / "main_other.txt").write_text("from main other\n", encoding="utf-8")
        git(git_repo, "add", "main_other.txt")
        git(git_repo, "commit", "-q", "-m", "main unrelated")

        real_squash = g.squash_merge
        attempts = {"n": 0}

        def flaky_squash(*args, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise g.GitError("simulated transient squash failure")
            return real_squash(*args, **kwargs)

        monkeypatch.setattr(g, "squash_merge", flaky_squash)

        first = orch.finish_task(tid, "merge")
        assert "merge_blocked" in first
        assert attempts["n"] == 1

        # Second attempt runs _save_final_diff AFTER base was already merged into worktree
        second = orch.finish_task(tid, "merge")
        assert "merged" in second
        assert attempts["n"] == 2

        with (settings.runs_dir / tid / "final.diff").open("r", encoding="utf-8", newline="") as fh:
            final_diff = fh.read()
        assert "main_other.txt" not in final_diff
        assert "from main other" not in final_diff
        assert "feat.txt" in final_diff
        assert "+hello" in final_diff
        assert orch.read_task_diff(tid) == final_diff
    finally:
        orch.shutdown()


def test_seed_files_without_base_integration_uses_work_base(fake_agy, git_repo):
    settings, set_calls, _ = fake_agy
    set_calls([{"writes": {"impl.txt": "impl\n"}}])
    orch = Orchestrator(settings, TaskStore(settings.db_path))
    try:
        tid = orch.create_task(
            str(git_repo), "seeded", "spec",
            [{"id": "AC-1", "description": "ok", "type": "command", "command": "test -f impl.txt"}],
            seed_files={"tests/test_seed.py": "SEED_CONTENT\n"},
        ).split()[0]
        rep = orch.run_task(tid, wait_seconds=60)
        assert "checks_passed" in rep

        # Even if main moves forward, base was not integrated so work_base is still used
        (git_repo / "other_main.txt").write_text("MAIN_OTHER\n", encoding="utf-8")
        git(git_repo, "add", "other_main.txt")
        git(git_repo, "commit", "-q", "-m", "main moved")

        t = orch.store.get(tid)
        wt = Path(t.worktree_path)
        assert g.net_base(wt, t.work_base, t.base_branch) == t.work_base
        assert (t.metrics.files_changed_count, t.metrics.lines_added, t.metrics.lines_deleted) == (1, 1, 0)

        diff_live = orch.read_task_diff(tid)
        assert "impl.txt" in diff_live and "+impl" in diff_live
        assert "SEED_CONTENT" not in diff_live
        assert "MAIN_OTHER" not in diff_live

        orch.finish_task(tid, "keep")
        diff_closed = orch.read_task_diff(tid)
        assert diff_closed == diff_live
    finally:
        orch.shutdown()
