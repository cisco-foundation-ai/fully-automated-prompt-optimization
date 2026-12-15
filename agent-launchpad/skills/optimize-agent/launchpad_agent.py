#!/usr/bin/env python3
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Set up the four agent optimization agents on Splunk Agent Launchpad, read a target agent, and apply
approved changes to it with a way back.

Claude makes every Launchpad call through the Splunk MCP tools and saves each reply's JSON, exactly as
returned, to a file. This script reads those files, prepares the next call's arguments, and checks the
results. Arguments named *_file in a plan are files whose exact content you pass as that argument
(system_prompt_file -> system_prompt).

Setup, once per stack:
    launchpad_agent.py connections --reply FILE
        each LLM connection (a saved launchpad_list_llm_connections reply) against the tested settings, and
        the one each agent should use; exit 1 if an agent has none
    launchpad_agent.py create-spec --role ROLE --template FILE --out FILE
                                   [--connections FILE --connection NAME]
                                   [--timeout 900] [--name NAME] [--description TEXT]
        launchpad_create_agent arguments for one of the four agents, from its Launchpad template (a saved
        launchpad_get_template reply)
    launchpad_agent.py check --role ROLE --agent FILE --template FILE [--connections FILE]
                             [--timeout 900] [--min-max-tokens 32000]
        check a deployed agent (launchpad_get_agent reply): current prompt, the timeout, no tools or skills,
        Available, and LLM settings that won't cut its output off or fail; with --connections, also the
        settings it takes from its connection, and its reasoning effort against the tested one
    launchpad_agent.py smoke-input --role ROLE --out FILE     a tiny test input, encoded for invoke_agent
    launchpad_agent.py smoke-check --role ROLE --reply FILE   check the test run's reply

Agent replies:
    launchpad_agent.py outputs-spl --search-ids SID [SID ...]
        the _audit search that returns those runs' finished events; its reply is large, so Claude Code
        saves it to a file
    launchpad_agent.py collect --reply FILE --save SID=OUT [...] [--sent SID=IN ...]
        write each run's reply, decoded, to OUT; report runs not finished; with --sent, check that Launchpad
        recorded exactly the prompt that was sent (it turns newlines into spaces, so those are ignored)

The target agent:
    launchpad_agent.py target --agent FILE [--skills FILE ...] --out target/
        write the target's files and the Observer and Proposer input blocks, and keep a backup of its settings
    launchpad_agent.py apply --target target/ --proposal FILE --changes C1 C2 ... --out apply/
        apply the approved changes to copies, check Launchpad's limits, and write the update plan
    launchpad_agent.py verify --plan apply/plan.json --agent FILE [--skills FILE ...]
        after the update, check the agent holds exactly what the plan says, and record when it changed
    launchpad_agent.py rollback --plan apply/plan.json
        the calls that put the agent back as it was

Roles: episode-observer, guideline-synthesizer, harness-proposer, change-validator.
"""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from launchpad_text import SWAP, back, back_in_strings  # noqa: E402

ROLES = {
    "episode-observer": (
        "EpisodeObserver",
        "RSI Subagent Episode Observer",
        "observations-v3",
        "episodes",
        "Agent optimization step 1: reads an agent's past episodes and extracts lessons with verbatim "
        "evidence, as JSON.",
    ),
    "guideline-synthesizer": (
        "GuidelineSynthesizer",
        "RSI Subagent Guideline Synthesizer",
        "guidelines-v3",
        "guidelines",
        "Agent optimization step 2: combines lessons from many episodes into evidence-rated guidelines "
        "and facts, as JSON.",
    ),
    "harness-proposer": (
        "HarnessProposer",
        "RSI Subagent Harness Proposer",
        "proposal-v3",
        "changes",
        "Agent optimization step 3: proposes minimal changes to an agent's prompt and skills from the "
        "guidelines, as JSON.",
    ),
    "change-validator": (
        "ChangeValidator",
        "RSI Subagent Change Validator",
        "judgments-v1",
        "cases",
        "Agent optimization step 4: judges blind replays with and without each proposed change, as JSON.",
    ),
}
SKILL_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
XML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9_.:-]*(\s[^<>]*)?/?>")
MAX_TIMEOUT = 900  # Launchpad's limit for agent_timeout, in seconds

# The tested LLM settings (INPUTS.md, "LLM connections"): one model, two connections that differ only in
# reasoning effort.
TESTED_MODEL = "gpt-6.1-sol"
REASONING = {
    "episode-observer": "medium",
    "guideline-synthesizer": "medium",
    "harness-proposer": "high",
    "change-validator": "high",
}
MIN_REQUEST_TIMEOUT = 600  # seconds; Synthesizer and Proposer calls have taken up to about 6 minutes
CONNECTION_SETTINGS = (
    f"model {TESTED_MODEL} (OpenAI), max tokens 64000, response variability 1, request timeout 600 s"
)


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def sha(text):
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def first_result(data):
    if isinstance(data, dict) and isinstance(data.get("results"), list) and data["results"]:
        return data["results"][0]
    return data


def load_agent(path, name=None):
    """The agent's current settings from a saved launchpad_get_agent or launchpad_list_agents reply.

    For list_agents, pick one with name. Its reply is large enough that Claude Code saves it to a file, so
    nothing is copied by hand.
    """
    top = first_result(load(path))
    if isinstance(top, dict) and isinstance(top.get("agents"), list):
        found = [a for a in top["agents"] if a.get("agent_name") == name]
        if not found:
            sys.exit(
                f"{path} is a list of agents: pass --agent-name (one of: "
                f"{', '.join(a.get('agent_name', '?') for a in top['agents'])})"
            )
        top = found[0]
    versions = top.get("versions") or [top]
    agent = dict(max(versions, key=lambda v: v.get("version", 0)))
    agent["agent_name"] = top.get("agent_name", agent.get("agent_name"))
    return agent


def find_skills(paths):
    """Skills (name -> dict) from saved launchpad_list_skills or launchpad_get_skill replies."""
    found = {}

    def walk(x):
        if isinstance(x, dict):
            if "skill_text" in x and "name" in x:
                found[x["name"]] = x
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    for p in paths or []:
        walk(load(p))
    return found


def expected_prompt(role, template):
    """The prompt a deployed agent should have: its Launchpad template's. Returns (prompt, where from)."""
    t = first_result(load(template))
    if t.get("name") != ROLES[role][1]:
        sys.exit(f"{template} is the template {t.get('name')!r}; the {role} role uses {ROLES[role][1]!r}")
    if not t.get("system_prompt"):
        sys.exit(
            f"{template} has no system_prompt: save the launchpad_get_template reply exactly as returned"
        )
    return t["system_prompt"], f"template {t.get('name')!r} version {t.get('version')}"


