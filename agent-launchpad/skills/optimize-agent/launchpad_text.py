#!/usr/bin/env python3
# Copyright 2026 Cisco Systems, Inc. and its affiliates
#
# SPDX-License-Identifier: Apache-2.0

"""Get agent optimization inputs through Launchpad's invoke_agent unchanged.

Launchpad passes each prompt through an SPL command that reads {...} with a double quote inside as a
placeholder (the run fails with "Missing columns in CSV"), turns " into a backslash, and doubles every
backslash. Until that's fixed, swap those characters for look-alikes before sending, and map them back
afterward.

    launchpad_text.py encode <in> <out>
        Replace " { } \\ with ＂ ｛ ｝ ＼. Refuses input that already has them.
    launchpad_text.py decode-json <in> <out>
        Parse an agent's JSON reply, then map ＂ ｛ ｝ ＼ back inside its strings.
    launchpad_text.py decode-text <in> <out>
        Map ＂ ｛ ｝ ＼ back everywhere, for a plain-text reply such as a replay.
    launchpad_text.py compose <out> PART [PART ...] [--max-chars 90000]
        Build an agent's input from parts, in order. TAG=FILE adds <TAG>file content</TAG>; a bare FILE
        that is already tagged (such as target's proposer_surfaces.md) goes in as is. JSON files are
        written compact, to save characters. Writes <out> and the encoded <out-stem>.fw.txt, and refuses
        an input over --max-chars.
"""

import json
import sys
from pathlib import Path

SWAP = {'"': "＂", "{": "｛", "}": "｝", "\\": "＼"}


def back(text):
    for plain, look_alike in SWAP.items():
        text = text.replace(look_alike, plain)
    return text


def back_in_strings(value):
    if isinstance(value, str):
        return back(value)
    if isinstance(value, list):
        return [back_in_strings(v) for v in value]
    if isinstance(value, dict):
        return {back(k): back_in_strings(v) for k, v in value.items()}
    return value


def compose(argv):
    """Join tagged parts into one input, compact any JSON part, and write it plain and encoded."""
    max_chars = 90000
    if "--max-chars" in argv:
        i = argv.index("--max-chars")
        max_chars = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2 :]
    if len(argv) < 2:
        sys.exit(__doc__)
    out, parts = Path(argv[0]), []
    for spec in argv[1:]:
        tag, path = spec.split("=", 1) if "=" in spec else (None, spec)
        text = Path(path).read_text(encoding="utf-8").strip()
        if path.endswith(".json"):
            text = json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
        parts.append(f"<{tag}>\n{text}\n</{tag}>" if tag else text)
    plain = "\n".join(parts) + "\n"
    if any(c in plain for c in SWAP.values()):
        sys.exit("the parts already contain ＂, ｛, ｝ or ＼: the encoding would not be reversible")
    encoded = plain
    for p, look_alike in SWAP.items():
        encoded = encoded.replace(p, look_alike)
    if len(encoded) > max_chars:
        sys.exit(
            f"{len(encoded):,} characters is over --max-chars {max_chars:,}: split the input "
            "(for the synthesizer, send part of the observations, then the rest with <existing_catalog>)"
        )
    out.write_text(plain, encoding="utf-8")
    fw = out.with_name(out.stem + ".fw.txt")
    fw.write_text(encoded, encoding="utf-8")
    print(f"compose: {out} and {fw} ({len(encoded):,} characters)")


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "compose":
        return compose(sys.argv[2:])
    if len(sys.argv) != 4 or sys.argv[1] not in ("encode", "decode-json", "decode-text"):
        sys.exit(__doc__)
    mode, src, dst = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    text = src.read_text(encoding="utf-8")
    if mode == "encode":
        if any(c in text for c in SWAP.values()):
            sys.exit(f"{src} already contains ＂, ｛, ｝ or ＼: the swap would not be reversible")
        for plain, look_alike in SWAP.items():
            text = text.replace(plain, look_alike)
        out = text
    elif mode == "decode-text":
        out = back(text)
    else:
        body = text.strip()
        if body.startswith("```"):
            body = body.split("\n", 1)[1].rsplit("```", 1)[0]
        out = json.dumps(back_in_strings(json.loads(body)), indent=2, ensure_ascii=False) + "\n"
    dst.write_text(out, encoding="utf-8")
    print(f"{mode}: {dst} ({len(out)} characters)")


if __name__ == "__main__":
    main()
