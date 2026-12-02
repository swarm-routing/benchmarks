#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""The verdict file of every recorded run, computed by the pinned reader, and the runs index (#89).

  verdicts.py write --ns3-tools PYDIR [--runs DIR] [--out DIR]
                        write verdicts/<run>.json for every run under runs/,
                        and verdicts/index.json (schemas/runs-index.schema.json)
  verdicts.py check --ns3-tools PYDIR [--runs DIR] [--out DIR]
                        regenerate in a temporary directory and fail unless
                        verdicts/ is exactly that, byte for byte (golden rule 12)
  verdicts.py pin        the pinned reader: <repo> <tag> <commit> (make reader)
  verdicts.py --self-test

PYDIR is the python/ directory of a swarm-routing/sim-tools checkout at the
pinned release (READER below):

  make reader            # a shallow fetch of that commit into READER_DIR
  python3 -I tools/verdicts.py check --ns3-tools ~/.cache/swarm-routing/sim-tools-reader/python

A run's verdict: for each scenario, every arm other than the reference arm,
minus the reference, paired seed by seed over the run's ##RUN## rows, through
bench_parse.parse_runs and bench_parse.paired_stats (95% intervals: t for pdr
and nrl, percentile bootstrap for delay99; the two-sided Wilcoxon p; the
verdict word). The reference arm is the pre-registration's: a plan file's
`reference`, or the reference of the suite its URL pins (README "Suites"). A
comparison carries the pinned suite's label for its arm, if any. The file
serialises the reader's result, each number rounded once to DIGITS (12)
significant digits so it regenerates byte for byte on any platform; nothing
is typed. Only runs/ is
read, never legacy/ (ADR-0003). Stdlib only, besides the reader.