def skill_file(name, description, body):
    """A Launchpad skill as one file: YAML frontmatter (name, description), then its instructions."""
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"


def parse_skill(text):
    """Split a skill file into (name, description, instructions)."""
    m = re.match(r"\s*---\n(.*?)\n---\n?(.*)\Z", text, re.S)
    if not m:
        raise ValueError("no YAML frontmatter (--- name / description ---)")
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip().strip("\"'")
    return meta.get("name", ""), meta.get("description", ""), m.group(2).lstrip("\n")


def skill_problems(name, description, body):
    """What Launchpad would reject in a skill: its name, description length, size, or an XML tag."""
    p = []
    if not SKILL_NAME.match(name):
        p.append(f"name {name!r}: lowercase letters, digits and hyphens, under 64 characters")
    if not 10 <= len(description) <= 1024 or len(description.split()) < 6:
        p.append(
            f"description: 10 to 1,024 characters and at least 6 words (has {len(description)} characters)"
        )
    lines, words = body.count("\n") + 1, len(body.split())
    if lines > 500 or words > 5000:
        p.append(f"instructions: at most 500 lines and 5,000 words (has {lines} lines, {words} words)")
    for label, text in (("description", description), ("instructions", body)):
        tag = XML_TAG.search(text)
        if tag:
            p.append(f"{label}: no XML tags allowed, found {tag.group(0)!r}")
    return p


# ---------------------------------------------------------------- setup


def create_spec(args):
    """Write the launchpad_create_agent arguments for one role, and its prompt as a separate file."""
    agent, _, _, _, description = ROLES[args.role]
    timeout = valid_timeout(args.timeout)
    prompt, source = expected_prompt(args.role, args.template)
    spec = {
        "name": args.name or agent,
        "description": args.description or description,
        "system_prompt_file": write(Path(args.out).with_suffix(".system_prompt.md"), prompt),
        "task_prompt": "",
        "agent_timeout": timeout,
        "mcps": "[]",
        "llm_connection_name": args.connection or "ASK: the dedicated LLM connection for these agents",
        "llm_provider": "from launchpad_list_llm_connections",
        "llm_model": "from launchpad_list_llm_connections",
    }
    if args.connections and args.connection:
        for c in walk_dicts(load(args.connections)):
            if args.connection in (c.get("name"), c.get("connection_name")):
                spec["llm_provider"] = c.get("provider") or c.get("llm_provider") or spec["llm_provider"]
                spec["llm_model"] = (
                    c.get("model") or c.get("llm_model") or c.get("default_model") or spec["llm_model"]
                )
    write(args.out, json.dumps(spec, indent=1) + "\n")
    print(
        f"{args.out}: create {spec['name']} from {source}; pass system_prompt_file's content as system_prompt"
    )
    if spec["llm_provider"].startswith("from "):
        print("  fill llm_provider and llm_model from launchpad_list_llm_connections for that connection")


def valid_timeout(seconds):
    if not 1 <= seconds <= MAX_TIMEOUT:
        sys.exit(f"--timeout {seconds}: Launchpad allows 1 to {MAX_TIMEOUT} seconds")
    return seconds


def walk_dicts(x):
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from walk_dicts(v)
    elif isinstance(x, list):
        for v in x:
            yield from walk_dicts(v)


def load_connections(path):
    """LLM connections (name -> settings) from a saved launchpad_list_llm_connections reply."""
    found = {}
    for c in walk_dicts(load(path)):
        if c.get("name") and isinstance(c.get("llm_params"), dict):
            p = c["llm_params"]
            found[c["name"]] = {
                "connection_name": c["name"],
                "provider": c.get("provider"),
                "model": c.get("model"),
                "reasoning_effort": p.get("reasoning_effort"),
                "max_tokens": p.get("max_tokens"),
                "response_variability": p.get("response_variability"),
                "request_timeout": (c.get("connection_details") or {}).get("request_timeout"),
            }
    return found


