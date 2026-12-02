#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""The campaign plans a release trigger runs, generated from a suite (#24, ADR-0002).

  release_run.py payload TYPE JSON       validate one trigger's payload; prints it
                                          normalized (one line of JSON)
  release_run.py plan --type TYPE --payload JSON --out DIR
                     [--suite suites/global.toml]
                     [--release ARM=TAG@COMMIT ...] [--cell-workflow ARM=FILE ...]
                                          write one ns3-campaign plan per protocol
                                          the trigger runs into DIR/<name>.toml,
                                          and print each path
  release_run.py admitted [--suite FILE]  every admitted protocol: <arm> TAB <repo>
  release_run.py --self-test

Trigger types and their payloads (repository_dispatch client_payload):
  protocol-release  {"repository": "owner/repo", "tag": "vX.Y.Z", "commit": <40 hex>}
                    runs the suite's cells for that protocol, which the suite
                    must admit (its `repo`);
  ns3-release       {"ref": "ghcr.io/swarm-routing/ns3-dev:<ver>-optimized-<sha7>",
                     "digest": "sha256:<64 hex>"}
  tool-release      {"repository": "owner/repo", "tag": "vX.Y.Z", "commit": <40 hex>}
                    both rerun the suite for every admitted protocol at its latest
                    release, given as --release ARM=TAG@COMMIT (the workflow
                    resolves them). An ns-3 release runs only once the suite's
                    base_image names it: the suite is bumped by its own PR first,
                    so a run never leaves its suite's image. A tool release
                    replaces the routing-bench (harness) dependency's repository
                    and commit.

Each protocol's dependencies (swarm-core, routing-bench, ...) are read from its
cell workflow at the released commit (--cell-workflow ARM=FILE): the
`dependencies: |` block of a reusable-benchmark-cell.yml caller in build mode,
one `name=owner/repo@<40 hex>[:subdir]` per line. A protocol without one fails.

The plan is swarm-routing/sim-tools' ns3-campaign format: name
<trigger>-<arm>-<subject> (the run directory <date>-<name>), the suite's base
tag, arms [<protocol>, <reference>], seeds, the protocol's module first (it
names the campaign image), then its dependencies, one cell per family with the
family's parameters as flags. Its header records the trigger, which the run's
manifest carries in `notes`. Stdlib only; reads no network.
"""

import argparse
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import tomllib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GLOBAL_SUITE = os.path.join(REPO, "suites", "global.toml")
TYPES = ("protocol-release", "ns3-release", "tool-release")
REPOSITORY = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
TAG = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
BASE_REF = re.compile(
    r"^ghcr\.io/swarm-routing/ns3(?:-dev)?:([0-9]+\.[0-9]+(?:\.[0-9]+)?)-optimized-[0-9a-f]{7}$"
)
MODULE = re.compile(
    r"^([a-z0-9][a-z0-9-]*)=([A-Za-z0-9-]+/[A-Za-z0-9._-]+)@([0-9a-f]{40})(?::([A-Za-z0-9._/-]+))?$"
)
RELEASE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*)=(v[^@\s]+)@([0-9a-f]{40})$")
HARNESS_DEP = "routing-bench"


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
        (("ref", BASE_REF, "an immutable ns3-dev <ver>-optimized-<sha7> tag"),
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


def _spec(name, repo, commit, subdir):
    return f"{name}={repo}@{commit}" + (f":{subdir}" if subdir else "")


def plan_text(suite, arm, release, deps, name, trigger):
    """One ns3-campaign plan: `arm` at `release` (tag, commit) with `deps`."""
    entry = suite["admitted"][arm]
    base = BASE_REF.match(suite["base_image"]["ref"])
    if not base:
        raise Refused(
            f"suite base_image {suite['base_image']['ref']} is not an ns3-dev optimized tag"
        )
    tag, commit = release
    lines = [
        f"# Generated by tools/release_run.py from suites/{suite['name']}.toml (#24).",
        f"# trigger: {trigger}",
        f"# {arm} {tag} against {suite['reference']}, on {suite['base_image']['ref']}",
        f"#   @{suite['base_image']['digest']}",
        f'name = "{name}"',
        f'base = "{base[1]}-optimized"',
        f'arms = ["{arm}", "{suite["reference"]}"]',
        f'reference = "{suite["reference"]}"',
        f"seeds = {suite['seeds']}",
        f"first_seed = {suite['first_seed']}",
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
                        f"payload {k} is not the suite's base_image.{k}: bump "
                        f"suites/{suite['name']}.toml by its own PR first"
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
        if kind == "tool-release":
            hits = [d for d in deps if d["name"] == HARNESS_DEP]
            if not hits:
                raise Refused(f"{arm}'s cell workflow has no {HARNESS_DEP} dependency")
            hits[0].update(repo=payload["repository"], commit=payload["commit"])
        trigger = f"{kind} " + " ".join(f"{k}={payload[k]}" for k in sorted(payload))
        name = _slug(f"{kind}-{arm}-{subject}")
        out[name] = plan_text(suite, arm, release, deps, name, trigger)
    return out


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
    ad.add_argument("--suite", default=GLOBAL_SUITE)
    pn = sub.add_parser("plan")
    pn.add_argument("--type", required=True)
    pn.add_argument("--payload", required=True)
    pn.add_argument("--out", required=True)
    pn.add_argument("--suite", default=GLOBAL_SUITE)
    pn.add_argument("--release", action="append", help="ARM=TAG@COMMIT (ns3- and tool-release)")
    pn.add_argument(
        "--cell-workflow", action="append", help="ARM=FILE, the protocol's cell workflow"
    )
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
            with open(args.suite, "rb") as f:
                for arm, entry in tomllib.load(f)["admitted"].items():
                    print(f"{arm}\t{entry.get('repo', '')}")
            return 0
        if args.cmd == "plan":
            with open(args.suite, "rb") as f:
                suite = tomllib.load(f)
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
            out = plans(suite, args.type, json.loads(args.payload), releases, workflows)
            os.makedirs(args.out, exist_ok=True)
            for name, text in out.items():
                path = os.path.join(args.out, f"{name}.toml")
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
                print(path)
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
        suite = tomllib.load(f)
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
    expect("plan arms", plan["arms"], ["ara", "aodv"])
    expect("plan base", plan["base"], "3.48-optimized")
    expect("plan seeds", (plan["seeds"], plan["first_seed"]), (20, 1))
    expect("plan modules", plan["modules"], [f"ara=swarm-routing/ARA@{_ARA}:ns3", _CORE, _BENCH])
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
        sorted(f"ns3-release-{a}-3-48-optimized-fb7596b" for a in suite["admitted"]),
    )
    refused(
        "ns3 not the suite's",
        lambda: plans(suite, "ns3-release", {**ns3, "digest": "sha256:" + "0" * 64}, every, flows),
        "bump",
    )
    refused(
        "ns3 missing release",
        lambda: plans(suite, "ns3-release", ns3, {"ara": every["ara"]}, flows),
        "no --release for anthocnet",
    )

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
                    "--release",
                    "ara=1.0@x",
                ]
            ),
            1,
        )
        expect("cli payload", main(["payload", "ns3-release", "{}"]), 1)
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            main(["admitted"])
        expect("cli admitted", buf.getvalue().splitlines()[-1], "ara\tswarm-routing/ARA")

    for f in failures:
        print(f"FAIL {f}")
    print(f"release_run self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
