#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""The campaign plans a release trigger runs, generated from the suites (#24, #23, ADR-0002).

  release_run.py payload TYPE JSON       validate one trigger's payload; prints it
                                          normalized (one line of JSON)
  release_run.py plan --type TYPE --payload JSON --out DIR --ns3-lock FILE
                     [--suite FILE ...]
                     [--release ARM=TAG@COMMIT ...] [--cell-workflow ARM=FILE ...]
                                          write one ns3-campaign plan per suite and
                                          protocol the trigger runs into
                                          DIR/<name>.toml, and print each path
  release_run.py admitted [--suite FILE ...]
                                          every protocol a suite admits: <arm> TAB <repo>
  release_run.py record RUN_DIR --commit SHA
                                          turn the run directory `ns3-campaign
                                          collect` wrote from a plan of this tool
                                          into a release run: its preregistration
                                          the plan's suite at SHA, the commit that
                                          planned it, the plan's trigger in its
                                          notes (idempotent)
  release_run.py --self-test

The suites are every suites/<name>.toml (or each --suite); a trigger plans
every suite whose `triggers` names it (#23). A suite names no base image and no
harness: both are read when a plan is written from swarm-routing/.github's
ns3-image.lock (--ns3-lock), the image validate_run.py requires of a run that
day (#211), so a lock bump leaves no suite behind (#244). The plan, and so the
run's manifest, pins what was read.

Trigger types and their payloads (repository_dispatch client_payload):
  protocol-release  {"repository": "owner/repo", "tag": "vX.Y.Z", "commit": <40 hex>}
                    runs each suite's cells for that protocol, in every suite
                    that admits it (its `repo`); none admitting it is refused;
  ns3-release       {"ref": "ghcr.io/swarm-routing/ns3-dev:<ver>-optimized-<sha7>",
                     "digest": "sha256:<64 hex>"}, the tag of a refreshed image
                    ending in -<sha7>-r<run id>-<attempt>
  tool-release      {"repository": "owner/repo", "tag": "vX.Y.Z", "commit": <40 hex>}
                    both rerun each suite for every protocol it admits at its latest
                    release, given as --release ARM=TAG@COMMIT (the workflow
                    resolves them). An ns-3 release runs only once ns3-image.lock
                    names it, so a run never leaves the org's image. A tool
                    release replaces the routing-bench (harness) dependency's
                    repository and commit; any other trigger puts it at the
                    lock's (with the NS3-001 guard).

Each protocol's dependencies (swarm-core, routing-bench, ...) are read from its
cell workflow at the released commit (--cell-workflow ARM=FILE): the
`dependencies: |` block of a reusable-benchmark-cell.yml caller in build mode,
one `name=owner/repo@<40 hex>[:subdir]` per line. A protocol without one fails.

The plan is swarm-routing/sim-tools' ns3-campaign format: name
[<suite>-]<trigger>-<arm>-<subject> (no prefix for the global suite; the run
directory <date>-<name>), the suite's base pinned by digest
(`<ver>-optimized@sha256:...`, so the image is built FROM it and a moved tag
stops the build), arms [<protocol>, <reference>, <stock arms>...], seeds, the
suite's budget_minutes (ns3-campaign dispatch refuses a larger estimate), the
protocol's module first (it names the campaign image), then its dependencies,
one cell per family with the family's parameters as flags and its seed `blocks`. Its header records
the suite and the trigger, which `record` copies into the run's manifest `notes` as a
`trigger: ...` line (the overview reads it). Stdlib only; reads no network.
"""

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SUITES_DIR = os.path.join(REPO, "suites")
GLOBAL_SUITE = os.path.join(SUITES_DIR, "global.toml")
TYPES = ("protocol-release", "ns3-release", "tool-release")
REPOSITORY = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
BASE_REF = re.compile(
    r"^ghcr\.io/swarm-routing/ns3(?:-dev)?:([0-9]+\.[0-9]+(?:\.[0-9]+)?)"
    r"-optimized-[0-9a-f]{7}(?:-r[0-9]+-[0-9]+)?$"
)
MODULE = re.compile(
    r"^([a-z0-9][a-z0-9-]*)=([A-Za-z0-9-]+/[A-Za-z0-9._-]+)@([0-9a-f]{40})(?::([A-Za-z0-9._/-]+))?$"
)
RELEASE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*)=(v[^@\s]+)@([0-9a-f]{40})$")
HARNESS_DEP = "routing-bench"
HARNESS_SUBDIR = "ns3/routing-bench"
# tools/validate_run.py SUITE_URL: the suite file at a commit of this repository.
SUITE_URL = re.compile(
    r"^https://github\.com/swarm-routing/benchmarks/blob/[0-9a-f]{40}/"
    r"suites/[a-z0-9][a-z0-9._-]*\.toml$"
)
PLAN_FILE = "plan.toml"
RUNS_DIR = os.path.join(REPO, "runs")
# A run directory's name, <date>-<campaign> (validate_run.py's RUN_DIR).
RUN_NAME = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9][a-z0-9._-]*$")


class Refused(Exception):
    """A trigger or its inputs this tool will not turn into a plan."""


def payload_errors(kind, p):
    """Every problem of one payload of trigger type `kind`."""
    if kind not in TYPES:
        return [f"type {kind!r} is none of {', '.join(TYPES)}"]
    if not isinstance(p, dict):
        return ["payload: not a JSON object"]
    want = {"ref", "digest"} if kind == "ns3-release" else {"repository", "tag", "commit"}
    errs = [f"payload: no {k}" for k in sorted(want - set(p))]
    errs += [f"payload: {k} is not a {kind} key" for k in sorted(set(p) - want)]
    if errs:
        return errs
    checks = (
        (("ref", BASE_REF, "an immutable ns3-dev <ver>-optimized-<sha7>[-r<run id>-<attempt>] tag"),
         ("digest", DIGEST, "a sha256 digest"))
        if kind == "ns3-release"
        else (("repository", REPOSITORY, "owner/repo"),
              ("tag", TAG, "a vX.Y.Z release tag"),
              ("commit", COMMIT, "a 40-character commit"))
    )  # fmt: skip
    for key, pattern, what in checks:
        if not isinstance(p[key], str) or not pattern.match(p[key]):
            errs.append(f"payload: {key} {p[key]!r} is not {what}")
    return errs


def cell_dependencies(text):
    """The `dependencies: |` block of a cell workflow: [{name, repo, commit, subdir}]."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(r"^\s*dependencies:\s*\|\s*$", line):
            indent = len(line) - len(line.lstrip())
            out = []
            for dep in lines[i + 1 :]:
                if dep.strip() and len(dep) - len(dep.lstrip()) <= indent:
                    break
                if not dep.strip():
                    continue
                m = MODULE.match(dep.strip())
                if not m:
                    raise Refused(
                        f"dependency line {dep.strip()!r} is not name=owner/repo@<commit>[:subdir]"
                    )
                out.append({"name": m[1], "repo": m[2], "commit": m[3], "subdir": m[4] or ""})
            if out:
                return out
    raise Refused("no `dependencies: |` block (a build-mode reusable-benchmark-cell.yml caller)")


def _slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _flag(key, value):
    if value is True:
        return f"--{key}"
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise Refused(f"parameter {key}={value!r} has no flag form")
    return f"--{key}={value}"


def lock_pins(text):
    """The base image and harness swarm-routing/.github's ns3-image.lock names."""
    v = dict(
        ln.split("=", 1)
        for ln in text.splitlines()
        if "=" in ln and not ln.lstrip().startswith("#")
    )

    def get(key, pattern):
        got = v.get(key, "")
        if not pattern.fullmatch(got):
            raise Refused(f"ns3-image.lock: {key} {got!r} is missing or malformed")
        return got

    revision = get("IMAGE_OPTIMIZED_REVISION", COMMIT)
    # The tag that names the digest (swarm-routing/.github#1355). A refreshed
    # image's ends in -r<run id>-<attempt>, which the revision does not tell; a
    # lock from before the key gets the tag its version and revision make.
    made = f"{v.get('NS3_VERSION')}-optimized-{revision[:7]}"
    tag = v.get("IMAGE_OPTIMIZED_TAG", made)
    if not re.fullmatch(re.escape(made) + r"(?:-r[0-9]+-[0-9]+)?", tag):
        raise Refused(
            f"ns3-image.lock: IMAGE_OPTIMIZED_TAG {tag!r} is not {made}[-r<run id>-<attempt>]"
        )
    ref = f"{v.get('NS3_IMAGE_REPO')}:{tag}"
    if not BASE_REF.fullmatch(ref):
        raise Refused(f"ns3-image.lock: {ref} is not an ns3-dev optimized tag")
    return {
        "base_image": {"ref": ref, "digest": get("IMAGE_OPTIMIZED_DIGEST", DIGEST)},
        "harness": {
            "repo": get("ROUTING_BENCH_REPO", REPOSITORY),
            "commit": get("ROUTING_BENCH_BUILD_COMMIT", COMMIT),
            "subdir": HARNESS_SUBDIR,
        },
    }


def read_lock(path):
    with open(path, encoding="utf-8") as f:
        return lock_pins(f.read())


def pinned(suite, pins):
    """`suite` with the lock's image and harness; a suite with its own is refused."""
    own = sorted(set(pins) & set(suite))
    if own:
        raise Refused(f"suite {suite['name']}: {', '.join(own)} comes from ns3-image.lock (#244)")
    return {**suite, **pins}


def _spec(name, repo, commit, subdir):
    return f"{name}={repo}@{commit}" + (f":{subdir}" if subdir else "")


def plan_text(suite, arm, release, deps, name, trigger):
    """One ns3-campaign plan: `arm` at `release` (tag, commit) with `deps`."""
    entry = suite["admitted"][arm]
    base = BASE_REF.match(suite["base_image"]["ref"])
    if not base:
        raise Refused(f"base image {suite['base_image']['ref']} is not an ns3-dev optimized tag")
    tag, commit = release
    lines = [
        f"# Generated by tools/release_run.py from suites/{suite['name']}.toml (#24).",
        f"# suite: {suite['name']}",
        f"# trigger: {trigger}",
        f"# {arm} {tag} against {suite['reference']}, on {suite['base_image']['ref']}",
        f"#   @{suite['base_image']['digest']}",
        f'name = "{name}"',
        f'base = "{base[1]}-optimized@{suite["base_image"]["digest"]}"',
        "arms = ["
        + ", ".join(f'"{a}"' for a in [arm, suite["reference"], *suite.get("stock", [])])
        + "]",
        f'reference = "{suite["reference"]}"',
        f"seeds = {suite['seeds']}",
        f"first_seed = {suite['first_seed']}",
        *([f"budget_minutes = {suite['budget_minutes']}"] if "budget_minutes" in suite else []),
        "modules = [",
        f'  "{_spec(arm, entry["repo"], commit, entry.get("subdir", ""))}",',
    ]
    lines += [f'  "{_spec(d["name"], d["repo"], d["commit"], d["subdir"])}",' for d in deps]
    lines.append("]")
    if "install" in entry:
        lines += ["", "[install]", f"{arm} = {json.dumps(entry['install'])}"]
    for fam, spec in suite["families"].items():
        args = " ".join(_flag(k, v) for k, v in spec["parameters"].items())
        lines += ["", f"[cells.{fam}]", f'args = "{args}"']
        if "blocks" in spec:
            lines.append(f"blocks = {spec['blocks']}")
    return "\n".join(lines) + "\n"


def plans(suite, kind, payload, releases, workflows):
    """{name: text} for one trigger. `releases` maps arm -> (tag, commit) and
    `workflows` arm -> its cell workflow's text."""
    errs = payload_errors(kind, payload)
    if errs:
        raise Refused("; ".join(errs))
    admitted = suite["admitted"]
    for arm, entry in admitted.items():
        if "repo" not in entry:
            raise Refused(f"suite admitted.{arm} has no repo")
    if kind == "protocol-release":
        arms = [
            a for a, e in admitted.items() if e["repo"].lower() == payload["repository"].lower()
        ]
        if not arms:
            raise Refused(f"{payload['repository']} is no protocol the suite admits")
        releases = {arms[0]: (payload["tag"], payload["commit"])}
        subject = payload["tag"]
    else:
        missing = sorted(set(admitted) - set(releases))
        if missing:
            raise Refused(f"no --release for {', '.join(missing)} (every admitted protocol reruns)")
        if kind == "ns3-release":
            for k in ("ref", "digest"):
                if payload[k] != suite["base_image"][k]:
                    raise Refused(
                        f"payload {k} is not ns3-image.lock's {suite['base_image'][k]}: bump "
                        "the lock in swarm-routing/.github first"
                    )
            subject = payload["ref"].rsplit(":", 1)[1]
        else:
            subject = f"{payload['repository'].rsplit('/', 1)[1]}-{payload['tag']}"
    out = {}
    for arm, release in sorted(releases.items()):
        if arm not in admitted:
            raise Refused(f"--release {arm}: not admitted to the suite")
        if arm not in workflows:
            raise Refused(f"no --cell-workflow for {arm}")
        deps = cell_dependencies(workflows[arm])
        hits = [d for d in deps if d["name"] == HARNESS_DEP]
        if not hits:
            raise Refused(f"{arm}'s cell workflow has no {HARNESS_DEP} dependency")
        if kind == "tool-release":
            hits[0].update(repo=payload["repository"], commit=payload["commit"])
        else:
            # The lock's harness, not the release's own pin: a protocol
            # released before ns3-image.lock's harness (its NS3-001 guard) still
            # runs on the lock's image with that guard (#23).
            hits[0].update({k: suite["harness"][k] for k in ("repo", "commit", "subdir")})
        trigger = f"{kind} " + " ".join(f"{k}={payload[k]}" for k in sorted(payload))
        prefix = "" if suite["name"] == "global" else f"{suite['name']}-"
        name = _slug(f"{prefix}{kind}-{arm}-{subject}")
        out[name] = plan_text(suite, arm, release, deps, name, trigger)
    return out


def all_plans(suites, kind, payload, releases, workflows):
    """{name: text} over every suite whose `triggers` names `kind` (#23): a
    protocol release plans each suite that admits the protocol, an ns-3 or tool
    release every protocol each such suite admits. Refused when none applies."""
    out = {}
    for suite in suites:
        if kind not in suite.get("triggers", []):
            continue
        adm = suite["admitted"]
        if kind == "protocol-release":
            repo = str(payload.get("repository", "")).lower()
            if not any(str(e.get("repo", "")).lower() == repo for e in adm.values()):
                continue
            got = plans(suite, kind, payload, {}, workflows)
        else:
            mine = {a: r for a, r in releases.items() if a in adm}
            got = plans(suite, kind, payload, mine, workflows)
        clash = set(got) & set(out)
        if clash:
            raise Refused(f"two suites plan {', '.join(sorted(clash))}")
        out.update(got)
    if not out:
        errs = payload_errors(kind, payload)
        raise Refused("; ".join(errs) or f"no suite runs {kind} for this payload")
    return out


def load_suites(paths):
    """The suites at `paths`, else every suites/<name>.toml."""
    if not paths:
        paths = sorted(
            os.path.join(SUITES_DIR, f) for f in os.listdir(SUITES_DIR) if f.endswith(".toml")
        )
    out = []
    for path in paths:
        with open(path, "rb") as f:
            out.append(tomllib.load(f))
    return out


def admitted(suites):
    """Every protocol any suite admits: {arm: repo}; one arm, one repo."""
    out = {}
    for suite in suites:
        for arm, entry in suite["admitted"].items():
            repo = entry.get("repo", "")
            if out.setdefault(arm, repo).lower() != repo.lower():
                raise Refused(f"admitted.{arm}: {out[arm]} in one suite, {repo} in another")
    return out


def _header(lines, key):
    hits = [ln[len(f"# {key}: ") :] for ln in lines if ln.startswith(f"# {key}: ")]
    if len(hits) != 1:
        raise Refused(f"{PLAN_FILE}: no single `# {key}:` line (not a release_run.py plan)")
    return hits[0]


def record(run_dir, commit, runs_root=RUNS_DIR):
    """Make the run directory `ns3-campaign collect` wrote from one of this
    tool's plans a release run: the preregistration is the plan's suite (its
    `# suite:` line) at `commit`, the commit that planned it (validate_run.py
    then checks the run against that version), the plan stays in the run as
    `other`, and the notes carry the plan's trigger, before any line added by
    hand (#265). A `confirms:` line is not carried over: it excuses an image off
    the lock, so a person adds it after recording (#262). Running it again changes nothing (golden rule 5). Only a run directory directly under `runs_root`
    (runs/) is written: the path is rebuilt from its checked name, never taken
    as given."""
    if not COMMIT.match(commit):
        raise Refused(f"--commit {commit} is not a 40-character commit")
    name = os.path.basename(os.path.normpath(run_dir))
    if not RUN_NAME.match(name):
        raise Refused(f"{run_dir}: not a run directory, <date>-<campaign>")
    root = os.path.realpath(runs_root)
    run_dir = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(run_dir) != root:
        raise Refused(f"{run_dir}: not directly under {root}")
    path = os.path.join(run_dir, "manifest.json")
    with open(path, encoding="utf-8") as f:
        m = json.load(f)
    with open(os.path.join(run_dir, PLAN_FILE), encoding="utf-8") as f:
        lines = f.read().splitlines()
    trigger = _header(lines, "trigger")
    suite_url = (
        f"https://github.com/swarm-routing/benchmarks/blob/{commit}/suites/"
        f"{_header(lines, 'suite')}.toml"
    )
    if not SUITE_URL.match(suite_url):
        raise Refused(f"{suite_url} is not suites/<name>.toml at a commit")
    pre = m.get("preregistration")
    if pre not in ({"path": PLAN_FILE}, {"url": suite_url}):
        raise Refused(f"preregistration {pre} is neither {PLAN_FILE} nor {suite_url}")
    plan = [e for e in m.get("files", []) if e.get("path") == PLAN_FILE]
    if len(plan) != 1:
        raise Refused(f"files: {PLAN_FILE} is not listed once")
    plan[0]["kind"] = "other"
    m["preregistration"] = {"url": suite_url}
    notes = (
        "A release run (swarm-routing/benchmarks#24): plan.toml is the campaign plan "
        "tools/release_run.py generated from the suite the preregistration pins.\n"
        f"trigger: {trigger}"
    )
    # Lines as the validator splits them, each with its own terminator.
    own, old = notes.splitlines(), (m.get("notes") or notes).splitlines(keepends=True)
    added = [
        x
        for x in old
        if "".join(x.splitlines()) not in own and not x.strip().startswith("confirms:")
    ]
    m["notes"] = "\n".join([notes, "".join(added)] if added else [notes])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2)
        f.write("\n")
    return trigger


def _pairs(items, what):
    out = {}
    for item in items or []:
        arm, sep, value = item.partition("=")
        if not sep or not arm or not value:
            raise Refused(f"{what} {item!r} is not ARM=VALUE")
        out[arm] = value
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--self-test", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    pl = sub.add_parser("payload")
    pl.add_argument("type")
    pl.add_argument("json")
    ad = sub.add_parser("admitted")
    ad.add_argument("--suite", action="append", help="a suite file (default: every suite)")
    pn = sub.add_parser("plan")
    pn.add_argument("--type", required=True)
    pn.add_argument("--payload", required=True)
    pn.add_argument("--out", required=True)
    pn.add_argument("--ns3-lock", required=True, help="swarm-routing/.github's ns3-image.lock")
    pn.add_argument("--suite", action="append", help="a suite file (default: every suite)")
    pn.add_argument("--release", action="append", help="ARM=TAG@COMMIT (ns3- and tool-release)")
    pn.add_argument(
        "--cell-workflow", action="append", help="ARM=FILE, the protocol's cell workflow"
    )
    rc = sub.add_parser("record")
    rc.add_argument("run_dir", help="runs/<date>-<campaign> (only its name is read)")
    rc.add_argument("--commit", required=True, help="the commit of this repo that planned it")
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    try:
        if args.cmd == "payload":
            payload = json.loads(args.json)
            errs = payload_errors(args.type, payload)
            if errs:
                raise Refused("; ".join(errs))
            print(json.dumps(payload, sort_keys=True))
            return 0
        if args.cmd == "admitted":
            for arm, repo in sorted(admitted(load_suites(args.suite)).items()):
                print(f"{arm}\t{repo}")
            return 0
        if args.cmd == "plan":
            pins = read_lock(args.ns3_lock)
            suites = [pinned(s, pins) for s in load_suites(args.suite)]
            releases = {}
            for arm, value in _pairs(args.release, "--release").items():
                m = RELEASE.match(f"{arm}={value}")
                if not m:
                    raise Refused(f"--release {arm}={value} is not ARM=vX.Y.Z@<40 hex>")
                releases[arm] = (m[2], m[3])
            workflows = {}
            for arm, path in _pairs(args.cell_workflow, "--cell-workflow").items():
                with open(path, encoding="utf-8") as f:
                    workflows[arm] = f.read()
            out = all_plans(suites, args.type, json.loads(args.payload), releases, workflows)
            os.makedirs(args.out, exist_ok=True)
            for name, text in out.items():
                path = os.path.join(args.out, f"{name}.toml")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                print(path)
            return 0
        if args.cmd == "record":
            print(f"{args.run_dir}\ttrigger: {record(args.run_dir, args.commit)}")
            return 0
    except (Refused, ValueError, OSError, tomllib.TOMLDecodeError) as e:
        print(f"release_run: {e}", file=sys.stderr)
        return 1
    p.print_help()
    return 2


# --- self-test ---------------------------------------------------------------

_ARA = "36c820a1b6f2570f2a40991259402e3bc4da5b2f"
_CORE = "swarm-core=swarm-routing/swarm-adapter-ns3@36d9d75eddbd2c8489bfaba822f7abd89163463a"
_BENCH = "routing-bench=swarm-routing/ns3-tools@3d279b83392a00288050574cee4288f30205658b:ns3/routing-bench"
_WORKFLOW = f"""jobs:
  cell:
    with:
      modules: ara=ns3
      dependencies: |
        {_CORE}
        {_BENCH}
    other: x
"""
# The plan landed for benchmarks#194 (sim-tools campaigns/global-ara-v0-5-0.toml),
# without its comments and its static-mesh `blocks`: what the generator must match.
_ARGS = (
    "--scenario=paper --nNodes=50 --time=300 --areaX=1500 --areaY=300 --speed=20 "
    "--pause={} --range=300 --propagation=range --mobility=rwp --transport=udp --diag"
)


_LOCK = f"""# a comment, KEY=x
NS3_VERSION=3.49
NS3_IMAGE_REPO=ghcr.io/swarm-routing/ns3-dev
IMAGE_OPTIMIZED_DIGEST=sha256:{"1" * 64}
IMAGE_OPTIMIZED_REVISION=81374d9{"0" * 33}
ROUTING_BENCH_REPO=swarm-routing/sim-tools
ROUTING_BENCH_BUILD_COMMIT={"2" * 40}
"""


# A driver at its cap for two calls, then done: it logs one cell per call, and
# would send a cell twice if a call were cut short.
_DRIVER = """\
import os, sys
work = sys.argv[sys.argv.index("--work") + 1]
if os.path.exists(os.path.join(work, "broken")):
    sys.exit("dispatch refused")
log = os.path.join(work, "runs.tsv")
n = len(open(log).readlines()) if os.path.exists(log) else 0
open(log, "a").write(f"cell-{n}\\t{n}\\n")
done = n + 1 >= int(os.environ["CALLS"])
print("all 3 job(s) dispatched" if done else "cap 1 reached; 1 of 3 dispatched", file=sys.stderr)
"""


def _dispatch_self_test(expect):
    """tools/dispatch_cells.sh on a stand-in driver: its exit codes, and no call cut short."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dispatch_cells.sh")
    with tempfile.TemporaryDirectory() as d:
        pkg = os.path.join(d, "ns3_tool")
        os.makedirs(pkg)
        for name, text in (("__init__.py", ""), ("campaign.py", _DRIVER)):
            with open(os.path.join(pkg, name), "w", encoding="utf-8") as f:
                f.write(text)

        def sent(calls, minutes, broken=False):
            work = tempfile.mkdtemp(dir=d)
            if broken:
                open(os.path.join(work, "broken"), "w").close()
            env = {**os.environ, "PYTHONPATH": d, "PAUSE": "0", "CALLS": str(calls)}
            args = ["bash", script, "plan.toml", work, str(minutes)]
            rc = subprocess.run(args, env=env, capture_output=True, check=False).returncode
            log = os.path.join(work, "runs.tsv")
            if not os.path.exists(log):
                return rc, 0
            with open(log, encoding="utf-8") as f:
                return rc, len(f.readlines())

        expect("dispatch: all sent at once", sent(1, 5), (0, 1))
        expect("dispatch: called again at the cap", sent(3, 5), (0, 3))
        expect("dispatch: cells left when the time is up", sent(3, 0), (75, 1))
        expect("dispatch: the driver's refusal", sent(1, 5, broken=True), (1, 0))


def self_test():
    failures = []

    def expect(name, got, want):
        if got != want:
            failures.append(f"{name}: expected {want!r}, got {got!r}")

    def refused(name, fn, needle):
        try:
            fn()
        except Refused as e:
            if needle not in str(e):
                failures.append(f"{name}: refused with {e}, not {needle!r}")
            return
        failures.append(f"{name}: not refused")

    with open(GLOBAL_SUITE, "rb") as f:
        unpinned = tomllib.load(f)
    pins = lock_pins(_LOCK)
    expect(
        "lock pins",
        pins,
        {
            "base_image": {
                "ref": "ghcr.io/swarm-routing/ns3-dev:3.49-optimized-81374d9",
                "digest": "sha256:" + "1" * 64,
            },
            "harness": {
                "repo": "swarm-routing/sim-tools",
                "commit": "2" * 40,
                "subdir": "ns3/routing-bench",
            },
        },
    )
    for key in ("IMAGE_OPTIMIZED_DIGEST", "ROUTING_BENCH_BUILD_COMMIT", "NS3_VERSION"):
        refused(
            f"a lock without {key}",
            lambda key=key: lock_pins(_LOCK.replace(key, "X")),
            "ns3-image.lock: ",
        )
    made = "3.49-optimized-81374d9"
    for tag in (made, f"{made}-r51462901780-1"):
        expect(
            f"the lock's tag {tag}",
            lock_pins(f"{_LOCK}IMAGE_OPTIMIZED_TAG={tag}\n")["base_image"],
            {
                "ref": f"ghcr.io/swarm-routing/ns3-dev:{tag}",
                "digest": "sha256:" + "1" * 64,
            },
        )
    for tag in ("", "3.49-optimized", "3.49-optimized-706bf93", "3.49-debug-81374d9", f"{made}-r5"):
        refused(
            f"the lock's tag {tag!r}",
            lambda tag=tag: lock_pins(f"{_LOCK}IMAGE_OPTIMIZED_TAG={tag}\n"),
            f"IMAGE_OPTIMIZED_TAG {tag!r} is not {made}",
        )
    suite = pinned(unpinned, pins)
    refused("a suite with its own image", lambda: pinned(suite, pins), "comes from ns3-image.lock")
    pr = {"repository": "swarm-routing/ARA", "tag": "v0.5.0", "commit": _ARA}
    expect("protocol payload", payload_errors("protocol-release", pr), [])
    expect("unknown type", payload_errors("x", pr)[0].startswith("type 'x'"), True)
    expect(
        "short commit",
        payload_errors("protocol-release", {**pr, "commit": "36c820a"})[0][:24],
        "payload: commit '36c820a",
    )
    expect(
        "extra key",
        payload_errors("tool-release", {**pr, "x": 1}),
        ["payload: x is not a tool-release key"],
    )
    expect(
        "ns3 payload",
        payload_errors(
            "ns3-release",
            {"ref": suite["base_image"]["ref"], "digest": suite["base_image"]["digest"]},
        ),
        [],
    )
    # a refreshed image's tag (swarm-routing/sim-containers#356)
    for tail, errors in (("-r51062269048-1", 0), ("-r51062269048", 1)):
        ref = f"ghcr.io/swarm-routing/ns3-dev:3.49-optimized-eec083e{tail}"
        got = payload_errors("ns3-release", {"ref": ref, "digest": suite["base_image"]["digest"]})
        expect(f"ns3 ref ending in {tail}", len(got), errors)
    expect(
        "rolling ns3 ref",
        len(
            payload_errors(
                "ns3-release",
                {
                    "ref": "ghcr.io/swarm-routing/ns3-dev:latest-optimized",
                    "digest": suite["base_image"]["digest"],
                },
            )
        ),
        1,
    )
    expect(
        "dependencies",
        [d["name"] for d in cell_dependencies(_WORKFLOW)],
        ["swarm-core", "routing-bench"],
    )
    refused(
        "no dependencies", lambda: cell_dependencies("jobs: {}\n"), "no `dependencies: |` block"
    )
    refused(
        "bad dependency",
        lambda: cell_dependencies("      dependencies: |\n        x=y\n"),
        "is not name=",
    )

    got = plans(suite, "protocol-release", pr, {}, {"ara": _WORKFLOW})
    expect("protocol plan names", list(got), ["protocol-release-ara-v0-5-0"])
    plan = tomllib.loads(got["protocol-release-ara-v0-5-0"])
    expect("plan arms", plan["arms"], ["ara", "aodv", *suite["stock"]])
    expect("plan budget", plan["budget_minutes"], suite["budget_minutes"])
    expect("plan base", plan["base"], f"3.49-optimized@{suite['base_image']['digest']}")
    expect("plan seeds", (plan["seeds"], plan["first_seed"]), (20, 1))
    h = suite["harness"]
    expect(
        "plan modules: the lock's harness, not the release's",
        plan["modules"],
        [
            f"ara=swarm-routing/ARA@{_ARA}:ns3",
            _CORE,
            _spec(HARNESS_DEP, h["repo"], h["commit"], h["subdir"]),
        ],
    )
    expect("plan grid-rwp", plan["cells"]["grid-rwp"]["args"], _ARGS.format(30))
    expect("plan static-mesh", plan["cells"]["static-mesh"]["args"], _ARGS.format(300))
    expect(
        "plan records the trigger",
        "# trigger: protocol-release commit=" in got["protocol-release-ara-v0-5-0"],
        True,
    )
    refused(
        "unadmitted protocol",
        lambda: plans(
            suite, "protocol-release", {**pr, "repository": "swarm-routing/OLSR"}, {}, {}
        ),
        "no protocol the suite admits",
    )
    refused(
        "no workflow",
        lambda: plans(suite, "protocol-release", pr, {}, {}),
        "no --cell-workflow for ara",
    )

    ns3 = {"ref": suite["base_image"]["ref"], "digest": suite["base_image"]["digest"]}
    every = {a: ("v1.0.0", _ARA) for a in suite["admitted"]}
    flows = {a: _WORKFLOW for a in suite["admitted"]}
    got = plans(suite, "ns3-release", ns3, every, flows)
    expect(
        "ns3 plans",
        sorted(got),
        sorted(f"ns3-release-{a}-3-49-optimized-81374d9" for a in suite["admitted"]),
    )
    refused(
        "ns3 not the lock's",
        lambda: plans(suite, "ns3-release", {**ns3, "digest": "sha256:" + "0" * 64}, every, flows),
        "bump the lock",
    )
    refused(
        "ns3 missing release",
        lambda: plans(suite, "ns3-release", ns3, {"ara": every["ara"]}, flows),
        "no --release for anthocnet",
    )

    # Every suite (#23): a protocol release plans each suite admitting it, an
    # ns-3 release only the suites whose triggers name it.
    every_suite = [pinned(s, pins) for s in load_suites(None)]
    names = {x["name"] for x in every_suite}
    expect("suites", {"global", "manet-mobility", "attack-grid"} <= names, True)
    got = all_plans(every_suite, "protocol-release", pr, {}, {"ara": _WORKFLOW})
    expect(
        "protocol plans every suite that names it",
        sorted(got),
        ["manet-mobility-protocol-release-ara-v0-5-0", "protocol-release-ara-v0-5-0"],
    )
    # attack-grid names no trigger yet (#117): planned here as if it did.
    on = [
        {**s, "triggers": ["protocol-release"]} for s in every_suite if s["name"] == "attack-grid"
    ]
    refused(
        "a suite without triggers",
        lambda: all_plans([{**on[0], "triggers": []}], "protocol-release", pr, {}, {}),
        "no suite runs protocol-release",
    )
    got.update(all_plans(on, "protocol-release", pr, {}, {"ara": _WORKFLOW}))
    grid = tomllib.loads(got["attack-grid-protocol-release-ara-v0-5-0"])["cells"]
    expect(
        "attack-grid blocks",
        {f: c.get("blocks") for f, c in grid.items()},
        {f: 2 if f.startswith("paper-base") else None for f in grid},
    )
    expect(
        "attacker flags",
        [a for a in grid["fanet-main-grayhole-3"]["args"].split() if "hole" in a],
        ["--grayhole=14,15,16,0.5"],
    )
    expect(
        "plan names its suite",
        "# suite: manet-mobility\n" in got["manet-mobility-protocol-release-ara-v0-5-0"],
        True,
    )
    got = all_plans(every_suite, "ns3-release", ns3, every, flows)
    expect(
        "ns3 plans only its suites",
        sorted(got),
        sorted(f"ns3-release-{a}-3-49-optimized-81374d9" for a in suite["admitted"]),
    )
    refused(
        "no suite admits it",
        lambda: all_plans(
            every_suite, "protocol-release", {**pr, "repository": "swarm-routing/OLSR"}, {}, {}
        ),
        "no suite runs protocol-release",
    )
    refused("bad payload, no suite", lambda: all_plans([], "ns3-release", {}, {}, {}), "no digest")
    refused(
        "two suites, one plan name",
        lambda: all_plans([suite, suite], "protocol-release", pr, {}, {"ara": _WORKFLOW}),
        "two suites plan",
    )
    expect("admitted over suites", admitted(every_suite)["ara"], "swarm-routing/ARA")
    other = {**suite, "admitted": {"ara": {"repo": "x/ARA"}}}
    refused("one arm, two repos", lambda: admitted([suite, other]), "in another")

    tool = {"repository": "swarm-routing/sim-tools", "tag": "v1.3.0", "commit": "a" * 40}
    got = plans(suite, "tool-release", tool, every, flows)
    plan = tomllib.loads(got["tool-release-ara-sim-tools-v1-3-0"])
    expect(
        "tool replaces the harness",
        plan["modules"][2],
        f"routing-bench=swarm-routing/sim-tools@{'a' * 40}:ns3/routing-bench",
    )

    with tempfile.TemporaryDirectory() as tmp:
        wf = os.path.join(tmp, "cell.yml")
        with open(wf, "w", encoding="utf-8") as f:
            f.write(_WORKFLOW)
        lock = os.path.join(tmp, "ns3-image.lock")
        with open(lock, "w", encoding="utf-8") as f:
            f.write(_LOCK)
        out = os.path.join(tmp, "plans")
        rc = main(
            [
                "plan",
                "--type",
                "protocol-release",
                "--payload",
                json.dumps(pr),
                "--out",
                out,
                "--suite",
                GLOBAL_SUITE,
                "--ns3-lock",
                lock,
                "--cell-workflow",
                f"ara={wf}",
            ]
        )
        expect("cli plan", (rc, os.listdir(out)), (0, ["protocol-release-ara-v0-5-0.toml"]))
        expect(
            "cli bad release",
            main(
                [
                    "plan",
                    "--type",
                    "ns3-release",
                    "--payload",
                    json.dumps(ns3),
                    "--out",
                    out,
                    "--ns3-lock",
                    lock,
                    "--release",
                    "ara=1.0@x",
                ]
            ),
            1,
        )
        expect("cli payload", main(["payload", "ns3-release", "{}"]), 1)
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            main(["admitted"])
        expect("cli admitted", "ara\tswarm-routing/ARA" in buf.getvalue().splitlines(), True)

    # record: what `ns3-campaign collect` writes, made a release run.
    url = f"https://github.com/swarm-routing/benchmarks/blob/{_ARA}/suites/global.toml"
    text = plans(suite, "protocol-release", pr, {}, {"ara": _WORKFLOW})[
        "protocol-release-ara-v0-5-0"
    ]
    with tempfile.TemporaryDirectory() as runs:
        run = os.path.join(runs, "2026-12-02-protocol-release-ara-v0-5-0")
        os.mkdir(run)
        with open(os.path.join(run, PLAN_FILE), "w", encoding="utf-8") as f:
            f.write(text)
        collected = {
            "schema_version": 1,
            "preregistration": {"path": PLAN_FILE},
            "files": [
                {"path": "cells/grid-rwp.txt", "kind": "cell", "sha256": "0" * 64},
                {"path": PLAN_FILE, "kind": "preregistration", "sha256": "1" * 64},
            ],
        }
        mpath = os.path.join(run, "manifest.json")

        def collect(m=collected):
            with open(mpath, "w", encoding="utf-8") as f:
                json.dump(m, f)

        collect()
        got = record(run, _ARA, runs)
        expect("record trigger", got.startswith("protocol-release commit="), True)
        with open(mpath, encoding="utf-8") as f:
            once = f.read()
        m = json.loads(once)
        expect("record preregistration", m["preregistration"], {"url": url})
        expect("record plan kind", m["files"][1], {**collected["files"][1], "kind": "other"})
        expect("record notes trigger", m["notes"].splitlines()[-1], f"trigger: {got}")
        record(run, _ARA, runs)
        with open(mpath, encoding="utf-8") as f:
            expect("record is idempotent", f.read(), once)
        for what, old, new in (
            ("an added note", "\nDispatched by hand.", None),
            ("its line endings", "\nBy hand.\r\nTwo\u2028lines.\n", None),
            ("no confirms line", "\nBy hand.\nconfirms: 2026-01-01-x", "\nBy hand.\n"),
            ("a note after confirms", "\nconfirms: 2026-01-01-x\u2028By hand.", "\nBy hand."),
            ("a note before it", "\nBy hand.\u2028confirms: 2026-01-01-x", "\nBy hand.\u2028"),
        ):
            collect({**m, "notes": m["notes"] + old})
            record(run, _ARA, runs)
            with open(mpath, encoding="utf-8") as f:
                want = m["notes"] + (old if new is None else new)
                expect(f"record keeps {what}", json.load(f)["notes"], want)
        refused("record short commit", lambda: record(run, _ARA[:7], runs), "not a 40-character")
        refused("record other suite pin", lambda: record(run, "f" * 40, runs), "is neither")
        collect({**collected, "preregistration": {"url": "https://github.com/x/issues/1"}})
        refused("record other plan", lambda: record(run, _ARA, runs), "is neither")
        collect({**collected, "files": collected["files"][:1]})
        refused("record unlisted plan", lambda: record(run, _ARA, runs), "not listed once")
        collect()
        with open(os.path.join(run, PLAN_FILE), "w", encoding="utf-8") as f:
            f.write('name = "x"\n')
        refused("record hand plan", lambda: record(run, _ARA, runs), "no single `# trigger:`")
        expect("cli record refused", main(["record", "runs/x", "--commit", _ARA]), 1)
        refused("record outside runs/", lambda: record(runs, _ARA, runs), "not a run directory")
        refused(
            "record a traversal", lambda: record(f"{run}/..", _ARA, runs), "not a run directory"
        )

    _dispatch_self_test(expect)

    for f in failures:
        print(f"FAIL {f}")
    print(f"release_run self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
