<!--
Copyright 2026 Cisco Systems, Inc. and its affiliates

SPDX-License-Identifier: Apache-2.0
-->

# Changelog

## Unreleased

- `optimize-agent`: outcomes recorded outside the audit log are optional for a chat agent, and Claude
  shows each Episode Observer output's summary.
- `optimize-agent`: validation replays each case three times and decides by majority, counts a changed
  replay that didn't load its skill as unchanged, and uses a less brittle pass rule with a `review` verdict
  for a change with one worse case.
- Add the `optimize-agent` Claude Code plugin (`agent-launchpad/`), which improves a Splunk Agent Launchpad
  agent from its own history, and a `cisco-foundation-ai` plugin marketplace at the repository root.

## 0.1.0 — 2026-04-20

Initial open-source release.