def llm_findings(s, role=None, min_max_tokens=32000):
    """Problems (runs that fail or get cut off) and notes (untested settings) for one set of LLM settings.

    With a role, also note a reasoning effort other than the one that role was tested with.
    """
    problems, notes = [], []
    effort = str(s.get("reasoning_effort") or "").lower()
    if s.get("max_tokens") is not None and int(s["max_tokens"]) < min_max_tokens:
        problems.append(f"max tokens {s['max_tokens']}: outputs run to about 27,000 tokens; use 64,000")
    variability = s.get("response_variability")
    if variability is not None and effort not in ("", "none") and float(variability) != 1:
        if float(variability) == 0:
            problems.append(
                "response variability 0 with reasoning on: such runs fail but still say Completed; set "
                "variability to 1"
            )
        else:
            notes.append(f"response variability {variability} with reasoning on: only 1 is tested")
    if s.get("request_timeout") is not None and int(s["request_timeout"]) < MIN_REQUEST_TIMEOUT:
        problems.append(
            f"request timeout {s['request_timeout']} s: calls have taken up to about 6 minutes; use "
            f"{MIN_REQUEST_TIMEOUT}"
        )
    if s.get("model") and s["model"] != TESTED_MODEL:
        notes.append(f"model {s['model']}: not tested with these agents (tested: {TESTED_MODEL})")
    if role and effort and effort != REASONING[role]:
        notes.append(f"reasoning effort {effort}: this agent was tested at {REASONING[role]}")
    return problems, notes


def connections(args):
    """Report each LLM connection against the tested settings, and which one each agent should use."""
    found = load_connections(args.reply)
    if not found:
        sys.exit(f"{args.reply}: no LLM connections in it; save the launchpad_list_llm_connections reply")
    fits = {}
    for name, s in found.items():
        problems, notes = llm_findings(s)
        effort = str(s.get("reasoning_effort") or "none").lower()
        print(
            f"{name}: {s['provider']} {s['model']}, reasoning {effort}, max tokens {s['max_tokens']}, "
            f"variability {s['response_variability']}, request timeout {s['request_timeout']} s"
        )
        for p in problems:
            print("  PROBLEM:", p)
        for n in notes:
            print("  note:", n)
        if not problems and not notes:
            fits.setdefault(effort, []).append(name)
    print("\nConnection for each agent:")
    missing = []
    for role, effort in REASONING.items():
        names = fits.get(effort)
        if not names:
            missing.append(effort)
        print(f"  {ROLES[role][0]} (reasoning {effort}): " + (" or ".join(names) if names else "none fits"))
    for effort in dict.fromkeys(missing):
        print(
            f"\nCreate a connection in the Launchpad UI with reasoning effort {effort.capitalize()}, "
            f"{CONNECTION_SETTINGS}."
        )
    sys.exit(1 if missing else 0)


def check(args):
    """Report what is wrong with a deployed agent; exit 1 if anything is."""
    _, _, schema, _, _ = ROLES[args.role]
    a = load_agent(args.agent, args.agent_name)
    prompt, source = expected_prompt(args.role, args.template)
    problems, notes = [], []
    if a.get("state") not in (None, "Available"):
        problems.append(f"state is {a.get('state')}: wait until it is Available")
    deployed = a.get("system_prompt") or ""
    if deployed.strip() != prompt.strip():
        old, new = deployed.strip().splitlines(), prompt.strip().splitlines()
        line = next((i for i, (x, y) in enumerate(zip(old, new)) if x != y), min(len(old), len(new)))
        why = (
            "it doesn't name the current schema " + schema + "; it is an older version"
            if schema not in deployed
            else f"first difference at line {line + 1}"
        )
        problems.append(f"system prompt differs from {source} ({why}): update it with launchpad_update_agent")
    timeout = a.get("agent_timeout")
    want = valid_timeout(args.timeout)
    if not timeout or int(timeout) < want:
        problems.append(f"timeout is {timeout} s: set agent_timeout to {want} with launchpad_update_agent")
    tools = a.get("tools") or {}
    if tools.get("mcps"):
        problems.append(f"has MCP tools {tools['mcps']}: these agents must have none (mcps [])")
    if tools.get("knowledge_bases"):
        problems.append(f"has knowledge bases {tools['knowledge_bases']}: these agents must have none")
    if a.get("skills"):
        problems.append(f"has skills {a['skills']}: these agents must have none")
    if a.get("structured_output"):
        problems.append("has a structured output schema: remove it (the prompt defines the JSON)")
    llm = a.get("llm") or {}
    # Settings the agent doesn't set itself come from its connection.
    conn = load_connections(args.connections).get(llm.get("connection_name")) if args.connections else None
    if args.connections and conn is None:
        notes.append(f"connection {llm.get('connection_name')!r} isn't in {args.connections}")
    s = dict(conn or {}, **{k: v for k, v in llm.items() if v is not None})
    if s.get("max_tokens") is None:
        notes.append(
            f"max tokens come from connection {llm.get('connection_name')!r}: it must allow at least "
            f"{args.min_max_tokens:,} (64,000 recommended), or outputs get cut off; pass --connections "
            "to check"
        )
    found, untested = llm_findings(s, args.role, args.min_max_tokens)
    problems += found
    notes += untested
    print(
        f"{a.get('agent_name')} ({args.role}): " + ("OK" if not problems else f"{len(problems)} problem(s)")
    )
    print(
        f"  connection {llm.get('connection_name')} / {llm.get('model')}, reasoning "
        f"{str(s.get('reasoning_effort') or '?').lower()}, timeout {timeout} s"
    )
    for p in problems:
        print("  PROBLEM:", p)
    for n in notes:
        print("  note:", n)
    sys.exit(1 if problems else 0)


