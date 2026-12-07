#!/usr/bin/env python3
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""The mechanical parts of validating agent optimization changes.

Pick the cases, pair the replays for blind judging, and compute the verdicts.

    validate.py pick    --proposal P --catalog C --observations O [O ...] --episodes DIR --out DIR
    validate.py pair    --dir DIR [--per-batch 4] [--seed N]
    validate.py judge-input --dir DIR --batch NN
    validate.py verdict --dir DIR

pick     Writes DIR/cases.json. For each change: up to 3 `fix` episodes (behind failure or improvement
         lessons of its guidelines) and up to 2 `keep` episodes (behind success lessons), shortest first,
         plus the proposal's test cases.
pair     Run after the replays exist as DIR/replays/<case>.current.md and DIR/replays/<case>.changed.md.
         Labels each pair A and B at random, and writes, per batch of changes, DIR/batch-<NN>.json (what
         the judge reads), DIR/changes-<NN>.json and DIR/guidelines-<NN>.json (slices of the proposal and
         catalog, copied unchanged). The labels go to DIR/key.json, which the judge never sees.
judge-input  Writes the Change Validator's input for batch NN, DIR/judge-input-<NN>.txt, from the
         batch's three files and the files they name, plus DIR/judge-input-<NN>.fw.txt, encoded for
         Launchpad's invoke_agent. JSON is compact.
verdict  Reads DIR/judgments-<NN>.json, unblinds them with key.json, applies the pass rule below, and
         writes DIR/verdicts.json and DIR/verdicts.md.

Test cases come from the proposal's `how_to_check.test_cases`, each naming its `changes`; a
`how_to_check.test_conversations` list naming `cards` is read the same way.

The pass rule, per change:
  - a case is `improved` when the judge prefers the reply with the change, `worse` when it prefers the
    current one, `same`, or `not_testable` (the judge couldn't tell, or the current replay of a fix or
    keep case didn't reproduce the recorded reply, so the case can't show what the change does);
  - fail          if any case is worse;
  - inconclusive  if fewer than 2 testable cases where the change should act (fix cases, and test cases
                  that fire);
  - pass          if at least half of those are improved;
  - fail          otherwise: the change doesn't help.
