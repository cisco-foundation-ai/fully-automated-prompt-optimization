# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for audit_episodes.py: Launchpad's _audit records into episodes, then Observer inputs."""

from __future__ import annotations

import json

AGENT = "TriageBot"


def event(session, request, kind, when, **fields):
    """One Launchpad audit event, as its _raw JSON."""
    raw = {
        "request_id": request,
        "session_id": session,
        "agent_name": AGENT,
        "type": kind,
        "trigger": "adhoc_search",
        "search_id": f"{request}.1",
        **fields,
    }
    return {"_time": when, "_raw": json.dumps(raw)}


def write_fixtures(tmp_path):
    """Two sessions in the plan, plus one from another agent and one the plan doesn't know."""
    pending = [{"tool_call_id": "call-1", "name": "create_ticket", "arguments": {"severity": "high"}}]
    trace = [
        {
            "tool_call_id": "q-1",
            "name": "splunk_run_query",
            "arguments": {"query": "index=main"},
            "tool_call_status": "success",
        }
    ]
    rows = [
        # s1: a tool call, a pause for approval, the human's decision, then the reply
        event("s1", "r1", "run_started", "2026-12-01T10:00:00+00:00", prompt="Triage alert 42"),
        event(
            "s1",
            "r1",
            "run_finished",
            "2026-12-01T10:01:00+00:00",
            trace=json.dumps(trace),
            hitl_pending=json.dumps(pending),
            response="",
        ),
        event("s1", "r2", "run_started", "2026-12-01T10:05:00+00:00", prompt="Triage alert 42"),
        event(
            "s1",
            "r2",
            "run_finished",
            "2026-12-01T10:06:00+00:00",
            response="Ticket opened.",
            hitl_input=json.dumps({"decisions": [{"tool_call_id": "call-1", "approved": False}]}),
        ),
        # s2: one failed run
        event("s2", "r3", "run_started", "2026-12-01T11:00:00+00:00", prompt="Triage alert 43"),
        event("s2", "r3", "run_failure", "2026-12-01T11:00:30+00:00", response="LLM Invocation failed"),
        # not ours: another agent, and a session outside the plan
        {
            "_time": "2026-12-01T12:00:00+00:00",
            "_raw": json.dumps(
                {"request_id": "x", "session_id": "s9", "agent_name": "OtherAgent", "type": "run_started"}
            ),
        },
        event("s3", "r4", "run_started", "2026-12-01T13:00:00+00:00", prompt="Not planned"),
    ]
    sessions = [
        {
            "session": "s1",
            "first": "1796119200",
            "last": "1796119560",
            "started": "2",
            "finished": "2",
            "failed": "0",
            "decisions": "1",
            "bytes": "2000",
            "trigger": "adhoc_search",
        },
        {
            "session": "s2",
            "first": "1796122800",
            "last": "1796122830",
            "started": "1",
            "finished": "0",
            "failed": "1",
            "decisions": "0",
            "bytes": "800",
            "trigger": "adhoc_search",
        },
    ]
    (tmp_path / "sessions.json").write_text(json.dumps({"results": sessions}), encoding="utf-8")
    (tmp_path / "header.md").write_text(
        "<target_agent>\nidentity: TriageBot\n</target_agent>\n", encoding="utf-8"
    )
    return rows


def build(tmp_path, run_script, rows):
    run_script("audit_episodes.py", "plan", "--agent", AGENT, "--sessions", "sessions.json", "--out", "audit")
    plan = json.loads((tmp_path / "audit" / "plan.json").read_text(encoding="utf-8"))
    (tmp_path / "audit" / "page-01.json").write_text(json.dumps({"results": rows}), encoding="utf-8")
    result = run_script(
        "audit_episodes.py", "build", "--plan", "audit/plan.json", "--out", "episodes", "audit/page-01.json"
    )
    return plan, result


def test_sessions_spl_filters_on_the_agent_and_time_range(run_script):
    spl = run_script("audit_episodes.py", "sessions-spl", "--agent", AGENT, "--earliest", "1796000000").stdout
    assert f'"{AGENT}" earliest=1796000000' in spl
    assert f'where agent="{AGENT}"' in spl
    assert "by session" in spl


def test_sessions_spl_rejects_a_name_launchpad_would_not_allow(run_script):
    result = run_script("audit_episodes.py", "sessions-spl", "--agent", 'Bad" OR 1=1', check=False)
    assert result.returncode != 0


def test_plan_writes_one_search_per_page_for_the_planned_sessions(tmp_path, run_script):
    write_fixtures(tmp_path)
    plan, _ = build(tmp_path, run_script, [])
    assert [s["session"] for s in plan["selected"]] == ["s1", "s2"]
    spl = (tmp_path / "audit" / "page-01.spl").read_text(encoding="utf-8")
    assert 'in(session, "s1", "s2")' in spl


def test_build_writes_each_run_tool_call_decision_and_failure(tmp_path, run_script):
    rows = write_fixtures(tmp_path)
    _, result = build(tmp_path, run_script, rows)
    assert "2 episodes" in result.stdout and "1 human decisions" in result.stdout
    assert "1 sessions in the replies were not in the plan" in result.stdout
    s1 = (tmp_path / "episodes" / "s1.md").read_text(encoding="utf-8")
    assert "Triage alert 42" in s1
    assert '- splunk_run_query {"query": "index=main"}: success' in s1
    assert "waiting for human approval of:" in s1
    assert "- create_ticket (call-1): denied" in s1
    assert "resumes the same input after the decision" in s1
    assert s1.rstrip().endswith("Ticket opened.")
    s2 = (tmp_path / "episodes" / "s2.md").read_text(encoding="utf-8")
    assert "run 1 failed:\nLLM Invocation failed" in s2
    index = json.loads((tmp_path / "episodes" / "index.json").read_text(encoding="utf-8"))
    assert index["s1"]["decisions"] == 1 and index["s1"]["tool_calls"] == 1
    assert index["s2"]["failed"] == 1
    assert not (tmp_path / "episodes" / "s3.md").exists()


def test_build_reports_a_planned_session_missing_from_the_pages(tmp_path, run_script):
    rows = write_fixtures(tmp_path)
    _, result = build(tmp_path, run_script, [r for r in rows if '"s2"' not in r["_raw"]])
    assert "1 missing" in result.stdout and "s2" in result.stdout


def test_observer_inputs_split_by_episode_count_and_encode_for_launchpad(tmp_path, run_script):
    rows = write_fixtures(tmp_path)
    build(tmp_path, run_script, rows)
    result = run_script(
        "audit_episodes.py",
        "observer-inputs",
        "--episodes",
        "episodes",
        "--header",
        "header.md",
        "--out",
        "inputs",
        "--per-call",
        "1",
    )
    assert "observer-01: 1 episodes" in result.stdout and "observer-02: 1 episodes" in result.stdout
    plain = (tmp_path / "inputs" / "observer-01.txt").read_text(encoding="utf-8")
    assert plain.startswith("<target_agent>") and '<episode id="s1">' in plain
    encoded = (tmp_path / "inputs" / "observer-01.fw.txt").read_text(encoding="utf-8")
    assert '"' not in encoded and "{" not in encoded
    assert encoded.replace("＂", '"').replace("｛", "{").replace("｝", "}").replace("＼", "\\") == plain
