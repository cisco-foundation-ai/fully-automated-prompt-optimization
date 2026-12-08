# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for validate.py: picking cases, blind pairing, repeats, and the pass rule."""

from __future__ import annotations

import json

import pytest

TESTS = [
    ("User: check host h1", "Look up h1 first.", "yes"),
    ("User: check host h2", "Look up h2 first.", "yes"),
    ("User: say hello", "Greet; no lookup.", "no"),
]


def write_run(tmp_path, file="system_prompt"):
    """One change citing one guideline: a failure episode, a success episode, and three test cases."""

    def w(name, data):
        text = data if isinstance(data, str) else json.dumps(data)
        (tmp_path / name).write_text(text, encoding="utf-8")

    tests = [{"situation": s, "expected_behavior": e, "changes": ["C1"], "fires": f} for s, e, f in TESTS]
    w(
        "proposal.json",
        {
            "changes": [{"id": "C1", "file": file, "guidelines": ["G1"]}],
            "how_to_check": {"test_cases": tests},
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


def pick_and_replay(tmp_path, run_script, repeats=None, file="system_prompt"):
    write_run(tmp_path, file)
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
        for n in [None] if repeats is None else range(1, repeats + 1):
            for side in ("current", "changed"):
                name = f"{c['case']}.{side}.md" if n is None else f"{c['case']}.{side}.{n}.md"
                (tmp_path / "val" / "replays" / name).write_text(f"{side} reply {n}", encoding="utf-8")
    return cases


def judge(tmp_path, outcomes, recorded="current"):
    """Write judgments: outcomes maps a pair ID to improved, worse, same or cannot_tell (default same)."""
    key = json.loads((tmp_path / "val" / "key.json").read_text(encoding="utf-8"))
    cases = []
    for pid, k in key.items():
        changed = "A" if k["A"] == "changed" else "B"
        current = "B" if changed == "A" else "A"
        better = {"improved": changed, "worse": current, "same": "same", "cannot_tell": "cannot_tell"}[
            outcomes.get(pid, "same")
        ]
        cases.append(
            {
                "case": pid,
                "change": k["change"],
                "better": better,
                "matches_recorded": current if recorded == "current" else "neither",
            }
        )
    (tmp_path / "val" / "judgments-01.json").write_text(
        json.dumps({"cases": cases, "changes": []}), encoding="utf-8"
    )


def verdict(tmp_path, run_script):
    run_script("validate.py", "verdict", "--dir", "val")
    return json.loads((tmp_path / "val" / "verdicts.json").read_text(encoding="utf-8"))["changes"][0]


def test_pick_takes_fix_and_keep_episodes_and_the_test_cases(tmp_path, run_script):
    cases = pick_and_replay(tmp_path, run_script)
    assert [(c["case"], c["kind"], c.get("fires")) for c in cases] == [
        ("C1-1", "fix", None),
        ("C1-2", "keep", None),
        ("C1-3", "test", "yes"),
        ("C1-4", "test", "yes"),
        ("C1-5", "test", "no"),
    ]


def test_pair_hides_the_labels_from_the_judge_input(tmp_path, run_script):
    pick_and_replay(tmp_path, run_script)
    run_script("validate.py", "pair", "--dir", "val", "--seed", "3")
    run_script("validate.py", "judge-input", "--dir", "val", "--batch", "1")
    text = (tmp_path / "val" / "judge-input-01.txt").read_text(encoding="utf-8")
    assert "<changes>" in text and "real incident" in text and "<situation>" in text
    assert "current reply" in text and "changed reply" in text  # both replies, but only as A and B
    assert '"current"' not in text and "key.json" not in text
    assert '"' not in (tmp_path / "val" / "judge-input-01.fw.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "outcomes, recorded, expected",
    [
        ({"C1-1": "improved", "C1-3": "improved", "C1-4": "improved"}, "current", "pass"),
        ({"C1-1": "improved", "C1-3": "improved", "C1-4": "worse"}, "current", "review"),
        ({"C1-1": "improved", "C1-3": "worse", "C1-4": "worse"}, "current", "fail"),  # two worse
        ({"C1-1": "improved", "C1-3": "worse"}, "current", "fail"),  # as many worse as improved
        ({"C1-1": "improved", "C1-3": "improved", "C1-4": "improved", "C1-2": "worse"}, "current", "fail"),
        ({"C1-1": "improved", "C1-3": "improved", "C1-4": "improved", "C1-5": "worse"}, "current", "fail"),
        ({"C1-1": "improved"}, "current", "fail"),  # 1 of 3 improved
        ({"C1-3": "improved", "C1-4": "cannot_tell"}, "neither", "inconclusive"),  # 1 testable acting case
    ],
)
def test_verdict_applies_the_pass_rule(tmp_path, run_script, outcomes, recorded, expected):
    pick_and_replay(tmp_path, run_script)
    run_script("validate.py", "pair", "--dir", "val", "--seed", "3")
    judge(tmp_path, outcomes, recorded)
    result = verdict(tmp_path, run_script)
    assert result["verdict"] == expected, result["reason"]
    assert f"**{expected}**" in (tmp_path / "val" / "verdicts.md").read_text(encoding="utf-8")


def test_repeats_are_paired_by_number_and_decided_by_majority(tmp_path, run_script):
    pick_and_replay(tmp_path, run_script, repeats=3)
    run_script("validate.py", "pair", "--dir", "val", "--seed", "3")
    key = json.loads((tmp_path / "val" / "key.json").read_text(encoding="utf-8"))
    assert len(key) == 15 and key["C1-1#2"]["case"] == "C1-1"
    judge(
        tmp_path,
        {
            "C1-1#1": "improved",
            "C1-1#2": "improved",
            "C1-1#3": "worse",  # improved, 2 of 3
            "C1-3#1": "improved",
            "C1-3#2": "worse",
            "C1-3#3": "cannot_tell",  # a tie: same
            "C1-4#1": "improved",
            "C1-4#2": "improved",
            "C1-4#3": "improved",
        },
    )
    cases = {c["case"]: c for c in verdict(tmp_path, run_script)["cases"]}
    assert cases["C1-1"]["result"] == "improved" and cases["C1-1"]["note"] == "2 of 3 pairs"
    assert cases["C1-3"]["result"] == "same" and cases["C1-4"]["result"] == "improved"


def test_a_changed_replay_without_its_skill_is_not_judged_and_counts_as_same(tmp_path, run_script):
    pick_and_replay(tmp_path, run_script, file="skill:host-lookup")
    replays = tmp_path / "val" / "replays"
    for case, loaded in (("C1-1", ["host-lookup"]), ("C1-3", []), ("C1-4", ["other-skill"])):
        (replays / f"{case}.changed.md.skills.json").write_text(json.dumps(loaded), encoding="utf-8")
    result = run_script("validate.py", "pair", "--dir", "val", "--seed", "3")
    assert "2 pairs not judged" in result.stdout and "C1-3" in result.stdout
    batch = json.loads((tmp_path / "val" / "batch-01.json").read_text(encoding="utf-8"))
    assert {c["case"] for c in batch["cases"]} == {"C1-1", "C1-2", "C1-5"}
    judge(tmp_path, {"C1-1": "improved", "C1-3": "worse"})  # C1-3 isn't in the judge's batch
    cases = {c["case"]: c for c in verdict(tmp_path, run_script)["cases"]}
    assert cases["C1-3"]["result"] == "same" and "didn't load the skill" in cases["C1-3"]["note"]


def test_pair_splits_a_large_change_across_batches(tmp_path, run_script):
    pick_and_replay(tmp_path, run_script, repeats=2)
    result = run_script("validate.py", "pair", "--dir", "val", "--seed", "3", "--max-chars", "1200")
    batches = sorted((tmp_path / "val").glob("batch-*.json"))
    assert len(batches) > 1 and f"in {len(batches)} batches" in result.stdout
    judged = [c["case"] for b in batches for c in json.loads(b.read_text(encoding="utf-8"))["cases"]]
    assert sorted(judged) == sorted(json.loads((tmp_path / "val" / "key.json").read_text(encoding="utf-8")))
    assert all((tmp_path / "val" / b.name.replace("batch", "changes")).is_file() for b in batches)
