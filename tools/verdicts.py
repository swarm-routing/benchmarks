#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""The verdict file of every recorded run, computed by a pinned reader, and the runs index (#89).

  verdicts.py write --readers DIR [--runs DIR] [--out DIR]
                        write verdicts/<run>.json for every run under runs/,
                        verdicts/losses/<run>.json for one with attackers,
                        and verdicts/index.json (schemas/runs-index.schema.json)
  verdicts.py check --readers DIR [--runs DIR] [--out DIR]
                        regenerate in a temporary directory and fail unless
                        verdicts/ is exactly that, byte for byte (golden rule 12),
                        or if the newest pin cannot compute the recorded runs
  verdicts.py pins       the pinned readers, oldest first, one <repo> <tag> <commit>
                        per line (make reader)
  verdicts.py --self-test

READERS below pins swarm-routing/sim-tools releases. A run whose verdict file
exists is regenerated with the reader that file names, so a merged verdict
stays the same bytes when a pin is added (#198); a run without one gets the
newest pin. A verdict naming a reader that is not pinned is refused. DIR holds
one checkout per pin, DIR/<tag>:

  make reader            # a shallow fetch of each pinned commit into READER_DIR
  python3 -I tools/verdicts.py check --readers ~/.cache/swarm-routing/sim-tools-readers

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

A run with attacked scenarios also gets verdicts/losses/<run>.json
(schemas/losses.schema.json, #117), by the same reader: for each of them, every
arm, the reference included, minus the same arm in the run's control scenario
(the same parameters, no attacker), paired seed by seed.

The index lists every run (by directory name) with its manifest's pins, each
scenario's family (its name), the suite it pins, the run it supersedes and the
runs that supersede it, and its verdict file's path. It is a function of the
tree alone, so it regenerates byte for byte.
"""

import argparse
import builtins
import difflib
import filecmp
import importlib
import itertools
import json
import os
import shutil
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
# Oldest first; the last one computes new runs. Append only: an entry stays as
# long as a merged verdict names it (README "Verdicts", the bump procedure).
READERS = (
    {
        "repo": "swarm-routing/sim-tools",
        "tag": "v1.2.0",
        "commit": "8c1a9b36d1aa4f20242b24b8692c69256b1f8564",
        "function": "ns3_tool.bench_parse.paired_stats",
    },
    {
        "repo": "swarm-routing/sim-tools",
        "tag": "v1.3.0",
        "commit": "c0b32385ade735dc4a8cb1bf802e104c4e385713",
        "function": "ns3_tool.bench_parse.paired_stats",
    },
)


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


def load_reader(pydir, pin):
    """bench_parse from PYDIR, which must be the checkout of `pin`."""
    head = subprocess.run(
        ["git", "-C", pydir, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    if head.returncode or head.stdout.strip() != pin["commit"]:
        raise Refused(
            f"{pydir} is not a checkout of {pin['repo']} {pin['tag']} ({pin['commit']}): make reader"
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
    # Every pin is a package named ns3_tool: forget the one loaded before.
    for name in [n for n in sys.modules if n.split(".")[0] == "ns3_tool"]:
        del sys.modules[name]
    importlib.invalidate_caches()
    sys.path.insert(0, os.path.abspath(pydir))
    try:
        return importlib.import_module("ns3_tool.bench_parse")
    finally:
        del sys.path[0]


def reader_loader(root):
    """pin -> its bench_parse from ROOT/<tag>/python, loaded on first use."""
    loaded = {}

    def load(pin):
        if pin["tag"] not in loaded:
            loaded[pin["tag"]] = load_reader(os.path.join(root, pin["tag"], "python"), pin)
        return loaded[pin["tag"]]

    return load


def pin_of(path, pins=READERS):
    """The pin a run's verdict file names; the newest for a run without one, or
    whose file names no reader at all (`check` then reports it as drift)."""
    try:
        named = validate_run.load_json(path).get("reader")
    except (FileNotFoundError, ValueError, AttributeError):  # no file, not JSON, not an object
        return pins[-1]
    if named is None:
        return pins[-1]
    if named not in pins:
        raise Refused(f"{path}: its reader {json.dumps(named)} is not one of the pinned READERS")
    return named


def load_manifest(run_dir):
    """The run's manifest, refused unless it matches its schema: the paths it
    names are opened below, and the schema allows no absolute path and no `..`
    component (it does not check symlinks)."""
    m = validate_run.load_json(os.path.join(run_dir, validate_run.MANIFEST))
    schema = validate_run.load_json(validate_run.SCHEMA_PATH)
    errs = validate_run.schema_errors(m, schema, schema)
    if errs:
        raise Refused(f"{run_dir}: " + "; ".join(errs))
    return m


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


def scenario_runs(run_dir, m, name, reader):
    """The ##RUN## rows of one scenario's cells, as the reader parses them."""
    texts = []
    for f in m["files"]:
        if f["kind"] == "cell" and f.get("scenario") == name:
            with open(os.path.join(run_dir, f["path"]), encoding="utf-8") as fh:
                texts.append(fh.read())
    return reader.parse_runs("\n".join(texts))


def paired(row, got, label):
    """`row` with the reader's paired_stats result `got`, and the arm's label if any."""
    n, stats, word = got
    if label is not None:
        row["label"] = label
    row["n"] = n
    row["metrics"] = {
        k: {"delta": _fixed(d), "ci95_lo": _fixed(lo), "ci95_hi": _fixed(hi), "p": _fixed(p)}
        for k, (d, lo, hi, p) in stats.items()
    }
    row["verdict"] = word
    return row


def run_losses(run_dir, reader, pin, repo=REPO):
    """The losses document of one run directory, or None without an attacked scenario."""
    m = load_manifest(run_dir)
    pairs, errs = validate_run.controls(m)
    if errs:
        raise Refused("; ".join(errs))
    if not pairs:
        return None
    labels = reference_of(run_dir, m, repo)[1]
    rows = []
    for scen in m["scenarios"]:
        control = pairs.get(scen["name"])
        if control is None:
            continue
        attacked = scenario_runs(run_dir, m, scen["name"], reader)
        base = scenario_runs(run_dir, m, control, reader)
        for arm in scen["arms"]:
            got = reader.paired_stats(base.get(arm, {}), attacked.get(arm, {}))
            if got is None:
                raise Refused(f"{scen['name']}: fewer than 2 seeds of {arm} also in {control}")
            row = {"scenario": scen["name"], "control": control, "arm": arm}
            rows.append(paired(row, got, labels.get(arm)))
    return {
        "schema_version": 1,
        "run": os.path.basename(os.path.normpath(run_dir)),
        "reader": pin,
        "losses": rows,
    }


def run_verdict(run_dir, reader, pin, repo=REPO):
    """The verdict document of one run directory, by `reader`, the module of `pin`."""
    m = load_manifest(run_dir)
    reference, labels = reference_of(run_dir, m, repo)
    comparisons = []
    for scen in m["scenarios"]:
        if reference not in scen["arms"]:
            raise Refused(f"{scen['name']}: no reference arm {reference}")
        runs = scenario_runs(run_dir, m, scen["name"], reader)
        for arm in scen["arms"]:
            if arm == reference:
                continue
            got = reader.paired_stats(runs.get(reference, {}), runs.get(arm, {}))
            if got is None:
                raise Refused(f"{scen['name']}: fewer than 2 seeds where {arm} and {reference} ran")
            row = {"scenario": scen["name"], "arm": arm}
            comparisons.append(paired(row, got, labels.get(arm)))
    return {
        "schema_version": 1,
        "run": os.path.basename(os.path.normpath(run_dir)),
        "reader": pin,
        "reference": reference,
        "comparisons": comparisons,
    }


def write_all(runs_root, out, load, committed, pins=READERS, repo=REPO):
    """verdicts/<run>.json for every run directory of runs_root; the paths written.
    `load` gives a pin's module; `committed` holds the verdicts that name theirs."""
    os.makedirs(out, exist_ok=True)
    written = []
    for entry in sorted(os.listdir(runs_root) if os.path.isdir(runs_root) else []):
        run_dir = os.path.join(runs_root, entry)
        if not os.path.isdir(run_dir):
            continue
        pin = pin_of(os.path.join(committed, f"{entry}.json"), pins)
        for sub, make in (("", run_verdict), (validate_run.LOSSES, run_losses)):
            doc = make(run_dir, load(pin), pin, repo)
            path = os.path.join(out, sub, f"{entry}.json")
            if doc is None:
                if os.path.exists(path):  # the run had attackers when it was written
                    os.remove(path)
                continue
            os.makedirs(os.path.join(out, sub), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(json.dumps(doc, indent=2) + "\n")
            written.append(path)
    path = os.path.join(out, INDEX)
    with open(path, "w", encoding="utf-8") as f:
        f.write(validate_run.index_text(runs_root))
    written.append(path)
    return written


def _run_files(d):
    """The per-run files under verdicts/: <run>.json and losses/<run>.json."""
    mine, out = validate_run.RUN_VERDICT.match, set()
    for sub in ("", validate_run.LOSSES):
        path = os.path.join(d, sub)
        if os.path.isdir(path):
            out |= {os.path.join(sub, f) for f in os.listdir(path) if mine(f)}
    return out


def drift(want_dir, have_dir):
    """Every difference between the regenerated and the committed verdicts."""
    want, have = _run_files(want_dir), _run_files(have_dir)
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
    sub.add_parser("pins")
    for name in ("write", "check"):
        c = sub.add_parser(name)
        c.add_argument("--readers", required=True, help="one checkout per pin, DIR/<tag>")
        c.add_argument("--runs", default=RUNS_DIR)
        c.add_argument("--out", default=VERDICTS_DIR)
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.cmd == "pins":
        for pin in READERS:
            print(pin["repo"], pin["tag"], pin["commit"])
        return 0
    if args.cmd not in ("write", "check"):
        p.print_help()
        return 2
    try:
        load = reader_loader(args.readers)
        if args.cmd == "write":
            for path in write_all(args.runs, args.out, load, args.out):
                print(path)
            return 0
        with tempfile.TemporaryDirectory() as tmp:
            write_all(args.runs, tmp, load, args.out)
            errs = drift(tmp, args.out)
        # No merged verdict may name the newest pin yet: run it over every run,
        # as a new run would, so an unusable reader fails here and not there.
        with tempfile.TemporaryDirectory() as tmp:
            write_all(args.runs, tmp, load, tmp)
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


# A reader package's bench_parse: every pdr delta is its sibling module's SHIFT.
_STAND_IN = """\
from . import shift


def parse_runs(text):
    rows = [line.split() for line in text.splitlines() if line.startswith("##RUN## ")]
    return {arm: {int(r[1]): {} for r in rows if r[2] == arm} for arm in {r[2] for r in rows}}


def paired_stats(base, cur):
    d = shift.SHIFT
    return len(set(base) & set(cur)), {"pdr": (d, d - 1, d + 1, None)}, "PAIRED-NOISE"
"""


def _stand_in(root, tag, shift):
    """A committed stand-in reader at ROOT/<tag>, its pdr delta `shift`; its pin."""
    pkg = os.path.join(root, tag, "python", "ns3_tool")
    os.makedirs(pkg)
    with open(os.path.join(pkg, "__init__.py"), "w", encoding="utf-8"):
        pass
    with open(os.path.join(pkg, "shift.py"), "w", encoding="utf-8") as f:
        f.write(f"SHIFT = {shift}\n")
    with open(os.path.join(pkg, "bench_parse.py"), "w", encoding="utf-8") as f:
        f.write(_STAND_IN)
    git = ["git", "-C", os.path.join(root, tag)]
    git += ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "python"], check=True)
    subprocess.run([*git, "commit", "-qm", "reader"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    return {
        "repo": "swarm-routing/sim-tools",
        "tag": tag,
        "commit": head.stdout.strip(),
        "function": "ns3_tool.bench_parse.paired_stats",
    }


def _self_test_pins():
    """Two stand-in readers that disagree: adding the second pin leaves the
    first run's verdict as it was, and a new run gets the second (#198)."""
    failures = []

    def expect(name, got, want):
        if got != want:
            failures.append(f"{name}: expected {want!r}, got {got!r}")

    def read(path):
        with open(path, "rb") as f:
            return f.read()

    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as tmp:
        old, new = _stand_in(root, "v0.0.1", 1), _stand_in(root, "v0.0.2", 6)
        load = reader_loader(root)
        run = _fixture(root, {"path": "plan.toml"})
        runs, out = os.path.join(root, "runs"), os.path.join(root, "verdicts")
        first, second = (os.path.join(out, f"2026-12-02-{n}.json") for n in "xy")
        write_all(runs, out, load, out, pins=(old,))
        merged = read(first)
        shutil.copytree(run, os.path.join(runs, "2026-12-02-y"))
        pins = (old, new)
        write_all(runs, out, load, out, pins=pins)
        expect("a merged verdict keeps its bytes", read(first), merged)
        docs = [validate_run.load_json(p) for p in (first, second)]
        expect("each verdict names its reader", [d["reader"] for d in docs], [old, new])
        expect(
            "each verdict is its reader's",
            [d["comparisons"][0]["metrics"]["pdr"]["delta"] for d in docs],
            [1.0, 6.0],
        )
        write_all(runs, tmp, load, out, pins=pins)
        expect("check with two pins", drift(tmp, out), [])
        with open(second, "w", encoding="utf-8") as f:
            json.dump({**docs[1], "reader": old}, f, indent=2)
        write_all(runs, tmp, load, out, pins=pins)
        expect(
            "numbers of another reader",
            any("2026-12-02-y.json: differs" in e for e in drift(tmp, out)),
            True,
        )
        try:
            write_all(runs, tmp, load, out, pins=(new,))
            failures.append("a pin a merged verdict names, dropped: not refused")
        except Refused as e:
            expect("dropped pin", "is not one of the pinned READERS" in str(e), True)
    return failures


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
            write_all(os.path.join(root, "runs"), out, lambda _pin: _Reader, out)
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
    # attacked against control, per arm (#117): ara loses 40, aodv 20
    lschema = validate_run.load_json(validate_run.LOSSES_SCHEMA_PATH)
    with tempfile.TemporaryDirectory() as root:
        run = _fixture(root, {"path": "plan.toml"})
        expect("no attackers, no losses", run_losses(run, _Reader, READERS[-1]), None)
        out = os.path.join(root, "verdicts")
        runs_root = os.path.join(root, "runs")
        write_all(runs_root, out, lambda _pin: _Reader, out)
        expect("no losses directory", os.path.isdir(os.path.join(out, "losses")), False)
        os.mkdir(os.path.join(out, "losses"))
        stale = os.path.join(out, "losses", "2026-12-02-x.json")
        with open(stale, "w", encoding="utf-8") as f:
            f.write("{}\n")
        write_all(runs_root, out, lambda _pin: _Reader, out)
        expect("a losses file the run no longer has", os.path.exists(stale), False)
        with open(os.path.join(run, "cells", "b.txt"), "w", encoding="utf-8") as f:
            for arm, pdr in (("ara", 51), ("aodv", 70)):
                f.write("".join(f"##RUN## {s} {arm} {pdr + s}\n" for s in (1, 2, 3)))
        mp = os.path.join(run, "manifest.json")
        m = validate_run.load_json(mp)
        hole = {**m["scenarios"][0], "name": "hole", "parameters": {"blackhole": "1"}}
        m["scenarios"].append(hole)
        m["files"].append({**m["files"][0], "path": "cells/b.txt", "scenario": "hole"})
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(m, f)
        write_all(runs_root, out, lambda _pin: _Reader, out)
        path = os.path.join(out, "losses", "2026-12-02-x.json")
        doc = validate_run.load_json(path)
        expect("losses validate", validate_run.schema_errors(doc, lschema, lschema), [])
        expect(
            "each arm against its own control, the reference included",
            [
                (x["scenario"], x["control"], x["arm"], x["metrics"]["pdr"]["delta"])
                for x in doc["losses"]
            ],
            [("hole", "grid-rwp", "ara", -40.0), ("hole", "grid-rwp", "aodv", -20.0)],
        )
        with tempfile.TemporaryDirectory() as other:
            shutil.copytree(out, other, dirs_exist_ok=True)
            expect("losses: no drift", drift(out, other), [])
            copy = os.path.join(other, "losses", "2026-12-02-x.json")
            with open(copy, "a", encoding="utf-8") as f:
                f.write("\n")
            got = drift(out, other)
            expect("losses edited", "losses/2026-12-02-x.json: differs" in got[0], True)
            os.remove(copy)
            expect(
                "losses missing", "losses/2026-12-02-x.json: missing" in drift(out, other)[0], True
            )
        m["scenarios"][0]["parameters"] = {"nNodes": 50}
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(m, f)
        try:
            run_losses(run, _Reader, READERS[-1])
            failures.append("no control: not refused")
        except Refused as e:
            expect("no control", "0 control scenarios" in str(e), True)
    for name, kw, needle in (
        ("no reference in the plan", {"plan": "x = 1\n"}, "names no reference arm"),
        ("reference not an arm", {"plan": "reference = 'olsr'\n"}, "no reference arm olsr"),
        ("one seed pair short", {"arms": ("ara",), "plan": "reference = 'ara'\n"}, None),
    ):
        with tempfile.TemporaryDirectory() as root:
            run = _fixture(root, {"path": "plan.toml"}, **kw)
            try:
                doc = run_verdict(run, _Reader, READERS[-1])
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
            run_verdict(run, _Reader, READERS[-1])
            failures.append("unpinned URL: not refused")
        except Refused as e:
            expect("unpinned URL", "neither a plan file nor a pinned suite" in str(e), True)
    # a path that leaves the run directory, although the file it names exists
    for name, make, edit in (
        ("a cell", run_verdict, lambda m: m["files"][0].update(path="../out/a.txt")),
        ("a plan", run_verdict, lambda m: m.update(preregistration={"path": "../out/plan.toml"})),
        ("a cell, losses", run_losses, lambda m: m["files"][0].update(path="../out/a.txt")),
    ):
        with tempfile.TemporaryDirectory() as root:
            run = _fixture(root, {"path": "plan.toml"})
            outside = os.path.join(root, "runs", "out")
            os.mkdir(outside)
            shutil.copy(os.path.join(run, "cells", "a.txt"), outside)
            shutil.copy(os.path.join(run, "plan.toml"), outside)
            mp = os.path.join(run, validate_run.MANIFEST)
            m = validate_run.load_json(mp)
            m["scenarios"].append(
                {**m["scenarios"][0], "name": "hole", "parameters": {"blackhole": "1"}}
            )
            m["files"].append({**m["files"][0], "scenario": "hole"})
            edit(m)
            with open(mp, "w", encoding="utf-8") as f:
                json.dump(m, f)
            try:
                make(run, _Reader, READERS[-1])
                failures.append(f"{name} outside the run directory: not refused")
            except Refused as e:
                expect(f"{name} outside the run directory", "does not match" in str(e), True)
    failures += _self_test_pins()
    try:
        load_reader(tempfile.gettempdir(), READERS[-1])
        failures.append("unpinned reader: not refused")
    except Refused as e:
        expect("unpinned reader", READERS[-1]["commit"] in str(e), True)
    with tempfile.TemporaryDirectory() as root:
        pin = _stand_in(root, "v0.0.1", 0)
        pydir = os.path.join(root, "v0.0.1", "python")
        with open(os.path.join(pydir, "ns3_tool", "bench_parse.py"), "a", encoding="utf-8") as f:
            f.write("x = 2\n")  # a local edit at the pinned commit
        try:
            load_reader(pydir, pin)
            failures.append("modified reader: not refused")
        except Refused as e:
            expect("modified reader", "has local changes" in str(e), True)

    for f in failures:
        print(f"FAIL {f}")
    print(f"verdicts self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
