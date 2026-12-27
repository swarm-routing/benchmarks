#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""One seed per arm of an attacked cell: does the attack fire on it? (#117)

  attack_fires.py PLAN [CELL] --image REF [--jobs N]
  attack_fires.py --self-test

Run between `ns3-campaign build` and `dispatch` of an attack-grid plan. The
harness recognises data by the UDP or TCP header right after IPv4, so an arm
with a header of its own there passes its data through an attacker untouched,
and 20 seeds of it would read as an arm the attack does not harm.

Every arm of PLAN (a tools/release_run.py plan) runs alone in REF, the plan's
campaign image by digest, with CELL's flags and the plan's first seed, at most
N at a time (default 2). CELL must name attackers; without it, the plan's cell
with the most of them is used, so that no drop at all points to the arm and not
to a seed that routed around the attackers. A plan with no attacked cell needs
no check. An arm's line is

  fires           <arm> relayed=<n> dropped=<n>
  NOT MEASURABLE  <arm> <why>

from its `##DIAG## <seed> <arm> attack` line (sim-tools docs/markers.md). An arm
whose attackers relay more frames than its `##DROPID##` line says were sent is
not measurable either: they act on frames they only overheard. Nor is one whose
attackers drop more than they relay. Exit 0
when the attack fires on every arm, 1 when it does not on one, 2 on a usage
error. This is no result: nothing here is recorded under runs/. Stdlib and
docker only.
"""

import argparse
import concurrent.futures
import contextlib
import io
import os
import re
import shlex
import subprocess
import sys
import tempfile
import tomllib

IMAGE = re.compile(r"^[a-z0-9.-]+/[A-Za-z0-9._/-]+(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$")


def attackers(args):
    """How many attackers a cell's flags name."""
    n = 0
    for flag in shlex.split(args):
        ids = [x for x in flag.partition("=")[2].split(",") if x]
        if flag.startswith("--blackhole="):
            n += len(ids)
        elif flag.startswith("--grayhole="):
            n += max(len(ids) - 1, 0)  # the last field is the drop probability
    return n


def default_cell(plan):
    """The plan's cell with the most attackers (the first of a tie), or None."""
    counts = {c: attackers(v["args"]) for c, v in plan["cells"].items()}
    best = max(counts, key=counts.get)
    return best if counts[best] > 0 else None


def command(plan, cell, arm):
    """The harness line of one seed of `arm` on `cell`."""
    program = plan.get("program", "routing-compare")
    seed = plan.get("first_seed", 1)
    args = plan["cells"][cell]["args"]
    return f"{program} {args} --protocols={arm} --runs=1 --firstRun={seed}"


def docker(image, line):
    """(exit code, output) of one harness line in the campaign image."""
    r = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "./ns3", "-w", "/opt/ns-3", image]
        + ["run", "--no-build", line],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.returncode, r.stdout if r.returncode == 0 else r.stderr


COUNT = re.compile(r"[0-9]{1,18}")


def judge(arm, seed, rc, text):
    """(fires, the arm's line)."""
    if rc:
        last = (text.strip().splitlines() or ["no output"])[-1]
        return False, f"NOT MEASURABLE  {arm} the run failed (exit {rc}): {last}"
    hits = re.findall(rf"^##DIAG## {seed} {re.escape(arm)} attack (.*)$", text, re.M)
    if len(hits) != 1:
        return False, f"NOT MEASURABLE  {arm} {len(hits)} attack lines for seed {seed}, not 1"
    books = dict(t.split("=", 1) for t in hits[0].split() if "=" in t)
    relayed, dropped = books.get("relayed", ""), books.get("dropped", "")
    if not (COUNT.fullmatch(relayed) and COUNT.fullmatch(dropped)):
        return False, f"NOT MEASURABLE  {arm} malformed attack line: {hits[0]}"
    if int(dropped) == 0:
        return False, f"NOT MEASURABLE  {arm} the attackers dropped nothing (relayed={relayed})"
    if int(dropped) > int(relayed):
        return False, f"NOT MEASURABLE  {arm} dropped={dropped} of only relayed={relayed}"
    # An attacker is asked to forward at most every data frame sent (hopTx).
    # More means it also counts, and drops, frames it only overheard.
    sent = re.findall(
        rf"^##DROPID## {seed} {re.escape(arm)} hopTx=([0-9]{{1,18}})(?!\S)", text, re.M
    )
    if not sent:
        return False, f"NOT MEASURABLE  {arm} no hopTx count to check relayed={relayed} against"
    if len({int(n) for n in sent}) > 1:
        return False, f"NOT MEASURABLE  {arm} hopTx counts that differ: {', '.join(sent)}"
    if int(relayed) > int(sent[0]):
        return False, (
            f"NOT MEASURABLE  {arm} relayed={relayed} of only {sent[0]} data frames sent: "
            "the attackers count overheard frames"
        )
    return True, f"fires           {arm} relayed={relayed} dropped={dropped}"


def check(plan, cell, image, jobs=2, run=docker, out=print):
    """True when the attack fires on every arm of the plan's `cell`."""
    if cell not in plan.get("cells", {}):
        raise ValueError(f"{cell} is no cell of the plan")
    if attackers(plan["cells"][cell]["args"]) < 1:
        raise ValueError(f"{cell} has no attackers")
    if not IMAGE.match(image):
        raise ValueError(f"{image} is not an image by digest")
    seed = plan.get("first_seed", 1)
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        got = pool.map(lambda a: judge(a, seed, *run(image, command(plan, cell, a))), plan["arms"])
        ok = True
        for fires, line in got:
            out(line)
            ok = ok and fires
    return ok