def smoke_input(args):
    """Write the role's tiny test input (smoke/<role>.txt), encoded for invoke_agent."""
    text = (HERE / "smoke" / f"{args.role}.txt").read_text(encoding="utf-8")
    for plain, look_alike in SWAP.items():
        text = text.replace(plain, look_alike)
    write(args.out, text)
    print(f"{args.out}: {len(text):,} characters, encoded; send it as the prompt to {ROLES[args.role][0]}")


def reply_text(path):
    """An agent's reply: the file's text, or the response inside a saved launchpad_get_run_result reply."""
    text = Path(path).read_text(encoding="utf-8").strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict) and data.get("results") and "response" in data["results"][0]:
            run = data["results"][0]
            if run.get("state") not in (None, "Completed"):
                sys.exit(f"the run is {run.get('state')}, not Completed: poll again")
            return (run.get("response") or "").strip()
    except ValueError:
        pass
    return text


def cut_off(text):
    """Whether JSON text stops before its last string, array or object closes (cut off by max tokens)."""
    depth, in_string, escaped = 0, False, False
    for c in text:
        if escaped:
            escaped = False
        elif in_string and c == "\\":
            escaped = True
        elif in_string:
            in_string = c != '"'
        elif c == '"':
            in_string = True
        elif c in "[{":
            depth += 1
        elif c in "]}":
            depth -= 1
    return in_string or depth > 0


def smoke_check(args):
    """Check a test reply: the model call worked, the JSON is complete, and the schema is the current one."""
    _, _, schema, key, _ = ROLES[args.role]
    text = reply_text(args.reply)
    if re.match(r"(LLM Invocation failed|Agent Builder Error)", text):
        sys.exit(f"FAILED: the model call failed, though the run says Completed: {text[:200]}")
    body = text
    if body.startswith("```"):
        body = body.split("\n", 1)[1].rsplit("```", 1)[0]
    try:
        data = back_in_strings(json.loads(body))
    except ValueError:
        if cut_off(body):
            sys.exit(
                f"FAILED: the reply stops mid-way ({len(text):,} characters, ending {text[-60:]!r}): it "
                "was cut off. "
                "Raise the connection's max tokens."
            )
        try:
            json.loads(body)
        except ValueError as e:
            sys.exit(
                f"FAILED: not valid JSON ({e}). Ask the agent again; if it keeps happening, the prompt or "
                "model may not suit it."
            )
    problems = []
    if data.get("schema") != schema:
        problems.append(
            f"schema is {data.get('schema')!r}, expected {schema!r}: the deployed prompt may be an older "
            "version"
        )
    items = data.get(key)
    if not isinstance(items, list) or not items:
        problems.append(f"no {key} in the reply")
    if problems:
        sys.exit("FAILED: " + "; ".join(problems))
    print(f"OK: {schema}, {len(items)} {key}, {len(text):,} characters")


# ---------------------------------------------------------------- agent replies


def outputs_spl(args):
    """Print a search that returns, per finished or failed run, only what collect reads.

    That is its ID, type, reply, and an MD5 of its prompt with whitespace runs collapsed (Launchpad flattens
    newlines), to check against what was sent. The rows carry neither the prompt nor the event's other
    fields, so a reply that comes back inline (not saved to a file) holds little more than the agents'
    replies.
    """
    for s in args.search_ids:
        if not re.match(r"^[0-9]+\.[0-9]+$", s):
            sys.exit(f"{s!r} doesn't look like a search_id")
    ids = ", ".join(f'"{s}"' for s in args.search_ids)
    print(
        "search index=_audit source=aiagent_processor sourcetype=ai_agent:response earliest="
        + args.earliest
        + "\n"
        '| eval sid=json_extract(_raw,"search_id"), type=json_extract(_raw,"type")\n'
        f'| where in(sid, {ids}) AND (type="run_finished" OR type="run_failure")\n'
        '| eval prompt_md5=md5(replace(trim(json_extract(_raw,"prompt")), "[ \\t\\r\\n]+", " ")), '
        'response=json_extract(_raw,"response"), skills=coalesce(json_extract(_raw,"skills"), "[]")\n'
        "| table sid type prompt_md5 response skills"
    )