"""

import argparse
import json
import os
import random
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


def pick(a):
    proposal, catalog = load(a.proposal), load(a.catalog)
    guidelines = {g["id"]: g for g in catalog.get("guidelines", [])}
    lesson_type = {}
    for path in a.observations:
        for ep in load(path).get("episodes", []):
            for lesson in ep.get("lessons", []):
                lesson_type[lesson["id"]] = lesson.get("type")
    episodes = Path(a.episodes)

    def find(ep_id):
        hits = sorted(p for p in episodes.glob(ep_id + ".*") if p.is_file()) or (
            [episodes / ep_id] if (episodes / ep_id).is_file() else []
        )
        return hits[0] if hits else None

    cases, report = [], []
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
        chosen = [("fix", p) for p in sorted(fix.values(), key=lambda p: p.stat().st_size)[: a.fix]]
        chosen += [("keep", p) for p in sorted(keep.values(), key=lambda p: p.stat().st_size)[: a.keep]]
        n = 0
        for kind, path in chosen:
            n += 1
            cases.append(
                {"case": f"{change['id']}-{n}", "change": change["id"], "kind": kind, "episode": rel(path)}
            )
        for t in tests_for(proposal, change):
            n += 1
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
                sum(k == "fix" for k, _ in chosen),
                sum(k == "keep" for k, _ in chosen),
                len(tests_for(proposal, change)),
            )
        )
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    save(out / "cases.json", {"proposal": rel(a.proposal), "catalog": rel(a.catalog), "cases": cases})
    print(f"{len(cases)} cases for {len(report)} changes -> {out / 'cases.json'}")
    for cid, f, nf, nk, nt in report:
        print(
            f"  {cid:<5} {f:<55} fix {nf}  keep {nk}  test {nt}"
            + ("   (built only from facts, or no cases: likely inconclusive)" if nf + nt == 0 else "")
        )


def pair(a):
    d = Path(a.dir)
    data = load(d / "cases.json")
    proposal, catalog = load(data["proposal"]), load(data["catalog"])
    by_id = {c["id"]: c for c in proposal.get("changes", [])}
    guidelines = {g["id"]: g for g in catalog.get("guidelines", [])}
    facts = {k["id"]: k for k in catalog.get("facts", [])}
    rng = random.Random(a.seed)
    key, missing, ready = {}, [], OrderedDict()
    for c in data["cases"]:
        cur, chg = d / "replays" / f"{c['case']}.current.md", d / "replays" / f"{c['case']}.changed.md"
        if not (cur.is_file() and chg.is_file()):
            missing.append(c["case"])
            continue
        a_is_changed = rng.random() < 0.5
        key[c["case"]] = {
            "change": c["change"],
            "kind": c["kind"],
            "fires": c.get("fires"),
            "A": "changed" if a_is_changed else "current",
            "B": "current" if a_is_changed else "changed",
        }
        entry = {k: c[k] for k in ("case", "change", "kind") if k in c}
        if c["kind"] == "test":
            entry.update({"fires": c.get("fires", "yes"), "message": c["message"], "expected": c["expected"]})
        else:
            entry["conversation"] = c["episode"]
        entry["reply_a"], entry["reply_b"] = (
            rel(chg if a_is_changed else cur),
            rel(cur if a_is_changed else chg),
        )
        ready.setdefault(c["change"], []).append(entry)
    changes = list(ready)
    batches = [changes[i : i + a.per_batch] for i in range(0, len(changes), a.per_batch)]
    for n, batch in enumerate(batches, 1):
        cs = [by_id[c] for c in batch]
        gids = {g for c in cs for g in c.get("guidelines", [])}
        fids = {k for c in cs for k in c.get("facts", [])} | {
            k for g in gids for k in guidelines.get(g, {}).get("facts", [])
        }
        save(d / f"batch-{n:02d}.json", {"cases": [e for c in batch for e in ready[c]]})
        save(d / f"changes-{n:02d}.json", {"schema": proposal.get("schema"), "changes": cs})
        save(
            d / f"guidelines-{n:02d}.json",
            {
                "schema": catalog.get("schema"),
                "guidelines": [guidelines[g] for g in sorted(gids) if g in guidelines],
                "facts": [facts[k] for k in sorted(fids) if k in facts],
            },
        )
    save(d / "key.json", key)
    print(f"{len(key)} pairs in {len(batches)} batches -> {d}/batch-NN.json (labels in key.json)")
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
            parts += [
                f'<case id="{c["case"]}" change="{c["change"]}" kind="{c["kind"]}">',
                f"<episode>\n{text(c['conversation'])}\n</episode>",
            ]
        parts += [
            f"<reply_a>\n{text(c['reply_a'])}\n</reply_a>",
            f"<reply_b>\n{text(c['reply_b'])}\n</reply_b>",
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
    results = OrderedDict()
    for case, k in key.items():
        j, cur, chg = (
            judged.get(case),
            ("A" if k["A"] == "current" else "B"),
            ("A" if k["A"] == "changed" else "B"),
        )
        if j is None:
            result, note = "not_testable", "not judged"
        elif k["kind"] in ("fix", "keep") and j.get("matches_recorded") not in (cur, "both"):
            result, note = "not_testable", "the current replay didn't reproduce the recorded reply"
        else:
            result = {chg: "improved", cur: "worse", "same": "same"}.get(j.get("better"), "not_testable")
            note = ""
        results.setdefault(k["change"], []).append(
            {
                "case": case,
                "kind": k["kind"],
                "fires": k.get("fires"),
                "result": result,
                "why": (j or {}).get("why", ""),
                "note": note,
            }
        )
    out, rows = [], []
    for change, cases in results.items():
        counts = {
            r: sum(c["result"] == r for c in cases) for r in ("improved", "same", "worse", "not_testable")
        }
        acting = [
            c
            for c in cases
            if c["result"] != "not_testable"
            and (c["kind"] == "fix" or (c["kind"] == "test" and c["fires"] != "no"))
        ]
        if counts["worse"]:
            v = "fail"
        elif len(acting) < 2:
            v = "inconclusive"
        elif 2 * sum(c["result"] == "improved" for c in acting) >= len(acting):
            v = "pass"
        else:
            v = "fail"
        n = notes.get(change, {})
        out.append(
            {
                "change": change,
                "file": files.get(change, ""),
                "verdict": v,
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
        d / "verdicts.json",
        {
            "rule": __doc__.split("The pass rule, per change:")[1].strip(),
            "changes": out,
        },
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
            md += [f"## {c['change']} · {c['verdict']}", ""]
            md += [
                f"- {c['case']} ({c['kind']}): {c['result']}. {c['why']} {c['note']}".rstrip()
                for c in c["cases"]
                if c["result"] in ("worse", "not_testable")
            ]
            md += [f"- Static issue: {s}" for s in c["static_issues"]]
            md += ([f"- What a revision needs: {c['revision_needed']}"] if c["revision_needed"] else []) + [
                ""
            ]
    (d / "verdicts.md").write_text("\n".join(md), encoding="utf-8")
    tally = {v: sum(c["verdict"] == v for c in out) for v in ("pass", "fail", "inconclusive")}
    print(
        f"{len(out)} changes: {tally['pass']} pass, {tally['fail']} fail, "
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
