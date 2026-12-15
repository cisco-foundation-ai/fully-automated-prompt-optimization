<!--
Copyright 2026 Cisco Systems, Inc. and its affiliates

SPDX-License-Identifier: Apache-2.0
-->

# Agent optimization for Splunk Agent Launchpad

A Claude Code plugin that improves a Splunk Agent Launchpad agent from its own history. It adapts Cisco
Foundation AI's Fully automated flow optimization to Launchpad: four Launchpad agents read what happened after
your agent acted, turn the consequences into evidence-backed rules, propose exact edits to its system prompt
and skills, and test each edit on past cases. Nothing changes until you approve.

An agent's work doesn't come with ratings, so the feedback comes from what happened afterward. For example:

- a ticket the agent opened is closed as a false positive;
- an alert it closed is reopened as a real incident;
- a user replies "wrong, it's X", or asks the same question again;
- a reply reports results from a search that failed or never ran;
- someone approves or denies a tool call it asked to make.

```
episodes ──▶ Episode Observer ──▶ Guideline Synthesizer ──▶ Harness Proposer ──▶ replay ──▶ Change Validator ──▶ you approve
             lessons, with        rules, with evidence      exact edits         each edit's  judges each pair
             evidence quotes      and limits                and a review        cases, with  blind; a script
                                                                                and without  gives the verdict
```

## What you need

- **Claude Code**, with Python 3.8 or later on the same machine. The skill's scripts use the standard library
  only.
- **The Splunk MCP server** connected to Claude Code, with the Agent Launchpad tools.
- **The four agent templates published on your Launchpad stack:** `RSI Subagent Episode Observer`,
  `RSI Subagent Guideline Synthesizer`, `RSI Subagent Harness Proposer`, and `RSI Subagent Change Validator`.
- **A Splunk role** that can search the `_audit` index, and edit rights on the agents you want to improve.
- **Two dedicated LLM connections** in Launchpad for the four agents, which take their LLM settings from
  their connection. The MCP tools can't set them per agent. Both connections use OpenAI gpt-6.1-sol, max
  tokens 64000, response variability 1, and a request timeout of 600 s. They differ only in reasoning effort:

  | Connection | Reasoning effort | Agents |
  |---|---|---|
  | Medium | Medium | EpisodeObserver, GuidelineSynthesizer |
  | High | High | HarnessProposer, ChangeValidator |

  This is the tested setup; Claude checks your connections against it during setup. Variability 0 fails with
  reasoning on, even though the run reports Completed. The tests behind these settings are in
  [`INPUTS.md`](skills/optimize-agent/INPUTS.md#llm-connections).

## Install

In Claude Code:

```
/plugin install optimize-agent --marketplace cisco-foundation-ai/fully-automated-prompt-optimization
```

Before Claude Code 2.1.275, add the marketplace first:

```
/plugin marketplace add cisco-foundation-ai/fully-automated-prompt-optimization
/plugin install optimize-agent@cisco-foundation-ai
```

Then raise Claude Code's MCP limits in `.claude/settings.json`, because agent calls can take minutes and
return large JSON:

```json
{
  "env": {
    "MAX_MCP_OUTPUT_TOKENS": "100000",
    "MCP_TOOL_TIMEOUT": "900000",
    "CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT": "900000"
  }
}
```

## Set up the four agents

Ask Claude: "Set up the agent optimization agents." Once per stack, it:

1. checks your LLM connections against the tested settings, recommends one for each agent, and gives you the
   exact settings for any connection you still need to create in the UI;
2. looks up the four templates by name;
3. creates EpisodeObserver, GuidelineSynthesizer, HarnessProposer and ChangeValidator from them, asking first;
4. checks each agent's prompt and settings, and runs a small test on each.

If the agents already exist, it checks them instead.

## Improve an agent

Ask Claude, for example: "Improve our Launchpad agent `AlertTriage` from its history." It pulls the agent's
sessions since its last change from `_audit`, runs the four agents, and replays each proposed edit with and
without it. It stops for you twice:

- **Where are outcomes recorded?** The audit log holds the agent's runs, follow-up turns, and approval
  decisions. It doesn't hold outcomes recorded elsewhere, such as ticket status, a notable's disposition, or
  an analyst's note. Point Claude to them if there are any: for an agent triggered by alerts or
  schedules, they are most of what the agents learn from. For a chat agent, the conversation and its tool
  calls are often enough.
- **Which edits to apply?** Claude shows you the proposal's review and each edit's validation verdict, and
  applies only what you approve. It backs up the agent first, checks that the change landed exactly, and can
  roll it back.

To limit what changes, say so: "only improve the prompt", or "add new skills, but don't touch the prompt".
For an agent that isn't on Launchpad, point Claude at its episodes and give it the agent's instructions: it
hands you the edited files instead of applying them.

Everything a run reads and writes stays in a run folder, `runs/<run-name>/`, in your working directory.

## What makes it work

- **Evidence, not opinion.** Every lesson needs a consequence in the record, with verbatim quotes. Silence
  doesn't count as success, and decisions are judged by what the agent could know at the time.
- **Rules that generalize.** Lessons are grouped by cause, and each rule is only as broad as its evidence.
  Each rule is checked against the agent's successes, so it doesn't break what already works.
- **Evidence-gated changes.** Rules from 3 or more episodes become standard changes; rules with less evidence
  become trial changes to roll out separately, or are listed as needing more evidence.
- **Minimal, exact edits.** Edits are find-and-replace operations, so what you approve is what gets applied.
- **Tested before you approve.** Each edit is replayed on cases with and without it, three times each, on
  tool-less copies of the agent that touch nothing live. The judge doesn't know which reply has the edit,
  and the pass rule is code: an edit fails if a case it must not change gets worse, and passes only if it
  improves at least half the cases where it should act. If one of those gets worse, it's marked for your
  review instead.

## Limits

- **One reply per case is replayed,** at the turn its lessons judge, and Launchpad's records keep no tool
  results. When that reply starts with a discovery search, the replay can stop before the step an edit
  changes. Proposer test cases that supply tool results cover that gap.
- **Replays are noisy.** Two replies from the same setup can still be judged different. Three replays per case
  and a majority vote reduce that, but read the verdicts alongside the evidence, and roll out `trial` changes
  separately.
- **Validation tests the episodes the edits came from.** For a new skill, also compare the changed agent on
  inputs it wasn't built from: an attached skill can shift answers well outside its purpose.
- **Episodes don't say which instructions they ran on.** Launchpad keeps no version history, so Claude pulls
  only episodes since the agent's last change, and records each change it applies.
- **Every input is typed into a tool call.** One call carries about 90,000 characters, so a long history is
  sampled: about 100 sessions by default.
- **Launchpad workarounds, for now:** prompts go through with quotes, braces and backslashes swapped for
  look-alikes, and agents and skills can only be deleted in the Launchpad UI.

## What's in the plugin

| File | What it is |
|---|---|
| `skills/optimize-agent/SKILL.md` | The steps Claude follows |
| `skills/optimize-agent/INPUTS.md` | What to send each agent, the audit log's records, and the validation templates |
| `skills/optimize-agent/SCRIPTS.md` | The scripts, the files they read and write, and the settings you can change |
| `skills/optimize-agent/*.py` | The scripts that do the exact, mechanical work |
| `skills/optimize-agent/smoke/` | A tiny real input for each of the four agents, for the setup test |

The four agents' prompts are not in the plugin: they come from the Launchpad templates.