def collect(args):
    """Write each run's reply from a saved outputs-spl reply, decoded.

    With --sent, check the recorded prompts against what was sent.
    """
    events = {}
    for row in load(args.reply).get("results", []):
        if "_raw" not in row:  # outputs-spl's rows: sid, type, prompt_md5 (or prompt), response, skills
            events[row.get("sid")] = {
                "search_id": row.get("sid"),
                **{k: row[k] for k in ("type", "prompt", "prompt_md5", "response", "skills") if k in row},
            }
            continue
        try:  # whole events, from an older outputs-spl search
            e = json.loads(row["_raw"])
        except ValueError:
            continue
        events[e.get("search_id")] = e

    def flat(s):
        return re.sub(r"[ \t\r\n]+", " ", (s or "").strip(" \t\r\n"))

    def md5(s):
        return hashlib.md5(s.encode("utf-8")).hexdigest()

    problems = 0
    for pair in args.sent or []:
        sid, path = pair.split("=", 1)
        e, sent = events.get(sid), flat(Path(path).read_text(encoding="utf-8"))
        if e and (e["prompt_md5"] != md5(sent) if "prompt_md5" in e else flat(e.get("prompt")) != sent):
            problems += 1
            print(f"{sid}: the prompt Launchpad recorded differs from {path} (beyond newlines)")
        elif e:
            print(f"{sid}: prompt as sent ({path})")
    for pair in args.save:
        sid, out = pair.split("=", 1)
        e = events.get(sid)
        if not e:
            problems += 1
            print(f"{sid}: not finished yet (or not in this reply): poll again")
            continue
        if e.get("type") == "run_failure":
            problems += 1
            print(f"{sid}: the run failed: {str(e.get('response'))[:200]}")
            continue
        text = (e.get("response") or "").strip()
        if re.match(r"(LLM Invocation failed|Agent Builder Error)", text):
            problems += 1
            print(f"{sid}: the model call failed, though the run says finished: {text[:200]}")
            continue
        if out.endswith(".json"):
            body = text.split("\n", 1)[1].rsplit("```", 1)[0] if text.startswith("```") else text
            try:
                write(out, json.dumps(back_in_strings(json.loads(body)), indent=2, ensure_ascii=False) + "\n")
            except ValueError as err:
                problems += 1
                write(out + ".raw.txt", text)
                print(f"{sid}: reply isn't valid JSON ({err}); kept as {out}.raw.txt")
                continue
        else:
            write(out, back(text) + "\n")
        if "skills" in e and not out.endswith(".json"):  # skills a replay loaded, read by validate.py pair
            loaded = e["skills"]
            if isinstance(loaded, str):
                try:
                    loaded = json.loads(loaded)
                except ValueError:
                    loaded = [loaded]
            write(out + ".skills.json", json.dumps(loaded or []) + "\n")
        print(f"{sid}: {len(text):,} characters -> {out}")
    sys.exit(1 if problems else 0)


# ---------------------------------------------------------------- target


def target(args):
    """Write the target's files, the Observer and Proposer input blocks, and a backup of its settings."""
    a = load_agent(args.agent, args.agent_name)
    name = a["agent_name"]
    out = Path(args.out)
    skills_found = find_skills(args.skills)
    attached = list(a.get("skills") or [])
    missing = [s for s in attached if s not in skills_found]
    if missing:
        sys.exit(
            f"{name} uses skills {missing}: save launchpad_get_skill (or launchpad_list_skills) for them "
            "and pass --skills"
        )
    prompt, task = a.get("system_prompt") or "", a.get("task_prompt") or ""
    backup = {
        "agent_name": name,
        "saved_at": now(),
        "settings": a,
        "system_prompt_sha256": sha(prompt),
        "skills": {
            s: {k: skills_found[s].get(k) for k in ("name", "description", "skill_text")} for s in attached
        },
    }
    write(out / "agent.json", json.dumps(backup, indent=1, ensure_ascii=False) + "\n")
    write(out / "system_prompt.md", prompt)
    if task:
        write(out / "task_prompt.md", task)
    skill_blocks = []
    for s in attached:
        sk = skills_found[s]
        text = skill_file(s, sk.get("description", ""), sk.get("skill_text", ""))
        write(out / "skills" / f"{s}.md", text)
        write(out / "skills" / f"{s}.skill_text.md", sk.get("skill_text", ""))
        skill_blocks.append(f'<skill name="{s}">\n{text.rstrip()}\n</skill>')
    tools = a.get("tools") or {}
    tool_lines = []
    for m in tools.get("mcps") or []:
        if isinstance(m, dict):
            tool_lines.append(
                f"- MCP connection {m.get('name')}: "
                + (", ".join(m.get("tools") or []) or "all of its tools")
            )
        else:
            tool_lines.append(f"- MCP connection {m}: all of its tools")
    for kb in tools.get("knowledge_bases") or []:
        tool_lines.append(f"- knowledge base {kb}")
    tools_text = "\n".join(tool_lines) or "none"
    write(out / "tools.md", tools_text + "\n")
    skills_text = "\n".join(skill_blocks) or "none"
    task_block = f"<task_prompt>\n{task.rstrip()}\n</task_prompt>\n" if task else ""
    write(
        out / "observer_header.md",
        "<target_agent>\n"
        f'identity: the Splunk Agent Launchpad agent `{name}`. In each episode, "input" is what the '
        "agent was sent (a person's "
        'message, or a scheduled or alert-triggered prompt) and "agent" is its reply. Tool calls, human '
        "approval decisions, "
        "and failed runs are marked; tool results are not recorded.\n"
        f"<system_prompt>\n{prompt.rstrip()}\n</system_prompt>\n{task_block}<skills>\n{skills_text}\n</skills>\n"
        f"<tools>\n{tools_text}\n</tools>\n</target_agent>\n",
    )
    write(
        out / "proposer_surfaces.md",
        f"<system_prompt>\n{prompt.rstrip()}\n</system_prompt>\n{task_block}<skills>\n{skills_text}\n</skills>\n"
        f"<tools>\n{tools_text}\n</tools>\n"
        "<conventions>\n"
        "Skills on Splunk Agent Launchpad: markdown with YAML frontmatter (name, description), then the "
        "instructions. The agent "
        "loads a skill when its description matches the task. The name uses lowercase letters, digits "
        "and hyphens, under 64 "
        "characters. The description is 10 to 1,024 characters and at least 6 words. The instructions "
        "are at most 500 lines and "
        "5,000 words. Neither may contain XML tags.\n"
        + (
            "The task prompt is sent with every run; it is context only, and can't be changed here.\n"
            if task
            else ""
        )
        + "</conventions>\n",
    )
    print(
        f"{name}: {len(prompt):,}-character prompt, {len(attached)} skill(s), tools: "
        f"{tools_text if tools_text == 'none' else len(tool_lines)}"
        + (", has a task prompt" if task else "")
        + f" -> {out}/"
    )
    print("  Use observer_header.md before the episodes, and proposer_surfaces.md in the proposer input.")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- apply / verify / rollback


