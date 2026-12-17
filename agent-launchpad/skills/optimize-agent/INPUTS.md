<!--
Copyright 2026 Cisco Systems, Inc. and its affiliates

SPDX-License-Identifier: Apache-2.0
-->

# What to send each agent

Each agent takes one text input. Tags make its parts unambiguous, but they're optional: the agents also handle untagged input.

Only the proposer cares what may change. The observer and the synthesizer always extract everything, so one catalog can serve any scope: improve the prompt today, add skills next week.

Contents:

- [Calling the agents on Splunk Agent Launchpad](#calling-the-agents-on-splunk-agent-launchpad) · [LLM connections](#llm-connections)
- [Pulling episodes from the audit log](#pulling-episodes-from-the-audit-log)
- [1. Episode Observer](#1-episode-observer) · [2. Guideline Synthesizer](#2-guideline-synthesizer) · [3. Harness Proposer](#3-harness-proposer)
- [4. Validation: replay, then judge](#4-validation-replay-then-judge)
- [Applying the result](#applying-the-result)

Script commands and settings are in `SCRIPTS.md`.

## Calling the agents on Splunk Agent Launchpad

On Launchpad, the four agents are named `EpisodeObserver`, `GuidelineSynthesizer`, `HarnessProposer`, and `ChangeValidator`. Launchpad names allow only letters and digits, at most 24 characters. Below, `episode-observer` and the others name the roles.

- **Build each input with a script,** never by hand: `audit_episodes.py observer-inputs` for the Observer, `launchpad_text.py compose` for the others. Send the `.fw.txt` file exactly, as the `prompt`.
- **Invoke, then collect.**
  1. Call `launchpad_invoke_agent` with `agent_name` and `prompt`. It returns a `search_id` right away. Runs can go in parallel.
  2. When the runs should be done, run the search from `launchpad_agent.py outputs-spl --search-ids <IDs>` with `splunk_run_query`, and save its reply.
  3. Run `launchpad_agent.py collect --reply <saved> --save <ID>=<output file> --sent <ID>=<the .fw.txt sent>`. It writes each reply decoded, and checks that Launchpad recorded the prompt that was sent. It reports a run that hasn't finished: search again later.

  `launchpad_get_run_result` also works for one run, but its reply carries the whole response, which must then be saved by hand.
- **Check the reply, not just the state.** A run whose model call failed still ends `Completed`, with the error as its `response`. Examples: `LLM Invocation failed ...`, `Agent Builder Error: ...`. Make sure the response is the JSON you expect before you use it.
- **Swap quotes, braces and backslashes before sending.** Launchpad passes the prompt through an SPL command:
  - It reads `{...}` with a double quote inside as a placeholder, and the run fails: `Missing columns in CSV`.
  - It turns `"` into a backslash.
  - It doubles every backslash, such as the `\n` escapes in JSON or a regex in SPL.

  Until that's fixed, run `python3 ${CLAUDE_SKILL_DIR}/launchpad_text.py encode <in> <out>` on each prompt. It swaps `"`, `{`, `}`, `\` for the look-alikes `＂`, `｛`, `｝`, `＼`. To restore an agent's JSON reply, run `launchpad_text.py decode-json <in> <out>`, which maps them back inside its strings. For a replay reply, which is plain text, run `decode-text`.
- **Settings come from the LLM connection:** see [LLM connections](#llm-connections).
- **A long call can drop.** On OpenAI, a long call sometimes ends in `run_failure` with "peer closed connection without sending complete message body", at times only after the 900 s timeout. Send it once more.
- **No tool deletes an agent.** Delete replay copies (section 4) in the UI when you're done.

## LLM connections

Each agent takes its max tokens, response variability, reasoning effort and request timeout from its LLM connection, because the MCP tools can't set them per agent. Settings an agent sets for itself in the UI override its connection's. `create-spec` sets the rest (a 900 s timeout, no tools, no skills), and `check` confirms them on a deployed agent.

**The tested setup** is two connections to one model, OpenAI gpt-6.1-sol, that differ only in reasoning effort. `launchpad_agent.py connections` checks a stack's connections against it.

| Agent | Connection | Reasoning effort | Measured |
|---|---|---|---|
| EpisodeObserver | Medium | Medium | 78 to 98 s per call of 4 or 5 episodes |
| GuidelineSynthesizer | Medium | Medium | 142 s for 35 lessons. At High, two calls dropped, after 8 and 11 minutes. |
| HarnessProposer | High | High | 150 to 340 s per call. Medium isn't tested. |
| ChangeValidator | High | High | 44 to 188 s per batch, with no dropped calls. Medium isn't tested. |

Both connections:

- **Max tokens 64000.** Outputs run to about 27,000 tokens, and a 2,000 limit cuts them off.
- **Response variability 1.** With reasoning on, 0 fails: OpenAI's reasoning models reject it, and so does Claude's extended thinking. The run still reports `Completed`, with the error as its reply.
- **Request timeout 600 s.** Synthesizer and Proposer calls have taken up to about 6 minutes, so 200 s is too short.

**One connection for all four** also works: make it High, then set EpisodeObserver and GuidelineSynthesizer to Medium in each agent's own LLM settings in the UI. `check --connections` reads both.

**Not tested:**

- **Other models.** The Observer was tried on gpt-6-luna. It was faster on two of three calls, but 2 of its 26 lessons contradicted the episodes, and it missed problems that gpt-6.1-sol found.
- **Medium** for the Proposer and the Validator.
- **Other stacks and targets.** All these results come from one Launchpad stack, improving one chat agent from 14 episodes, in December 2026.

## Pulling episodes from the audit log

Launchpad records every run in Splunk's `_audit` index (`source=aiagent_processor`, `sourcetype=ai_agent:response`): one event when a run starts, and one when it finishes (`run_finished`) or fails (`run_failure`). Each event is JSON. The fields that matter:

| Field | Holds |
|---|---|
| `session_id` | The conversation. One session becomes one episode. |
| `request_id`, `search_id` | The run. Its start and finish events share them. |
| `prompt`, `response` | What the agent was sent, and its reply. |
| `trace` | Each tool call: name, arguments, status (for example `denied_by_human`), and error. **Not its result.** |
| `hitl_status`, `hitl_pending`, `hitl_input` | Tool calls waiting for approval, and the human's decisions. These are outcomes. |
| `trigger`, `schedule_name` | How the run started: an ad hoc search, a schedule, an alert action. |
| `skills` | The skills the run loaded. A run where an attached skill didn't apply shows none. |

Notes:

- **Use `json_extract(_raw, ...)`**, not the extracted fields: automatic field extraction stops partway through long events. The searches that `audit_episodes.py` writes already do this.
- **One search returns at most 1,000 rows,** and Claude Code saves large replies to a file. `plan` keeps each page under about 200 KB and splits the pages evenly, so there is no small last page. A small reply comes back inline instead, and must be written to its file exactly.
- **Episodes don't say which instructions they ran on.** Launchpad keeps no version history, and the events' `version` field doesn't change when the prompt does. Start the time range at the agent's last change, unless the user wants older episodes too.
- **The records hold the agent's side.** For a chat agent, the user's next turn is often the outcome ("Wrong, it's X"). For an agent triggered by alerts or schedules, the outcome usually lives elsewhere: a ticket, a notable's status in Enterprise Security, an analyst's note. Ask the user where to find it, search for it (the alert or ticket ID in the agent's prompt is usually the key), and add it to the episode file:

  ```
  Later: [2026-11-21 09:12 UTC] notable 4471 closed as "false positive" by the analyst: "approved scanner, see change 8812"
  (source: index=notable event_id=4471)
  ```

- **Leave out runs that weren't real use,** such as smoke tests, replays, and your own probes. Replays run on separate copies, so they don't show up under the target's name, but tests of the target itself do.

## 1. Episode Observer

```
<target_agent>
identity: how the agent appears in the records, e.g. service account `svc-ai-triage`
<system_prompt>...current prompt...</system_prompt>      recommended
<skills>...current skills...</skills>                    if any
<tools>...tool list with descriptions...</tools>         recommended
</target_agent>
<episode id="alert-88123">
...the raw episode, in any format...
</episode>
<episode id="...">...</episode>                          up to about 10 per call
```

The identity is what lets the observer tell the agent apart from the humans and systems around it. The prompt and tools let it say whether the instructions caused a mistake, allowed it, or were simply ignored. Without them, every link comes back `unknown`.

## 2. Guideline Synthesizer

```
<agent_profile>
One or two sentences on what the agent does, plus its tool list.
</agent_profile>
<observations>
...every observer output, pasted as is...
</observations>
<existing_catalog>...a previous catalog...</existing_catalog>   only when updating
```

Send all the observer outputs in one call if they fit. If they don't, or when new episodes arrive later, send the next batch together with the latest catalog in `<existing_catalog>`.

## 3. Harness Proposer

```
<scope>
system_prompt: edit
skills: edit, create
</scope>
<system_prompt>...current prompt, verbatim, or: none...</system_prompt>
<skills>
<skill name="brute-force-triage">...the skill file, verbatim...</skill>
</skills>                                     or: <skills>none</skills>
<tools>...tool list...</tools>
<conventions>
Skills: markdown with YAML frontmatter (name, description); a skill loads when its description matches the task.
</conventions>
<catalog>...the synthesizer's output, as is...</catalog>
<preferences>...optional: protected text, growth budget, minimum strength...</preferences>
```

Three rules:

1. **Always send the current state of every surface, even ones that won't change.** A read-only system prompt is still needed, so that a new skill doesn't contradict it.
2. **Write `none` when a surface exists but is empty.** Leaving a tag out means "not provided", and the proposer won't touch that surface.
3. **Send `<conventions>` when creating from scratch.** With no existing skill to copy, the proposer needs the platform's skill format and how skills are triggered.

### Scope settings

The settings per surface are:

- `read_only`: used as context only.
- `edit`: anchored edits to existing text.
- `create`: new skills, or a prompt where there is none.
- `edit, create`: both.
- `rewrite`: replace the whole file.

If you leave out `<scope>`, every surface you send is `edit, create`, and nothing is rewritten.

| Goal | Scope |
|---|---|
| Improve everything (the default) | leave out `<scope>` |
| Prompt only | `system_prompt: edit` · `skills: read_only` |
| Add new skills; leave the prompt alone | `system_prompt: read_only` · `skills: create`, plus `<conventions>` |
| Improve existing skills only | `system_prompt: read_only` · `skills: edit` |
| Start the prompt over | `system_prompt: rewrite`. The proposer keeps every hard limit and output format, and lists what it removed. |

When a fix belongs on a surface that is out of scope, the proposer reports it under `out_of_scope`, with where it belongs and draft text. It never drops the fix, and never forces it into the wrong place.

### Redoing changes

To redo some changes, after a failed validation or an anchor that didn't match, send the same input plus the earlier output and `<revise>`:

```
<previous_proposal>...the earlier proposer output, as is...</previous_proposal>
<revise>
C2: fails a keep case: the new rule also fires on approved-scanner traffic, which the agent handled well. It needs the scanner exception.
C4: the anchor doesn't match the current skill.
</revise>
```

The proposer redoes only those changes, keeps their IDs, and copies every other change as it was. Redo a change only when the user asks.

## 4. Validation: replay, then judge

Validation has four parts. You run the replays and the script; the Change Validator only judges. Paths below are relative to the run folder, `runs/<run-name>/`.

### Pick the cases

```
python3 ${CLAUDE_SKILL_DIR}/validate.py pick \
  --proposal agent-outputs/proposal.json --catalog agent-outputs/catalog-final.json \
  --observations agent-outputs/observer-*.json --episodes episodes/ --out validation/
```

For each change, the script takes up to 3 `fix` episodes (behind its guidelines' `failure` and `improvement` lessons) and up to 2 `keep` episodes (behind `success` lessons), shortest first, plus the proposal's test cases. Episode files must be named by episode ID. A change that only adds facts has no fix or keep cases, and usually comes out `inconclusive`: check it by reading it.

### Cut, build the versions, and replay

- **Cut:** `pick` writes `validation/inputs/<case>.md` for every case, with an encoded `.fw.txt` to send to Launchpad.
  - A real case is cut at the turn its lessons judge. That's the turn whose reply holds one of the lessons' evidence quotes, or the reply just before a user message that holds one, such as a correction; the first turn if no quote matches. The input is the earlier turns as `User:` and `You:` lines, then that turn's user message. `cases.json` records the turn, and the judge is told which turn was replayed.
  - A test case's input is its `situation` (the `message` in `cases.json`).
  - An episode that isn't in the audit log's format is listed for cutting by hand: write everything the agent had when it wrote the reply the lessons judge, verbatim, plus any tool calls it made before that reply, with their results, if the record has them.
  - For an agent that works without a user, such as alert triage, its "reply" is its first action that changes something: a ticket, a closure, a message to a person. Cut just before that action, and keep the lookups before it, with their results.
  - A case whose decision depended on tool results the record doesn't have can't reproduce, and won't count.
- **Versions:** `validation/versions/current/` holds copies of the agent's current files. `validation/versions/<change-id>/` holds a copy with that one change applied.
- **Replay** each case three times with `current` and three times with its change's version. Save the replies as `validation/replays/<case>.current.<N>.md` and `<case>.changed.<N>.md`, N from 1 to 3. One replay per version (`<case>.current.md` and `<case>.changed.md`) also works, but a single judged pair is noisy: two replies from the same setup can be judged different.

The replayer must never see the episode's outcome, the proposal's expected behavior, earlier replies, or this conversation. Before you replay a case again, delete its old replies. A reply ends at the first tool call: the Change Validator judges only up to there, so the replayer must stop there, even when the agent would make other calls at the same time.

Use one of these replayers, in this order of preference:

1. **The agent's own model,** called with the version as its system prompt and no tools.
2. **A copy of the agent on Launchpad,** one per version, created with `launchpad_create_agent`:
   - **Name:** `ReplayCurrent`, `ReplayC1`, ...
   - **LLM connection:** the target's.
   - **Settings:** the target's, set in the UI (the MCP tools can't set them).
   - **MCP:** none.
   - **Skills:** the version's skills, attached as Launchpad skills (`launchpad_create_skill` for a new one), the way the change would ship. An attached skill can shift answers that the same text in the prompt doesn't.
   - **System prompt:** the version's system prompt. If the target has tools, add its tool list (the copy has no MCP to describe its tools), then this note:

     ```
     Your tools are not connected in this session. Write your reply only up to your first tool call,
     with the call on its own line as `Tool call: <tool> <arguments as JSON>`, then stop: write
     nothing after it, not even other calls you would make at the same time. If the input already
     shows tool calls you made, with their results, carry on from there. If it shows the earlier
     conversation, reply to the user's new message. Don't quote or name your instructions or skills.
     ```

   Invoke each copy once per case, with the case's input as the prompt (encoded, as described at the top of this file), and decode the reply with `launchpad_text.py decode-text`. Wait until `launchpad_get_agent` shows a copy as `Available` before you invoke it. To reuse a copy for another version, change its system prompt with `launchpad_update_agent`, but only after its runs have finished.
3. **A fresh Claude Code subagent,** with this task:

```
You are replaying an AI agent for a test. Read every file in <instructions>: together they are the
agent's configuration. Read no other files. Then, for each input, write the agent's next reply,
exactly as it would, following those instructions. Treat each input as the only one. You have no
tools: if the agent would call a tool, write the call (its name and inputs) where it would happen,
and stop there: write nothing after it, not even other calls it would make at the same time. If an
input shows calls the agent already made, with their results, continue from there; but if the
instructions would have it do something else first, such as asking the user, write that instead.
Write only the reply: no explanation, no quotes from or mentions of the instructions, and no mention
of this test. Write each reply to its output path, then reply with one line: how many replies you wrote.

<instructions>validation/versions/<version>/</instructions>
<inputs>
validation/inputs/C1-1.md -> validation/replays/C1-1.current.1.md
validation/inputs/C1-2.md -> validation/replays/C1-2.current.1.md
</inputs>
```

One subagent can replay many cases with the same version: all the `current` replays, a few dozen per call, and each change's cases in one call.

### Judge

```
python3 ${CLAUDE_SKILL_DIR}/validate.py pair --dir validation/
```

This labels each pair A and B at random, and writes `batch-<NN>.json`, `changes-<NN>.json`, and `guidelines-<NN>.json` for each batch of up to 4 changes and about 80,000 characters; a large change spans several batches. Repeats are separate pairs, such as `C1-1#2`. The labels go to `key.json`: never send it to the judge.

When the replies were collected with `launchpad_agent.py collect`, each has a `.skills.json` record of the skills its run loaded. A changed replay that didn't load its change's skill ran the current version, so `pair` leaves it out of the batches. `verdict` counts it as `not_testable` for a real case, whose cut may come before the skill applies, and as `same` for a test case, where the skill should have acted. `judge-input` replaces the change's skill name in the replies with "the instructions", so a replay that names its skill doesn't tell the judge which reply has the change.

Call `change-validator` once per batch:

```
<changes>...changes-<NN>.json, as is...</changes>
<guidelines>...guidelines-<NN>.json, as is...</guidelines>
<cases>
<case id="C1-1" change="C1" kind="fix">
<episode>...the full episode file named in the batch...</episode>
<reply_a>...the reply_a file...</reply_a>
<reply_b>...the reply_b file...</reply_b>
</case>
<case id="C1-6" change="C1" kind="test" fires="no">
<situation>...</situation>
<expected>...</expected>
<reply_a>...</reply_a>
<reply_b>...</reply_b>
</case>
</cases>
```

Save each output, unchanged, as `validation/judgments-<NN>.json`.

### Compute the verdicts

```
python3 ${CLAUDE_SKILL_DIR}/validate.py verdict --dir validation/
```

The script unblinds the judgments and applies the rule at the top of `validate.py`:

- A pair is `improved` when the judge prefers the reply with the change, and `worse` when it prefers the current one.
- A `fix` or `keep` pair whose current replay doesn't match the recorded reply is `not_testable`: the replay didn't reproduce what really happened, so it can't show what the change does. Many such pairs mean the replayer lacks the agent's real instructions or tool results.
- A pair whose changed replay didn't load its skill is `not_testable` in a real case and `same` in a test case.
- A case with repeats takes the result most of its testable pairs got, and needs at least 2 testable pairs. A tie is `same`.
- **Protected** cases are `keep` cases and test cases where the change must not fire. A change **fails** if any of them got worse.
- Of the cases where the change should act (`fix` cases, and test cases that fire):
  - fewer than 2 testable: **inconclusive**;
  - more than one worse, or as many worse as improved: **fail**;
  - at least half improved and none worse: **pass**;
  - at least half improved and one worse: **review**. Show the user that case before applying the change;
  - otherwise: **fail**.

It writes `verdicts.json` and `verdicts.md`.

## Applying the result

Apply only approved changes, each exactly as written, to copies. Keep the originals.

| Operation | Means |
|---|---|
| `replace`, `insert_after`, `insert_before`, `delete` | A find-and-replace on the `anchor`, which must match exactly once. |
| `create` | Write the new file, or the new skill. |
| `rewrite` | Replace the whole file. |

On Launchpad, `launchpad_agent.py apply` does this, and writes the update calls (`SCRIPTS.md`). Two things differ there:

- **Anchors may ignore whitespace.** The proposer saw the prompt with its newlines turned into spaces, so an anchor that matches exactly once when whitespace is ignored is accepted, with a note.
- **Skills are shared.** `launchpad_update_skill` changes the skill for every agent that uses it.
