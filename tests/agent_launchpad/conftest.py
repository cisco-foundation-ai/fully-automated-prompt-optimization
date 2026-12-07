# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for the agent-launchpad skill's script tests."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parents[2] / "agent-launchpad" / "skills" / "optimize-agent"


@pytest.fixture
def run_script(tmp_path):
    """Run one of the skill's scripts from tmp_path, the way the skill runs them."""

    def run(script: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [sys.executable, "-I", str(SKILL_DIR / script), *args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if check and result.returncode != 0:
            raise AssertionError(f"{script} {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
        return result

    return run
