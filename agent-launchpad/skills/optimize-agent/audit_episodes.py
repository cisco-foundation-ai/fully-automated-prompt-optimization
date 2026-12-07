#!/usr/bin/env python3
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Turn a Splunk Agent Launchpad agent's run records into episode files, and episodes into Observer inputs.

Launchpad records every run in Splunk's _audit index (source=aiagent_processor,
sourcetype=ai_agent:response): one event when a run starts, one when it finishes or fails. Each event is
JSON with the run's prompt, response, tool calls (trace: name, arguments, status, error, but no results)
and human-approval fields (hitl_*). A session (session_id) is one conversation of one or more runs. One
session becomes one episode.

You run the searches with splunk_run_query and save each reply's JSON, exactly as returned, to a file.
This script writes the searches, and reads the saved replies.

    audit_episodes.py sessions-spl --agent NAME [--earliest T] [--latest T]
        Print the search that lists the agent's sessions. Save its reply as sessions.json.

    audit_episodes.py plan --agent NAME --sessions sessions.json --out audit/
                           [--max 100] [--page-bytes 200000] [--page-sessions 40] [--exclude FILE]
                           [--seed 0]
        Pick the sessions (all of them, or a sample of --max that keeps the rare kinds; --max 0 takes
        all), split them into pages small enough for one search reply, and write audit/plan.json and one
        search per page, audit/page-NN.spl.

    audit_episodes.py build --plan audit/plan.json --out episodes/ audit/page-*.json
        Build episodes/<session_id>.md from the saved page replies, plus episodes/index.json, and report
        anything missing or incomplete.

    audit_episodes.py observer-inputs --episodes episodes/ --header target/observer_header.md
                                      --out agent-inputs/ [--per-call 10] [--max-chars 90000]
                                      [--order time|kind]
        Write the Observer's inputs: up to --per-call episodes per call, each input under --max-chars so
        it fits in one invoke_agent call, as observer-NN.txt and, encoded for Launchpad,
        observer-NN.fw.txt. --order kind puts sessions of the same kind (failed, human decision,
        follow-ups, trigger) in the same calls; time is the default.
"""

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from launchpad_text import SWAP  # noqa: E402

BASE = 'search index=_audit source=aiagent_processor sourcetype=ai_agent:response "{agent}"'
AGENT_NAME = re.compile(r"^[A-Za-z0-9]{1,24}$")


def rows_of(path):
    """The result rows of a saved splunk_run_query reply: {"results": [...]} or a plain list."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("results", [])
    return data


