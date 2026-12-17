# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for launchpad_agent.py: agents from templates, checks, and applying changes to a target."""

from __future__ import annotations

import json

PROMPT = "You judge replays.\nReturn one JSON object."
LLM = {
    "connection_name": "c",
    "model": "m",
    "response_variability": 1,
    "max_tokens": 64000,
    "reasoning_effort": "high",
}


def agent(name, prompt, **extra):
    version = {
        "state": "Available",
        "system_prompt": prompt,
        "agent_timeout": 900,
        "skills": [],
        "llm": LLM,
        "tools": {"mcps": [], "knowledge_bases": []},
        **extra,
    }
    return {"results": [{"agent_name": name, "versions": [version]}]}


def save(tmp_path, name, data):
    (tmp_path / name).write_text(json.dumps(data), encoding="utf-8")
    return name


def template(tmp_path, name="RSI Subagent Change Validator"):
    return save(
        tmp_path, "t.json", {"results": [{"name": name, "version": "1.0.0", "system_prompt": PROMPT}]}
    )


def test_create_spec_takes_the_prompt_from_the_roles_template(tmp_path, run_script):
    run_script(
        "launchpad_agent.py",
        "create-spec",
        "--role",
        "change-validator",
        "--template",
        template(tmp_path),
        "--out",
        "spec.json",
    )
    spec = json.loads((tmp_path / "spec.json").read_text(encoding="utf-8"))
    assert spec["name"] == "ChangeValidator" and spec["agent_timeout"] == 900
    assert (tmp_path / spec["system_prompt_file"]).read_text(encoding="utf-8") == PROMPT


def test_create_spec_refuses_another_roles_template_and_a_missing_one(tmp_path, run_script):
    t = template(tmp_path, "RSI Subagent Episode Observer")
    wrong = run_script(
        "launchpad_agent.py",
        "create-spec",
        "--role",
        "change-validator",
        "--template",
        t,
        "--out",
        "s.json",
        check=False,
    )
    assert wrong.returncode != 0 and "uses 'RSI Subagent Change Validator'" in wrong.stderr
    missing = run_script(
        "launchpad_agent.py", "create-spec", "--role", "change-validator", "--out", "s.json", check=False
    )
    assert missing.returncode != 0 and "--template" in missing.stderr


def test_check_passes_a_matching_agent_and_flags_a_stale_prompt_and_tools(tmp_path, run_script):
    t = template(tmp_path)
    good = save(tmp_path, "good.json", agent("ChangeValidator", PROMPT + "\n"))
    assert (
        "OK"
        in run_script(
            "launchpad_agent.py", "check", "--role", "change-validator", "--agent", good, "--template", t
        ).stdout
    )
    bad = save(
        tmp_path,
        "bad.json",
        agent("ChangeValidator", "old prompt", tools={"mcps": ["Splunk"], "knowledge_bases": []}),
    )
    result = run_script(
        "launchpad_agent.py",
        "check",
        "--role",
        "change-validator",
        "--agent",
        bad,
        "--template",
        t,
        check=False,
    )
    assert result.returncode == 1 and "prompt" in result.stdout and "tools" in result.stdout.lower()


def connection(name, effort, model="gpt-6.1-sol", max_tokens=64000, variability=1, request_timeout=600):
    return {
        "name": name,
        "provider": "OpenAI",
        "model": model,
        "connection_details": {"request_timeout": request_timeout},
        "llm_params": {
            "response_variability": variability,
            "max_tokens": max_tokens,
            "reasoning_effort": effort,
        },
    }


def connection_list(tmp_path, *conns):
    return save(tmp_path, "connections.json", {"results": [{"data": list(conns), "status": "success"}]})