def self_test():
    failures = []

    def expect(name, got, want):
        if got != want:
            failures.append(f"{name}: expected {want!r}, got {got!r}")

    plan = {
        "arms": ["good", "own-header", "silent", "broken"],
        "first_seed": 3,
        "cells": {
            "hole": {"args": "--scenario=paper --blackhole=24,25 --diag"},
            "control": {"args": "--scenario=paper --diag"},
        },
    }
    image = "ghcr.io/x/y@sha256:" + "a" * 64
    diag = "##DIAG## 3 {} attack relayed={} dropped={} relayedPkts=1 offered=9\n"
    seen = []

    def run(ref, line):
        seen.append((ref, line))
        arm = re.search(r"--protocols=(\S+)", line)[1]
        return {
            "good": (0, "##DROPID## 3 good hopTx=9 hopRx=9\n" + diag.format("good", 7, 7)),
            "own-header": (0, diag.format("own-header", 0, 0)),
            "silent": (0, "##RUN## 3 silent 90\n"),
            "broken": (1, "trace\nno such arm\n"),
        }[arm]

    lines = []
    expect("one arm fails", check(plan, "hole", image, run=run, out=lines.append), False)
    expect(
        "lines",
        lines,
        [
            "fires           good relayed=7 dropped=7",
            "NOT MEASURABLE  own-header the attackers dropped nothing (relayed=0)",
            "NOT MEASURABLE  silent 0 attack lines for seed 3, not 1",
            "NOT MEASURABLE  broken the run failed (exit 1): no such arm",
        ],
    )
    want = "routing-compare --scenario=paper --blackhole=24,25 --diag --protocols=good"
    expect("command", (image, f"{want} --runs=1 --firstRun=3") in seen, True)
    one = {**plan, "arms": ["good"]}
    expect("every arm fires", check(one, "hole", image, run=run, out=lines.append), True)
    expect(
        "malformed counters",
        judge("a", 1, 0, "##DIAG## 1 a attack relayed=x dropped=2\n")[0],
        False,
    )
    for relayed, dropped, fires in ((5, 2, True), (5, 6, False), (0, 5, False)):
        text = f"##DROPID## 1 a hopTx=9\n##DIAG## 1 a attack relayed={relayed} dropped={dropped}\n"
        expect(f"{dropped} drops of {relayed}", judge("a", 1, 0, text)[0], fires)
    expect("attackers", attackers("--blackhole=1,2 --grayhole=3,4,5,0.5 --x=9,9"), 5)
    expect("attacker-free flags", attackers("--blackhole= --grayhole= --diag"), 0)
    more = {**plan["cells"], "more": {"args": "--grayhole=1,2,3,0.5"}}
    expect("the cell with the most attackers", default_cell({"cells": more}), "more")
    expect("no attacked cell", default_cell({"cells": {"c": more["control"]}}), None)
    sent = "##DROPID## 1 a hopTx={} hopRx=1\n"
    for hop_tx, fires in ((44688, False), (161816, True)):
        text = sent.format(hop_tx) + "##DIAG## 1 a attack relayed=161816 dropped=161816\n"
        expect(f"relayed against hopTx={hop_tx}", judge("a", 1, 0, text)[0], fires)
    alone = "##DIAG## 1 a attack relayed=5 dropped=5\n"
    twice = sent.format(9) + sent.format(8) + alone
    expect("hopTx counts that differ", judge("a", 1, 0, twice)[0], False)
    expect("no hopTx count", judge("a", 1, 0, alone)[0], False)
    for name, cell, ref in (
        ("unknown cell", "x", image),
        ("a cell without attackers", "control", image),
        ("an image by tag", "hole", "ghcr.io/x/y:latest"),
    ):
        try:
            check(plan, cell, ref, run=run, out=lines.append)
            failures.append(f"{name}: not refused")
        except ValueError:
            pass
    with tempfile.TemporaryDirectory() as tmp:

        def cli(cells, *args):
            path = os.path.join(tmp, "plan.toml")
            with open(path, "w", encoding="utf-8") as f:
                f.write('arms = ["good"]\nfirst_seed = 3\n' + cells)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                with contextlib.redirect_stderr(out):
                    return main([path, *args], run=run), out.getvalue()

        control = '[cells.control]\nargs = "--diag"\n'
        hole = control + '[cells.hole]\nargs = "--blackhole=24,25"\n'
        text = "cell hole, seed 3\nfires           good relayed=7 dropped=7\n"
        expect("main, the default cell", cli(hole, "--image", image), (0, text))
        text = "no attacked cell: nothing to check\n"
        expect("main, no attackers", cli(control, "--image", image), (0, text))
        rc, text = cli(hole, "control", "--image", image)
        expect("main, a cell without attackers", (rc, "has no attackers" in text), (2, True))
    for f in failures:
        print(f"FAIL {f}")
    print(f"attack_fires self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


def main(argv=None, run=docker):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--self-test", action="store_true")
    p.add_argument("plan", nargs="?", help="the campaign plan (a TOML file)")
    p.add_argument("cell", nargs="?", help="an attacked cell (default: the most attackers)")
    p.add_argument("--image", help="the plan's campaign image, by digest")
    p.add_argument("--jobs", type=int, default=2, help="arms run at once (default 2)")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if not (args.plan and args.image):
        p.error("needs PLAN --image REF")
    try:
        with open(args.plan, "rb") as f:
            plan = tomllib.load(f)
        cell = args.cell or default_cell(plan)
        if cell is None:
            print("no attacked cell: nothing to check")
            return 0
        print(f"cell {cell}, seed {plan.get('first_seed', 1)}")
        return 0 if check(plan, cell, args.image, args.jobs, run) else 1
    except (OSError, ValueError) as e:
        print(f"attack_fires: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
