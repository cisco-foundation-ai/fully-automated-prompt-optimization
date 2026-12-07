# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for validate.py: picking cases, blind pairing, and the pass rule."""

from __future__ import annotations

import json

import pytest


def write_run(tmp_path):
    """One change citing one guideline, backed by a failure and a success episode, plus a test case."""

    def w(name, data):
        text = data if isinstance(data, str) else json.dumps(data)
        (tmp_path / name).write_text(text, encoding="utf-8")

    test = {
        "situation": "User: check host h1",
        "expected_behavior": "Look up h1 first.",
        "changes": ["C1"],
        "fires": "yes",
    }
    w(
        "proposal.json",
        {
            "changes": [{"id": "C1", "file": "system_prompt", "guidelines": ["G1"]}],
            "how_to_check": {"test_cases": [test]},
        },
    )
    w("catalog.json", {"guidelines": [{"id": "G1", "evidence": {"lessons": ["e1:L1", "e2:L1"]}}]})
    w(
        "obs.json",
        {
            "episodes": [
                {"episode_id": "e1", "lessons": [{"id": "e1:L1", "type": "failure"}]},
                {"episode_id": "e2", "lessons": [{"id": "e2:L1", "type": "success"}]},
            ]
        },
    )
    (tmp_path / "episodes").mkdir()
    w("episodes/e1.md", "input: alert 1\nagent: closed it\nanalyst: reopened, real incident\n")
    w("episodes/e2.md", "input: alert 2\nagent: escalated\nanalyst: confirmed\n")


def judge(tmp_path, better_changed=("fix", "test"), worse=(), recorded="current"):
    """Write judgments that prefer the changed reply for the kinds listed, using the blind key."""
    key = json.loads((tmp_path / "val" / "key.json").read_text(encoding="utf-8"))
    cases = []
    for case, k in key.items():
        changed = "A" if k["A"] == "changed" else "B"
        current = "B" if changed == "A" else "A"
        better = changed if k["kind"] in better_changed else current if k["kind"] in worse else "same"
        cases.append(
            {
                "case": case,
                "change": k["change"],
                "better": better,
                "matches_recorded": current if recorded == "current" else "neither",
            }
        )
    (tmp_path / "val" / "judgments-01.json").write_text(
        json.dumps({"cases": cases, "changes": []}), encoding="utf-8"
    )


@pytest.fixture
def paired(tmp_path, run_script):
    write_run(tmp_path)
    run_script(
        "validate.py",
        "pick",
        "--proposal",
        "proposal.json",
        "--catalog",
        "catalog.json",
        "--observations",
        "obs.json",
        "--episodes",
        "episodes",
        "--out",
        "val",
    )
    cases = json.loads((tmp_path / "val" / "cases.json").read_text(encoding="utf-8"))["cases"]
    (tmp_path / "val" / "replays").mkdir()
    for c in cases:
        for side in ("current", "changed"):
            (tmp_path / "val" / "replays" / f"{c['case']}.{side}.md").write_text(
                f"{side} reply", encoding="utf-8"
            )
    run_script("validate.py", "pair", "--dir", "val", "--seed", "3")
    return cases


def test_pick_takes_fix_and_keep_episodes_and_the_test_case(paired):
    assert [(c["case"], c["kind"]) for c in paired] == [("C1-1", "fix"), ("C1-2", "keep"), ("C1-3", "test")]
    assert paired[0]["episode"].endswith("e1.md") and paired[2]["fires"] == "yes"


def test_pair_hides_the_labels_from_the_judge_input(tmp_path, run_script, paired):
    run_script("validate.py", "judge-input", "--dir", "val", "--batch", "1")
    text = (tmp_path / "val" / "judge-input-01.txt").read_text(encoding="utf-8")
    assert "<changes>" in text and "real incident" in text and "<situation>" in text
    assert "current reply" in text and "changed reply" in text  # both replies, but only as A and B
    assert '"current"' not in text and "key.json" not in text
    assert '"' not in (tmp_path / "val" / "judge-input-01.fw.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "judged, verdict",
    [
        (dict(), "pass"),  # fix and test improved, keep the same
        (dict(worse=("keep",)), "fail"),  # any worse case fails the change
        (dict(better_changed=()), "fail"),  # nothing improved
        (dict(better_changed=("test",), recorded="neither"), "inconclusive"),  # real cases didn't reproduce
    ],
)
def test_verdict_applies_the_pass_rule(tmp_path, run_script, paired, judged, verdict):
    judge(tmp_path, **judged)
    run_script("validate.py", "verdict", "--dir", "val")
    result = json.loads((tmp_path / "val" / "verdicts.json").read_text(encoding="utf-8"))
    assert result["changes"][0]["verdict"] == verdict
    assert f"**{verdict}**" in (tmp_path / "val" / "verdicts.md").read_text(encoding="utf-8")