class CannotApply(Exception):
    """A change that can't be applied as written; the proposer has to redo it."""


def edit(text, c, notes):
    """Apply one anchored change to a text. Raises CannotApply rather than guess."""
    op, anchor, new = c["operation"], c.get("anchor") or "", c.get("new_text") or ""
    if op == "rewrite" or (op == "create" and not text.strip()):
        return new
    if op not in ("replace", "delete", "insert_after", "insert_before"):
        raise CannotApply(f"{c['id']}: operation {op!r} doesn't apply to an existing file")
    if text.count(anchor) != 1 or not anchor:
        # Launchpad turns every newline in an invoke_agent prompt into a space, so the proposer may never have
        # seen the newlines in its anchor. Accept a match that ignores whitespace, but only if it is unique.
        hits = list(re.finditer(r"\s+".join(map(re.escape, anchor.split())), text)) if anchor.split() else []
        if len(hits) != 1:
            raise CannotApply(
                f"{c['id']}: its anchor matches {text.count(anchor) if anchor else 0} times exactly and "
                f"{len(hits)} times ignoring whitespace; don't guess: ask harness-proposer to redo it "
                "with <revise>"
            )
        notes.append(f"{c['id']}: anchor matched ignoring whitespace")
        anchor = hits[0].group(0)
    return text.replace(
        anchor,
        {"replace": new, "delete": "", "insert_after": anchor + new, "insert_before": new + anchor}[op],
        1,
    )


def apply(args):
    """Apply the approved changes to copies, check Launchpad's limits, and write plan.json (the calls)."""
    t = Path(args.target)
    backup = load(t / "agent.json")
    name = backup["agent_name"]
    prompt = (t / "system_prompt.md").read_text(encoding="utf-8")
    attached = list(backup["skills"])
    skills = {s: (t / "skills" / f"{s}.md").read_text(encoding="utf-8") for s in attached}
    proposal = load(args.proposal)
    by_id = {c["id"]: c for c in proposal.get("changes", [])}
    unknown = [i for i in args.changes if i not in by_id]
    if unknown:
        sys.exit(f"not in the proposal: {unknown}")
    new_prompt, new_skills, created, edited, notes, errors = prompt, dict(skills), [], [], [], []
    for c in proposal["changes"]:
        if c["id"] not in args.changes:
            continue
        f = c.get("file", "")
        try:
            if f == "system_prompt":
                new_prompt = edit(new_prompt, c, notes)
            elif f.startswith("skill:"):
                s = f.split(":", 1)[1].strip()
                if c["operation"] == "create":
                    if s in new_skills:
                        raise CannotApply(f"{c['id']}: skill {s} already exists")
                    new_skills[s] = c["new_text"]
                    created.append(s)
                elif s in new_skills:
                    new_skills[s] = edit(new_skills[s], c, notes)
                    if s not in created and s not in edited:
                        edited.append(s)
                else:
                    raise CannotApply(f"{c['id']}: the agent has no skill {s}")
            else:
                raise CannotApply(
                    f"{c['id']}: file {f!r} isn't a surface the kit changes (only system_prompt and "
                    "skill:<name>)"
                )
        except CannotApply as e:
            errors.append(str(e))
    if errors:
        sys.exit("Not applied:\n  " + "\n  ".join(errors))
    out = Path(args.out)
    calls, problems = [], []
    for s in created + edited:
        try:
            sname, desc, body = parse_skill(new_skills[s])
        except ValueError as e:
            problems.append(f"skill {s}: {e}")
            continue
        if sname != s:
            problems.append(
                f"skill {s}: its frontmatter names it {sname!r}; renaming a skill isn't supported"
            )
        problems += [f"skill {s}: {p}" for p in skill_problems(s, desc, body)]
        write(out / "skills" / f"{s}.md", new_skills[s])
        body_file = write(out / "skills" / f"{s}.skill_text.md", body)
        if s in created:
            calls.append(
                {
                    "tool": "launchpad_create_skill",
                    "name": s,
                    "description": desc,
                    "skill_text_file": body_file,
                }
            )
        else:
            old = backup["skills"][s]
            call = {
                "tool": "launchpad_update_skill",
                "name": s,
                "skill_text_file": body_file,
                "warning": "skills are shared: every agent that uses this skill changes too",
            }
            if desc != old.get("description"):
                call["description"] = desc
            calls.append(call)
    if problems:
        sys.exit(
            "Launchpad would reject these; ask harness-proposer to redo them with <revise>:\n  "
            + "\n  ".join(problems)
        )
    update = {"tool": "launchpad_update_agent", "name": name}
    if new_prompt != prompt:
        update["system_prompt_file"] = write(out / "system_prompt.md", new_prompt)
    after_skills = attached + [s for s in created if s not in attached]
    if after_skills != attached:
        update["skills"] = json.dumps(after_skills)
    if len(update) > 2:
        calls.append(update)
    plan = {
        "agent": name,
        "target": str(t),
        "proposal": str(args.proposal),
        "changes": args.changes,
        "created": now(),
        "before": {"system_prompt_sha256": sha(prompt), "skills": attached},
        "after": {
            "system_prompt_sha256": sha(new_prompt),
            "skills": after_skills,
            "skill_files": {s: str(out / "skills" / f"{s}.skill_text.md") for s in created + edited},
        },
        "created_skills": created,
        "edited_skills": edited,
        "calls": calls,
        "notes": notes,
    }
    write(out / "plan.json", json.dumps(plan, indent=1, ensure_ascii=False) + "\n")
    print(f"{name}: {len(args.changes)} change(s) -> {out}/plan.json, {len(calls)} call(s) in this order:")
    for c in calls:
        print(
            "  "
            + c["tool"]
            + " "
            + ", ".join(f"{k}={v}" for k, v in c.items() if k not in ("tool", "warning"))
            + (f"   ({c['warning']})" if "warning" in c else "")
        )
    for n in notes:
        print("  note:", n)
    print("Before the calls, keep the backup in", t / "agent.json", "; after them, run verify.")