The index lists every run (by directory name) with its manifest's pins, each
scenario's family (its name), the suite it pins, the run it supersedes and the
runs that supersede it, and its verdict file's path. It is a function of the
tree alone, so it regenerates byte for byte.
"""

import argparse
import builtins
import difflib
import filecmp
import itertools
import json
import os
import subprocess
import sys
import tempfile
import tomllib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import validate_run  # noqa: E402  (this directory; dual-licensed)

REPO = validate_run.REPO
RUNS_DIR = os.path.join(REPO, "runs")
VERDICTS_DIR = os.path.join(REPO, "verdicts")
INDEX = "index.json"
READER = {
    "repo": "swarm-routing/sim-tools",
    "tag": "v1.2.0",
    "commit": "8c1a9b36d1aa4f20242b24b8692c69256b1f8564",
    "function": "ns3_tool.bench_parse.paired_stats",
}


# Every number is written rounded once to this many significant digits: the
# reader's last bit follows the platform's libm (the Wilcoxon p differed by 1
# ulp between a cloud container and ubuntu-latest: RCAPA NST-001,
# swarm-routing/sim-tools#444), and a verdict
# must regenerate byte for byte anywhere (golden rules 5 and 12).
DIGITS = 12


def _fixed(x):
    return None if x is None else float(f"{x:.{DIGITS}g}")


class Refused(Exception):
    """A run or a reader this tool will not turn into a verdict."""


def load_reader(pydir):
    """bench_parse from PYDIR, which must be the pinned release's checkout."""
    head = subprocess.run(
        ["git", "-C", pydir, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    if head.returncode or head.stdout.strip() != READER["commit"]:
        raise Refused(
            f"{pydir} is not a checkout of {READER['repo']} {READER['tag']} ({READER['commit']})"
        )
    dirty = subprocess.run(
        ["git", "-C", pydir, "status", "--porcelain", "--untracked-files=all", "--", "."],
        capture_output=True,
        text=True,
        check=False,
    )
    if dirty.returncode or dirty.stdout.strip():
        raise Refused(
            f"{pydir} has local changes: the reader must be the pinned commit, unmodified"
        )
    sys.path.insert(0, os.path.abspath(pydir))
    from ns3_tool import bench_parse  # noqa: PLC0415  (the pinned reader, found at run time)

    return bench_parse


def reference_of(run_dir, m, repo=REPO):
    """(reference arm, {arm: label}) from the run's pre-registration."""
    pre = m["preregistration"]
    if "path" in pre:
        with open(os.path.join(run_dir, pre["path"]), "rb") as f:
            plan = tomllib.load(f)
        if not isinstance(plan.get("reference"), str):
            raise Refused(f"{pre['path']}: names no reference arm")
        return plan["reference"], {}
    hit = validate_run.SUITE_URL.match(pre["url"])
    if not hit:
        raise Refused(f"preregistration {pre['url']} is neither a plan file nor a pinned suite")
    commit, name = hit.groups()
    shown = validate_run._git(repo, "show", f"{commit}:suites/{name}.toml")
    if shown.returncode:
        raise Refused(f"suite {name}@{commit[:7]} not readable ({shown.stderr.strip()})")
    suite = tomllib.loads(shown.stdout)
    labels = {a: e["label"] for a, e in suite["admitted"].items() if "label" in e}
    return suite["reference"], labels


def run_verdict(run_dir, reader, repo=REPO):
    """The verdict document of one run directory."""
    m = validate_run.load_json(os.path.join(run_dir, validate_run.MANIFEST))
    reference, labels = reference_of(run_dir, m, repo)
    comparisons = []
    for scen in m["scenarios"]:
        if reference not in scen["arms"]:
            raise Refused(f"{scen['name']}: no reference arm {reference}")
        texts = []
        for f in m["files"]:
            if f["kind"] == "cell" and f.get("scenario") == scen["name"]:
                with open(os.path.join(run_dir, f["path"]), encoding="utf-8") as fh:
                    texts.append(fh.read())
        runs = reader.parse_runs("\n".join(texts))
        for arm in scen["arms"]:
            if arm == reference:
                continue
            got = reader.paired_stats(runs.get(reference, {}), runs.get(arm, {}))
            if got is None:
                raise Refused(f"{scen['name']}: fewer than 2 seeds where {arm} and {reference} ran")
            n, stats, word = got
            row = {"scenario": scen["name"], "arm": arm}
            if arm in labels:
                row["label"] = labels[arm]
            row["n"] = n
            row["metrics"] = {
                k: {
                    "delta": _fixed(d),
                    "ci95_lo": _fixed(lo),
                    "ci95_hi": _fixed(hi),
                    "p": _fixed(p),
                }
                for k, (d, lo, hi, p) in stats.items()
            }
            row["verdict"] = word
            comparisons.append(row)
    return {
        "schema_version": 1,
        "run": os.path.basename(os.path.normpath(run_dir)),
        "reader": READER,
        "reference": reference,
        "comparisons": comparisons,
    }


def write_all(runs_root, out, reader, repo=REPO):
    """verdicts/<run>.json for every run directory of runs_root; the paths written."""
    os.makedirs(out, exist_ok=True)
    written = []
    for entry in sorted(os.listdir(runs_root) if os.path.isdir(runs_root) else []):
        run_dir = os.path.join(runs_root, entry)
        if not os.path.isdir(run_dir):
            continue
        doc = run_verdict(run_dir, reader, repo)
        path = os.path.join(out, f"{entry}.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(doc, indent=2) + "\n")
        written.append(path)
    path = os.path.join(out, INDEX)
    with open(path, "w", encoding="utf-8") as f:
        f.write(validate_run.index_text(runs_root))
    written.append(path)
    return written


def drift(want_dir, have_dir):
    """Every difference between the regenerated and the committed verdicts."""
    mine = validate_run.RUN_VERDICT.match
    want = {f for f in os.listdir(want_dir) if mine(f)}
    have = {f for f in os.listdir(have_dir) if mine(f)} if os.path.isdir(have_dir) else set()
    out = [f"verdicts/{f}: missing (a run without its verdict file)" for f in sorted(want - have)]
    out += [f"verdicts/{f}: no run of that name" for f in sorted(have - want)]
    if INDEX not in os.listdir(have_dir) if os.path.isdir(have_dir) else True:
        out.append(f"verdicts/{INDEX}: missing")
    elif not filecmp.cmp(
        os.path.join(want_dir, INDEX), os.path.join(have_dir, INDEX), shallow=False
    ):
        out.append(f"verdicts/{INDEX}: differs from the regenerated index (hand-edited or stale)")
    for f in sorted(want & have):
        if not filecmp.cmp(os.path.join(want_dir, f), os.path.join(have_dir, f), shallow=False):
            out.append(f"verdicts/{f}: differs from the regenerated file (hand-edited or stale)")
            out += _diff(os.path.join(have_dir, f), os.path.join(want_dir, f))
    return out


def _diff(have, want, limit=20):
    """The first lines of the committed-vs-regenerated diff, so a failure shows what moved."""
    with open(have, encoding="utf-8") as a, open(want, encoding="utf-8") as b:
        lines = difflib.unified_diff(a.readlines(), b.readlines(), "committed", "regenerated", n=0)
        return [f"    {line.rstrip()}" for line in itertools.islice(lines, limit)]


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--self-test", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("pin")
    for name in ("write", "check"):
        c = sub.add_parser(name)
        c.add_argument("--ns3-tools", required=True, help="python/ of the pinned sim-tools release")
        c.add_argument("--runs", default=RUNS_DIR)
        c.add_argument("--out", default=VERDICTS_DIR)
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.cmd == "pin":
        print(READER["repo"], READER["tag"], READER["commit"])
        return 0
    if args.cmd not in ("write", "check"):
        p.print_help()
        return 2
    try:
        reader = load_reader(args.ns3_tools)
        if args.cmd == "write":
            for path in write_all(args.runs, args.out, reader):
                print(path)
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            write_all(args.runs, tmp, reader)
            errs = drift(tmp, args.out)
        return 0 if validate_run.report(f"{args.out} against {args.runs}", errs) else 1
    except (Refused, OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as e:
        print(f"verdicts: {e}", file=sys.stderr)
        return 1


# --- self-test ---------------------------------------------------------------


class _Reader:
    """A stand-in for bench_parse: arm rows are `##RUN## <seed> <arm> <pdr>`."""

    @staticmethod
    def parse_runs(text):
        out = {}
        for line in text.splitlines():
            if line.startswith("##RUN## "):
                _, seed, arm, pdr = line.split()[:4]
                out.setdefault(arm, {})[int(seed)] = {"pdr": float(pdr)}
        return out

    @staticmethod
    def paired_stats(base, cur):
        common = sorted(set(base) & set(cur))
        if len(common) < 2:
            return None
        d = sum(cur[s]["pdr"] - base[s]["pdr"] for s in common) / len(common)
        return len(common), {"pdr": (d, d - 1, d + 1, None)}, "PAIRED-NOISE"


def _fixture(root, prereg, arms=("ara", "aodv"), plan="reference = 'aodv'\n"):
    run = os.path.join(root, "runs", "2026-12-02-x")
    os.makedirs(os.path.join(run, "cells"))
    with open(os.path.join(run, "cells", "a.txt"), "w", encoding="utf-8") as f:
        f.write(
            "".join(f"##RUN## {s} {a} {90 + s + (a == 'ara')}\n" for a in arms for s in (1, 2, 3))
        )
    with open(os.path.join(run, "plan.toml"), "w", encoding="utf-8") as f:
        f.write(plan)
    m = {
        **validate_run.load_json(validate_run.EXAMPLE_PATH),
        "preregistration": prereg,
        "scenarios": [{"name": "grid-rwp", "arms": list(arms), "parameters": {}}],
        "files": [
            {"path": "cells/a.txt", "kind": "cell", "scenario": "grid-rwp", "sha256": "0" * 64}
        ],
    }
    with open(os.path.join(run, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(m, f)
    legacy = os.path.join(root, "legacy", "src", "c1")
    os.makedirs(legacy)
    with open(os.path.join(legacy, "manifest.json"), "w", encoding="utf-8") as f:
        f.write("not read\n")
    return run


def self_test():
    failures = []

    def expect(name, got, want):
        if got != want:
            failures.append(f"{name}: expected {want!r}, got {got!r}")

    schema = validate_run.load_json(validate_run.VERDICT_SCHEMA_PATH)
    expect("schema uses only enforced keywords", validate_run.unsupported_keywords(schema), [])
    with tempfile.TemporaryDirectory() as root:
        run = _fixture(root, {"path": "plan.toml"})
        opened, real_open = [], builtins.open

        def spy(path, *a, **kw):
            opened.append(os.path.abspath(str(path)))
            return real_open(path, *a, **kw)

        builtins.open = spy
        try:
            out = os.path.join(root, "verdicts")
            write_all(os.path.join(root, "runs"), out, _Reader)
        finally:
            builtins.open = real_open
        expect("legacy/ is never read", [p for p in opened if "/legacy/" in p], [])
        doc = validate_run.load_json(os.path.join(out, "2026-12-02-x.json"))
        expect("verdict validates", validate_run.schema_errors(doc, schema, schema), [])
        expect("reference from the plan", doc["reference"], "aodv")
        expect(
            "one comparison",
            [(c["scenario"], c["arm"], c["n"]) for c in doc["comparisons"]],
            [("grid-rwp", "ara", 3)],
        )
        expect("delta serialised", doc["comparisons"][0]["metrics"]["pdr"]["delta"], 1.0)
        # the CI case: 1 ulp apart on two platforms, one value in the file
        expect(
            "1 ulp apart",
            (_fixed(9.542330812821151e-05), _fixed(9.54233081282115e-05)),
            (9.54233081282e-05,) * 2,
        )
        expect("None stays None", _fixed(None), None)
        expect("no drift", drift(out, out), [])
        idx = validate_run.load_json(os.path.join(out, INDEX))
        ischema = validate_run.load_json(validate_run.INDEX_SCHEMA_PATH)
        expect("index schema enforced", validate_run.unsupported_keywords(ischema), [])
        expect("index lists the run", [r["run"] for r in idx["runs"]], ["2026-12-02-x"])
        expect("index family", idx["runs"][0]["scenarios"][0]["family"], "grid-rwp")
        expect(
            "index prereg path", idx["runs"][0]["preregistration"], "runs/2026-12-02-x/plan.toml"
        )
        with tempfile.TemporaryDirectory() as other:
            with open(os.path.join(other, "2026-12-02-x.json"), "w", encoding="utf-8") as f:
                f.write("{}\n")
            with open(os.path.join(other, "2026-01-01-gone.json"), "w", encoding="utf-8") as f:
                f.write("{}\n")
            with open(os.path.join(other, INDEX), "w", encoding="utf-8") as f:
                f.write("{}\n")
            got = drift(out, other)
            expect("hand-edited index", any(f"{INDEX}: differs" in e for e in got), True)
            expect("hand-edited", any("differs from the regenerated" in e for e in got), True)
            expect("orphan", any("no run of that name" in e for e in got), True)
            expect(
                "run without verdict",
                drift(out, os.path.join(other, "none"))[0].endswith(
                    "a run without its verdict file)"
                ),
                True,
            )
        bad = dict(doc, comparisons=[dict(doc["comparisons"][0], verdict="BETTER")])
        expect(
            "schema refuses a hand verdict word",
            bool(validate_run.schema_errors(bad, schema, schema)),
            True,
        )
    for name, kw, needle in (
        ("no reference in the plan", {"plan": "x = 1\n"}, "names no reference arm"),
        ("reference not an arm", {"plan": "reference = 'olsr'\n"}, "no reference arm olsr"),
        ("one seed pair short", {"arms": ("ara",), "plan": "reference = 'ara'\n"}, None),
    ):
        with tempfile.TemporaryDirectory() as root:
            run = _fixture(root, {"path": "plan.toml"}, **kw)
            try:
                doc = run_verdict(run, _Reader)
                if needle:
                    failures.append(f"{name}: not refused")
                else:
                    expect(f"{name}: no comparison", doc["comparisons"], [])
            except Refused as e:
                if not needle or needle not in str(e):
                    failures.append(f"{name}: {e}")
    with tempfile.TemporaryDirectory() as root:
        run = _fixture(root, {"url": "https://github.com/swarm-routing/ARA/issues/5"})
        try:
            run_verdict(run, _Reader)
            failures.append("unpinned URL: not refused")
        except Refused as e:
            expect("unpinned URL", "neither a plan file nor a pinned suite" in str(e), True)
    try:
        load_reader(tempfile.gettempdir())
        failures.append("unpinned reader: not refused")
    except Refused as e:
        expect("unpinned reader", READER["commit"] in str(e), True)
    with tempfile.TemporaryDirectory() as pydir:
        git = ["git", "-C", pydir, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        with open(os.path.join(pydir, "x.py"), "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        subprocess.run([*git, "add", "x.py"], check=True)
        subprocess.run([*git, "commit", "-qm", "reader"], check=True)
        head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True)
        with open(os.path.join(pydir, "x.py"), "w", encoding="utf-8") as f:
            f.write("x = 2\n")  # a local edit at the pinned commit
        pinned = READER["commit"]
        READER["commit"] = head.stdout.strip()
        try:
            load_reader(pydir)
            failures.append("modified reader: not refused")
        except Refused as e:
            expect("modified reader", "has local changes" in str(e), True)
        finally:
            READER["commit"] = pinned

    for f in failures:
        print(f"FAIL {f}")
    print(f"verdicts self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