def as_json(value):
    """Launchpad stores trace, hitl_* and skills as JSON text inside the event. Parse them when they are."""
    if isinstance(value, str) and value[:1] in "[{":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def epoch(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def time_range(args):
    return f" earliest={args.earliest}" + (f" latest={args.latest}" if args.latest else "")


# ---------------------------------------------------------------- sessions-spl


def sessions_spl(args):
    """Print a search that summarizes each of the agent's sessions.

    Per session: time span, runs, failures, decisions, size.
    """
    check_name(args.agent)
    print(
        BASE.format(agent=args.agent) + time_range(args) + "\n"
        '| eval agent=json_extract(_raw,"agent_name"), type=json_extract(_raw,"type"), '
        'session=json_extract(_raw,"session_id"), trigger=json_extract(_raw,"trigger"), '
        'schedule=json_extract(_raw,"schedule_name"), decision=json_extract(_raw,"hitl_input"), '
        "bytes=len(_raw)\n"
        f'| where agent="{args.agent}"\n'
        '| stats min(_time) as first max(_time) as last count(eval(type="run_started")) as started '
        'count(eval(type="run_finished")) as finished count(eval(type="run_failure")) as failed '
        "count(eval(isnotnull(decision))) as decisions sum(bytes) as bytes "
        "values(trigger) as trigger values(schedule) as schedule by session\n"
        "| sort 0 first"
    )


def check_name(agent):
    """Launchpad agent names are letters and digits, at most 24; anything else would break the search."""
    if not AGENT_NAME.match(agent):
        sys.exit(f"{agent!r} is not a Launchpad agent name (letters and digits, at most 24)")


# ---------------------------------------------------------------- plan


def runs_of(s):
    """How many runs a session summary row stands for."""
    return max(int(s.get("started") or 0), int(s.get("finished") or 0) + int(s.get("failed") or 0))


def kind_of(s):
    """What makes a session worth keeping in a sample: failures, human decisions, follow-up runs."""
    parts = []
    if int(s.get("failed") or 0):
        parts.append("failed")
    if int(s.get("decisions") or 0):
        parts.append("human decision")
    parts.append("several runs" if runs_of(s) > 1 else "one run")
    trigger = s.get("trigger")
    parts.append(", ".join(trigger) if isinstance(trigger, list) else str(trigger or "unknown trigger"))
    return "; ".join(parts)


def plan(args):
    """Pick the sessions, split them into pages of about equal size, and write one search per page."""
    check_name(args.agent)
    sessions = [s for s in rows_of(args.sessions) if s.get("session")]
    excluded = set()
    if args.exclude:
        text = Path(args.exclude).read_text(encoding="utf-8").strip()
        excluded = set(json.loads(text)) if text.startswith("[") else set(text.split())
    pool = [s for s in sessions if s["session"] not in excluded]
    if len(sessions) >= 1000:
        print(
            "warning: 1,000 sessions came back, the most one search returns; "
            "narrow the time range and plan again"
        )

    if not args.max or len(pool) <= args.max:
        chosen = pool
        how = f"all {len(pool)} sessions"
    else:
        # Keep the rare kinds: deal one session at a time from each kind, smallest kind first, until full.
        kinds = defaultdict(list)
        for s in pool:
            kinds[kind_of(s)].append(s)
        rng = random.Random(args.seed)
        for group in kinds.values():
            rng.shuffle(group)
        order = sorted(kinds, key=lambda k: len(kinds[k]))
        chosen = []
        while len(chosen) < args.max:
            for k in order:
                if kinds[k] and len(chosen) < args.max:
                    chosen.append(kinds[k].pop())
        how = f"{len(chosen)} of {len(pool)} sessions, dealt evenly across kinds (seed {args.seed})"
    chosen.sort(key=lambda s: epoch(s["first"]))

    # Pages of about equal size, none over the byte budget or --page-sessions: no small last page.
    # (Claude Code saves a large search reply to a file, which can be copied as is; a small one comes
    # back inline and has to be written out.)
    total = sum(int(s.get("bytes") or 0) for s in chosen)
    count = max(1, -(-total // args.page_bytes), -(-len(chosen) // args.page_sessions))
    while True:
        target = total / count
        pages, page, size = [], [], 0
        for s in chosen:
            b = int(s.get("bytes") or 0)
            if page and (
                size + b > args.page_bytes
                or len(page) >= args.page_sessions
                or (size >= target and len(pages) < count - 1)
            ):
                pages.append(page)
                page, size = [], 0
            page.append(s)
            size += b
        if page:
            pages.append(page)
        if len(pages) <= count or count >= len(chosen):
            break
        count += 1

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    plan_pages = []
    for n, page in enumerate(pages, 1):
        first = int(min(epoch(s["first"]) for s in page))
        last = int(max(epoch(s["last"]) for s in page)) + 1
        ids = ", ".join(f'"{s["session"]}"' for s in page)
        spl = (
            BASE.format(agent=args.agent) + f" earliest={first} latest={last}\n"
            '| eval agent=json_extract(_raw,"agent_name"), session=json_extract(_raw,"session_id")\n'
            f'| where agent="{args.agent}" AND in(session, {ids})\n'
            "| table _time _raw"
        )
        f = out / f"page-{n:02d}.spl"
        f.write_text(spl + "\n", encoding="utf-8")
        size = sum(int(s.get("bytes") or 0) for s in page)
        plan_pages.append(
            {
                "page": n,
                "spl": str(f),
                "save_as": str(out / f"page-{n:02d}.json"),
                "bytes": size,
                "sessions": [s["session"] for s in page],
            }
        )
        if size > 3 * args.page_bytes:
            print(f"warning: page {n} holds one session of {size:,} bytes; its reply may be cut off")
    plan_doc = {
        "agent": args.agent,
        "sessions_file": str(args.sessions),
        "sessions_found": len(sessions),
        "excluded": sorted(excluded & {s["session"] for s in sessions}),
        "selection": how,
        "selected": [
            {
                "session": s["session"],
                "first": iso(epoch(s["first"])),
                "runs": runs_of(s),
                "bytes": int(s.get("bytes") or 0),
                "kind": kind_of(s),
            }
            for s in chosen
        ],
        "pages": plan_pages,
    }
    (out / "plan.json").write_text(
        json.dumps(plan_doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"{how}; {len(pages)} page(s) -> {out / 'plan.json'}")
    for p in plan_pages:
        print(
            f"  page {p['page']:2d}: {len(p['sessions']):3d} sessions, {p['bytes']:>9,} bytes  "
            f"{p['spl']} -> {p['save_as']}"
        )


# ---------------------------------------------------------------- build


def event_of(row):
    """The Launchpad event in a search result row.

    Parsed from _raw, or the row itself if it holds the fields.
    """
    raw = row.get("_raw")
    if raw is None:
        return dict(row)
    try:
        return json.loads(raw)
    except ValueError:
        return {"_unreadable": raw[:200], "_time": row.get("_time")}


def call_line(call):
    """One line per tool call: name, arguments, and status or error."""
    args = call.get("arguments", call.get("tool_arguments"))
    text = f"- {call.get('name') or call.get('tool_name')} {json.dumps(args, ensure_ascii=False)}"
    status = call.get("tool_call_status")
    if status:
        text += f": {status}"
    if call.get("error"):
        text += f", error: {call['error']}"
    return text


def render(agent, session, events):
    """Write one session as an episode: each run's input, tool calls, approvals, and reply, in time order.
    Returns the text, and counts of runs, failures, decisions, tool calls, and unfinished runs."""
    runs = defaultdict(dict)
    for e in events:
        # request_id is shared by a run's start and finish events; search_id is the fallback
        runs[e.get("request_id") or e.get("search_id") or id(e)][e.get("type", "unknown")] = e

    def start_of(run):
        e = (
            run.get("run_started")
            or run.get("run_finished")
            or run.get("run_failure")
            or next(iter(run.values()))
        )
        return epoch(e.get("_time") or 0) if e.get("_time") else 0

    ordered = sorted(runs.values(), key=start_of)
    triggers = sorted({str(e.get("trigger")) for e in events if e.get("trigger")})
    schedules = sorted({str(e.get("schedule_name")) for e in events if e.get("schedule_name")})
    skills = sorted({s for e in events for s in (as_json(e.get("skills")) or []) if isinstance(s, str)})
    lines = [
        f"Launchpad agent: {agent}",
        f"Session: {session}",
        "Trigger: "
        + (", ".join(triggers) or "unknown")
        + (f" (schedule: {', '.join(schedules)})" if schedules else ""),
    ]
    if skills:
        lines.append("Skills attached: " + ", ".join(skills))
    lines.append(f"Runs: {len(ordered)}")
    lines.append("")
    facts = {"runs": len(ordered), "failed": 0, "decisions": 0, "tool_calls": 0, "incomplete": 0}
    previous_prompt, names = None, {}
    for n, run in enumerate(ordered, 1):
        start, end, fail = run.get("run_started"), run.get("run_finished"), run.get("run_failure")
        main = end or fail or start
        when = (start or main).get("_time", "")
        for c in (as_json((end or fail or start or {}).get("trace")) or []) + (
            as_json((end or {}).get("hitl_pending")) or []
        ):
            if isinstance(c, dict) and c.get("tool_call_id"):
                names[c["tool_call_id"]] = c.get("name") or c.get("tool_name")
        decision = as_json((end or fail or {}).get("hitl_input"))
        if decision:
            facts["decisions"] += 1
            lines.append(f"[{when}] run {n}, human decision on the pending tool calls:")
            for d in decision.get("decisions", []) if isinstance(decision, dict) else []:
                call = d.get("tool_call_id")
                verdict = "approved" if d.get("approved") else "denied"
                lines.append(f"- {names.get(call, 'tool call')} ({call}): {verdict}")
            if not isinstance(decision, dict):
                lines.append(str(decision))
            lines.append("")
        prompt = (start or main).get("prompt")
        if prompt is not None:
            if decision and prompt == previous_prompt:
                lines += [f"[{when}] run {n}: resumes the same input after the decision", ""]
            else:
                lines += [f"[{when}] run {n}, input:", str(prompt), ""]
            previous_prompt = prompt
        trace = as_json((end or fail or {}).get("trace"))
        if isinstance(trace, list) and trace:
            facts["tool_calls"] += len(trace)
            lines.append(f"[{main.get('_time', when)}] run {n}, tool calls (results are not recorded):")
            lines += [call_line(c) for c in trace]
            lines.append("")
        pending = as_json((end or {}).get("hitl_pending"))
        if isinstance(pending, list) and pending:
            lines.append(f"[{main.get('_time', when)}] run {n}, waiting for human approval of:")
            lines += [call_line(c) + (f" (connection {c['mcp']})" if c.get("mcp") else "") for c in pending]
            lines.append("")
        if fail:
            facts["failed"] += 1
            lines += [
                f"[{fail.get('_time', when)}] run {n} failed:",
                str(fail.get("response") or fail.get("error") or "(no error text)"),
                "",
            ]
        elif end:
            reply = end.get("response")
            lines += [
                f"[{end.get('_time', when)}] run {n}, agent:",
                str(reply)
                if reply not in (None, "")
                else "(no reply text" + (": waiting for human approval)" if pending else ")"),
                "",
            ]
        else:
            facts["incomplete"] += 1
            lines += [f"run {n}: no finish record (still running, or the record was lost)", ""]
    return "\n".join(lines).rstrip() + "\n", facts


def build(args):
    """Build one episode file per planned session, and report sessions missing from the page replies."""
    plan_doc = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    agent = plan_doc["agent"]
    wanted = {s["session"]: s for s in plan_doc["selected"]}
    by_session, unreadable, extra = defaultdict(list), 0, set()
    for f in args.pages:
        for row in rows_of(f):
            e = event_of(row)
            if "_unreadable" in e:
                unreadable += 1
                continue
            e.setdefault("_time", row.get("_time"))
            sid = e.get("session_id")
            if e.get("agent_name") != agent:
                continue
            if sid not in wanted:
                extra.add(sid)
                continue
            by_session[sid].append(e)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    index, short = {}, []
    for sid in wanted:
        if sid not in by_session:
            continue
        text, facts = render(agent, sid, by_session[sid])
        if re.search(r"[^A-Za-z0-9_.-]", sid):
            sys.exit(f"unexpected session ID {sid!r}")
        (out / f"{sid}.md").write_text(text, encoding="utf-8")
        index[sid] = dict(facts, file=f"{sid}.md", first=wanted[sid]["first"], kind=wanted[sid]["kind"])
        if facts["runs"] < wanted[sid]["runs"]:
            short.append(f"{sid}: {facts['runs']} runs found, {wanted[sid]['runs']} expected")
    (out / "index.json").write_text(json.dumps(index, indent=1) + "\n", encoding="utf-8")
    missing = [s for s in wanted if s not in by_session]
    calls = sum(f["tool_calls"] for f in index.values())
    decisions = sum(f["decisions"] for f in index.values())
    failed = sum(f["failed"] for f in index.values())
    print(
        f"{len(index)} episodes -> {out}/ ({calls} tool calls, {decisions} human decisions, "
        f"{failed} failed runs)"
    )
    for label, items in (
        ("missing (not in any page reply: rerun its page)", missing),
        ("fewer runs than expected", short),
        ("incomplete runs", [s for s, f in index.items() if f["incomplete"]]),
    ):
        if items:
            print(f"{len(items)} {label}: " + ", ".join(items[:8]) + (" ..." if len(items) > 8 else ""))
    if unreadable:
        print(f"{unreadable} events could not be read as JSON (cut off?)")
    if extra:
        print(f"{len(extra)} sessions in the replies were not in the plan, and were left out")


# ---------------------------------------------------------------- observer-inputs


def observer_inputs(args):
    """Group the episodes into Observer inputs under the size limit; write each plain and encoded."""
    folder = Path(args.episodes)
    index = json.loads((folder / "index.json").read_text(encoding="utf-8"))
    header = Path(args.header).read_text(encoding="utf-8").rstrip() + "\n"
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    key = (
        (lambda kv: (kv[1].get("kind", ""), kv[1]["first"]))
        if args.order == "kind"
        else (lambda kv: kv[1]["first"])
    )
    episodes = [
        (sid, (folder / f["file"]).read_text(encoding="utf-8")) for sid, f in sorted(index.items(), key=key)
    ]
    if args.per_call > 10:
        print(
            "note: the Observer's prompt analyzes about 10 episodes per call and lists the rest under "
            f"not_analyzed; to send {args.per_call}, raise that limit in the Observer's prompt first"
        )
    batches, batch = [], []
    for sid, text in episodes:
        block = f'<episode id="{sid}">\n{text.rstrip()}\n</episode>\n'
        if batch and (
            len(batch) >= args.per_call or len(header) + sum(map(len, batch)) + len(block) > args.max_chars
        ):
            batches.append(batch)
            batch = []
        batch.append(block)
    if batch:
        batches.append(batch)
    for n, batch in enumerate(batches, 1):
        text = header + "".join(batch)
        if any(c in text for c in SWAP.values()):
            sys.exit(
                f"batch {n} already contains ＂, ｛, ｝ or ＼: the Launchpad encoding would not be reversible"
            )
        encoded = text
        for plain, look_alike in SWAP.items():
            encoded = encoded.replace(plain, look_alike)
        (out / f"observer-{n:02d}.txt").write_text(text, encoding="utf-8")
        (out / f"observer-{n:02d}.fw.txt").write_text(encoded, encoding="utf-8")
        note = "  TOO BIG for one call: split this episode" if len(encoded) > args.max_chars else ""
        print(f"observer-{n:02d}: {len(batch)} episodes, {len(encoded):,} characters{note}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sessions-spl", help="print the search that lists the agent's sessions")
    s.add_argument("--agent", required=True, help="the target agent's Launchpad name")
    s.add_argument(
        "--earliest", default="-30d", help="Splunk time: an epoch, or relative like -7d (default -30d)"
    )
    s.add_argument("--latest", help="Splunk time (default: now)")

    p = sub.add_parser("plan", help="pick the sessions and write one search per page")
    p.add_argument("--agent", required=True, help="the target agent's Launchpad name")
    p.add_argument("--sessions", required=True, help="the saved reply of the sessions-spl search")
    p.add_argument("--out", required=True, help="folder for plan.json and page-NN.spl")
    p.add_argument("--max", type=int, default=100, help="most sessions to keep (default 100; 0 = all)")
    p.add_argument(
        "--page-bytes", type=int, default=200000, help="most bytes of records per page (default 200000)"
    )
    p.add_argument("--page-sessions", type=int, default=40, help="most sessions per page (default 40)")
    p.add_argument("--exclude", help="session IDs to leave out: a JSON list, or one per line")
    p.add_argument(
        "--seed", type=int, default=0, help="seed for the sample, when there are more than --max (default 0)"
    )

    b = sub.add_parser("build", help="build the episodes from the saved page replies")
    b.add_argument("--plan", required=True, help="audit/plan.json")
    b.add_argument("--out", required=True, help="folder for the episodes and index.json")
    b.add_argument("pages", nargs="+", help="the saved page replies, audit/page-NN.json")

    o = sub.add_parser(
        "observer-inputs", help="write the Observer's inputs, in calls of up to --per-call episodes"
    )
    o.add_argument("--episodes", required=True, help="the episodes folder, with index.json")
    o.add_argument("--header", required=True, help="the <target_agent> block: target/observer_header.md")
    o.add_argument("--out", required=True, help="folder for observer-NN.txt and observer-NN.fw.txt")
    o.add_argument(
        "--per-call",
        type=int,
        default=10,
        help="most episodes per call (default 10; the Observer's prompt handles about 10)",
    )
    o.add_argument(
        "--max-chars",
        type=int,
        default=90000,
        help="most characters per input (default 90000; one call carries about 104000)",
    )
    o.add_argument(
        "--order",
        choices=("time", "kind"),
        default="time",
        help="time, or kind to put similar sessions together (default time)",
    )

    args = ap.parse_args()
    {"sessions-spl": sessions_spl, "plan": plan, "build": build, "observer-inputs": observer_inputs}[
        args.cmd
    ](args)


if __name__ == "__main__":
    main()
