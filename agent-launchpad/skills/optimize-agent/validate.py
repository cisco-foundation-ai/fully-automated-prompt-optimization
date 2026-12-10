#!/usr/bin/env python3
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""The mechanical parts of validating agent optimization changes.

Pick the cases, pair the replays for blind judging, and compute the verdicts.

    validate.py pick    --proposal P --catalog C --observations O [O ...] --episodes DIR --out DIR
    validate.py pair    --dir DIR [--per-batch 4] [--max-chars 80000] [--seed N]
    validate.py judge-input --dir DIR --batch NN
    validate.py verdict --dir DIR

pick     Writes DIR/cases.json. For each change: up to 3 `fix` episodes (behind failure or improvement
         lessons of its guidelines) and up to 2 `keep` episodes (behind success lessons), shortest first,
         plus the proposal's test cases. Also writes each case's replay input, DIR/inputs/<case>.md and its
         encoded .fw.txt. A real case is cut at the turn its lessons judge: the turn whose reply holds one
         of their evidence quotes, or the reply just before a user message that holds one (the first turn
         if none matches). The input is the earlier conversation, then that turn's user message; the turn
         is recorded in the case. An episode not written by audit_episodes.py build is listed for cutting
         by hand.
pair     Run after the replays exist in DIR/replays/: <case>.current.md and <case>.changed.md, or repeats
         numbered <case>.current.<N>.md and <case>.changed.<N>.md, paired by N. Labels each pair A and B
         at random, and writes batches of up to --per-batch changes and about --max-chars characters:
         DIR/batch-<NN>.json (what the judge reads), DIR/changes-<NN>.json and DIR/guidelines-<NN>.json
         (slices of the proposal and catalog, copied unchanged). The labels go to DIR/key.json, which the
         judge never sees. A changed replay whose <reply>.skills.json (written by launchpad_agent.py
         collect) shows that it didn't load the change's skill ran the current version, so it isn't
         sent to the judge.
judge-input  Writes the Change Validator's input for batch NN, DIR/judge-input-<NN>.txt, from the
         batch's three files and the files they name, plus DIR/judge-input-<NN>.fw.txt, encoded for
         Launchpad's invoke_agent. JSON is compact. A real case says which turn was replayed. A reply that
         names the change's skill would tell the judge which reply has the change, so the name is replaced
         with "the instructions".
verdict  Reads DIR/judgments-<NN>.json, unblinds them with key.json, applies the pass rule below, and
         writes DIR/verdicts.json and DIR/verdicts.md.

Test cases come from the proposal's `how_to_check.test_cases`, each naming its `changes`; a
`how_to_check.test_conversations` list naming `cards` is read the same way.

