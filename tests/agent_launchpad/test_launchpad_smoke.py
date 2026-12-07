# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for launchpad_agent.py's smoke test: the bundled inputs, and checking a reply."""

from __future__ import annotations

import json

import pytest

ROLES = {
    "episode-observer": ("observations-v3", "episodes"),
    "guideline-synthesizer": ("guidelines-v3", "guidelines"),
    "harness-proposer": ("proposal-v3", "changes"),
    "change-validator": ("judgments-v1", "cases"),
}


@pytest.mark.parametrize("role", ROLES)
def test_smoke_input_is_encoded_for_launchpad(tmp_path, run_script, role):
    run_script("launchpad_agent.py", "smoke-input", "--role", role, "--out", "in.txt")
    text = (tmp_path / "in.txt").read_text(encoding="utf-8")
    assert len(text) > 500 and not any(c in text for c in '"{}\\')


@pytest.mark.parametrize("role", ROLES)
def test_smoke_check_accepts_a_complete_reply_in_a_saved_run_result(tmp_path, run_script, role):
    schema, key = ROLES[role]
    reply = json.dumps({"schema": schema, key: [{"id": "x"}]})
    (tmp_path / "r.json").write_text(
        json.dumps({"results": [{"state": "Completed", "response": reply}]}), encoding="utf-8"
    )
    assert "OK" in run_script("launchpad_agent.py", "smoke-check", "--role", role, "--reply", "r.json").stdout


@pytest.mark.parametrize(
    "reply, problem",
    [
        ('{"schema": "judgments-v1", "cases": [{"case": "C1-1", "why": "cut off he', "cut off"),
        ("LLM Invocation failed: temperature may only be 1", "model call failed"),
        ('{"schema": "judgments-v0", "cases": [{}]}', "older"),
    ],
)
def test_smoke_check_names_the_problem(tmp_path, run_script, reply, problem):
    (tmp_path / "r.txt").write_text(reply, encoding="utf-8")
    result = run_script(
        "launchpad_agent.py", "smoke-check", "--role", "change-validator", "--reply", "r.txt", check=False
    )
    assert result.returncode != 0 and problem in result.stderr
