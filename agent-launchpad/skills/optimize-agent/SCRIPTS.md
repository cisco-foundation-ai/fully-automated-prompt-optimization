<!--
Copyright 2026 Cisco Systems, Inc. and its affiliates

SPDX-License-Identifier: Apache-2.0
-->

# Scripts

Four scripts do the exact, mechanical work. Claude makes every Launchpad and Splunk call, and decides what to do next. The scripts prepare each call's arguments and check the replies Claude saves.

- **Python 3.8 or later, standard library only.** Run them as `python3 ${CLAUDE_SKILL_DIR}/<script> <command> ...`.
- **`--help` lists every option,** for each script and each command.
- **Paths are relative to the run folder,** unless they're absolute.

| Script | What it's for |
|---|---|
| [`launchpad_agent.py`](#launchpad_agentpy) | The agents on Launchpad: set up and check the four agents, read the target agent, and apply approved changes with a backup and rollback |
| [`audit_episodes.py`](#audit_episodespy) | The episodes: pull the target's sessions from Splunk's `_audit` index, and build the Observer's inputs |
| [`launchpad_text.py`](#launchpad_textpy) | Getting text through `invoke_agent` unchanged |
| [`validate.py`](#validatepy) | Validation: pick the cases, pair the replays blind, and compute the verdicts |

## Saving MCP replies

The scripts read MCP replies from files. Save each reply's JSON **exactly as returned**:

- If Claude Code saved the reply to a file (a "persisted-output" note), copy that file.
- Otherwise, write the JSON to the file exactly. The searches the scripts print return only the fields they need, so an inline reply is short: 16 replay replies came to about 2.5 KB.

An argument in a plan named `<x>_file` means: pass that file's exact content as `<x>`. For example, pass `system_prompt_file`'s content as `system_prompt`.

## Run folder

```
runs/<run-name>/
  setup/           connections.json (the LLM connections), create-spec arguments, smoke-test inputs and replies
  target/          the target agent: agent.json (backup), system_prompt.md, task_prompt.md, skills/, tools.md,
                   observer_header.md, proposer_surfaces.md
  audit/           sessions.json, exclude.json, plan.json, page-NN.spl (searches), page-NN.json (their replies)
  episodes/        <session_id>.md, one per episode, and index.json
  agent-inputs/    what each agent was sent; observer-NN.fw.txt is the encoded copy that goes to Launchpad
  agent-outputs/   every agent's output, decoded
  validation/      cases.json, inputs/, versions/, replays/, batches, judgments, verdicts.md
  apply/           plan.json, the changed files, applied.json, rollback.json
```

## `launchpad_agent.py`

| Command | Reads | Writes or does |
|---|---|---|
| `connections --reply F` | a saved `launchpad_list_llm_connections` reply | Each connection's settings, with problems (max tokens below 32,000, variability 0 with reasoning on, a request timeout under 600 s) and notes (an untested model or variability), then the connection that fits each agent (`INPUTS.md`, "LLM connections"). If one has none, the settings to create it in the UI, and exit code 1. |
| `create-spec --role R --template T --out F [--connection N --connections C]` | `T`, the role's saved `launchpad_get_template` reply; `C`, the saved connections, to fill in connection `N`'s provider and model | `F`: the `launchpad_create_agent` arguments, and `F.system_prompt.md`. It refuses another role's template. |
| `check --role R --agent F [--agent-name N] --template T [--connections C]` | a `launchpad_get_agent` reply, or a `launchpad_list_agents` reply with `--agent-name`; `T`, the role's saved template; and `C`, the saved connections, for the settings the agent takes from its connection | A report, with exit code 1 if anything is wrong: a stale prompt, a short timeout, tools, skills, knowledge bases or a response schema attached, not `Available`, max tokens too low, variability 0 with reasoning on, or a request timeout under 600 s. Notes, which don't fail it: a model or reasoning effort other than the tested one. |
| `smoke-input --role R --out F` | `smoke/<role>.txt` | `F`: a tiny real input, encoded |
| `smoke-check --role R --reply F` | the test run's reply: the bare text, or the saved `launchpad_get_run_result` reply | OK, or what's wrong: the model call failed, the reply was cut off (raise max tokens), the JSON is broken, or the schema is old |
| `target --agent F [--agent-name N] --skills F... --out target/` | `launchpad_get_agent` (or `launchpad_list_agents` with `--agent-name`), and `launchpad_get_skill` or `launchpad_list_skills` replies | The target's files, the Observer and Proposer input blocks, and a backup of its settings in `agent.json` |
| `apply --target target/ --proposal F --changes C1 C2 --out apply/` | the backup, and the proposal | Changed copies, and `plan.json`: the calls to make, in order. It refuses an anchor that doesn't match, and a skill Launchpad would reject. |
| `verify --plan apply/plan.json --agent F` | `launchpad_get_agent` (and `--skills`) after the calls | OK, or what differs. Writes `applied.json`, with the time the agent changed. |
| `rollback --plan apply/plan.json` | the plan and the backup | `rollback.json`: the calls that restore the backup |
| `outputs-spl --search-ids SID...` | nothing | Prints one search that returns these runs' replies from `_audit`: per run, its ID, `run_finished` or `run_failure`, the reply, an MD5 of the prompt Launchpad recorded, and the skills the run loaded |
| `collect --reply F --save SID=OUT... [--sent SID=IN...]` | the saved reply of that search | Each reply, decoded, to its `OUT` (`.json` files are parsed; broken JSON is kept as `OUT.raw.txt`). For a text reply, such as a replay, it also writes `OUT.skills.json`: the skills that run loaded. With `--sent`, it checks each recorded prompt against the file that was sent, ignoring newlines. Exit code 1 if a run isn't finished, failed, had a failed model call, or got a different prompt. |

Roles: `episode-observer`, `guideline-synthesizer`, `harness-proposer`, `change-validator`. Their Launchpad names are `EpisodeObserver`, `GuidelineSynthesizer`, `HarnessProposer`, and `ChangeValidator`. Their template names are `RSI Subagent Episode Observer`, `RSI Subagent Guideline Synthesizer`, `RSI Subagent Harness Proposer`, and `RSI Subagent Change Validator`.

What `apply` checks against Launchpad's skill limits:

- a name of lowercase letters, digits and hyphens, under 64 characters;
- a description of 10 to 1,024 characters and at least 6 words;
- instructions of at most 500 lines and 5,000 words;
- no XML tags.

## `audit_episodes.py`

| Command | Reads | Writes |
|---|---|---|
| `sessions-spl --agent A` | nothing | Prints the search that lists the agent's sessions. Save its reply as `audit/sessions.json`. |
| `plan --agent A --sessions F --out audit/` | the sessions reply, and `--exclude` (session IDs to leave out) | `plan.json`, and `page-NN.spl`: one search per page of sessions |
| `build --plan audit/plan.json --out episodes/ audit/page-*.json` | the page replies | `<session_id>.md` and `index.json`. It reports missing sessions (rerun their page) and incomplete runs. |
| `observer-inputs --episodes episodes/ --header F --out agent-inputs/` | the episodes, and `target/observer_header.md` | `observer-NN.txt`, and `observer-NN.fw.txt` (encoded) |

An episode is one session: each run's input and reply, plus its tool calls with their status and error, approval requests and the human's decisions, and failed or unfinished runs. Tool results aren't in Launchpad's records.

When there are more sessions than `--max`, `plan` deals them out evenly across kinds, so rare kinds stay in the sample. A kind combines: failed, human decision, several runs or one, and trigger.

## `launchpad_text.py`

Launchpad passes each prompt through an SPL command. That command breaks on `{"...}`, turns `"` into a backslash, and doubles every backslash, so the swap below is needed until Splunk fixes it.

| Command | Does |
|---|---|
| `encode IN OUT` | Swaps `"` `{` `}` `\` for the look-alikes `＂` `｛` `｝` `＼`. It refuses text that already contains them. |
| `decode-json IN OUT` | Parses an agent's JSON reply, and maps the look-alikes back inside its strings. |
| `decode-text IN OUT` | Maps them back everywhere, for a plain-text reply such as a replay. |
| `compose OUT PART... [--max-chars N]` | Builds an agent's input from parts, in order. `TAG=FILE` adds `<TAG>` the file `</TAG>`; a bare `FILE` that's already tagged, such as `target/proposer_surfaces.md`, goes in as is. JSON files are written compact. Writes `OUT` and the encoded `OUT-stem.fw.txt`, and refuses an input over `--max-chars` (90,000). |

## `validate.py`

| Command | Does |
|---|---|
| `pick --proposal F --catalog F --observations F... --episodes DIR --out DIR` | Writes `cases.json`: for each change, up to 3 `fix` episodes, up to 2 `keep` episodes, and the proposal's test cases. Writes each case's input to `inputs/<case>.md` and `.fw.txt`: a real case is cut at the turn its lessons' evidence quotes judge, with the earlier conversation before it. Lists the episodes it can't cut, for cutting by hand. |
| `pair --dir DIR [--per-batch 4] [--max-chars 80000]` | Labels each replay pair A and B at random, and writes the judge's batches, each under about `--max-chars`. Repeats (`<case>.current.<N>.md`, `<case>.changed.<N>.md`) are paired by `N`. A changed replay whose `.skills.json` shows it didn't load its change's skill isn't sent to the judge. The labels go to `key.json`, which the judge never sees. |
| `judge-input --dir DIR --batch N` | Writes the Change Validator's input for batch `N`, `judge-input-NN.txt`, and its encoded `.fw.txt`. Marks each real case's replayed turn, and replaces the change's skill name in the replies. |
| `verdict --dir DIR` | Unblinds the judgments, takes each case's majority over its repeats, applies the pass rule, and writes `verdicts.md` with each verdict's reason. |

The pass rule:

- **fail** if a protected case gets worse: a `keep` case, or a test case where the change must not fire;
- **inconclusive** if fewer than 2 cases where the change should act can be tested;
- **fail** if more than one of those gets worse, or as many get worse as improve;
- **pass** if at least half of them improve and none gets worse;
- **review** if at least half improve and one gets worse: the user decides, after seeing that case;
- **fail** otherwise.

A changed replay that didn't load its skill counts as `not_testable` in a real case and `same` in a test case. A case with repeats goes by the majority of its pairs, and needs at least 2 testable pairs.

## Settings

Every setting has a default. Change one when the run needs it.

| Setting | Option | Default | When to change it |
|---|---|---|---|
| Agent run timeout | `create-spec --timeout`; `check --timeout` is the least it accepts | 900 s | To fail faster. Launchpad allows at most 900 s. |
| Least max tokens | `check --min-max-tokens` | 32,000 | Only if the outputs are known to be short. Outputs run to about 27,000 tokens. |
| Agent name, description | `create-spec --name`, `--description` | `EpisodeObserver`..., one line | The name is taken, or several setups share a stack. |
| Episode time range | `sessions-spl --earliest`, `--latest` | the last 30 days | Start at the agent's last change, so every episode ran on the current instructions. |
| Total episodes | `plan --max` | 100 (`0` takes all) | More finds rarer patterns, but means more Observer calls, and a Synthesizer input that needs several calls (`INPUTS.md`, section 2). |
| Sample | `plan --seed` | 0 | To draw a different sample of the same size. |
| Search page size | `plan --page-bytes`, `--page-sessions` | 200,000 bytes, 40 sessions | A page reply is cut off, or sessions are very large. |
| Episodes per Observer call | `observer-inputs --per-call` | 10 | The Observer's prompt analyzes about 10 per call, and lists the rest under `not_analyzed`. To send more, raise that limit in the Observer's prompt first. |
| Characters per call | `observer-inputs --max-chars`, `compose --max-chars` | 90,000 | One `invoke_agent` call carries up to about 104,000 characters, Claude's reply limit. If Claude relays inputs through subagents, have each relay read the file in character ranges of about 20,000; relays that did so delivered inputs of up to 100,000 characters whole. Check every relayed input with `collect --sent`. |
| Grouping into calls | `observer-inputs --order` | `time` | `kind` puts similar sessions in the same call, so the Observer sees them side by side. |
| Validation cases per change | `validate.py pick --fix`, `--keep` | 3, 2 | More cases give a firmer verdict, at the cost of more replays. |
| Replays per case | how many `<case>.current.<N>.md` and `<case>.changed.<N>.md` you write | 3 | 1 to save replay calls, at the cost of noisier verdicts. |
| Changes per judge call | `validate.py pair --per-batch` | 4 | Fewer if the judge's inputs get long. |
| Characters per judge call | `validate.py pair --max-chars` | 80,000 | Lower it if the judge's inputs get cut off when relayed. |