The pass rule, per change:
  - each judged pair is `improved` when the judge prefers the reply with the change, `worse` when it
    prefers the current one, `same`, or `not_testable` (the judge couldn't tell, or the current replay
    of a fix or keep case didn't reproduce the recorded reply). When the changed replay didn't load the
    change's skill, both replies ran the current version: the pair is `not_testable` for a fix or keep
    case (the cut may come before the skill applies) and `same` for a test case (the skill didn't act);
  - a case with repeats takes the result most of its testable pairs got, and needs at least 2 testable
    pairs; a tie is `same`;
  - protected cases are keep cases and test cases where the change must not fire; acting cases are fix
    cases and test cases where it should;
  - fail          if any protected case is worse;
  - inconclusive  if fewer than 2 acting cases are testable;
  - fail          if more than one acting case is worse, or if worse cases are at least as many as
                  improved ones;
  - pass          if at least half of the testable acting cases are improved and none is worse;
  - review        if at least half are improved and one is worse: show that case to the user;
  - fail          otherwise: the change doesn't help enough.
"""

import argparse
import json
import os
import random
import re
import sys
from collections import OrderedDict
from pathlib import Path


def rel(path):
    """A path relative to the working directory, so records hold no absolute paths.

    Run these commands from the run folder.
    """
    return os.path.relpath(Path(path).resolve())


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save(path, data):
    Path(path).write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def tests_for(proposal, change):
    """The proposal's made-up test cases that name this change (directly, or through its card)."""
    checks = proposal.get("how_to_check", {})
    card = change["file"].split(":", 1)[1] if change.get("file", "").startswith("card:") else None
    out = []
    for t in checks.get("test_cases", []):
        if change["id"] in t.get("changes", []):
            out.append(
                {
                    "message": t.get("situation", ""),
                    "expected": t.get("expected_behavior", ""),
                    "fires": t.get("fires", "yes"),
                }
            )
    for t in checks.get("test_conversations", []):
        if card and card in t.get("cards", []):
            out.append(
                {
                    "message": t.get("user_message", ""),
                    "expected": t.get("expected_behavior", ""),
                    "fires": t.get("fires", "yes"),
                }
            )
    return out


HEADER = re.compile(r"^\[[^\]]*\] run (\d+)\b[,:]?\s*(.*)$")


def turns(text):
    """An episode written by audit_episodes.py build, as (run, kind, text) blocks in order.

    kind is input, agent, tools or other; a Later: line (an outcome added by hand) is kind later.
    """
    blocks = []
    for line in text.splitlines():
        m = HEADER.match(line)
        if m:
            rest = m.group(2)
            kinds = {"input": "input", "agent": "agent", "tool calls": "tools"}
            kind = next((k for prefix, k in kinds.items() if rest.startswith(prefix)), "other")
            blocks.append([int(m.group(1)), kind, []])
        elif line.startswith("Later:"):
            blocks.append([None, "later", [line]])
        elif blocks:
            blocks[-1][2].append(line)
    return [(r, k, "\n".join(b).strip()) for r, k, b in blocks]


def decision_turn(blocks, quotes):
    """The earliest turn the quotes judge: a quote in a reply or its tool calls judges that turn, and a
    quote in a user message judges the reply before it. The first turn if no quote is found."""
    flat = [(r, k, " ".join(b.split())) for r, k, b in blocks]
    found = []
    for q in (" ".join(q.split()) for q in quotes):
        hit = next((i for i, (r, _, b) in enumerate(flat) if r is not None and len(q) >= 8 and q in b), None)
        if hit is None:
            continue
        r, k, _ = flat[hit]
        if k == "input":
            earlier = [x for x, kind, _ in flat[:hit] if kind == "agent" and x is not None and x < r]
            found.append(earlier[-1] if earlier else r)
        else:
            found.append(r)
    runs = sorted({r for r, k, _ in blocks if k == "input"})
    return min(found) if found else (runs[0] if runs else None)


def cut_at(blocks, run):
    """What the agent had when it wrote that turn's reply: the earlier turns, then that turn's input."""
    inputs = {r: b for r, k, b in blocks if k == "input"}
    replies = {r: b for r, k, b in blocks if k == "agent"}
    if run not in inputs:
        return None
    earlier = [r for r in sorted(inputs) if r < run]
    if not earlier:
        return inputs[run]
    parts = ["Earlier in this conversation:", ""]
    for r in earlier:
        parts += [
            f"User: {inputs[r]}",
            "",
            f"You: {replies.get(r, '(this run failed before you replied)')}",
            "",
        ]
    return "\n".join(parts + ["The user's new message:", "", inputs[run]])


def write_input(folder, case, text):
    """Write a case's replay input and its copy encoded for Launchpad's invoke_agent."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from launchpad_text import SWAP

    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case}.md").write_text(text.rstrip() + "\n", encoding="utf-8")
    if any(ch in text for ch in SWAP.values()):
        return False
    encoded = text.rstrip() + "\n"
    for ch, look_alike in SWAP.items():
        encoded = encoded.replace(ch, look_alike)
    (folder / f"{case}.fw.txt").write_text(encoded, encoding="utf-8")
    return True


def pick(a):
    proposal, catalog = load(a.proposal), load(a.catalog)
    guidelines = {g["id"]: g for g in catalog.get("guidelines", [])}
    lesson_type, lesson_quotes = {}, {}
    for path in a.observations:
        for ep in load(path).get("episodes", []):
            for lesson in ep.get("lessons", []):
                lesson_type[lesson["id"]] = lesson.get("type")
                lesson_quotes[lesson["id"]] = [
                    q if isinstance(q, str) else q.get("quote", "")
                    for q in lesson.get("evidence", [])
                    if isinstance(q, str) or q.get("source") != "agent_instructions"
                ]
    episodes = Path(a.episodes)

    def find(ep_id):
        hits = sorted(p for p in episodes.glob(ep_id + ".*") if p.is_file()) or (
            [episodes / ep_id] if (episodes / ep_id).is_file() else []
        )
        return hits[0] if hits else None

    out = Path(a.out)
    cases, report, by_hand, unencoded = [], [], [], []
    for change in proposal.get("changes", []):
        fix, keep = OrderedDict(), OrderedDict()
        for g in change.get("guidelines", []):
            for lid in guidelines.get(g, {}).get("evidence", {}).get("lessons", []):
                ep_id, kind = (
                    lid.split(":")[0],
                    {"failure": "fix", "improvement": "fix", "success": "keep"}.get(lesson_type.get(lid)),
                )
                path = find(ep_id) if kind else None
                if path and ep_id not in fix and ep_id not in keep:
                    (fix if kind == "fix" else keep)[ep_id] = path
        chosen = [("fix", e, p) for e, p in sorted(fix.items(), key=lambda x: x[1].stat().st_size)[: a.fix]]
        chosen += [
            ("keep", e, p) for e, p in sorted(keep.items(), key=lambda x: x[1].stat().st_size)[: a.keep]
        ]
        n = 0
        for kind, ep_id, path in chosen:
            n += 1
            case = {"case": f"{change['id']}-{n}", "change": change["id"], "kind": kind, "episode": rel(path)}
            wanted = ("failure", "improvement") if kind == "fix" else ("success",)
            quotes = [
                q
                for g in change.get("guidelines", [])
                for lid in guidelines.get(g, {}).get("evidence", {}).get("lessons", [])
                if lid.split(":")[0] == ep_id and lesson_type.get(lid) in wanted
                for q in lesson_quotes.get(lid, [])
            ]
            blocks = turns(path.read_text(encoding="utf-8"))
            run = decision_turn(blocks, quotes)
            text = cut_at(blocks, run) if run is not None else None
            if text is None:
                by_hand.append(case["case"])
            else:
                case["turn"] = run
                if not write_input(out / "inputs", case["case"], text):
                    unencoded.append(case["case"])
            cases.append(case)
        for t in tests_for(proposal, change):
            n += 1
            if not write_input(out / "inputs", f"{change['id']}-{n}", t["message"]):
                unencoded.append(f"{change['id']}-{n}")
            cases.append(
                {
                    "case": f"{change['id']}-{n}",
                    "change": change["id"],
                    "kind": "test",
                    "fires": t["fires"],
                    "message": t["message"],
                    "expected": t["expected"],
                }
            )
        report.append(
            (
                change["id"],
                change.get("file", ""),
                sum(k == "fix" for k, *_ in chosen),
                sum(k == "keep" for k, *_ in chosen),
                len(tests_for(proposal, change)),
            )
        )
    out.mkdir(parents=True, exist_ok=True)
    save(out / "cases.json", {"proposal": rel(a.proposal), "catalog": rel(a.catalog), "cases": cases})
    print(f"{len(cases)} cases for {len(report)} changes -> {out / 'cases.json'}, inputs in {out / 'inputs'}")
    for cid, f, nf, nk, nt in report:
        print(
            f"  {cid:<5} {f:<55} fix {nf}  keep {nk}  test {nt}"
            + ("   (built only from facts, or no cases: likely inconclusive)" if nf + nt == 0 else "")
        )
    later = [f"{c['case']} at turn {c['turn']}" for c in cases if c.get("turn", 1) > 1]
    if later:
        print(f"  cut after the first turn: {', '.join(later)}")
    if by_hand:
        print(f"  not in audit_episodes.py's format, so cut by hand: {', '.join(by_hand)}")
    if unencoded:
        print(f"  already contain look-alike characters, so no .fw.txt was written: {', '.join(unencoded)}")


def replay_pairs(d, case):
    """A case's (repeat, current, changed) replay files: one unnumbered pair, or repeats paired by N."""
    folder = d / "replays"
    cur, chg = folder / f"{case}.current.md", folder / f"{case}.changed.md"
    if cur.is_file() and chg.is_file():
        return [(None, cur, chg)]
    pairs = []
    for c in folder.glob(f"{case}.current.*.md"):
        n = c.name[len(f"{case}.current.") : -len(".md")]
        if n.isdigit() and (folder / f"{case}.changed.{n}.md").is_file():
            pairs.append((int(n), c, folder / f"{case}.changed.{n}.md"))
    return sorted(pairs)


def skill_not_loaded(change, changed_reply):
    """Whether the changed replay ran without the change's skill, per the .skills.json collect wrote."""
    f = change.get("file", "")
    record = Path(str(changed_reply) + ".skills.json")
    if not f.startswith("skill:") or not record.is_file():
        return False
    return f.split(":", 1)[1] not in (load(record) or [])


def pair(a):
    d = Path(a.dir)
    data = load(d / "cases.json")
    proposal, catalog = load(data["proposal"]), load(data["catalog"])
    by_id = {c["id"]: c for c in proposal.get("changes", [])}
    guidelines = {g["id"]: g for g in catalog.get("guidelines", [])}
    facts = {k["id"]: k for k in catalog.get("facts", [])}
    rng = random.Random(a.seed)
    key, missing, unloaded, ready = {}, [], [], OrderedDict()

    def compact(data):
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def slices(changes):
        cs = [by_id[c] for c in changes]
        gids = {g for c in cs for g in c.get("guidelines", [])}
        fids = {k for c in cs for k in c.get("facts", [])} | {
            k for g in gids for k in guidelines.get(g, {}).get("facts", [])
        }
        return (
            {"schema": proposal.get("schema"), "changes": cs},
            {
                "schema": catalog.get("schema"),
                "guidelines": [guidelines[g] for g in sorted(gids) if g in guidelines],
                "facts": [facts[k] for k in sorted(fids) if k in facts],
            },
        )

    for c in data["cases"]:
        pairs = replay_pairs(d, c["case"])
        if not pairs:
            missing.append(c["case"])
            continue
        for n, cur, chg in pairs:
            pid = c["case"] if n is None else f"{c['case']}#{n}"
            a_is_changed = rng.random() < 0.5
            key[pid] = {
                "case": c["case"],
                "repeat": n,
                "change": c["change"],
                "kind": c["kind"],
                "fires": c.get("fires"),
                "A": "changed" if a_is_changed else "current",
                "B": "current" if a_is_changed else "changed",
            }
            if skill_not_loaded(by_id[c["change"]], chg):
                key[pid]["unloaded"] = True  # both replies ran the current version: nothing to judge
                unloaded.append(pid)
                continue
            entry = {"case": pid, "change": c["change"], "kind": c["kind"]}
            if c["kind"] == "test":
                entry.update(
                    {"fires": c.get("fires", "yes"), "message": c["message"], "expected": c["expected"]}
                )
                size = len(c["message"]) + len(c["expected"])
            else:
                entry["conversation"] = c["episode"]
                if c.get("turn"):
                    entry["turn"] = c["turn"]
                size = len(Path(c["episode"]).read_text(encoding="utf-8"))
            entry["reply_a"], entry["reply_b"] = (
                rel(chg if a_is_changed else cur),
                rel(cur if a_is_changed else chg),
            )
            size += sum(len(Path(p).read_text(encoding="utf-8")) for p in (cur, chg)) + 300
            ready.setdefault(c["change"], []).append((entry, size))

    # Batches of up to --per-batch changes, each under about --max-chars: a large change spans batches.
    overhead = {ch: sum(len(compact(x)) for x in slices([ch])) for ch in ready}
    batches, batch, size = [], [], 0
    for ch, entries in ready.items():
        for entry, n_chars in entries:
            new_change = not batch or batch[-1][0] != ch
            add = n_chars + (overhead[ch] if new_change else 0)
            if batch and (size + add > a.max_chars or (new_change and len(batch) >= a.per_batch)):
                batches.append(batch)
                batch, size, new_change, add = [], 0, True, n_chars + overhead[ch]
            if new_change:
                batch.append((ch, []))
            batch[-1][1].append(entry)
            size += add
    if batch:
        batches.append(batch)
    for n, batch in enumerate(batches, 1):
        changes_slice, guidelines_slice = slices([ch for ch, _ in batch])
        save(d / f"batch-{n:02d}.json", {"cases": [e for _, entries in batch for e in entries]})
        save(d / f"changes-{n:02d}.json", changes_slice)
        save(d / f"guidelines-{n:02d}.json", guidelines_slice)
    save(d / "key.json", key)
    print(f"{len(key)} pairs in {len(batches)} batches -> {d}/batch-NN.json (labels in key.json)")
    if unloaded:
        print(
            f"  {len(unloaded)} pairs not judged, the changed replay didn't load its skill: "
            + ", ".join(unloaded)
        )
    if missing:
        print(
            f"  {len(missing)} cases skipped, replays missing: {', '.join(missing[:12])}"
            f"{' ...' if len(missing) > 12 else ''}"
        )


def judge_input(a):
    """Build one batch's Change Validator input: <changes>, <guidelines>, then each case and its replies."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from launchpad_text import SWAP

    d, n = Path(a.dir), f"{int(a.batch):02d}"

    def compact(path):
        return json.dumps(load(path), ensure_ascii=False, separators=(",", ":"))

    def text(path):
        return Path(path).read_text(encoding="utf-8").strip()

    skills = {
        c["id"]: c["file"].split(":", 1)[1]
        for c in load(d / f"changes-{n}.json").get("changes", [])
        if c.get("file", "").startswith("skill:")
    }
    removed = 0

    def reply(path, change):
        """A reply with the change's skill name replaced, so it can't tell the judge which reply has it."""
        nonlocal removed
        body = text(path)
        if change in skills:
            name = re.escape(skills[change])
            body, k = re.subn(
                rf"(?:\bthe\s+)?[`'\"]?{name}[`'\"]?(?:\s+skill\b)?", "the instructions", body, flags=re.I
            )
            removed += k
        return body

    parts = [
        f"<changes>\n{compact(d / f'changes-{n}.json')}\n</changes>",
        f"<guidelines>\n{compact(d / f'guidelines-{n}.json')}\n</guidelines>",
        "<cases>",
    ]
    for c in load(d / f"batch-{n}.json")["cases"]:
        if c["kind"] == "test":
            parts += [
                f'<case id="{c["case"]}" change="{c["change"]}" kind="test" fires="{c.get("fires", "yes")}">',
                f"<situation>\n{c['message'].strip()}\n</situation>",
                f"<expected>\n{c['expected'].strip()}\n</expected>",
            ]
        else:
            turn = f' turn="{c["turn"]}"' if c.get("turn") else ""
            parts += [
                f'<case id="{c["case"]}" change="{c["change"]}" kind="{c["kind"]}"{turn}>',
                f"<episode>\n{text(c['conversation'])}\n</episode>",
            ]
        parts += [
            f"<reply_a>\n{reply(c['reply_a'], c['change'])}\n</reply_a>",
            f"<reply_b>\n{reply(c['reply_b'], c['change'])}\n</reply_b>",
            "</case>",
        ]
    plain = "\n".join(parts + ["</cases>"]) + "\n"
    if any(ch in plain for ch in SWAP.values()):
        sys.exit(
            "the batch already contains look-alike characters: the Launchpad encoding would not be reversible"
        )
    encoded = plain
    for ch, look_alike in SWAP.items():
        encoded = encoded.replace(ch, look_alike)
    out = d / f"judge-input-{n}.txt"
    out.write_text(plain, encoding="utf-8")
    out.with_name(f"judge-input-{n}.fw.txt").write_text(encoded, encoding="utf-8")
    print(
        f"{rel(out)} and judge-input-{n}.fw.txt ({len(encoded):,} characters): "
        "send the .fw.txt to the Change Validator"
    )
    if removed:
        print(f"  replaced {removed} mention(s) of a change's skill name in the replies")


RESULTS = ("improved", "same", "worse", "not_testable")


def pair_result(k, j):
    """One judged pair's result for the change, and a note on why it can't count, if it can't."""
    if k.get("unloaded"):
        if k["kind"] in ("fix", "keep"):
            return "not_testable", "the changed replay didn't load the skill, so this cut can't test it"
        return "same", "the changed replay didn't load the skill, so both replies ran the current version"
    if j is None:
        return "not_testable", "not judged"
    cur, chg = ("A" if k["A"] == "current" else "B"), ("A" if k["A"] == "changed" else "B")
    if k["kind"] in ("fix", "keep") and j.get("matches_recorded") not in (cur, "both"):
        return "not_testable", "the current replay didn't reproduce the recorded reply"
    return {chg: "improved", cur: "worse", "same": "same"}.get(j.get("better"), "not_testable"), ""


def case_result(pairs):
    """A case's result from its pairs: what most testable pairs got, `same` on a tie. With repeats, a case
    needs at least 2 testable pairs: one judgment alone is too noisy to decide it."""
    votes = [p["result"] for p in pairs if p["result"] != "not_testable"]
    if not votes or (len(pairs) > 1 and len(votes) < 2):
        return "not_testable"
    top = max(votes.count(r) for r in set(votes))
    winners = [r for r in ("improved", "same", "worse") if votes.count(r) == top]
    return winners[0] if len(winners) == 1 else "same"


def rule(cases):
    """The pass rule (see the module docstring). Returns the verdict and the reason for it."""
    protected = [c for c in cases if c["kind"] == "keep" or (c["kind"] == "test" and c["fires"] == "no")]
    acting = [c for c in cases if c not in protected and c["result"] != "not_testable"]
    improved = sum(c["result"] == "improved" for c in acting)
    worse = sum(c["result"] == "worse" for c in acting)
    if any(c["result"] == "worse" for c in protected):
        return "fail", "a case it must not change got worse"
    if len(acting) < 2:
        return "inconclusive", f"only {len(acting)} testable case(s) where it should act"
    if worse > 1 or (worse and worse >= improved):
        return "fail", f"{worse} worse against {improved} improved"
    if 2 * improved >= len(acting):
        if worse:
            return (
                "review",
                f"{improved} of {len(acting)} improved, but one got worse: check it before applying",
            )
        return "pass", f"{improved} of {len(acting)} improved, none worse"
    return "fail", f"only {improved} of {len(acting)} improved"


def verdict(a):
    d = Path(a.dir)
    key = load(d / "key.json")
    proposal = load(load(d / "cases.json")["proposal"])
    files = {c["id"]: c.get("file", "") for c in proposal.get("changes", [])}
    judged, notes = {}, {}
    for path in sorted(d.glob("judgments-*.json")):
        j = load(path)
        judged.update({c["case"]: c for c in j.get("cases", [])})
        notes.update({c["change"]: c for c in j.get("changes", [])})
    grouped = OrderedDict()
    for pid, k in key.items():
        result, note = pair_result(k, judged.get(pid))
        case = grouped.setdefault(k["change"], OrderedDict()).setdefault(
            k.get("case", pid), {"kind": k["kind"], "fires": k.get("fires"), "pairs": []}
        )
        case["pairs"].append(
            {"pair": pid, "result": result, "why": (judged.get(pid) or {}).get("why", ""), "note": note}
        )
    out, rows = [], []
    for change, by_case in grouped.items():
        cases = []
        for name, c in by_case.items():
            result = case_result(c["pairs"])
            agree = [p for p in c["pairs"] if p["result"] == result] or c["pairs"]
            tally = f"{len(agree)} of {len(c['pairs'])} pairs" if len(c["pairs"]) > 1 else ""
            cases.append(
                {
                    "case": name,
                    "kind": c["kind"],
                    "fires": c["fires"],
                    "result": result,
                    "why": agree[0]["why"],
                    "note": "; ".join(x for x in [tally, agree[0]["note"]] if x),
                    "pairs": c["pairs"],
                }
            )
        v, reason = rule(cases)
        counts = {r: sum(c["result"] == r for c in cases) for r in RESULTS}
        n = notes.get(change, {})
        out.append(
            {
                "change": change,
                "file": files.get(change, ""),
                "verdict": v,
                "reason": reason,
                "counts": counts,
                "cases": cases,
                "static_issues": n.get("static_issues", []),
                "revision_needed": n.get("revision_needed", ""),
            }
        )
        rows.append(
            f"| {change} | `{files.get(change, '')}` | **{v}** | {counts['improved']} | {counts['same']} "
            f"| {counts['worse']} | {counts['not_testable']} |"
        )
    save(
        d / "verdicts.json", {"rule": __doc__.split("The pass rule, per change:")[1].strip(), "changes": out}
    )
    md = [
        "# Validation verdicts",
        "",
        "| Change | File | Verdict | Improved | Same | Worse | Not testable |",
        "|---|---|---|---|---|---|---|",
        *rows,
        "",
    ]
    for c in out:
        if c["verdict"] != "pass" or c["static_issues"]:
            md += [
                f"## {c['change']} · {c['verdict']}",
                "",
                f"{c['reason'][:1].upper()}{c['reason'][1:]}.",
                "",
            ]
            md += [
                f"- {x['case']} ({x['kind']}): {x['result']}. {x['why']} {x['note']}".rstrip()
                for x in c["cases"]
                if x["result"] in ("worse", "not_testable")
            ]
            md += [f"- Static issue: {s}" for s in c["static_issues"]]
            md += ([f"- What a revision needs: {c['revision_needed']}"] if c["revision_needed"] else []) + [
                ""
            ]
    (d / "verdicts.md").write_text("\n".join(md), encoding="utf-8")
    tally = {v: sum(c["verdict"] == v for c in out) for v in ("pass", "review", "fail", "inconclusive")}
    print(
        f"{len(out)} changes: {tally['pass']} pass, {tally['review']} review, {tally['fail']} fail, "
        f"{tally['inconclusive']} inconclusive -> {d / 'verdicts.md'}"
    )


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("pick")
    s.add_argument("--proposal", required=True)
    s.add_argument("--catalog", required=True)
    s.add_argument("--observations", nargs="+", required=True)
    s.add_argument("--episodes", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--fix", type=int, default=3)
    s.add_argument("--keep", type=int, default=2)
    s = sub.add_parser("pair")
    s.add_argument("--dir", required=True)
    s.add_argument("--per-batch", type=int, default=4)
    s.add_argument("--max-chars", type=int, default=80000, help="about the most characters per judge input")
    s.add_argument("--seed", type=int)
    s = sub.add_parser("judge-input")
    s.add_argument("--dir", required=True)
    s.add_argument("--batch", required=True)
    s = sub.add_parser("verdict")
    s.add_argument("--dir", required=True)
    a = p.parse_args()
    {"pick": pick, "pair": pair, "judge-input": judge_input, "verdict": verdict}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