def test_connections_names_one_per_agent_or_the_settings_to_create(tmp_path, run_script):
    high = connection("rsi_high", "HIGH")
    short = connection("defaults", "MEDIUM", max_tokens=2000, variability=0, request_timeout=200)
    other = connection("other_model", "MEDIUM", model="another-model")
    result = run_script(
        "launchpad_agent.py",
        "connections",
        "--reply",
        connection_list(tmp_path, high, short, other),
        check=False,
    )
    out = result.stdout
    assert result.returncode == 1
    assert (
        "HarnessProposer (reasoning high): rsi_high" in out
        and "ChangeValidator (reasoning high): rsi_high" in out
    )
    assert "EpisodeObserver (reasoning medium): none fits" in out
    assert "max tokens 2000" in out and "variability 0" in out and "request timeout 200 s" in out
    assert "model another-model: not tested" in out
    assert "reasoning effort Medium, model gpt-6.1-sol (OpenAI), max tokens 64000" in out

    medium = connection("rsi_medium", "MEDIUM")
    ok = run_script("launchpad_agent.py", "connections", "--reply", connection_list(tmp_path, high, medium))
    assert "GuidelineSynthesizer (reasoning medium): rsi_medium" in ok.stdout and "Create" not in ok.stdout


def test_check_reads_the_settings_an_agent_takes_from_its_connection(tmp_path, run_script):
    t = template(tmp_path)
    plain = save(
        tmp_path,
        "plain.json",
        agent("ChangeValidator", PROMPT, llm={"connection_name": "c", "model": "gpt-6.1-sol"}),
    )
    args = ["launchpad_agent.py", "check", "--role", "change-validator", "--agent", plain, "--template", t]
    without = run_script(*args)
    assert "OK" in without.stdout and "pass --connections" in without.stdout

    bad = connection_list(tmp_path, connection("c", "HIGH", variability=0))
    failed = run_script(*args, "--connections", bad, check=False)
    assert failed.returncode == 1 and "response variability 0 with reasoning on" in failed.stdout

    medium = connection_list(tmp_path, connection("c", "MEDIUM"))
    noted = run_script(*args, "--connections", medium)
    assert "OK" in noted.stdout and "reasoning effort medium: this agent was tested at high" in noted.stdout


def test_apply_edits_a_copy_writes_the_calls_and_refuses_a_bad_anchor(tmp_path, run_script):
    run_script(
        "launchpad_agent.py",
        "target",
        "--agent",
        save(tmp_path, "a.json", agent("Triage", PROMPT)),
        "--out",
        "target",
    )
    change = {
        "id": "C1",
        "file": "system_prompt",
        "operation": "replace",
        "anchor": "Return one JSON object.",
        "new_text": "Return one JSON object, and nothing else.",
    }
    proposal = save(
        tmp_path,
        "p.json",
        {"schema": "proposal-v3", "changes": [change, dict(change, id="C2", anchor="Not there.")]},
    )
    run_script(
        "launchpad_agent.py",
        "apply",
        "--target",
        "target",
        "--proposal",
        proposal,
        "--changes",
        "C1",
        "--out",
        "apply",
    )
    plan = json.loads((tmp_path / "apply" / "plan.json").read_text(encoding="utf-8"))
    call = plan["calls"][-1]
    assert call["tool"] == "launchpad_update_agent" and call["name"] == "Triage"
    assert (tmp_path / call["system_prompt_file"]).read_text(encoding="utf-8").endswith("and nothing else.")
    assert (tmp_path / "target" / "system_prompt.md").read_text(encoding="utf-8") == PROMPT
    refused = run_script(
        "launchpad_agent.py",
        "apply",
        "--target",
        "target",
        "--proposal",
        proposal,
        "--changes",
        "C2",
        "--out",
        "apply2",
        check=False,
    )
    assert refused.returncode != 0 and "C2" in refused.stdout + refused.stderr


def test_collect_records_the_skills_a_replay_loaded(tmp_path, run_script):
    rows = [
        {"sid": "1.1", "type": "run_finished", "response": "Tool call: x", "skills": '["host-lookup"]'},
        {"sid": "1.2", "type": "run_finished", "response": "Tool call: y", "skills": "[]"},
        {"sid": "1.3", "type": "run_finished", "response": '{"schema": "proposal-v3"}', "skills": "[]"},
    ]
    reply = save(tmp_path, "reply.json", {"results": rows})
    run_script(
        "launchpad_agent.py", "collect", "--reply", reply, "--save", "1.1=a.md", "1.2=b.md", "1.3=c.json"
    )
    assert json.loads((tmp_path / "a.md.skills.json").read_text(encoding="utf-8")) == ["host-lookup"]
    assert json.loads((tmp_path / "b.md.skills.json").read_text(encoding="utf-8")) == []
    assert not (tmp_path / "c.json.skills.json").exists()  # only replays need it
