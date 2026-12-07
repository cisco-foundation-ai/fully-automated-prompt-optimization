# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for launchpad_text.py: getting text through Launchpad's invoke_agent unchanged."""

from __future__ import annotations

import json

TRICKY = 'Search {"q": "index=main | rex \\"(?<ip>\\\\d+)\\""} and a C:\\temp path\n'


def test_encode_then_decode_text_restores_the_original(tmp_path, run_script):
    (tmp_path / "in.txt").write_text(TRICKY, encoding="utf-8")
    run_script("launchpad_text.py", "encode", "in.txt", "enc.txt")
    encoded = (tmp_path / "enc.txt").read_text(encoding="utf-8")
    assert not any(c in encoded for c in '"{}\\')
    run_script("launchpad_text.py", "decode-text", "enc.txt", "out.txt")
    assert (tmp_path / "out.txt").read_text(encoding="utf-8") == TRICKY


def test_encode_refuses_text_that_already_has_look_alikes(tmp_path, run_script):
    (tmp_path / "in.txt").write_text("already ＂swapped＂", encoding="utf-8")
    result = run_script("launchpad_text.py", "encode", "in.txt", "enc.txt", check=False)
    assert result.returncode != 0
    assert "not be reversible" in result.stderr
    assert not (tmp_path / "enc.txt").exists()


def test_decode_json_maps_look_alikes_back_inside_strings_and_strips_a_fence(tmp_path, run_script):
    reply = '```json\n{"schema": "x", "quote": "said ＂stop＂ at ｛a｝ with ＼n", "n": 3}\n```'
    (tmp_path / "reply.txt").write_text(reply, encoding="utf-8")
    run_script("launchpad_text.py", "decode-json", "reply.txt", "out.json")
    data = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert data == {"schema": "x", "quote": 'said "stop" at {a} with \\n', "n": 3}


def test_compose_tags_parts_compacts_json_and_writes_the_encoded_copy(tmp_path, run_script):
    (tmp_path / "profile.txt").write_text("An agent.\n", encoding="utf-8")
    (tmp_path / "obs.json").write_text(json.dumps({"a": [1, 2]}, indent=4), encoding="utf-8")
    (tmp_path / "surfaces.md").write_text("<system_prompt>\nBe brief.\n</system_prompt>\n", encoding="utf-8")
    run_script(
        "launchpad_text.py",
        "compose",
        "in.txt",
        "agent_profile=profile.txt",
        "observations=obs.json",
        "surfaces.md",
    )
    plain = (tmp_path / "in.txt").read_text(encoding="utf-8")
    assert plain.index("<agent_profile>") < plain.index("<observations>") < plain.index("<system_prompt>")
    assert '{"a":[1,2]}' in plain
    encoded = (tmp_path / "in.fw.txt").read_text(encoding="utf-8")
    assert "｛＂a＂:[1,2]｝" in encoded and '"' not in encoded


def test_compose_refuses_an_input_over_max_chars(tmp_path, run_script):
    (tmp_path / "big.txt").write_text("x" * 500, encoding="utf-8")
    result = run_script(
        "launchpad_text.py", "compose", "in.txt", "part=big.txt", "--max-chars", "100", check=False
    )
    assert result.returncode != 0
    assert "over --max-chars" in result.stderr
