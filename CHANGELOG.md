<!--
Copyright 2026 Cisco Systems, Inc. and its affiliates

SPDX-License-Identifier: Apache-2.0
-->

# Changelog

## Unreleased

- `optimize-agent`: setup recommends an LLM connection for each of the four agents: two connections to
  gpt-6.1-sol, at Medium reasoning for the Episode Observer and Guideline Synthesizer and High for the
  Harness Proposer and Change Validator. The new `launchpad_agent.py connections` command checks a stack's
  connections against these settings, and `check --connections` reads the settings an agent takes from its
  connection.
- `optimize-agent`: outcomes recorded outside the audit log are optional for a chat agent, and Claude
  shows each Episode Observer output's summary.
- `optimize-agent`: `validate.py pick` writes each case's replay input, cutting a real case at the turn its
  lessons judge, with the earlier conversation before it. A real case whose changed replay didn't load its
  skill is not testable, a case with repeats needs at least 2 testable pairs, and `judge-input` replaces a
  change's skill name in the replies so the judge stays blind.
- `optimize-agent`: validation replays each case three times and decides by majority, counts a changed
  replay that didn't load its skill as unchanged, and uses a less brittle pass rule with a `review` verdict
  for a change with one worse case.
- Add the `optimize-agent` Claude Code plugin (`agent-launchpad/`), which improves a Splunk Agent Launchpad
  agent from its own history, and a `cisco-foundation-ai` plugin marketplace at the repository root.

## 0.1.0 — 2026-04-20

Initial open-source release.