def verify(args):
    """Check the updated agent against the plan, and record when it changed in applied.json."""
    plan = load(args.plan)
    a = load_agent(args.agent, args.agent_name or plan["agent"])
    skills_found = find_skills(args.skills)
    problems = []
    if sha(a.get("system_prompt")) != plan["after"]["system_prompt_sha256"]:
        problems.append("the system prompt isn't the planned one")
    if sorted(a.get("skills") or []) != sorted(plan["after"]["skills"]):
        problems.append(f"skills are {a.get('skills')}, planned {plan['after']['skills']}")
    for s, f in plan["after"].get("skill_files", {}).items():
        if s in skills_found and skills_found[s].get("skill_text") != Path(f).read_text(encoding="utf-8"):
            problems.append(f"skill {s}: its text isn't the planned one")
        elif s not in skills_found and args.skills:
            problems.append(f"skill {s}: not in the saved skills reply")
    if problems:
        sys.exit(
            "NOT as planned:\n  "
            + "\n  ".join(problems)
            + "\nRun rollback to restore the backup, or fix and verify again."
        )
    changed = a.get("last_updated_at")
    when = (
        datetime.fromtimestamp(float(changed), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if changed
        else now()
    )
    record = {
        "agent": plan["agent"],
        "changes": plan["changes"],
        "verified_at": now(),
        "agent_changed_at": when,
        "agent_changed_epoch": int(float(changed)) if changed else None,
        "system_prompt_sha256": plan["after"]["system_prompt_sha256"],
    }
    write(Path(args.plan).with_name("applied.json"), json.dumps(record, indent=1) + "\n")
    print(f"OK: {plan['agent']} holds the planned changes {plan['changes']}, since {when}.")
    if record["agent_changed_epoch"]:
        print(
            "  Episodes before then ran on the old instructions: next time, pull episodes with "
            f"--earliest {record['agent_changed_epoch']}."
        )


def rollback(args):
    """Write rollback.json: the calls that restore the backup taken by target."""
    plan = load(args.plan)
    t = Path(plan["target"])
    backup = load(t / "agent.json")
    calls = []
    for s in plan.get("edited_skills", []):
        old = backup["skills"][s]
        calls.append(
            {
                "tool": "launchpad_update_skill",
                "name": s,
                "description": old.get("description"),
                "skill_text_file": str(t / "skills" / f"{s}.skill_text.md"),
            }
        )
    calls.append(
        {
            "tool": "launchpad_update_agent",
            "name": plan["agent"],
            "system_prompt_file": str(t / "system_prompt.md"),
            "skills": json.dumps(plan["before"]["skills"]),
        }
    )
    out = Path(args.plan).with_name("rollback.json")
    write(
        out,
        json.dumps(
            {
                "agent": plan["agent"],
                "calls": calls,
                "verify_with": {
                    "system_prompt_sha256": plan["before"]["system_prompt_sha256"],
                    "skills": plan["before"]["skills"],
                },
            },
            indent=1,
        )
        + "\n",
    )
    print(f"{out}: {len(calls)} call(s) restore {plan['agent']} to the backup of {backup['saved_at']}:")
    for c in calls:
        print("  " + c["tool"] + " " + ", ".join(f"{k}={v}" for k, v in c.items() if k != "tool"))
    if plan.get("created_skills"):
        print(
            f"  The new skills {plan['created_skills']} are detached but still exist: no MCP tool "
            "deletes a skill; delete them in the Launchpad UI if unwanted."
        )


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    role = dict(
        required=True,
        choices=ROLES,
        help="episode-observer, guideline-synthesizer, harness-proposer, or change-validator",
    )
    template = dict(required=True, help="a saved launchpad_get_template reply for the role's template")

    cn = sub.add_parser("connections", help="the LLM connection each of the four agents should use")
    cn.add_argument("--reply", required=True, help="a saved launchpad_list_llm_connections reply")

    s = sub.add_parser("create-spec", help="launchpad_create_agent arguments for one of the four agents")
    s.add_argument("--role", **role)
    s.add_argument(
        "--out", required=True, help="where to write the arguments (JSON); the prompt goes next to it"
    )
    s.add_argument("--template", **template)
    s.add_argument("--connection", help="the dedicated LLM connection's name")
    s.add_argument(
        "--connections", help="a saved launchpad_list_llm_connections reply, to fill in provider and model"
    )
    s.add_argument(
        "--timeout", type=int, default=MAX_TIMEOUT, help="run timeout in seconds, 1 to 900 (default 900)"
    )
    s.add_argument("--name", help="agent name, if the default is taken")
    s.add_argument("--description", help="agent description, instead of the one-line default")

    c = sub.add_parser("check", help="check a deployed agent's prompt and settings")
    c.add_argument("--role", **role)
    c.add_argument(
        "--agent", required=True, help="a saved launchpad_get_agent or launchpad_list_agents reply"
    )
    c.add_argument("--agent-name", help="which agent, when --agent is a launchpad_list_agents reply")
    c.add_argument("--template", **template)
    c.add_argument(
        "--timeout",
        type=int,
        default=MAX_TIMEOUT,
        help="the least run timeout to accept, in seconds (default 900)",
    )
    c.add_argument(
        "--min-max-tokens",
        type=int,
        default=32000,
        help="the least max tokens to accept (default 32000)",
    )
    c.add_argument(
        "--connections",
        help="a saved launchpad_list_llm_connections reply: the settings the agent takes from its connection",
    )

    si = sub.add_parser("smoke-input", help="write a tiny test input for one agent, encoded")
    si.add_argument("--role", **role)
    si.add_argument("--out", required=True, help="where to write the input")

    sc = sub.add_parser("smoke-check", help="check a test run's reply")
    sc.add_argument("--role", **role)
    sc.add_argument(
        "--reply", required=True, help="a saved launchpad_get_run_result reply, or the reply text"
    )

    o = sub.add_parser("outputs-spl", help="the search that returns runs' replies, to save to a file")
    o.add_argument(
        "--search-ids", nargs="+", required=True, help="search_id of each run, from launchpad_invoke_agent"
    )
    o.add_argument("--earliest", default="-24h", help="Splunk time to search from (default -24h)")

    co = sub.add_parser("collect", help="write each run's reply from the saved outputs-spl reply")
    co.add_argument("--reply", required=True, help="the saved reply of the outputs-spl search")
    co.add_argument(
        "--save",
        nargs="+",
        required=True,
        help="SID=FILE: where to write that run's reply (.json is parsed and decoded)",
    )
    co.add_argument(
        "--sent", nargs="*", help="SID=FILE: the prompt file sent for that run, to check it arrived unchanged"
    )

    t = sub.add_parser("target", help="write the target agent's files and a backup")
    t.add_argument(
        "--agent", required=True, help="a saved launchpad_get_agent or launchpad_list_agents reply"
    )
    t.add_argument("--agent-name", help="which agent, when --agent is a launchpad_list_agents reply")
    t.add_argument(
        "--skills",
        nargs="*",
        help="saved launchpad_get_skill or launchpad_list_skills replies, for its skills",
    )
    t.add_argument("--out", required=True, help="the target folder, usually target/")

    a = sub.add_parser("apply", help="apply approved changes to copies, and plan the update calls")
    a.add_argument("--target", required=True, help="the target folder written by target")
    a.add_argument("--proposal", required=True, help="the proposer's output, decoded")
    a.add_argument("--changes", nargs="+", required=True, help="the approved change IDs, such as C1 C2")
    a.add_argument("--out", required=True, help="folder for the changed files and plan.json, usually apply/")

    v = sub.add_parser("verify", help="after the update, check the agent holds exactly the plan")
    v.add_argument("--plan", required=True, help="apply/plan.json")
    v.add_argument(
        "--agent",
        required=True,
        help="a launchpad_get_agent or launchpad_list_agents reply saved after the update",
    )
    v.add_argument("--agent-name", help="which agent, when --agent is a list (default: the plan's agent)")
    v.add_argument(
        "--skills", nargs="*", help="launchpad_get_skill replies for the created or changed skills"
    )

    r = sub.add_parser("rollback", help="plan the calls that restore the backup")
    r.add_argument("--plan", required=True, help="apply/plan.json")

    args = ap.parse_args()
    {
        "connections": connections,
        "create-spec": create_spec,
        "check": check,
        "smoke-input": smoke_input,
        "smoke-check": smoke_check,
        "target": target,
        "outputs-spl": outputs_spl,
        "collect": collect,
        "apply": apply,
        "verify": verify,
        "rollback": rollback,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
