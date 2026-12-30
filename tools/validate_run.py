#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""Validate benchmark runs: the manifest, the marker data, and immutability.

A run is a directory runs/<yyyy-mm-dd>-<campaign>/ holding manifest.json and
the files it lists (cells of raw marker lines, the pre-registration, others).

  validate_run.py check RUN_DIR [...]     one or more runs, fully
  validate_run.py all [RUNS_ROOT]         every entry of runs/ (default: this
                                          repo's runs/); a directory without a
                                          manifest fails (golden rule 11); then
                                          every suite under suites/ (--suites DIR)
                                          check and all read ns3-image.lock's
                                          history from --ns3-lock DIR (default
                                          $NS3_IMAGE_LOCK_REPO, else the cache
                                          `make ns3-lock` fills) and fail without it
  validate_run.py manifest FILE          a manifest alone: schema and the checks
                                          that need no data (e.g. the example)
  validate_run.py legacy all [ROOT]       every legacy cell under legacy/ (default:
                                          this repo's) and each source's generated
                                          INDEX.md (ADR-0003)
  validate_run.py legacy check CELL [...] one or more legacy cell directories
  validate_run.py immutable [--base REF]  refuse a change to a merged run or legacy
                                          cell: any edit, deletion or addition under
                                          a run or cell directory that exists at the
                                          merge base with REF (default origin/main;
                                          rule 10); legacy/<source>/INDEX.md is
                                          generated and may change
  validate_run.py --self-test             every check, on fixtures built in a
                                          temporary directory

What a full check enforces:
  - manifest.json against schemas/manifest.schema.json (a stdlib interpreter of
    the keywords that schema uses; an unsupported keyword is an error, so the
    schema can never say more than is checked);
  - the directory is <date>-<campaign>; the base image tag's ns-3 version is the
    manifest's; the campaign image is not a rolling tag, and a campaign tag
    <commit7>-<basesha7>[-optimized] names a module commit; the harness module is a module;
  - every file in the directory is listed with its sha256, and every listed file
    is there; the pre-registration, when a path, is a listed file;
  - every cell parses under the marker contract schemas/markers/v<N>.json the
    manifest names: each ##NAME## known, ##RUN## rows well formed, ##CONFIG##,
    ##RUN## and ##PROV## present, a ##HARNESS## version equal to N;
  - per scenario, the data's arms are the manifest's, and each arm ran exactly
    the manifest's seeds (>= 20, golden rule 6), once each;
  - per cell, and per seed slice of one (a block opens at each ##CONFIG##
    scenario line): the attackers it names are the scenario's --blackhole and
    --grayhole=<ids>,<p>, which ##CONFIG## prints as grayhole= and
    grayholeDrop=, and none when it has none; every key of the scenario's
    parameters that the ##CONFIG## line carries has the manifest's value there,
    and its protocols= are the
    scenario's arms; each ##ARGS## line starts with harness.program, is one of
    the manifest's commands, carries every parameter ##CONFIG## does not
    (--key=value, or --key for a true flag such as diag), has the manifest's
    value for each parameter it carries, and its --protocols, when it has one,
    are the arms. ##ARGS## stays
    optional in marker contract v1: a slice without one has its commands and
    those parameters unchecked;
  - per scenario with attackers, every arm has its attack line for every seed
    (##DIAG## <seed> <arm> attack relayed= dropped=), the attackers dropped
    something of it over the seeds and never more than they were asked to
    forward, a blackhole all of that, and no seed has them relaying more frames
    than were sent: otherwise the arm is not measurable (#117);
  - every ##PROV## line names the base digest, the campaign-image digest and
    every module commit, and no other digest or commit;
  - a supersedes entry names an existing run;
  - the base image digest is the IMAGE_OPTIMIZED_DIGEST swarm-routing/.github's
    ns3-image.lock named on the run's date (its history in a clone, --ns3-lock;
    a run before the lock's first version is not checked), unless the notes
    name the run it confirms, `confirms: <run>` (#211): an earlier one on the
    same digest that passes this check without a `confirms` line (#262);
  - when the preregistration is the URL of suites/<name>.toml at a commit of
    swarm-routing/benchmarks, the run against that version of the suite (read
    with git show): the suite's base image ref and digest, its seeds, one
    scenario per family with the family's parameters and no other, the
    reference arm and every stock arm in each, and every other arm admitted.

What a suite check enforces (suites/<name>.toml, ADR-0002 item 3): exactly the
keys schema_version (1), name (the file's), reference, first_seed, seeds (>= 20),
admitted (the
protocols other than the reference: each its repo, and optionally subdir or
install; a label needs its evidence URL) and
families (each its parameters, and optionally blocks, the jobs a plan splits
its seeds over); a suite under suites/ also its
budget_minutes (runner-minutes per plan, > 0) and triggers (the release
triggers that run it), which a version a run pinned may lack; optionally stock
(arms every scenario runs besides the reference, neither it nor admitted). Only
a version a run pinned may name its base_image (an immutable -optimized-<sha7>
or -optimized-<sha7>-r<run id>-<attempt> ref and its digest) and harness (the
routing-bench repo, commit and subdir): since #244 both come from
ns3-image.lock when a plan is written.

What a legacy check enforces (legacy/<source>/<cell>/, ADR-0003): the manifest
against schemas/legacy-manifest.schema.json; the directory holds exactly the
manifest and the cell, byte-identical to source.sha256 (the file the release
tag published); measured, images and arms are exactly what the cell's ##PROV##
and ##RUN## lines say; an unverified (rolling-tag) digest names where it was
read; the declared defects equal the ones found (garbled markers, missing
##PROV##, several commits, duplicate seeds, fewer than 20 seeds); the invalid
entry is exactly what the recorded #459 ancestry gives (swarm-routing/AntHocNet
#460: ##COMMON##/##MATCH## of a cell not known to contain the fix); a
superseded legacy cell exists; INDEX.md is the generated one.

Stdlib only. Exit 0 when everything passes, 1 on a problem, 2 on a usage error.
"""

import argparse
import contextlib
import datetime
import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA_PATH = os.path.join(REPO, "schemas", "manifest.schema.json")
MARKERS_DIR = os.path.join(REPO, "schemas", "markers")
EXAMPLE_PATH = os.path.join(REPO, "schemas", "examples", "manifest.example.json")
VERDICT_SCHEMA_PATH = os.path.join(REPO, "schemas", "verdict.schema.json")
LOSSES_SCHEMA_PATH = os.path.join(REPO, "schemas", "losses.schema.json")
INDEX_SCHEMA_PATH = os.path.join(REPO, "schemas", "runs-index.schema.json")
VERDICTS_DIR = os.path.join(REPO, "verdicts")
# verdicts/<yyyy-mm-dd>-<campaign>.json is a run's verdict; any other name there
# is an aggregate its own generator writes and checks (the index, the overview).
LOSSES = "losses"  # verdicts/losses/<run>.json: attacked against control (#117)
RUN_VERDICT = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9][a-z0-9._-]*\.json$")
MANIFEST = "manifest.json"

MARKER = re.compile(r"^##([A-Z]+)##(?:\s+(.*))?$")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
BASE_TAG = re.compile(r":([0-9]+\.[0-9]+(?:\.[0-9]+)?)-")
# <commit7>-<basesha7>, or with the -optimized profile suffix that
# swarm-routing/.github reusable-ns3-image.yml appends to every tag it pushes.
CAMPAIGN_TAG = re.compile(r"^([0-9a-f]{7})-([0-9a-f]{7})(-optimized)?$")
# A campaign image's package: <repo>-dev, or <repo>-ns3-campaign before
# swarm-routing/.github#370. Any other package is a release image (<repo>, or
# <repo>-ns3 before #370); the base packages are neither.
CAMPAIGN_REPO = re.compile(r"-(ns3-campaign|dev)$")
BASE_REPOS = {"ghcr.io/swarm-routing/ns3", "ghcr.io/swarm-routing/ns3-dev"}

# --- the JSON Schema subset ---------------------------------------------------

ANNOTATIONS = {"$schema", "$id", "title", "description", "$defs"}
KEYWORDS = {
    "$ref",
    "type",
    "const",
    "enum",
    "pattern",
    "minLength",
    "minimum",
    "items",
    "minItems",
    "uniqueItems",
    "properties",
    "required",
    "additionalProperties",
    "anyOf",
}
TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
}


def unsupported_keywords(schema, where="$"):
    """Keywords of `schema` this interpreter does not enforce (must be none)."""
    out = []
    if isinstance(schema, dict):
        for k, v in schema.items():
            if k not in KEYWORDS and k not in ANNOTATIONS:
                out.append(f"{where}.{k}")
            if k in ("properties", "$defs"):
                for name, sub in v.items():
                    out += unsupported_keywords(sub, f"{where}.{k}.{name}")
            elif k == "items" or (k == "additionalProperties" and isinstance(v, dict)):
                out += unsupported_keywords(v, f"{where}.{k}")
            elif k == "anyOf":
                for i, sub in enumerate(v):
                    out += unsupported_keywords(sub, f"{where}.anyOf[{i}]")
    return out


def _same(a, b):
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def schema_errors(inst, schema, root, path="manifest"):
    """Every way `inst` breaks `schema`, as 'path: reason' strings."""
    if "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/$defs/"):
            return [f"{path}: unsupported $ref {ref}"]
        return schema_errors(inst, root["$defs"][ref[len("#/$defs/") :]], root, path)
    errs = []
    if "type" in schema and not TYPES[schema["type"]](inst):
        return [f"{path}: expected {schema['type']}, got {type(inst).__name__}"]
    if "const" in schema and not _same(inst, schema["const"]):
        errs.append(f"{path}: must be {json.dumps(schema['const'])}")
    if "enum" in schema and not any(_same(inst, e) for e in schema["enum"]):
        errs.append(f"{path}: must be one of {', '.join(map(json.dumps, schema['enum']))}")
    if isinstance(inst, str):
        if "pattern" in schema and not re.search(schema["pattern"], inst):
            errs.append(f"{path}: {inst!r} does not match {schema['pattern']}")
        if len(inst) < schema.get("minLength", 0):
            errs.append(f"{path}: shorter than {schema['minLength']}")
    if TYPES["number"](inst) and "minimum" in schema and inst < schema["minimum"]:
        errs.append(f"{path}: below the minimum {schema['minimum']}")
    if isinstance(inst, list):
        if len(inst) < schema.get("minItems", 0):
            errs.append(f"{path}: {len(inst)} items, at least {schema['minItems']} required")
        if schema.get("uniqueItems"):
            seen = [json.dumps(i, sort_keys=True) for i in inst]
            if len(set(seen)) != len(seen):
                errs.append(f"{path}: items are not unique")
        if "items" in schema:
            for i, item in enumerate(inst):
                errs += schema_errors(item, schema["items"], root, f"{path}[{i}]")
    if isinstance(inst, dict):
        for key in schema.get("required", []):
            if key not in inst:
                errs.append(f"{path}: missing required '{key}'")
        props = schema.get("properties", {})
        for key, val in inst.items():
            if key in props:
                errs += schema_errors(val, props[key], root, f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: unknown field '{key}'")
            elif isinstance(schema.get("additionalProperties"), dict):
                errs += schema_errors(val, schema["additionalProperties"], root, f"{path}.{key}")
    if "anyOf" in schema:
        branches = [schema_errors(inst, s, root, path) for s in schema["anyOf"]]
        if all(branches):
            errs.append(f"{path}: matches none of its forms ({'; '.join(b[0] for b in branches)})")
    return errs


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def known_marker_versions():
    out = {}
    for name in sorted(os.listdir(MARKERS_DIR)):
        m = re.fullmatch(r"v([0-9]+)\.json", name)
        if m:
            out[int(m.group(1))] = load_json(os.path.join(MARKERS_DIR, name))
    return out


# --- the manifest's own consistency ------------------------------------------


def manifest_errors(m, run_name=None):
    """Schema, then the checks that need no data. `run_name` is the directory's name."""
    schema = load_json(SCHEMA_PATH)
    errs = schema_errors(m, schema, schema)
    if errs:
        return errs  # the semantic checks below assume the shape
    try:
        datetime.date.fromisoformat(m["date"])
    except ValueError:
        errs.append(f"date: {m['date']} is not a calendar date")
    if run_name is not None and run_name != f"{m['date']}-{m['campaign']}":
        errs.append(f"directory {run_name} is not <date>-<campaign> = {m['date']}-{m['campaign']}")
    base = m["base_image"]
    tag_ver = BASE_TAG.search(base["ref"]).group(1)
    if tag_ver != base["ns3_version"]:
        errs.append(f"base_image: tag names ns-3 {tag_ver}, ns3_version says {base['ns3_version']}")
    if base["digest"] == m["campaign_image"]["digest"]:
        errs.append("campaign_image: same digest as the base image (the modules are not in it)")
    commits = [mod["commit"] for mod in m["modules"]]
    names = [mod["name"] for mod in m["modules"]]
    if len(set(names)) != len(names):
        errs.append("modules: a module is listed twice")
    ref = m["campaign_image"]["ref"]
    repo, tag = ref.rsplit(":", 1)
    if "latest" in tag:
        errs.append(f"campaign_image: {ref} is a rolling tag (golden rule 11)")
    elif repo in BASE_REPOS:
        errs.append(f"campaign_image: {repo} is the base image, not a campaign or release image")
    elif CAMPAIGN_REPO.search(repo):
        t = CAMPAIGN_TAG.match(tag)
        if not t:
            errs.append(f"campaign_image: tag {tag} is not <commit7>-<basesha7>[-optimized]")
        elif not any(c.startswith(t.group(1)) for c in commits):
            errs.append(f"campaign_image: tag commit {t.group(1)} is none of the modules' commits")
    elif not tag.endswith("-optimized"):
        errs.append(
            f"campaign_image: release tag {tag} is not <version>-optimized (golden rule 13)"
        )
    if m["harness"]["module"] not in names:
        errs.append(f"harness: module {m['harness']['module']} is not in modules")
    scen = [s["name"] for s in m["scenarios"]]
    if len(set(scen)) != len(scen):
        errs.append("scenarios: a scenario is listed twice")
    paths = [f["path"] for f in m["files"]]
    if len(set(paths)) != len(paths):
        errs.append("files: a path is listed twice")
    if MANIFEST in paths:
        errs.append("files: manifest.json lists itself")
    for f in m["files"]:
        if f["kind"] == "cell" and f.get("scenario") not in scen:
            errs.append(f"files: cell {f['path']} names no scenario of the manifest")
        if f["kind"] != "cell" and "scenario" in f:
            errs.append(f"files: {f['path']} is not a cell but names a scenario")
    for s in scen:
        if not any(f["kind"] == "cell" and f.get("scenario") == s for f in m["files"]):
            errs.append(f"scenarios: {s} has no cell file")
    prereg = m["preregistration"].get("path")
    listed_prereg = [f["path"] for f in m["files"] if f["kind"] == "preregistration"]
    if prereg is not None and prereg not in listed_prereg:
        errs.append(f"preregistration: {prereg} is not a files entry of kind preregistration")
    if prereg is None and listed_prereg:
        errs.append("files: a preregistration file is listed but the manifest points to a URL")
    if m["markers"]["schema_version"] not in known_marker_versions():
        errs.append(
            f"markers: schema_version {m['markers']['schema_version']} has no "
            "schemas/markers/v<N>.json"
        )
    sup = m.get("supersedes")
    if sup and run_name is not None and sup["run"] == run_name:
        errs.append("supersedes: a run cannot supersede itself")
    return errs


# --- the data ----------------------------------------------------------------


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _number(tok):
    try:
        float(tok)
        return True
    except ValueError:
        return False


def _agrees(want, got):
    """Whether the text `got` of a marker line is the manifest's value `want`."""
    if isinstance(want, bool):
        return got.lower() in (("true", "1") if want else ("false", "0"))
    if TYPES["number"](want):
        return _number(got) and float(got) == want
    return got == str(want)


def _shown(want):
    return json.dumps(want) if isinstance(want, bool) else str(want)


# The harness's packet-dropping attackers (swarm-routing/sim-tools#127): it prints
# --blackhole=<ids> as blackhole=, and --grayhole=<ids>,<p> as two keys, grayhole=
# and grayholeDrop=, each only when set.
ATTACKER_KEYS = ("blackhole", "grayhole", "grayholeDrop")


def attacker_params(params):
    """The ##CONFIG## attacker keys a scenario's parameters mean."""
    out = {}
    one = params.get("blackhole", "")
    if one != "":
        # a single id may be a number: 24.0 is the harness's 24
        out["blackhole"] = int(one) if isinstance(one, float) and one.is_integer() else one
    if params.get("grayhole", "") != "":
        ids, _, drop = str(params["grayhole"]).rpartition(",")
        out.update(grayhole=ids, grayholeDrop=drop)
    return out


def controls(m):
    """({attacked scenario: its control}, [errors]): the control is the run's one
    scenario with the same parameters and arms, and no attacker (#117)."""

    def rest(scen):
        return {k: v for k, v in scen["parameters"].items() if k not in ATTACKER_KEYS}

    out, errs = {}, []
    for scen in m["scenarios"]:
        if not attacker_params(scen["parameters"]):
            continue
        same = [
            s["name"]
            for s in m["scenarios"]
            if not attacker_params(s["parameters"])
            and _same_params(rest(s), rest(scen))
            and sorted(s["arms"]) == sorted(scen["arms"])
        ]
        if len(same) == 1:
            out[scen["name"]] = same[0]
        else:
            errs.append(
                f"{scen['name']}: {len(same)} control scenarios (the same parameters and arms, "
                "no attacker), not 1"
            )
    return out, errs


# What an attacked cell and its control may differ in: the attackers, and the
# slice of the seeds a block ran.
PAIR_FREE = {*ATTACKER_KEYS, "runs", "firstRun"}


def cell_settings(texts, numeric=()):
    """{(arm, seed): its settings} of a scenario's cell files: the ##CONFIG## and
    ##ARGS## lines of the block that holds its ##RUN## row, without PAIR_FREE.
    The keys in `numeric` are read by value (900.0 is 900)."""
    out = {}

    def fields(prefix, pairs):
        got = {k: v for k, v in pairs if k not in PAIR_FREE}  # the last one wins, as in the harness
        if "protocols" in got:
            got["protocols"] = ",".join(sorted(got["protocols"].split(",")))
        for k in got.keys() & set(numeric):
            got[k] = f"{float(got[k]):.15g}" if _number(got[k]) else got[k]
        return {f"{prefix}{k}={v}" for k, v in got.items()}

    for text in texts:
        block, rows = set(), []
        for line in [*text.splitlines(), "##CONFIG## scenario=end"]:
            mk = MARKER.match(line)
            name, body = (mk[1], (mk[2] or "").strip()) if mk else ("", "")
            toks = body.split()
            if name == "CONFIG" and toks[:1] == ["attr"]:
                block.add(body)
            elif name == "CONFIG":
                out.update(dict.fromkeys(rows, frozenset(block)))
                block, rows = fields("", _kv(body).items()), []
            elif name == "ARGS":
                with contextlib.suppress(ValueError):  # bad quoting: reported by cell_errors
                    toks = shlex.split(body)
                opts = [t[2:].partition("=") for t in toks if t.startswith("--")]
                block |= fields("--", [(k, v if eq else "true") for k, eq, v in opts])
            elif name == "RUN" and len(toks) > 1 and toks[0].isdecimal():
                rows.append((toks[1], int(toks[0])))  # another seed: reported by cell_errors
    return out


def pair_errors(m, texts):
    """Each attacked cell against its control, as the cells recorded what they ran:
    only the attackers may differ, else their difference is not the attack's (#265).
    `texts` maps a scenario to its cell files."""
    errs, scens = [], {s["name"]: s for s in m["scenarios"]}
    for name, control in controls(m)[0].items():
        numeric = [k for k, v in scens[name]["parameters"].items() if TYPES["number"](v)]
        attacked, base = (cell_settings(texts[s], numeric) for s in (name, control))
        found = {}  # what differs -> the seeds; a missing seed is reported elsewhere
        for arm, seed in sorted(set(attacked) & set(base)):
            a, b = attacked[arm, seed], base[arm, seed]
            if a != b:
                what = f"{' '.join(sorted(a - b)) or '-'} against {' '.join(sorted(b - a)) or '-'}"
                found.setdefault((arm, what), set()).add(seed)
        for (arm, what), seeds in found.items():
            errs.append(
                f"{name} {arm}: its cell and the control {control} differ in more than the "
                f"attackers: {what} (seeds {_ranges(seeds)})"
            )
    return errs


ATTACK_LINE = re.compile(r"^##DIAG## (\d+) (\S+) attack (.*)$", re.M)
HOP_TX = re.compile(r"^##DROPID## (\d+) (\S+) hopTx=([0-9]{1,18})(?!\S)", re.M)
COUNT = re.compile(r"[0-9]{1,18}")


def attack_errors(scen, seeds, texts):
    """Every arm of an attacked scenario the attack cannot be measured on (#117):
    its loss would read as unharmed. `texts` are the scenario's cell files. The
    harness prints one `attack` line per seed and arm when it has attackers."""
    if not attacker_params(scen["parameters"]):
        return []
    errs, books, sent = [], {}, {}
    for text in texts:
        for seed, arm, body in ATTACK_LINE.findall(text):
            kv = _kv(body)
            relayed, dropped = kv.get("relayed", ""), kv.get("dropped", "")
            if not (COUNT.fullmatch(relayed) and COUNT.fullmatch(dropped)):
                errs.append(f"{scen['name']} {arm} seed {seed}: malformed attack line: {body}")
                continue
            if int(seed) in books.setdefault(arm, {}):
                errs.append(f"{scen['name']} {arm} seed {seed}: a second attack line")
            books[arm][int(seed)] = int(relayed), int(dropped)
        for seed, arm, hop_tx in HOP_TX.findall(text):
            if sent.setdefault((arm, int(seed)), int(hop_tx)) != int(hop_tx):
                errs.append(f"{scen['name']} {arm} seed {seed}: two hopTx counts that differ")
    for arm in scen["arms"]:
        got = books.get(arm, {})
        where = f"{scen['name']} {arm}: not measurable"
        if set(seeds) - set(got):
            errs.append(f"{where}: no attack line for seeds {_ranges(set(seeds) - set(got))}")
        elif not any(got[s][1] for s in seeds):
            errs.append(f"{where}: the attackers dropped nothing over all seeds")
        if set(got) - set(seeds):
            errs.append(
                f"{where}: attack lines for seeds {_ranges(set(got) - set(seeds))}, "
                "not the manifest's"
            )
        excess = {s for s, (relayed, dropped) in got.items() if dropped > relayed}
        if excess:
            errs.append(
                f"{where}: the attackers dropped more packets than they were asked to "
                f"forward (seeds {_ranges(excess)})"
            )
        kept = {s for s, (relayed, dropped) in got.items() if dropped < relayed}
        if kept and "grayhole" not in attacker_params(scen["parameters"]):
            errs.append(f"{where}: a blackhole forwarded data (seeds {_ranges(kept)})")
        # An attacker is asked to forward at most every data frame sent.
        unsent = {s for s in got if (arm, s) not in sent}
        if unsent:
            errs.append(
                f"{where}: no ##DROPID## hopTx count for seeds {_ranges(unsent)}, so the frames "
                "the attackers relayed cannot be checked against the frames sent"
            )
        over = {s for s, (relayed, _) in got.items() if relayed > sent.get((arm, s), relayed)}
        if over:
            errs.append(
                f"{where}: the attackers relayed more frames than were sent, so they count "
                f"overheard ones (seeds {_ranges(over)})"
            )
    return errs


def config_errors(where, config, scen):
    """One ##CONFIG## scenario line (its key=value fields) against the manifest's scenario."""
    errs = []
    attackers = attacker_params(scen["parameters"])
    for key in ATTACKER_KEYS:
        # Both ways: attackers nobody named, and named ones the run did not have.
        want, got = str(attackers.get(key, "")), config.get(key, "")
        if got != want:
            errs.append(
                f"{where}: ##CONFIG## {key}={got or '(none)'}, the manifest's scenario "
                f"{scen['name']} means {key}={want or '(none)'}"
            )
    for key, want in scen["parameters"].items():
        if key in ATTACKER_KEYS:
            continue
        if key in config and not _agrees(want, config[key]):
            errs.append(
                f"{where}: ##CONFIG## {key}={config[key]}, the manifest's scenario "
                f"{scen['name']} says {key}={_shown(want)}"
            )
    if "protocols" in config and sorted(config["protocols"].split(",")) != sorted(scen["arms"]):
        errs.append(
            f"{where}: ##CONFIG## protocols={config['protocols']}, the manifest's scenario "
            f"{scen['name']} has arms {','.join(scen['arms'])}"
        )
    return errs


def args_errors(where, body, config, scen, m):
    """One ##ARGS## line against the manifest's harness, commands and scenario: every
    parameter it carries, each one its block's ##CONFIG## line (`config`) does not
    carry, and its --protocols, when it has one, against the arms."""
    errs = []
    try:
        toks = shlex.split(body)  # as sim-tools' campaign.py reads the same command
    except ValueError as e:
        return [f"{where}: malformed ##ARGS## line: {e}: {body}"]
    program = toks[0] if toks else ""
    if program != m["harness"]["program"]:
        errs.append(
            f"{where}: ##ARGS## runs {program}, the manifest's harness.program is "
            f"{m['harness']['program']}"
        )
    if body not in m["commands"]:
        errs.append(
            f"{where}: ##ARGS## {body!r} is none of the manifest's {len(m['commands'])} commands"
        )
    opts = {}
    for t in toks[1:]:
        if t.startswith("--"):
            key, eq, value = t[2:].partition("=")
            opts[key] = value if eq else "true"
    for key, want in scen["parameters"].items():
        says = f"the manifest's scenario {scen['name']} says {key}={_shown(want)}"
        if key not in opts:
            if key not in config and want is not False:  # ##CONFIG## may carry it instead
                errs.append(f"{where}: ##ARGS## has no --{key}, {says}")
        elif not _agrees(want, opts[key]):
            errs.append(f"{where}: ##ARGS## --{key}={opts[key]}, {says}")
    if "protocols" in opts and sorted(opts["protocols"].split(",")) != sorted(scen["arms"]):
        errs.append(
            f"{where}: ##ARGS## --protocols={opts['protocols']}, the manifest's scenario "
            f"{scen['name']} has arms {','.join(scen['arms'])}"
        )
    return errs


def cell_errors(path, rel, contract, m, rows, scen):
    """Marker-line errors of one cell of scenario `scen`; adds its ##RUN## rows to `rows`."""
    errs = []
    config = {}  # the ##CONFIG## scenario line of the block (seed slice) being read
    seen = set()
    version = m["markers"]["schema_version"]
    base = m["base_image"]["digest"]
    image = m["campaign_image"]["digest"]
    commits = {mod["commit"] for mod in m["modules"]}
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    for n, line in enumerate(lines, 1):
        if not line.startswith("##"):
            continue  # the human table and '# ...' lines are not markers
        where = f"{rel}:{n}"
        mk = MARKER.match(line)
        if not mk:
            errs.append(f"{where}: malformed marker line")
            continue
        name, body = mk.group(1), (mk.group(2) or "").strip()
        spec = contract["markers"].get(name)
        if spec is None:
            errs.append(f"{where}: ##{name}## is not in marker contract v{version}")
            continue
        seen.add(name)
        toks = body.split()
        if spec["form"] == "keyvalue" and not all("=" in t[1:] for t in toks):
            errs.append(f"{where}: ##{name}## fields must all be key=value")
        if spec["form"] == "positional":
            if len(toks) < spec["min_fields"]:
                errs.append(
                    f"{where}: ##{name}## has {len(toks)} fields, at least "
                    f"{spec['min_fields']} required"
                )
            elif name == "RUN":
                if not toks[0].isdigit() or not all(_number(t) for t in toks[2:]):
                    errs.append(f"{where}: ##RUN## is not <run> <arm> <numbers...>")
                else:
                    rows.append((int(toks[0]), toks[1], where))
        if name == "CONFIG" and toks and toks[0] != "attr":
            config = _kv(body)
            errs += config_errors(where, config, scen)
        if name == "ARGS":
            errs += args_errors(where, body, config, scen, m)
        if name == "HARNESS":
            v = dict(t.split("=", 1) for t in toks if "=" in t).get("version")
            if v != str(version):
                errs.append(f"{where}: ##HARNESS## version={v}, the manifest says {version}")
        if name == "PROV":
            digests = set(DIGEST.findall(body))
            hexes = set(COMMIT.findall(DIGEST.sub("", body)))
            for what, d in (("base", base), ("campaign-image", image)):
                if d not in digests:
                    errs.append(f"{where}: ##PROV## does not name the {what} digest {d}")
            for d in sorted(digests - {base, image}):
                errs.append(f"{where}: ##PROV## names digest {d}, not in the manifest")
            for c in sorted(commits - hexes):
                errs.append(f"{where}: ##PROV## does not name module commit {c}")
            for c in sorted(hexes - commits):
                errs.append(f"{where}: ##PROV## names commit {c}, not a module of the manifest")
    for name in contract["required"]:
        if name not in seen:
            errs.append(f"{rel}: no ##{name}## line")
    if contract.get("harness_line_required") and "HARNESS" not in seen:
        errs.append(f"{rel}: no ##HARNESS## version line (contract v{version} requires it)")
    return errs


def run_errors(run_dir, repo=REPO, lock=None):
    """Every problem of one run directory; `repo` is the git clone a pinned suite is read from,
    `lock` the ns3-image.lock history (lock_history) the run's image is checked against."""
    run_dir = os.path.normpath(run_dir)
    name = os.path.basename(run_dir)
    mpath = os.path.join(run_dir, MANIFEST)
    if not os.path.isfile(mpath):
        return [f"no {MANIFEST} (golden rule 11: no manifest, no merge)"]
    try:
        m = load_json(mpath)
    except (OSError, ValueError) as e:
        return [f"{MANIFEST}: not JSON ({e})"]
    schema = load_json(SCHEMA_PATH)
    if schema_errors(m, schema, schema):
        return manifest_errors(m, name)  # the schema errors; the data checks assume the shape
    errs = manifest_errors(m, name)
    on_disk = set()
    for dirpath, _dirs, files in os.walk(run_dir):
        for f in files:
            rel = os.path.relpath(os.path.join(dirpath, f), run_dir).replace(os.sep, "/")
            if rel != MANIFEST:
                on_disk.add(rel)
    listed = {f["path"]: f for f in m["files"]}
    for rel in sorted(on_disk - set(listed)):
        errs.append(f"{rel}: in the directory but not in files")
    for rel in sorted(set(listed) - on_disk):
        errs.append(f"{rel}: listed in files but missing")
    for rel in sorted(on_disk & set(listed)):
        if sha256(os.path.join(run_dir, rel)) != listed[rel]["sha256"]:
            errs.append(f"{rel}: sha256 differs from the manifest")
    sup = m.get("supersedes")
    if sup and not os.path.isfile(os.path.join(os.path.dirname(run_dir), sup["run"], MANIFEST)):
        errs.append(f"supersedes: run {sup['run']} does not exist")
    errs += run_suite_errors(m, repo)
    if lock is not None:
        errs += lock_errors(run_dir, m, lock)
    errs += reference_errors(run_dir, m, on_disk)
    errs += controls(m)[1]
    contract = known_marker_versions().get(m["markers"]["schema_version"])
    if contract is None:
        return errs
    seeds, all_texts = set(m["seeds"]), {}
    for scen in m["scenarios"]:
        rows, texts = [], all_texts.setdefault(scen["name"], [])
        for f in m["files"]:
            if f["kind"] == "cell" and f.get("scenario") == scen["name"] and f["path"] in on_disk:
                path = os.path.join(run_dir, f["path"])
                errs += cell_errors(path, f["path"], contract, m, rows, scen)
                with open(path, encoding="utf-8", errors="replace") as fh:
                    texts.append(fh.read())
        errs += attack_errors(scen, seeds, texts)
        per_arm = {}
        for seed, arm, where in rows:
            got = per_arm.setdefault(arm, {})
            if seed in got:
                errs.append(
                    f"{where}: {scen['name']} {arm} seed {seed} again (first at {got[seed]})"
                )
            got.setdefault(seed, where)
        for arm in sorted(set(per_arm) - set(scen["arms"])):
            errs.append(f"{scen['name']}: data has arm {arm}, not in the manifest's arms")
        for arm in scen["arms"]:
            got = set(per_arm.get(arm, {}))
            if not got:
                errs.append(f"{scen['name']}: no ##RUN## rows for arm {arm}")
                continue
            if seeds - got:
                errs.append(f"{scen['name']} {arm}: seeds missing {_ranges(seeds - got)}")
            if got - seeds:
                errs.append(
                    f"{scen['name']} {arm}: seeds not in the manifest {_ranges(got - seeds)}"
                )
    errs += pair_errors(m, all_texts)
    return errs


def reference_errors(run_dir, m, on_disk):
    """The run's reference arm must come from its pre-registration (#89): a TOML
    plan file with `reference`, or a pinned suite (whose check covers it). An
    issue URL names none, so tools/verdicts.py could not write the verdict."""
    pre = m["preregistration"]
    if "url" in pre:
        if SUITE_URL.match(pre["url"]):
            return []
        return [
            "preregistration: a URL other than a pinned suite names no reference arm; "
            "use a TOML plan file with `reference` or a pinned suite (#89)"
        ]
    if pre["path"] not in on_disk:
        return []  # reported as missing above
    try:
        with open(os.path.join(run_dir, pre["path"]), "rb") as f:
            ref = tomllib.load(f).get("reference")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        return [f"preregistration: {pre['path']} is not a TOML plan with `reference` (#89)"]
    if not isinstance(ref, str):
        return [f"preregistration: {pre['path']} names no `reference` arm (#89)"]
    return [
        f"preregistration: reference {ref} is not an arm of {s['name']}"
        for s in m["scenarios"]
        if ref not in s["arms"]
    ]


def _ranges(nums):
    return ",".join(str(n) for n in sorted(nums))


def report(label, errs):
    if errs:
        print(f"FAIL {label}")
        for e in errs:
            print(f"  - {e}")
    else:
        print(f"OK   {label}")
    return not errs


def check_all(root, lock=None):
    if not os.path.isdir(root):
        print(f"OK   {root}: no runs yet")
        return True
    ok = True
    for entry in sorted(os.listdir(root)):
        path = os.path.join(root, entry)
        if not os.path.isdir(path):
            ok = report(path, [f"{entry}: runs/ holds only run directories"]) and ok
        else:
            ok = report(path, run_errors(path, lock=lock)) and ok
    return ok


# --- verdicts (#89) -------------------------------------------------------------

# verdicts/<run>.json is generated by tools/verdicts.py with the pinned reader,
# which CI runs to fail on drift. This side needs no reader: every run has its
# verdict file and every verdict file its run, each validates against
# schemas/verdict.schema.json, and its comparisons are exactly the run's
# scenarios x non-reference arms.


def preregistered_reference(run_dir, m, repo=REPO):
    """The reference arm the run's pre-registration names (a TOML plan's
    `reference`, or the pinned suite's), or None when it names none: run_errors
    reports that."""
    pre = m["preregistration"]
    try:
        if "path" in pre:
            with open(os.path.join(run_dir, pre["path"]), "rb") as f:
                ref = tomllib.load(f).get("reference")
        else:
            hit = SUITE_URL.match(pre["url"])
            if not hit:
                return None
            shown = _git(repo, "show", f"{hit[1]}:suites/{hit[2]}.toml")
            if shown.returncode:
                return None
            ref = tomllib.loads(shown.stdout).get("reference")
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    return ref if isinstance(ref, str) else None


def verdict_errors(doc, m, run_name, reference=None):
    """`reference`: the pre-registered reference arm, when the run names one."""
    schema = load_json(VERDICT_SCHEMA_PATH)
    errs = schema_errors(doc, schema, schema, "verdict")
    if errs:
        return errs
    if doc["run"] != run_name:
        errs.append(f"verdict: run {doc['run']} is not {run_name}")
    if reference is not None and doc["reference"] != reference:
        errs.append(f"verdict: reference {doc['reference']} is not the pre-registered {reference}")
    want = [(s["name"], a) for s in m["scenarios"] for a in s["arms"] if a != doc["reference"]]
    got = [(c["scenario"], c["arm"]) for c in doc["comparisons"]]
    if got != want:
        errs.append(f"verdict: comparisons {got} are not the run's {want}")
    return errs


# A run of the attack grid is invalid unless the attack bites: AODV's delivery
# loss in the primary family has its whole 95% interval below 0 (#117, #265).
ATTACK_GRID = "attack-grid"
ATTACK_GRID_PRIMARY = ("paper-base-blackhole-5", "aodv")


def attack_bites_errors(doc, m):
    hit = SUITE_URL.match(m["preregistration"].get("url", ""))
    if not hit or hit[2] != ATTACK_GRID:
        return []
    family, arm = ATTACK_GRID_PRIMARY
    for x in doc["losses"]:
        if (x["scenario"], x["arm"]) == (family, arm) and "pdr" in x["metrics"]:
            hi = x["metrics"]["pdr"]["ci95_hi"]
            if hi < 0:
                return []
            return [
                f"losses: invalid run: {arm}'s pdr interval in {family} reaches {hi}, not below 0 "
                "(the attack does not bite)"
            ]
    return [f"losses: invalid run: no pdr loss of {arm} in {family}"]


def losses_errors(doc, m, run_name, reader):
    """verdicts/losses/<run>.json against the run; `reader`: its verdict file's."""
    schema = load_json(LOSSES_SCHEMA_PATH)
    errs = schema_errors(doc, schema, schema, "losses")
    if errs:
        return errs
    if doc["run"] != run_name:
        errs.append(f"losses: run {doc['run']} is not {run_name}")
    if doc["reader"] != reader:
        errs.append("losses: its reader is not the verdict file's")
    pairs = controls(m)[0]
    want = [
        (s["name"], pairs[s["name"]], a)
        for s in m["scenarios"]
        if s["name"] in pairs
        for a in s["arms"]
    ]
    got = [(x["scenario"], x["control"], x["arm"]) for x in doc["losses"]]
    if got != want:
        errs.append(f"losses: rows {got} are not the run's {want}")
    return errs + attack_bites_errors(doc, m)


def losses_check(path, m, run_name, reader):
    """Reports a run's losses file: there exactly when it has an attacked scenario."""
    attacked = any(attacker_params(s["parameters"]) for s in m["scenarios"])
    if not os.path.isfile(path):
        return report(path, ["missing: a run with attackers has one (#117)"]) if attacked else True
    if not attacked:
        return report(path, ["the run has no attacked scenario"])
    try:
        doc = load_json(path)
    except (OSError, ValueError) as e:
        return report(path, [f"not readable ({e})"])
    return report(path, losses_errors(doc, m, run_name, reader))


def build_index(runs_root):
    """The runs index: every run with its manifest's pins, from the tree alone."""
    runs = []
    mschema = load_json(SCHEMA_PATH)
    for entry in sorted(os.listdir(runs_root) if os.path.isdir(runs_root) else []):
        mpath = os.path.join(runs_root, entry, MANIFEST)
        if not os.path.isfile(mpath):
            continue
        try:
            m = load_json(mpath)
        except (OSError, ValueError):
            continue  # the run check reports it
        if schema_errors(m, mschema, mschema):
            continue  # an invalid manifest: the run check reports it
        pre = m["preregistration"]
        hit = SUITE_URL.match(pre.get("url", ""))
        runs.append(
            {
                "run": entry,
                "date": m["date"],
                "campaign": m["campaign"],
                "base_image": {k: m["base_image"][k] for k in ("ref", "digest")},
                "campaign_image": {k: m["campaign_image"][k] for k in ("ref", "digest")},
                "modules": [{k: x[k] for k in ("name", "repo", "commit")} for x in m["modules"]],
                "harness": m["harness"],
                "scenarios": [
                    {
                        "name": s["name"],
                        "family": s["name"],
                        "arms": s["arms"],
                        "parameters": s["parameters"],
                    }
                    for s in m["scenarios"]
                ],
                "seeds": m["seeds"],
                "commands": m["commands"],
                "preregistration": pre.get("url") or f"runs/{entry}/{pre['path']}",
                "suite": {"name": hit[2], "commit": hit[1]} if hit else None,
                "supersedes": m.get("supersedes", {}).get("run"),
                "superseded_by": [],
                "verdict": f"verdicts/{entry}.json",
            }
        )
    by_name = {r["run"]: r for r in runs}
    for r in runs:
        if r["supersedes"] in by_name:
            by_name[r["supersedes"]]["superseded_by"].append(r["run"])
    return {"schema_version": 1, "runs": runs}


def index_text(runs_root):
    """verdicts/index.json as tools/verdicts.py writes it."""
    return json.dumps(build_index(runs_root), indent=2) + "\n"


def verdicts_check_all(runs_root, verdicts_root):
    runs = (
        {e for e in os.listdir(runs_root) if os.path.isdir(os.path.join(runs_root, e))}
        if os.path.isdir(runs_root)
        else set()
    )
    files = (
        {f for f in os.listdir(verdicts_root) if RUN_VERDICT.match(f)}
        if os.path.isdir(verdicts_root)
        else set()
    )
    ok = True
    ipath = os.path.join(verdicts_root, "index.json")
    if os.path.isfile(ipath):
        try:
            idx, parsed = load_json(ipath), True
        except (OSError, ValueError) as e:
            parsed, errs = False, [f"not JSON ({e})"]
        if parsed:  # a parsed null is a schema error, not a skip
            ischema = load_json(INDEX_SCHEMA_PATH)
            errs = schema_errors(idx, ischema, ischema, "index")
            with open(ipath, "rb") as f:  # bytes: a CRLF copy is not the generated file
                if not errs and f.read() != index_text(runs_root).encode("utf-8"):
                    errs.append("index: not the generated one (tools/verdicts.py write)")
        ok = report(ipath, errs) and ok
    elif runs:
        ok = report(ipath, ["missing: the runs index (#89)"]) and ok
    for f in sorted(files - {f"{r}.json" for r in runs}):
        ok = report(os.path.join(verdicts_root, f), [f"{f}: no run of that name"]) and ok
    losses = os.path.join(verdicts_root, LOSSES)
    for f in sorted(os.listdir(losses)) if os.path.isdir(losses) else []:
        if f not in {f"{r}.json" for r in runs}:
            ok = report(os.path.join(losses, f), [f"{f}: no run of that name"]) and ok
    for r in sorted(runs):
        path = os.path.join(verdicts_root, f"{r}.json")
        if f"{r}.json" not in files:
            ok = report(path, ["missing: every run carries its verdict file (#89)"]) and ok
            continue
        try:
            doc = load_json(path)
            m = load_json(os.path.join(runs_root, r, MANIFEST))
        except (OSError, ValueError) as e:
            ok = report(path, [f"not readable ({e})"]) and ok
            continue
        mschema = load_json(SCHEMA_PATH)
        if schema_errors(m, mschema, mschema):
            ok = report(path, ["not checked: the run's manifest is invalid (see the run)"]) and ok
            continue
        ref = preregistered_reference(os.path.join(runs_root, r), m)
        ok = report(path, verdict_errors(doc, m, r, ref)) and ok
        reader = doc.get("reader") if isinstance(doc, dict) else None
        ok = losses_check(os.path.join(losses, f"{r}.json"), m, r, reader) and ok
    return ok


# --- suites (ADR-0002 item 3, #23) --------------------------------------------

# A suite is suites/<name>.toml. A run is recorded against one by pinning it:
# its preregistration is the URL of the suite file at a commit, and the run is
# checked against that version, so a family added later never fails a merged run.
SUITES_DIR = os.path.join(REPO, "suites")
SUITE_URL = re.compile(
    r"^https://github\.com/swarm-routing/benchmarks/blob/([0-9a-f]{40})/"
    r"suites/([a-z0-9][a-z0-9._-]*)\.toml$"
)
ADMITTED_KEYS = {"repo", "subdir", "install", "label", "evidence"}
SUITE_REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")
# A module spec's subdir, as the campaign driver's `name=owner/repo@commit:subdir`
# (tools/release_run.py MODULE): it is written into a quoted plan string.
SUITE_SUBDIR = re.compile(r"^[A-Za-z0-9._/-]+$")
SUITE_KEYS = {
    "schema_version",
    "name",
    "reference",
    "first_seed",
    "seeds",
    "admitted",
    "families",
}
# Optional: stock arms (ns-3's own protocols, not ours) every scenario runs
# besides the reference. Required of a suite that plans release runs (suites/
# today), optional in a version a run pinned before they existed (#23).
SUITE_OPTIONAL = {"stock"}
SUITE_PLANNING = {"budget_minutes", "triggers"}
# Only in a version a run pinned before #244: a suite under suites/ takes both
# from ns3-image.lock when its plan is written (tools/release_run.py).
SUITE_PAST = {"base_image", "harness"}
HARNESS_KEYS = {"repo", "commit", "subdir"}
SUITE_TRIGGERS = ("protocol-release", "ns3-release", "tool-release")


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def suite_errors(s, name, planning=True):
    """The shape of one suite; `name` is its file's stem. `planning`: the suite
    plans release runs (suites/ today), so every admitted protocol needs its
    repo; False checks a version a run pinned, which may predate `repo`."""
    need = SUITE_KEYS | (SUITE_PLANNING if planning else set())
    errs = [f"{k}: missing" for k in sorted(need - set(s))]
    known = SUITE_KEYS | SUITE_OPTIONAL | SUITE_PLANNING | SUITE_PAST
    errs += [f"{k}: not a suite key" for k in sorted(set(s) - known)]
    if planning:
        errs += [f"{k}: comes from ns3-image.lock (#244)" for k in sorted(set(s) & SUITE_PAST)]
    if errs:
        return errs
    if s["schema_version"] != 1:
        errs.append(f"schema_version: {s['schema_version']} is not 1")
    for k in ("name", "reference"):
        if not isinstance(s[k], str):
            errs.append(f"{k}: not a string")
    if errs:
        return errs
    if s["name"] != name:
        errs.append(f"name: {s['name']} is not the file's name {name}")
    if not _int(s["first_seed"]) or s["first_seed"] < 1:
        errs.append("first_seed: not an integer >= 1")
    if not _int(s["seeds"]) or s["seeds"] < 20:
        errs.append("seeds: not an integer >= 20 (golden rule 6)")
    if "budget_minutes" in s and not (_int(s["budget_minutes"]) and s["budget_minutes"] > 0):
        errs.append("budget_minutes: not an integer > 0 (runner-minutes per plan)")
    trig = s.get("triggers", [])
    if not isinstance(trig, list) or len(set(map(str, trig))) != len(trig):
        errs.append("triggers: not a list without repeats")
    else:
        errs += [
            f"triggers: {t!r} is none of {', '.join(SUITE_TRIGGERS)}"
            for t in trig
            if t not in SUITE_TRIGGERS
        ]
    h = s.get("harness", {"repo": "a/b", "commit": "0" * 40, "subdir": "x"})
    if not (
        isinstance(h, dict)
        and set(h) == HARNESS_KEYS
        and all(isinstance(h[k], str) for k in HARNESS_KEYS)
        and SUITE_REPO.fullmatch(h["repo"])
        and re.fullmatch(r"[0-9a-f]{40}", h["commit"])
        and SUITE_SUBDIR.fullmatch(h["subdir"])
    ):
        errs.append("harness: needs exactly repo (owner/repo), commit (40 hex) and subdir")
    stock = s.get("stock", [])
    if not (isinstance(stock, list) and all(isinstance(a, str) and a for a in stock)):
        errs.append("stock: not a list of arm names")
        stock = []
    elif len(set(stock)) != len(stock):
        errs.append("stock: an arm is listed twice")
    for a in stock:
        if a == s["reference"]:
            errs.append(f"stock: {a} is the reference arm")
        elif isinstance(s["admitted"], dict) and a in s["admitted"]:
            errs.append(f"stock: {a} is also admitted")
    base = s.get("base_image")
    if "base_image" not in s:
        pass  # the lock's, which every run is checked against (lock_errors)
    elif not isinstance(base, dict) or set(base) != {"ref", "digest"}:
        errs.append("base_image: needs exactly ref and digest")
    elif not all(isinstance(base[k], str) for k in ("ref", "digest")):
        errs.append("base_image: ref and digest are strings")
    else:
        if "latest" in base["ref"] or not re.search(
            r"-optimized-[0-9a-f]{7}(-r[0-9]+-[0-9]+)?$", base["ref"]
        ):
            errs.append(
                f"base_image: {base['ref']} is not an immutable optimized tag (rules 11, 13)"
            )
        if not DIGEST.fullmatch(str(base["digest"])):
            errs.append(f"base_image: {base['digest']} is not a sha256 digest")
    adm = s["admitted"]
    if not isinstance(adm, dict) or not adm:
        errs.append("admitted: no protocol")
    else:
        if s["reference"] in adm:
            errs.append(f"admitted: {s['reference']} is the reference arm")
        for arm, a in adm.items():
            if not isinstance(a, dict) or set(a) - ADMITTED_KEYS:
                errs.append(f"admitted.{arm}: takes only {', '.join(sorted(ADMITTED_KEYS))}")
            elif (planning or "repo" in a) and not (
                isinstance(a.get("repo"), str) and SUITE_REPO.fullmatch(a["repo"])
            ):
                errs.append(f"admitted.{arm}: repo is not owner/repo")
            elif "subdir" in a and not (
                isinstance(a["subdir"], str) and SUITE_SUBDIR.fullmatch(a["subdir"])
            ):
                errs.append(f"admitted.{arm}: subdir is not a module directory ([A-Za-z0-9._/-]+)")
            elif any(k in a and not (isinstance(a[k], str) and a[k]) for k in ("install", "label")):
                errs.append(f"admitted.{arm}: install and label are non-empty strings")
            elif "label" in a and not (
                isinstance(a.get("evidence"), str) and a["evidence"].startswith("https://")
            ):
                errs.append(f"admitted.{arm}: a label needs its evidence URL")
    fam = s["families"]
    if not isinstance(fam, dict) or not fam:
        errs.append("families: none")
    else:
        for f, v in fam.items():
            if not isinstance(v, dict) or set(v) - {"blocks"} != {"parameters"}:
                errs.append(f"families.{f}: needs parameters, and takes only blocks besides")
            elif not isinstance(v["parameters"], dict):
                errs.append(f"families.{f}: parameters is not a table")
            elif "blocks" in v and not (
                _int(v["blocks"])
                and v["blocks"] >= 1
                and _int(s["seeds"])
                and s["seeds"] % v["blocks"] == 0
            ):
                errs.append(f"families.{f}: blocks is not an integer >= 1 that divides the seeds")
    return errs


def suites_check_all(root):
    if not os.path.isdir(root):
        print(f"OK   {root}: no suites yet")
        return True
    ok = True
    for entry in sorted(os.listdir(root)):
        path = os.path.join(root, entry)
        if not entry.endswith(".toml") or not os.path.isfile(path):
            ok = report(path, [f"{entry}: suites/ holds only <name>.toml files"]) and ok
            continue
        try:
            with open(path, "rb") as f:
                s = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            ok = report(path, [f"not TOML ({e})"]) and ok
            continue
        ok = report(path, suite_errors(s, entry[: -len(".toml")])) and ok
    return ok


def _same_value(a, b):
    """Equal, numbers by value (900 == 900.0), a bool never equal to a number."""
    num = (int, float)
    if (
        isinstance(a, bool)
        or isinstance(b, bool)
        or not (isinstance(a, num) and isinstance(b, num))
    ):
        return type(a) is type(b) and a == b
    return a == b


def _same_params(run, suite):
    return set(run) == set(suite) and all(_same_value(run[k], suite[k]) for k in suite)


def run_suite_errors(m, repo=REPO):
    """When the preregistration pins a suite, the run against that suite version."""
    hit = SUITE_URL.match(m["preregistration"].get("url", ""))
    if not hit:
        return []
    commit, name = hit.groups()
    where = f"suite {name}@{commit[:7]}"
    shown = _git(repo, "show", f"{commit}:suites/{name}.toml")
    if shown.returncode:
        return [f"{where}: not readable in this clone ({shown.stderr.strip()})"]
    try:
        s = tomllib.loads(shown.stdout)
    except tomllib.TOMLDecodeError as e:
        return [f"{where}: not TOML ({e})"]
    errs = [f"{where}: {e}" for e in suite_errors(s, name, planning=False)]
    if errs:
        return errs
    for k in ("ref", "digest") if "base_image" in s else ():
        if m["base_image"][k] != s["base_image"][k]:
            errs.append(f"{where}: base_image.{k} is not the suite's {s['base_image'][k]}")
    want = list(range(s["first_seed"], s["first_seed"] + s["seeds"]))
    if sorted(m["seeds"]) != want:
        errs.append(f"{where}: seeds are not the suite's {want[0]}..{want[-1]}")
    scen = {x["name"]: x for x in m["scenarios"]}
    for f in sorted(set(s["families"]) - set(scen)):
        errs.append(f"{where}: family {f} has no scenario (a suite run covers every family)")
    for f in sorted(set(scen) - set(s["families"])):
        errs.append(f"{where}: scenario {f} is not a family of the suite")
    for f in sorted(set(scen) & set(s["families"])):
        if not _same_params(scen[f]["parameters"], s["families"][f]["parameters"]):
            errs.append(f"{where}: {f} parameters are not the family's")
        arms = scen[f]["arms"]
        if s["reference"] not in arms:
            errs.append(f"{where}: {f} lacks the reference arm {s['reference']}")
        stock = s.get("stock", [])
        for a in stock:
            if a not in arms:
                errs.append(f"{where}: {f} lacks the stock arm {a}")
        others = [a for a in arms if a != s["reference"] and a not in stock]
        for a in others:
            if a not in s["admitted"]:
                errs.append(f"{where}: {f} arm {a} is not admitted to the suite")
        if not others:
            errs.append(f"{where}: {f} has no admitted protocol, only the reference")
    return errs


# --- the org's one simulator image (#211, swarm-routing/.github#1205) ----------

# swarm-routing/.github's ns3-image.lock names the image every registered or
# published run uses (maintainer decision 2026-12-08, swarm-routing/.github
# #1197). A run is checked against the lock as it stood on the run's date, read
# from the lock's history in a clone of swarm-routing/.github (`make ns3-lock`):
# its base image digest must be the IMAGE_OPTIMIZED_DIGEST in force that day
# (the last version committed before it, or any committed on it). A run dated
# before the lock's first version predates the rule. The one exception is a
# confirmation run of an older image: a `confirms: <run>` line in its notes
# names an earlier run on the same base digest that was on the lock on its own
# date. Legacy cells are not runs and are never checked.
NS3_LOCK = "ns3-image.lock"
NS3_LOCK_KEY = "IMAGE_OPTIMIZED_DIGEST"
NS3_LOCK_DIR = os.environ.get(
    "NS3_IMAGE_LOCK_REPO",
    os.path.join(os.path.expanduser("~"), ".cache", "swarm-routing", "ns3-image-lock"),
)
CONFIRMS = re.compile(r"^confirms: ([0-9]{4}-[0-9]{2}-[0-9]{2}-[a-z0-9][a-z0-9._-]*)$")


def lock_history(repo):
    """[(UTC commit date, IMAGE_OPTIMIZED_DIGEST, commit)] of every version of
    ns3-image.lock in the clone `repo`, oldest first by full UTC commit time (not
    by place in the history, which need not be monotonic). Raises ValueError when
    the clone is shallow (its history may lack the versions a run needs) or a
    version is unreadable."""
    shallow = _git(repo, "rev-parse", "--is-shallow-repository")
    if shallow.returncode == 0 and shallow.stdout.strip() == "true":
        raise ValueError(
            f"{repo}: a shallow clone; {NS3_LOCK} needs its whole history "
            f"(`git -C {repo} fetch --unshallow origin main`, or `make ns3-lock`)"
        )
    log = _git(repo, "log", "--format=%H %cI", "--", NS3_LOCK)
    if log.returncode:
        raise ValueError(f"{repo}: no git history of {NS3_LOCK} ({log.stderr.strip()})")
    out = []
    for line in reversed(log.stdout.split("\n")):
        if not line.strip():
            continue
        commit, when = line.split()
        day = datetime.datetime.fromisoformat(when).astimezone(datetime.timezone.utc)
        text = _git(repo, "show", f"{commit}:{NS3_LOCK}")
        values = dict(
            ln.split("=", 1)
            for ln in text.stdout.splitlines()
            if "=" in ln and not ln.lstrip().startswith("#")
        )
        digest = values.get(NS3_LOCK_KEY, "")
        if text.returncode or not DIGEST.fullmatch(digest):
            raise ValueError(f"{NS3_LOCK}@{commit[:7]}: no {NS3_LOCK_KEY} sha256 digest")
        out.append((day, digest, commit))
    if not out:
        raise ValueError(f"{repo}: {NS3_LOCK} has no version (a clone of swarm-routing/.github?)")
    out.sort(key=lambda v: v[0])  # stable: equal times keep their history order
    return [(day.date().isoformat(), digest, commit) for day, digest, commit in out]


def lock_digests(history, date):
    """The digests ns3-image.lock allowed on `date`, or None before its first version."""
    before = [d for day, d, _c in history if day < date]
    on = [d for day, d, _c in history if day == date]
    if not before and not on:
        return None
    return set(before[-1:] + on)


def lock_errors(run_dir, m, history):
    """A run against ns3-image.lock on its date (#211)."""
    allowed = lock_digests(history, m["date"])
    digest = m["base_image"]["digest"]
    if allowed is None or digest in allowed:
        return []
    confirms = [
        hit[1] for ln in str(m.get("notes", "")).splitlines() if (hit := CONFIRMS.match(ln.strip()))
    ]
    if not confirms:
        return [
            f"base_image.digest {digest} is not {NS3_LOCK}'s {NS3_LOCK_KEY} on {m['date']} "
            f"({', '.join(sorted(allowed))}); a confirmation run of an older image names "
            "the run it confirms in its notes, `confirms: <run>` (#211)"
        ]
    errs = []
    for run in confirms:
        path = os.path.join(os.path.dirname(os.path.normpath(run_dir)), run, MANIFEST)
        if run == os.path.basename(os.path.normpath(run_dir)) or not os.path.isfile(path):
            errs.append(f"notes: confirms {run}, which is no other run under runs/")
            continue
        try:
            confirmed = load_json(path)
            other, day = confirmed["base_image"]["digest"], confirmed["date"]
            on_lock = lock_digests(history, day)
        except (OSError, ValueError, KeyError, TypeError) as e:
            errs.append(f"notes: confirms {run}, whose manifest is unreadable ({e})")
            continue
        if other != digest:
            errs.append(f"notes: confirms {run}, which ran on {other}, not this run's {digest}")
        # The original, on the lock on its own date: else two runs on an image
        # the lock never allowed could confirm each other (#262).
        elif day >= m["date"]:
            errs.append(f"notes: confirms {run}, which is not earlier than this run")
        elif on_lock is not None and other not in on_lock:
            errs.append(f"notes: confirms {run}, which is itself off the lock on {day}")
    return errs


def load_lock(path):
    """The lock history in the clone at `path`; ValueError when there is none."""
    if not os.path.isdir(path):
        raise ValueError(
            f"{NS3_LOCK}: no clone of swarm-routing/.github at {path} "
            "(`make ns3-lock`, or --ns3-lock DIR)"
        )
    return lock_history(path)


# --- the legacy (pre-org) archive (ADR-0003) ----------------------------------

# A legacy cell is not a run: legacy/<source>/<cell>/ holds manifest.json and
# the cell file, byte-identical to the file a protocol repository's release tag
# published. verdicts/ and the overview read runs/ only, never legacy/.
LEGACY_SCHEMA_PATH = os.path.join(REPO, "schemas", "legacy-manifest.schema.json")
LEGACY_DIR = os.path.join(REPO, "legacy")
LEGACY_INDEX = "INDEX.md"
# swarm-routing/AntHocNet#459: before it, ##COMMON##/##MATCH## keys named a
# different transmission in each arm (swarm-routing/AntHocNet#460).
FIX_459 = "1a7c32b9538d9a1d9449a00c114286ad49f64c93"
ISSUE_460 = "https://github.com/swarm-routing/AntHocNet/issues/460"
MATCHED_MARKERS = ("COMMON", "MATCH")
REASON_460 = (
    "measured before swarm-routing/AntHocNet#459 (or at a commit whose ancestry is unresolved): "
    "the cross-arm (flow, seq) keys named a different transmission in each arm; "
    "per-arm markers stand"
)


# Schema version 2 adds these defect kinds; version 1 manifests stay valid
# without them (merged cells are immutable), and cannot declare them.
LEGACY_VERSION = 2
LEGACY_V2_KINDS = ("no-config", "sd-check")


def _kv(body):
    return dict(t.split("=", 1) for t in body.split() if "=" in t[1:])


# The harness's "# stddev <arm> pdr=.. delay=.." line against the sample standard
# deviation of the arm's ##RUN## rows: ns3-tools v0.1.0 bench_parse's column
# mapping check (parse_stddev, mapping_check), same rows, same tolerance, so that
# a cell it rejects is recomputed as an sd-check defect without the reader.
SD_RUN = re.compile(r"##RUN##\s+(\d+)\s+([A-Za-z][\w-]*)\s+(\S.*)$")
SD_LINE = re.compile(r"^#\s+stddev\s+([A-Za-z][\w-]*)\s+(\S.*)$")
# metric -> (its ##RUN## column, the half-ulps bench_parse allows for printing it
# in the row and in the "# stddev" line)
SD_METRICS = {
    "pdr": (0, 0.05 + 0.005),
    "delay": (1, 0.05 + 0.05),
    "delay99": (2, 0.05 + 0.05),
    "nrl": (4, 0.005 + 0.0005),
    "nrl_bytes": (8, 0.00005 + 0.0005),
}


def _float(tok):
    try:
        return float(tok)
    except ValueError:
        return None


def legacy_sd_check(text):
    """(values checked, ["<arm> <metric>", ...] of those the rows do not reproduce)."""
    runs, lines, pending = {}, [], {}
    for line in text.splitlines():
        r = SD_RUN.search(line)
        if r:
            seed, arm = int(r.group(1)), r.group(2)
            pending.setdefault(arm, set()).add(seed)
            row = [_float(t) for t in r.group(3).split()]
            if row[0] is not None and math.isfinite(row[0]):
                runs.setdefault(arm, {})[seed] = row
            continue
        s = SD_LINE.match(line.strip())
        if not s:
            continue
        # converted token by token: of a metric named twice, a value that is no
        # number leaves the other one standing, as in bench_parse
        toks = (t.partition("=") for t in s.group(2).split() if "=" in t)
        vals = {k: x for k, _, v in toks if (x := _float(v)) is not None}
        if vals:
            lines.append((s.group(1), vals, pending.pop(s.group(1), set())))
    checks, fails = 0, []
    for arm, vals, block in lines:
        rows = runs.get(arm, {})
        # several lines: one per seed slice, each over the rows printed since the last
        if block and sum(1 for x in lines if x[0] == arm) > 1:
            rows = {s: r for s, r in rows.items() if s in block}
        for metric, (col, ulp) in SD_METRICS.items():
            if metric not in vals:
                continue
            xs = [r[col] for r in rows.values() if len(r) > col and r[col] is not None]
            xs = [x for x in xs if math.isfinite(x)]
            if len(xs) < 2:
                continue
            mean = sum(xs) / len(xs)
            sd = math.sqrt(sum((x - mean) ** 2 for x in xs) / (len(xs) - 1))
            checks += 1
            if abs(sd - vals[metric]) > ulp + 0.01 * max(sd, vals[metric]):
                fails.append(f"{arm} {metric}")
    return checks, fails


def legacy_scan(text, contract):
    """What a legacy cell holds, read under `contract` (a marker version)."""
    garbled, present, prov, rows = [], set(), [], {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.startswith("##"):
            continue
        mk = MARKER.match(line)
        name = mk.group(1) if mk else None
        spec = contract["markers"].get(name) if name else None
        if spec is None:
            garbled.append(n)
            continue
        body = (mk.group(2) or "").strip()
        toks = body.split()
        if name == "RUN":
            if len(toks) < spec["min_fields"] or not toks[0].isdigit():
                garbled.append(n)
                continue
            if not all(_number(t) for t in toks[2:]):
                garbled.append(n)
                continue
            rows.setdefault(toks[1], []).append(int(toks[0]))
        if name == "PROV":
            if not all("=" in t[1:] for t in toks):
                garbled.append(n)  # contract v1: every ##PROV## field is key=value
                continue
            prov.append(_kv(body))
        present.add(name)
    return {
        "garbled": garbled,
        "present": present,
        "prov": prov,
        "rows": rows,
        "sd": legacy_sd_check(text),
    }


def _split_image(value):
    ref, _, digest = value.partition("@")
    return ref, (digest if DIGEST.fullmatch(digest or "") else None)


def legacy_derived(scan):
    """The manifest fields a cell's content fixes: measured (without ancestry),
    images (role, ref, PROV digest or None), arms and defects."""
    measured, by_commit = [], {}
    for p in scan["prov"]:
        c = p.get("commit", "")
        if c not in by_commit:
            by_commit[c] = {"commit": c, "ref": p.get("ref", ""), "run_ids": []}
            measured.append(by_commit[c])
        rid = p.get("run_id", "")
        if rid.isdigit() and int(rid) not in by_commit[c]["run_ids"]:
            by_commit[c]["run_ids"].append(int(rid))
    for e in measured:
        e["run_ids"].sort()
    images = []
    for p in scan["prov"]:
        for role, key in (("run", "image"), ("base", "base")):
            if key in p:
                img = (role, *_split_image(p[key]))
                if img not in images:
                    images.append(img)
    arms = [{"arm": a, "seeds": sorted(set(s))} for a, s in sorted(scan["rows"].items())]
    defects = []
    if scan["garbled"]:
        defects.append({"kind": "garbled-marker", "detail": "lines " + _ranges(scan["garbled"])})
    if not scan["prov"]:
        defects.append({"kind": "no-prov", "detail": "no ##PROV## line"})
    if "CONFIG" not in scan["present"]:
        defects.append({"kind": "no-config", "detail": "no ##CONFIG## line"})
    checks, fails = scan["sd"]
    if fails:
        detail = (
            f"{len(fails)} of {checks} '# stddev' values not reproduced from the ##RUN## rows: "
            + ", ".join(dict.fromkeys(fails))
        )
        defects.append({"kind": "sd-check", "detail": detail})
    if len(measured) > 1:
        defects.append({"kind": "multi-commit", "detail": f"{len(measured)} commits"})
    for a, s in sorted(scan["rows"].items()):
        dup = sorted({x for x in s if s.count(x) > 1})
        if dup:
            defects.append({"kind": "duplicate-seed", "detail": f"{a} seeds {_ranges(dup)}"})
    short = [f"{x['arm']} {len(x['seeds'])}" for x in arms if len(x["seeds"]) < 20]
    if short:
        defects.append({"kind": "seeds-below-20", "detail": ", ".join(short)})
    return measured, images, arms, defects


def legacy_missing(scan, contract):
    """Required markers a cell lacks, other than ##PROV## and ##CONFIG## (declared
    no-prov and no-config defects)."""
    declared = ("PROV", "CONFIG")
    return [x for x in contract["required"] if x not in declared and x not in scan["present"]]


def legacy_invalid(scan, measured):
    """The #460 entry a cell needs: its matched-set markers, when any commit is not
    known to contain the fix (or there is no ##PROV## to tell)."""
    matched = sorted(m for m in MATCHED_MARKERS if m in scan["present"])
    unsure = not measured or any(e.get("contains_fix") is not True for e in measured)
    if matched and unsure:
        return [{"markers": matched, "issue": ISSUE_460, "reason": REASON_460}]
    return []


def _norm(items):
    return sorted(json.dumps(i, sort_keys=True) for i in items)


def legacy_cell_errors(cell_dir):
    """Every problem of one legacy cell directory."""
    cell_dir = os.path.normpath(cell_dir)
    name = os.path.basename(cell_dir)
    mpath = os.path.join(cell_dir, MANIFEST)
    if not os.path.isfile(mpath):
        return [f"no {MANIFEST} (golden rule 11: no manifest, no merge)"]
    try:
        m = load_json(mpath)
    except (OSError, ValueError) as e:
        return [f"{MANIFEST}: not JSON ({e})"]
    schema = load_json(LEGACY_SCHEMA_PATH)
    errs = schema_errors(m, schema, schema)
    if errs:
        return errs
    if m["cell"] != name:
        errs.append(f"cell: {m['cell']} is not the directory's name {name}")
    if not (m["cell"] == m["family"] or m["cell"].startswith(m["family"] + "-")):
        errs.append(f"family: {m['family']} is not the cell's name prefix")
    fname = os.path.basename(m["source"]["path"])
    if fname != f"{m['cell']}.txt":
        errs.append(f"source.path: {fname} is not {m['cell']}.txt")
    on_disk = sorted(os.listdir(cell_dir))
    if on_disk != sorted([MANIFEST, fname]):
        errs.append(f"directory holds {on_disk}, expected exactly {MANIFEST} and {fname}")
    path = os.path.join(cell_dir, fname)
    if not os.path.isfile(path):
        return errs + [f"{fname}: missing"]
    if sha256(path) != m["source"]["sha256"]:
        errs.append(f"{fname}: sha256 differs from source.sha256 (not the released file)")
    contract = known_marker_versions().get(m["markers"]["schema_version"])
    if contract is None:
        return errs + [f"markers: schema_version {m['markers']['schema_version']} unknown"]
    with open(path, encoding="utf-8", errors="replace") as f:
        scan = legacy_scan(f.read(), contract)
    for x in legacy_missing(scan, contract):
        errs.append(f"{fname}: no ##{x}## line (marker contract v{m['markers']['schema_version']})")
    measured, images, arms, defects = legacy_derived(scan)
    got = [{k: e[k] for k in ("commit", "ref", "run_ids")} for e in m["measured"]]
    if got != measured:
        errs.append(f"measured: {got} is not what ##PROV## names: {measured}")
    for e in m["measured"]:
        if (e["contains_fix"] == "unresolved") != (e["ancestry"] == "none"):
            errs.append(f"measured {e['commit'][:7]}: contains_fix and ancestry disagree")
    want, have = {}, {}
    for r, ref, d in images:
        if (r, ref) in want:
            errs.append(f"images: ##PROV## names {r} image {ref} with conflicting digests")
        want[(r, ref)] = d
    for i in m["images"]:
        if (i["role"], i["ref"]) in have:
            errs.append(f"images: {i['role']} image {i['ref']} is listed twice")
        have[(i["role"], i["ref"])] = i
    for key in sorted(set(want) - set(have)):
        errs.append(f"images: ##PROV## names {key[0]} image {key[1]}, not in the manifest")
    for key in sorted(set(have) - set(want)):
        errs.append(f"images: {key[0]} image {key[1]} is in no ##PROV## line")
    for key in sorted(set(want) & set(have)):
        i, d = have[key], want[key]
        if d is not None and (i["digest"] != d or not i["verified"]):
            errs.append(f"images: {key[1]}: ##PROV## names {d}, verified")
        if d is None and i["verified"]:
            errs.append(f"images: {key[1]}: a rolling tag's digest cannot be verified")
        if not i["verified"] and not ("digest_source" in i and "digest_read" in i):
            errs.append(
                f"images: {key[1]}: an unverified digest needs digest_source and digest_read"
            )
    if m["arms"] != arms:
        errs.append("arms: not the cell's ##RUN## arms and seeds")
    if m["schema_version"] < 2:
        # one the manifest declares is already a schema error
        newer = {d["kind"] for d in defects} & set(LEGACY_V2_KINDS)
        if newer:
            errs.append(f"defects: {', '.join(sorted(newer))} needs schema_version 2")
    if _norm(m["defects"]) != _norm(defects):
        errs.append(f"defects: declared {_norm(m['defects'])}, found {_norm(defects)}")
    inv, want_inv = m["invalid"], legacy_invalid(scan, m["measured"])
    if _norm(inv) != _norm(want_inv):
        errs.append(f"invalid: declared {_norm(inv)}, the #459 ancestry gives {_norm(want_inv)}")
    source_dir = os.path.dirname(cell_dir)
    root = os.path.dirname(source_dir)
    for s in m.get("supersedes", []):
        t = s["target"]
        if t.startswith("legacy/") and not os.path.isfile(
            os.path.join(root, *t.split("/")[1:], MANIFEST)
        ):
            errs.append(f"supersedes: {t} does not exist")
    return errs


def _cell_manifests(source_dir):
    out = []
    for entry in sorted(os.listdir(source_dir)):
        p = os.path.join(source_dir, entry, MANIFEST)
        if os.path.isfile(p):
            try:
                out.append(load_json(p))
            except ValueError:
                continue
    return out


def legacy_index(source_dir):
    """legacy/<source>/INDEX.md, generated from the manifests (never hand-edited)."""
    src = os.path.basename(os.path.normpath(source_dir))
    ms = _cell_manifests(source_dir)
    by = {}
    for m in ms:
        for s in m.get("supersedes", []):
            scope = " ".join(s["scope"].splitlines())  # one table row
            by.setdefault(s["target"], []).append(f"`legacy/{src}/{m['cell']}` ({scope})")
    lines = [
        f"# Legacy (pre-org) cells: {src}",
        "",
        "Generated by `tools/import_anthocnet.py` from the manifests; checked by",
        "`tools/validate_run.py legacy`. Never edit by hand. Pre-org numbers are not",
        "current results: verdicts and the overview never read them (ADR-0003).",
        "",
        f"{len(ms)} cell(s).",
        "",
        "| cell | family | tag | measured | image | defects | invalid | superseded by |",
        "|---|---|---|---|---|---|---|---|",
    ]

    def cellref(m):
        return f"[`{m['cell']}`]({m['cell']}/manifest.json)"

    for m in sorted(ms, key=lambda m: (m["family"], m["cell"])):
        meas = (
            ", ".join(
                f"`{e['commit'][:7]}`"
                + (
                    ""
                    if e["contains_fix"] is True
                    else " (pre-#459)"
                    if e["contains_fix"] is False
                    else " (ancestry unresolved)"
                )
                for e in m["measured"]
            )
            or "-"
        )
        imgs = (
            ", ".join(
                f"`{i['ref']}`" + ("" if i["verified"] else " (unverified)")
                for i in m["images"]
                if i["role"] == "run"
            )
            or "-"
        )
        defs = ", ".join(f"{d['kind']}: {d['detail']}" for d in m["defects"]) or "-"
        inv = (
            ", ".join(
                f"{'/'.join(i['markers'])} ({i['issue'].split('/')[-3]}#{i['issue'].split('/')[-1]})"
                for i in m["invalid"]
            )
            or "-"
        )
        sup = ", ".join(sorted(by.get(f"legacy/{src}/{m['cell']}", []))).replace("|", "\\|") or "-"
        lines.append(
            f"| {cellref(m)} | {m['family']} | {m['source']['tag']} | {meas} | {imgs} "
            f"| {defs} | {inv} | {sup} |"
        )
    return "\n".join(lines) + "\n"


def legacy_build(cell, family, source, text, ancestry, records):
    """A legacy manifest for one cell. `source`: repo, tag, commit, path, sha256;
    `ancestry(commit)` -> (contains_fix, how); `records`: rolling tag -> its
    digest of record ({digest, source, read}). Raises ValueError when a rolling
    tag has none (an image is never recorded without a digest)."""
    contract = known_marker_versions()[1]
    scan = legacy_scan(text, contract)
    missing = legacy_missing(scan, contract)
    if missing:
        raise ValueError(f"{cell}: no " + ", ".join(f"##{x}##" for x in missing) + " line")
    measured, images, arms, defects = legacy_derived(scan)
    for e in measured:
        e["contains_fix"], e["ancestry"] = ancestry(e["commit"])
    imgs = []
    for role, ref, digest in images:
        if digest:
            imgs.append({"role": role, "ref": ref, "digest": digest, "verified": True})
            continue
        rec = records.get(ref)
        if rec is None:
            raise ValueError(f"{cell}: no digest of record for {ref}")
        imgs.append(
            {
                "role": role,
                "ref": ref,
                "digest": rec["digest"],
                "verified": False,
                "digest_source": rec["source"],
                "digest_read": rec["read"],
            }
        )
    return {
        "schema_version": LEGACY_VERSION,
        "provenance": "pre-org",
        "cell": cell,
        "family": family,
        "source": source,
        "measured": measured,
        "images": imgs,
        "arms": arms,
        "markers": {"schema_version": 1},
        "defects": defects,
        "invalid": legacy_invalid(scan, measured),
    }


def legacy_write(source_dir, m, data):
    """Write one cell directory: the file's bytes and its manifest."""
    d = os.path.join(source_dir, m["cell"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, os.path.basename(m["source"]["path"])), "wb") as f:
        f.write(data)
    with open(os.path.join(d, MANIFEST), "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2)
        f.write("\n")


def legacy_write_index(source_dir):
    with open(os.path.join(source_dir, LEGACY_INDEX), "w", encoding="utf-8") as f:
        f.write(legacy_index(source_dir))


def legacy_check_all(root):
    """Every source directory of legacy/: each cell, and its generated INDEX.md."""
    if not os.path.isdir(root):
        print(f"OK   {root}: no legacy data")
        return True
    ok = True
    for src in sorted(os.listdir(root)):
        sdir = os.path.join(root, src)
        if not os.path.isdir(sdir):
            ok = report(sdir, [f"{src}: legacy/ holds only source directories"]) and ok
            continue
        for entry in sorted(os.listdir(sdir)):
            p = os.path.join(sdir, entry)
            if entry == LEGACY_INDEX:
                continue
            if not os.path.isdir(p):
                ok = (
                    report(p, [f"{entry}: a source directory holds cells and {LEGACY_INDEX}"])
                    and ok
                )
            else:
                ok = report(p, legacy_cell_errors(p)) and ok
        ipath = os.path.join(sdir, LEGACY_INDEX)
        errs = []
        if not os.path.isfile(ipath):
            errs.append(f"no {LEGACY_INDEX}")
        else:
            with open(ipath, encoding="utf-8") as f:
                if f.read() != legacy_index(sdir):
                    errs.append(
                        f"{LEGACY_INDEX} is not the generated one (rerun the importer's index)"
                    )
        ok = report(ipath, errs) and ok
    return ok


# --- immutability (golden rule 10) -------------------------------------------


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=False)


def immutable_errors(repo, base):
    """Changes under runs/, legacy/ and verdicts/ since the merge base with `base`
    that touch a merged run, a merged legacy cell or a merged verdict file. legacy/<source>/INDEX.md is generated
    (validate_run.py legacy checks it), so it may change."""
    mb = _git(repo, "merge-base", base, "HEAD")
    if mb.returncode:
        return [f"git merge-base {base} HEAD failed: {mb.stderr.strip()}"]
    mb = mb.stdout.strip()
    diff = _git(
        repo,
        "diff",
        "--name-status",
        "--no-renames",
        mb,
        "HEAD",
        "--",
        "runs/",
        "legacy/",
        "verdicts/",
    )
    if diff.returncode:
        return [f"git diff failed: {diff.stderr.strip()}"]
    errs = []
    verbs = {"M": "edits", "D": "deletes", "T": "changes the type of"}
    for line in diff.stdout.splitlines():
        status, path = line.split("\t", 1)
        parts = path.split("/")
        if parts[0] == "verdicts":
            if parts[1:-1] not in ([], [LOSSES]) or not RUN_VERDICT.match(parts[-1]):
                continue  # a generated aggregate (index, overview): checked by its generator
            # a merged run's verdict file is immutable like the run (#89); it may be
            # added once, for a run merged before verdicts existed
            if status != "A":
                errs.append(
                    f"{path}: {verbs.get(status[0], 'changes')} a merged verdict (golden rule 10)"
                )
            continue
        if parts[0] == "legacy":
            if len(parts) == 3 and parts[2] == LEGACY_INDEX:
                continue
            if len(parts) < 4:
                errs.append(
                    f"{path}: legacy/<source>/ holds only cell directories and {LEGACY_INDEX}"
                )
                continue
            unit, what = "/".join(parts[:3]), "legacy cell"
        else:
            if len(parts) < 3:
                errs.append(f"{path}: runs/ holds only run directories")
                continue
            unit, what = "/".join(parts[:2]), "run"
        merged = _git(repo, "cat-file", "-e", f"{mb}:{unit}").returncode == 0
        if status != "A":
            errs.append(f"{path}: {verbs.get(status[0], 'changes')} a merged file (golden rule 10)")
        elif merged:
            errs.append(
                f"{path}: adds a file to merged {what} {unit.rsplit('/', 1)[-1]} (golden rule 10)"
            )
    return errs


# --- self-test ---------------------------------------------------------------


def _cell(m, arms, seeds, prov=None, extra=()):
    base, image = m["base_image"]["digest"], m["campaign_image"]["digest"]
    mods = ",".join(f"{x['name']}@{x['commit']}" for x in m["modules"])
    out = ["# example cell", "##CONFIG## scenario=paper nNodes=50 time=900 runs=20 firstRun=1"]
    for arm in arms:
        for s in seeds:
            out.append(f"##RUN## {s} {arm} 95.1 18.4 258.5 12.51 6.06 27.79 2.5 120.5 7.7219")
    out.append("protocol  pdr  delay   (the human table is not a marker)")
    out += list(extra)
    out.append(
        prov
        if prov is not None
        else f"##PROV## base={m['base_image']['ref']}@{base} "
        f"image={m['campaign_image']['ref']}@{image} modules={mods} run_id=1 attempt=1"
    )
    return "\n".join(out) + "\n"


def _make_run(root, m, cell_text, extra_files=None):
    run = os.path.join(root, f"{m['date']}-{m['campaign']}")
    os.makedirs(os.path.join(run, "cells"), exist_ok=True)
    files = {"cells/paper-50n.txt": cell_text, **(extra_files or {})}
    for rel, text in files.items():
        if text is None:  # a file the case leaves out
            continue
        with open(os.path.join(run, rel), "w", encoding="utf-8") as f:
            f.write(text)
    for entry in m["files"]:
        p = os.path.join(run, entry["path"])
        if os.path.isfile(p):
            entry["sha256"] = sha256(p)
    with open(os.path.join(run, MANIFEST), "w", encoding="utf-8") as f:
        json.dump(m, f, indent=2)
    return run


def _legacy_cell_text(commit, seeds=range(1, 21), arms=("anthocnet", "aodv"), extra=(), prov=True):
    out = ["# legacy cell", "##CONFIG## scenario=paper nNodes=50 time=900"]
    for a in arms:
        for s in seeds:
            out.append(f"##RUN## {s} {a} 95.1 18.4 258.5 12.51 6.06")
            out.append(f"##COMMON## {s} {a} nCommon=10 hopsC=1.5")
    out += list(extra)
    if prov:
        out.append(
            f"##PROV## commit={commit} ref=main run_id=7 attempt=1 "
            "image=ghcr.io/example/ns3:3.42-opt profile=release harness=compare"
        )
    return "\n".join(out) + "\n"


def _legacy_self_test(expect):
    """The legacy checks on cells built in a temporary directory."""
    schema = load_json(LEGACY_SCHEMA_PATH)
    expect("legacy schema uses only enforced keywords", unsupported_keywords(schema), None)
    pre, post = "a" * 40, "b" * 40
    records = {
        "ghcr.io/example/ns3:3.42-opt": {
            "digest": "sha256:" + "c" * 64,
            "source": "https://github.com/example/p/blob/" + "d" * 40 + "/docker/README.md",
            "read": "2026-11-11",
        }
    }

    def ancestry(c):
        return {pre: (False, "git"), post: (True, "git")}.get(c, ("unresolved", "none"))

    def build(root, name, text, mutate=None):
        data = text.encode()
        src = {
            "repo": "example/p",
            "tag": "v1.0.0",
            "commit": "e" * 40,
            "path": f"results/cells/{name}.txt",
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        m = legacy_build(name, "fam", src, text, ancestry, records)
        if mutate:
            mutate(m)
        sdir = os.path.join(root, "legacy", "src")
        legacy_write(sdir, m, data)
        return os.path.join(sdir, name), m

    def case(name, needle, text, mutate=None, after=None):
        with tempfile.TemporaryDirectory() as root:
            d, _ = build(root, "fam-x", text, mutate)
            if after:
                after(d)
            expect(f"legacy: {name}", legacy_cell_errors(d), needle)

    case("post-fix cell", None, _legacy_cell_text(post))
    with tempfile.TemporaryDirectory() as root:
        _, m = build(root, "fam-x", _legacy_cell_text(pre))
        expect("legacy: pre-fix cell is flagged", [] if m["invalid"] else ["no invalid"], None)
        _, m = build(root, "fam-y", _legacy_cell_text("f" * 40))
        expect(
            "legacy: unresolved ancestry is flagged",
            [] if m["invalid"] and m["measured"][0]["ancestry"] == "none" else ["x"],
            None,
        )
        _, m = build(
            root, "fam-z", _legacy_cell_text(pre, seeds=(1, 2), extra=("##AI##RSS## t=1",))
        )
        kinds = sorted(d["kind"] for d in m["defects"])
        expect(
            "legacy: defects found",
            [] if kinds == ["garbled-marker", "seeds-below-20"] else [str(kinds)],
            None,
        )
        legacy_write_index(os.path.join(root, "legacy", "src"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = legacy_check_all(os.path.join(root, "legacy"))
        expect("legacy: all passes", [] if ok else [buf.getvalue()], None)
        with open(os.path.join(root, "legacy", "src", LEGACY_INDEX), "a", encoding="utf-8") as f:
            f.write("hand edit\n")
        with contextlib.redirect_stdout(buf):
            ok = legacy_check_all(os.path.join(root, "legacy"))
        expect("legacy: a hand-edited index fails", [] if not ok else ["passed"], None)
        _, m = build(root, "fam-w", _legacy_cell_text(post, prov=False))
        expect(
            "legacy: no PROV is a defect and flags COMMON",
            [] if m["invalid"] and m["defects"][0]["kind"] == "no-prov" else ["x"],
            None,
        )
        try:
            build(root, "fam-v", _legacy_cell_text(post).replace("example/ns3", "example/other"))
            expect("legacy: a tag without a digest of record is refused", ["built"], None)
        except ValueError:
            pass
    case(
        "undeclared garbled line",
        "defects: declared",
        _legacy_cell_text(post, extra=("##AI##RSS## t=1",)),
        lambda m: m.update(defects=[]),
    )
    case(
        "stale declared defect",
        "defects: declared",
        _legacy_cell_text(post),
        lambda m: m["defects"].append({"kind": "multi-commit", "detail": "2 commits"}),
    )
    case(
        "pre-fix without its invalid entry",
        "invalid: declared",
        _legacy_cell_text(pre),
        lambda m: m.update(invalid=[]),
    )
    case(
        "invalid entry on a post-fix cell",
        "invalid: declared",
        _legacy_cell_text(post),
        lambda m: m.update(invalid=[{"markers": ["COMMON"], "issue": ISSUE_460, "reason": "x"}]),
    )
    case(
        "ancestry claimed without an answer",
        "disagree",
        _legacy_cell_text(post),
        lambda m: m["measured"][0].update(ancestry="none"),
    )
    case(
        "wrong commit",
        "measured:",
        _legacy_cell_text(post),
        lambda m: m["measured"][0].update(commit="1" * 40),
    )
    case(
        "unverified digest without its source",
        "needs digest_source",
        _legacy_cell_text(post),
        lambda m: m["images"][0].pop("digest_source"),
    )
    case(
        "rolling tag claimed verified",
        "cannot be verified",
        _legacy_cell_text(post),
        lambda m: m["images"][0].update(verified=True),
    )
    case(
        "invalid reason replaced",
        "invalid: declared",
        _legacy_cell_text(pre),
        lambda m: m["invalid"][0].update(reason="something else"),
    )
    case(
        "image listed twice",
        "listed twice",
        _legacy_cell_text(post),
        lambda m: m["images"].append(dict(m["images"][0], digest="sha256:" + "0" * 64)),
    )
    case(
        "stray PROV token undeclared",
        "defects: declared",
        _legacy_cell_text(post).replace("harness=compare", "harness=compare stray"),
        lambda m: m.update(defects=[]),
    )

    def strip_runs(d):
        p = os.path.join(d, "fam-x.txt")
        with open(p, encoding="utf-8") as f:
            text = "".join(x for x in f.read().splitlines(True) if not x.startswith("##RUN##"))
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        mp = os.path.join(d, MANIFEST)
        m = load_json(mp)
        m["source"]["sha256"] = sha256(p)
        m["arms"] = []
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(m, f)

    # schema_version 2: no-config and sd-check, recomputed like the other defects
    def sd_text(*lines, seeds=range(1, 21)):
        rows = [f"##RUN## {s} anthocnet {90 + s % 2}.0 18.4 258.5 12.51 6.06" for s in seeds]
        text = _legacy_cell_text(post, arms=("aodv",))
        return text + "\n".join([*rows, *lines]) + "\n"

    def kinds(text):
        with tempfile.TemporaryDirectory() as root:
            return [d["kind"] for d in build(root, "fam-x", text)[1]["defects"]]

    def as_v1(m):
        m.update(schema_version=1)

    no_config = _legacy_cell_text(post).replace("##CONFIG##", "# config")
    # 20 rows alternating 90/91: sample standard deviation 0.513
    sd_ok = sd_text("# stddev anthocnet pdr=0.51 delay=0.0 nrl=0.000")
    sd_bad = sd_text("# stddev anthocnet pdr=0.90 delay=0.0 nrl=0.000")
    for name, text, want in (
        ("no ##CONFIG## line", no_config, ["no-config"]),
        ("a '# stddev' line the rows reproduce", sd_ok, []),
        ("a '# stddev' line they do not", sd_bad, ["sd-check"]),
        # a slice's line covers its own rows only: seeds 21-22 alone give 0.71
        (
            "one '# stddev' line per seed slice",
            sd_ok
            + "##RUN## 21 anthocnet 91.0 18.4 258.5 12.51 6.06\n"
            + "##RUN## 22 anthocnet 90.0 18.4 258.5 12.51 6.06\n"
            + "# stddev anthocnet pdr=0.71\n",
            [],
        ),
        # bench_parse skips a token that is no number and keeps the metric's other
        # value: the first slice's line must not be lost, or the second is
        # checked over both slices' rows
        (
            "a metric named twice, once with no number",
            sd_text("# stddev anthocnet pdr=0.51 pdr=oops")
            + "##RUN## 21 anthocnet 10.0 18.4 258.5 12.51 6.06\n"
            + "##RUN## 22 anthocnet 11.0 18.4 258.5 12.51 6.06\n"
            + "# stddev anthocnet pdr=0.71\n",
            [],
        ),
        ("an arm with one row is not checked", sd_text("# stddev aodv2 pdr=9.9"), []),
    ):
        got = kinds(text)
        expect(f"legacy: {name}", [] if got == want else [f"{got}, not {want}"], None)
        case(f"{name} validates", None, text)
    case("version 1 stays valid", None, _legacy_cell_text(post), as_v1)

    def as_v1_undeclared(m):
        m.update(schema_version=1, defects=[])

    for name, text in (("no-config", no_config), ("sd-check", sd_bad)):
        case(f"{name} under version 1", "matches none of its forms", text, as_v1)
        case(
            f"{name} undeclared under version 1",
            f"{name} needs schema_version 2",
            text,
            as_v1_undeclared,
        )
    case(
        "version 3", "schema_version", _legacy_cell_text(post), lambda m: m.update(schema_version=3)
    )
    for name, text in (("no-config", no_config), ("sd-check", sd_bad)):
        case(f"{name} undeclared", "defects: declared", text, lambda m: m.update(defects=[]))
        case(
            f"{name} stale",
            "defects: declared",
            _legacy_cell_text(post),
            lambda m, k=name: m["defects"].append({"kind": k, "detail": "x"}),
        )
    case(
        "sd-check with another detail",
        "defects: declared",
        sd_bad,
        lambda m: m["defects"][0].update(detail="rounding"),
    )
    case("no ##RUN## rows", "no ##RUN## line", _legacy_cell_text(post), after=strip_runs)
    case(
        "conflicting PROV digests",
        "conflicting digests",
        _legacy_cell_text(post, prov=False)
        + f"##PROV## commit={post} ref=main run_id=7 image=ghcr.io/x/y@sha256:{'1' * 64}\n"
        + f"##PROV## commit={post} ref=main run_id=7 image=ghcr.io/x/y@sha256:{'2' * 64}\n",
    )
    case("arms differ", "arms:", _legacy_cell_text(post), lambda m: m["arms"].pop())
    case("not pre-org", "must be", _legacy_cell_text(post), lambda m: m.update(provenance="org"))
    case(
        "branch as tag",
        "does not match",
        _legacy_cell_text(post),
        lambda m: m["source"].update(tag="main"),
    )
    case(
        "superseded cell missing",
        "does not exist",
        _legacy_cell_text(post),
        lambda m: m.update(
            supersedes=[{"target": "legacy/src/gone", "scope": "COMMON tables", "issue": ISSUE_460}]
        ),
    )

    def tamper(d):
        with open(os.path.join(d, "fam-x.txt"), "a", encoding="utf-8") as f:
            f.write("# edited\n")

    case("edited cell", "sha256 differs", _legacy_cell_text(post), after=tamper)

    def stray(d):
        with open(os.path.join(d, "extra.txt"), "w", encoding="utf-8") as f:
            f.write("x\n")

    case("stray file", "expected exactly", _legacy_cell_text(post), after=stray)


def _losses_self_test(expect, example, reader, metric):
    """verdicts/losses/: the schema, the pairing with the run, when a run has one."""
    schema = load_json(LOSSES_SCHEMA_PATH)
    expect("losses schema uses only enforced keywords", unsupported_keywords(schema), None)
    name = f"{example['date']}-{example['campaign']}"
    plain = example["scenarios"][0]
    hole = {**plain, "name": "hole", "parameters": {**plain["parameters"], "blackhole": "24,25"}}
    m = {**example, "scenarios": [plain, hole]}
    row = {"n": 20, "metrics": {"pdr": metric}, "verdict": "PAIRED-WORSE"}
    pair = {"scenario": "hole", "control": plain["name"]}
    rows = [{**pair, "arm": a, **row} for a in plain["arms"]]
    doc = {"schema_version": 1, "run": name, "reader": reader, "losses": rows}
    for what, changed, needle in (
        ("losses validate", {}, None),
        ("losses of another run", {"run": "2026-01-01-x"}, "is not"),
        ("losses by another reader", {"reader": {**reader, "tag": "v9.0.0"}}, "its reader is not"),
        ("losses without an arm", {"losses": rows[1:]}, "are not the run's"),
        ("losses against another control", {"losses": [{**rows[0], "control": "x"}]}, "are not"),
        ("no losses", {"losses": []}, "at least 1 required"),
    ):
        expect(what, losses_errors({**doc, **changed}, m, name, reader), needle)
    # the attack grid's own rule: AODV's whole pdr interval below 0
    family, arm = ATTACK_GRID_PRIMARY
    url = "https://github.com/swarm-routing/benchmarks/blob/{}/suites/{}.toml"
    grid = {
        **m,
        "preregistration": {"url": url.format("a" * 40, ATTACK_GRID)},
        "scenarios": [plain, {**hole, "name": family}],
    }

    def lost(hi, metric_name="pdr", **changed):
        stat = {"delta": -5.0, "ci95_lo": -9.0, "ci95_hi": hi, "p": None}
        rows_ = [
            {**x, "scenario": family, "metrics": {metric_name if x["arm"] == arm else "pdr": stat}}
            for x in rows
        ]
        return losses_errors({**doc, "losses": rows_}, {**grid, **changed}, name, reader)

    expect("the attack bites", lost(-0.1), None)
    expect("the attack does not bite", lost(0.0), "reaches 0.0, not below 0")
    expect("the interval crosses 0", lost(1.5), "the attack does not bite")
    expect("no pdr of the primary arm", lost(-0.1, "nrl"), "no pdr loss of aodv")
    other = {"url": url.format("a" * 40, "other")}
    expect("another suite has no such rule", lost(1.5, preregistration=other), None)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "x.json")
        for what, run, text, needle in (
            ("no attackers, no file", example, None, None),
            ("attackers, no file", m, None, "a run with attackers has one"),
            ("attackers, a file", m, json.dumps(doc), None),
            ("attackers, not JSON", m, "{", "not readable"),
            ("no attackers, a file", example, json.dumps(doc), "no attacked scenario"),
        ):
            if text is not None:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                ok = losses_check(path, run, name, reader)
            expect(f"losses file: {what}", [] if ok else [buf.getvalue()], needle)


def _verdict_self_test(expect, example):
    """verdicts/: the schema, the pairing with runs/, the comparisons."""
    schema = load_json(VERDICT_SCHEMA_PATH)
    expect("verdict schema uses only enforced keywords", unsupported_keywords(schema), None)
    name = f"{example['date']}-{example['campaign']}"
    metric = {"delta": 1.5, "ci95_lo": 0.5, "ci95_hi": 2.5, "p": None}
    doc = {
        "schema_version": 1,
        "run": name,
        "reader": {
            "repo": "swarm-routing/sim-tools",
            "tag": "v1.2.0",
            "commit": "b" * 40,
            "function": "ns3_tool.bench_parse.paired_stats",
        },
        "reference": "aodv",
        "comparisons": [
            {
                "scenario": s["name"],
                "arm": a,
                "n": 20,
                "metrics": {"pdr": metric},
                "verdict": "PAIRED-NOISE",
            }
            for s in example["scenarios"]
            for a in s["arms"]
            if a != "aodv"
        ],
    }
    expect("verdict validates", verdict_errors(doc, example, name), None)
    _losses_self_test(expect, example, doc["reader"], metric)
    expect("verdict of another run", verdict_errors(doc, example, "2026-01-01-x"), "is not")
    expect("verdict at the registered reference", verdict_errors(doc, example, name, "aodv"), None)
    flipped = {
        **doc,
        "reference": "ara",
        "comparisons": [{**doc["comparisons"][0], "arm": "aodv"}],
    }
    expect(
        "verdict with a reversed reference",
        verdict_errors(flipped, example, name, "aodv"),
        "is not the pre-registered aodv",
    )
    with tempfile.TemporaryDirectory() as run:
        with open(os.path.join(run, "plan.toml"), "w", encoding="utf-8") as f:
            f.write("reference = 'aodv'\n")
        planned = {**example, "preregistration": {"path": "plan.toml"}}
        got = preregistered_reference(run, planned)
        expect("reference from the plan", [] if got == "aodv" else [f"got {got}"], None)
        got = preregistered_reference(run, example)
        expect("no reference from an issue", [] if got is None else [f"got {got}"], None)
    bad = {**doc, "comparisons": doc["comparisons"][:0]}
    expect("verdict missing a comparison", verdict_errors(bad, example, name), "not the run's")
    alone = json.loads(json.dumps(example))
    alone["scenarios"] = [{**alone["scenarios"][0], "arms": ["aodv"]}]
    expect("a reference-only run has no comparisons", verdict_errors(bad, alone, name), None)
    c0 = doc["comparisons"][0]
    bad = {**doc, "comparisons": [{**c0, "metrics": {"pdr": {**metric, "p": "x"}}}]}
    expect("verdict metric checked", verdict_errors(bad, example, name), "matches none")
    bad = {**doc, "comparisons": [{**c0, "arm": "olsr"}]}
    expect("verdict comparisons are the run's", verdict_errors(bad, example, name), "not the run's")
    with tempfile.TemporaryDirectory() as root:
        runs, verdicts = os.path.join(root, "runs"), os.path.join(root, "verdicts")
        os.makedirs(os.path.join(runs, name))
        os.makedirs(verdicts)
        with open(os.path.join(runs, name, MANIFEST), "w", encoding="utf-8") as f:
            json.dump(example, f)
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("a run without its verdict fails", [] if not ok else ["passed"], None)
        with open(os.path.join(verdicts, f"{name}.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f)
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8") as f:
            f.write(index_text(runs))
        ischema = load_json(INDEX_SCHEMA_PATH)
        expect("index schema uses only enforced keywords", unsupported_keywords(ischema), None)
        idx = load_json(os.path.join(verdicts, "index.json"))
        expect("index validates", schema_errors(idx, ischema, ischema, "index"), None)
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("a run with its verdict and the index passes", [] if ok else ["failed"], None)
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8") as f:
            f.write(index_text(runs).replace('"family"', '"family" ', 1))
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("a hand-edited index fails", [] if not ok else ["passed"], None)
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8") as f:
            f.write(index_text(runs))
        with open(os.path.join(verdicts, "2026-01-01-gone.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f)
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("an orphan verdict fails", [] if not ok else ["passed"], None)
        with open(os.path.join(runs, name, MANIFEST), "w", encoding="utf-8") as f:
            f.write("{}\n")
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)  # no KeyError
        expect("an invalid manifest is reported, not raised", [] if not ok else ["passed"], None)
        with open(os.path.join(runs, name, MANIFEST), "w", encoding="utf-8") as f:
            json.dump(example, f)
        os.remove(os.path.join(verdicts, "2026-01-01-gone.json"))
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8") as f:
            f.write("{}\n")
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("a malformed index fails", [] if not ok else ["passed"], None)
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8") as f:
            f.write("null\n")
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)  # no UnboundLocalError
        expect("a null index fails", [] if not ok else ["passed"], None)
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8", newline="\r\n") as f:
            f.write(index_text(runs))
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("a CRLF copy of the index fails", [] if not ok else ["passed"], None)
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8", newline="\n") as f:
            f.write(index_text(runs))
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("the LF index passes", [] if ok else ["failed"], None)
        empty = {"schema_version": 1, "runs": []}
        expect(
            "no runs/ gives the empty index",
            []
            if index_text(os.path.join(root, "absent")) == json.dumps(empty, indent=2) + "\n"
            else ["x"],
            None,
        )
        idx = {"schema_version": 1, "runs": []}
        with open(os.path.join(verdicts, "index.json"), "w", encoding="utf-8") as f:
            json.dump(idx, f)
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("an index without the run fails", [] if not ok else ["passed"], None)
        os.remove(os.path.join(verdicts, "index.json"))
        with contextlib.redirect_stdout(io.StringIO()):
            ok = verdicts_check_all(runs, verdicts)
        expect("a missing index fails", [] if not ok else ["passed"], None)


def _suite_text(m, families):
    """A suite file for the example manifest; `families` maps a name to its parameters."""
    out = [
        "schema_version = 1",
        'name = "global"',
        'reference = "aodv"',
        "first_seed = 1",
        "seeds = 20",
        "budget_minutes = 120",
        'triggers = ["protocol-release"]',
        "[harness]",
        'repo = "swarm-routing/sim-tools"',
        f'commit = "{"e" * 40}"',
        'subdir = "ns3/routing-bench"',
        "[base_image]",
        f'ref = "{m["base_image"]["ref"]}"',
        f'digest = "{m["base_image"]["digest"]}"',
        "[admitted.ara]",
        'repo = "swarm-routing/ARA"',
        'label = "anchor: written infeasibility verdict"',
        'evidence = "https://example.invalid/verdict"',
    ]
    for name, params in families.items():
        inline = ", ".join(f"{k} = {json.dumps(v)}" for k, v in params.items())
        out += [f"[families.{name}]", f"parameters = {{ {inline} }}"]
    return "\n".join(out) + "\n"


def _suite_self_test(expect, failures, example, arms, seeds):
    """Suites: the shape of each file, and a run against the version it pins."""
    sc = example["scenarios"][0]
    past = tomllib.loads(_suite_text(example, {sc["name"]: sc["parameters"]}))
    good = {k: v for k, v in past.items() if k not in SUITE_PAST}
    expect("suite shape", suite_errors(good, "global"), None)
    expect("a pinned suite with its image", suite_errors(past, "global", planning=False), None)
    expect(
        "a planning suite with its image",
        suite_errors(past, "global"),
        "base_image: comes from ns3-image.lock",
    )
    for tail, needle in (("-r51062269048-1", None), ("-r51062269048", "is not an immutable")):
        base = {**past["base_image"], "ref": f"ghcr.io/x:3.49-optimized-eec083e{tail}"}
        got = suite_errors({**past, "base_image": base}, "global", planning=False)
        expect(f"a pinned suite on an image tag ending in {tail}", got, needle)
    expect("suite named after its file", suite_errors(good, "other"), "is not the file's name")
    for key, value, needle in (
        ("seeds", 10, ">= 20"),
        ("reference", [], "reference: not a string"),
        ("base_image", {"ref": 42, "digest": "sha256:0"}, "are strings"),
        ("families", {"f": {"parameters": 7}}, "parameters is not a table"),
        ("families", {"f": {"parameters": {}, "x": 1}}, "takes only blocks besides"),
        ("families", {"f": {"parameters": {}, "blocks": 3}}, "blocks is not an integer"),
        ("families", {"f": {"parameters": {}, "blocks": True}}, "blocks is not an integer"),
        ("families", {"f": {"parameters": {}, "blocks": 2}}, None),
        ("extra", 1, "not a suite key"),
        ("admitted", {"aodv": {"repo": "a/b"}}, "is the reference arm"),
        ("admitted", {"ara": {"repo": "a/b", "label": "x"}}, "needs its evidence URL"),
        ("admitted", {"ara": {"label": "x"}}, "repo is not owner/repo"),
        ("admitted", {"ara": {"repo": "a/b", "x": 1}}, "takes only"),
        ("admitted", {"ara": {"repo": "a/b", "subdir": 'ns3"bad'}}, "subdir is not a module"),
        ("admitted", {"ara": {"repo": "a/b", "subdir": "ns3\n"}}, "subdir is not a module"),
        ("admitted", {"ara": {"repo": "a/b\n"}}, "repo is not owner/repo"),
        ("admitted", {"ara": {"repo": "a/b", "subdir": False}}, "subdir is not a module"),
        ("admitted", {"ara": {"repo": "a/b", "install": 1}}, "non-empty strings"),
        ("base_image", {"ref": "ghcr.io/x:latest-optimized", "digest": "sha256:0"}, "immutable"),
        ("budget_minutes", 0, "budget_minutes: not an integer > 0"),
        ("budget_minutes", True, "budget_minutes: not an integer > 0"),
        ("triggers", ["nightly"], "'nightly' is none of"),
        ("triggers", ["ns3-release", "ns3-release"], "without repeats"),
        ("stock", "olsr", "stock: not a list"),
        ("stock", ["olsr", "olsr"], "listed twice"),
        ("stock", ["aodv"], "stock: aodv is the reference arm"),
        ("stock", ["ara"], "stock: ara is also admitted"),
        ("harness", {"repo": "a/b", "commit": "abc", "subdir": "x"}, "harness: needs exactly"),
        ("harness", {"repo": "a/b", "commit": "e" * 40}, "harness: needs exactly"),
    ):
        bad = {**good, key: value}
        errs = suite_errors(bad, "global", planning=key not in SUITE_PAST)
        expect(f"suite {key} {value!r}", errs, needle)
    # A version a run pinned before `repo` existed (9cdc86c's empty entries)
    # stays valid for that run; a planning suite still needs every repo.
    early = {**good, "admitted": {"ara": {}}}
    expect("a pinned suite without repo", suite_errors(early, "global", planning=False), None)
    expect("a planning suite without repo", suite_errors(early, "global"), "repo is not")
    sub = {**good, "admitted": {"ara": {"repo": "a/b", "subdir": "ns3"}}}
    expect("suite subdir ns3", suite_errors(sub, "global"), None)
    expect("suite with stock", suite_errors({**good, "stock": ["olsr"]}, "global"), None)
    # A version pinned before budget_minutes and triggers (#23) stays valid for
    # its run; a suite that plans release runs needs both.
    old = {k: v for k, v in good.items() if k not in ("budget_minutes", "triggers")}
    expect("a pinned suite without budget", suite_errors(old, "global", planning=False), None)
    expect(
        "a planning suite without budget", suite_errors(old, "global"), "budget_minutes: missing"
    )
    with tempfile.TemporaryDirectory() as root:
        with open(os.path.join(root, "notes.md"), "w", encoding="utf-8") as f:
            f.write("x\n")
        with contextlib.redirect_stdout(io.StringIO()):
            ok = suites_check_all(root)
        expect("suites/ holds only suites", [] if not ok else ["passed"], None)
    with contextlib.redirect_stdout(io.StringIO()):
        ok = suites_check_all(SUITES_DIR)
    expect("this repo's suites", [] if ok else ["failed"], None)
    if not shutil.which("git"):
        failures.append("git not found: the suite run cases did not run")
        return
    with tempfile.TemporaryDirectory() as repo:
        env_git = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]

        def g(*a):
            r = subprocess.run(["git", "-C", repo, *env_git, *a], capture_output=True, text=True)
            if r.returncode:
                failures.append(f"git {a}: {r.stderr}")
            return r.stdout.strip()

        def commit(text):
            with open(os.path.join(repo, "suites", "global.toml"), "w", encoding="utf-8") as f:
                f.write(text)
            g("add", "suites/global.toml")
            g("commit", "-q", "-m", "suite")
            return g("rev-parse", "HEAD")

        g("init", "-q", "-b", "main")
        os.makedirs(os.path.join(repo, "suites"))
        c1 = commit(_suite_text(example, {sc["name"]: sc["parameters"]}))
        c2 = commit(_suite_text(example, {sc["name"]: sc["parameters"], "more": {"x": 1}}))
        c3 = commit('stock = ["olsr"]\n' + _suite_text(example, {sc["name"]: sc["parameters"]}))

        def run(name, needle, pin=c1, mutate=None, cell_arms=arms):
            with tempfile.TemporaryDirectory() as root:
                m = json.loads(json.dumps(example))
                url = f"https://github.com/swarm-routing/benchmarks/blob/{pin}/suites/global.toml"
                m["preregistration"] = {"url": url}
                if mutate:
                    mutate(m)
                path = _make_run(root, m, _cell(m, cell_arms, m["seeds"]))
                expect(name, run_errors(path, repo), needle)

        def scen(**kw):
            return lambda m: m["scenarios"][0].update(kw)

        run("suite run passes", None)
        run("suite run at a later version", "family more has no scenario", pin=c2)
        run("suite run unknown commit", "not readable in this clone", pin="0" * 40)
        run(
            "suite run base digest",
            "base_image.digest",
            mutate=lambda m: m["base_image"].update(digest="sha256:" + "c" * 64),
        )
        run(
            "suite run seeds",
            "seeds are not the suite's",
            mutate=lambda m: m.update(seeds=list(range(2, 22))),
        )
        params = {**sc["parameters"], "time": float(sc["parameters"]["time"])}
        run("suite run numbers by value", None, mutate=scen(parameters=params))
        params = {**sc["parameters"], "flows": True}
        run("suite run bool is no number", "parameters are not the", mutate=scen(parameters=params))
        params = {**sc["parameters"], "flows": 11}
        run(
            "suite run parameters",
            "parameters are not the family's",
            mutate=scen(parameters=params),
        )
        run(
            "suite run arm not admitted",
            "arm olsr is not admitted",
            mutate=scen(arms=["olsr", "aodv"]),
            cell_arms=["olsr", "aodv"],
        )
        run(
            "suite run without the reference",
            "lacks the reference arm aodv",
            mutate=scen(arms=["ara"]),
            cell_arms=["ara"],
        )
        run(
            "suite run scenario outside the suite",
            "scenario other is not a family",
            mutate=scen(name="other"),
        )
        run(
            "suite run missing a cell (family)",
            "family more has no scenario (a suite run covers every family)",
            pin=c2,
        )
        run(
            "suite run without the stock arm",
            "lacks the stock arm olsr",
            pin=c3,
        )
        run(
            "suite run with the stock arm",
            None,
            pin=c3,
            mutate=scen(arms=["ara", "aodv", "olsr"]),
            cell_arms=["ara", "aodv", "olsr"],
        )


def _lock_self_test(expect, failures, example, arms):
    """ns3-image.lock (#211): a run against the lock's version on its date, each way."""
    if not shutil.which("git"):
        failures.append("git not found: the ns3-image.lock cases did not run")
        return
    old, new, other = ("sha256:" + c * 64 for c in "bcd")
    expect(
        "example is on the old digest",
        [] if example["base_image"]["digest"] == old else ["no"],
        None,
    )

    def g(repo, *a, when=None):
        env = {**os.environ, "GIT_COMMITTER_DATE": when or "", "GIT_AUTHOR_DATE": when or ""}
        r = subprocess.run(
            ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
            capture_output=True,
            text=True,
            env=env,
        )
        if r.returncode:
            failures.append(f"git {a}: {r.stderr}")

    def lock_repo_of(repo, versions):
        g(repo, "init", "-q", "-b", "main")
        for digest, when in versions:
            with open(os.path.join(repo, NS3_LOCK), "w", encoding="utf-8") as f:
                f.write(f"# the lock\nNS3_VERSION=3.49\n{NS3_LOCK_KEY}={digest}\n")
            g(repo, "add", NS3_LOCK)
            g(repo, "commit", "-q", "-m", "lock", when=when)

    with tempfile.TemporaryDirectory() as lock_repo:
        lock_repo_of(
            lock_repo,
            [
                (old, "2026-11-15T10:00:00+00:00"),
                (new, "2026-11-25T23:30:00-03:00"),  # 2026-11-26 in UTC
            ],
        )
        history = lock_history(lock_repo)
        expect(
            "lock history, oldest first, UTC days",
            []
            if [(d, x) for d, x, _c in history] == [("2026-11-15", old), ("2026-11-26", new)]
            else [str(history)],
            None,
        )
        expect(
            "before the lock: not checked",
            [] if lock_digests(history, "2026-11-14") is None else ["set"],
            None,
        )
        expect(
            "the bump day allows both",
            [] if lock_digests(history, "2026-11-26") == {old, new} else ["no"],
            None,
        )

        with tempfile.TemporaryDirectory() as root:

            def run(name, needle, date, digest, notes=None, campaign=None):
                m = json.loads(json.dumps(example))
                m["date"], m["base_image"]["digest"] = date, digest
                m["campaign"] = campaign or m["campaign"]
                if notes is not None:
                    m["notes"] = notes
                path = _make_run(root, m, _cell(m, arms, m["seeds"]))
                expect(name, run_errors(path, lock=history), needle)
                return os.path.basename(path)

            # The example's own ##PROV## names its base digest; a digest other
            # than the example's fails that check too, so these cases look for
            # the lock's message (needle) or for its absence among the errors.
            def lock_only(name, needle, *a, **kw):
                before = len(failures)
                kept = run(name, None, *a, **kw) if needle is None else run(name, needle, *a, **kw)
                if needle is None:  # only the lock's own errors count here
                    failures[before:] = [
                        f for f in failures[before:] if NS3_LOCK in f or "confirms" in f
                    ]
                return kept

            lock_only("a run before the lock is not checked", None, "2026-11-10", other)
            before = "2026-11-10-before-the-lock"
            lock_only("a run to confirm", None, before[:10], other, campaign=before[11:])
            lock_only(
                "a confirmation of a run dated before the lock passes",
                None,
                "2026-12-08",
                other,
                notes=f"confirms: {before}",
                campaign="confirm-before",
            )
            lock_only("a run on the lock's digest passes", None, "2026-11-20", old)
            lock_only(
                "a run off the lock's digest fails", "is not ns3-image.lock's", "2026-12-01", old
            )
            lock_only(
                "the bump day allows the old digest", None, "2026-11-26", old, campaign="bump-day"
            )
            older = lock_only("an older run", None, "2026-11-20", old, campaign="older")
            lock_only(
                "a confirmation run of an older image passes",
                None,
                "2026-12-02",
                old,
                notes=f"x\nconfirms: {older}",
                campaign="confirm-ok",
            )
            lock_only(
                "confirms a run that does not exist",
                "which is no other run",
                "2026-12-03",
                old,
                notes="confirms: 2026-01-01-nothing",
                campaign="confirm-missing",
            )
            lock_only(
                "confirms a run on another digest",
                "which ran on",
                "2026-12-04",
                other,
                notes=f"confirms: {older}",
                campaign="confirm-other",
            )
            # two runs on a digest the lock never allowed (#262)
            pair = ("2026-12-05-never-a", "2026-12-06-never-b")
            for _ in range(2):  # the second time round both exist
                for me, confirmed, needle in (
                    (pair[0], pair[1], "which is no other run"),
                    (pair[1], pair[0], "which is itself off the lock"),
                ):
                    if os.path.isdir(os.path.join(root, pair[1])) and me == pair[0]:
                        needle = "which is not earlier"
                    lock_only(
                        f"{me} confirms {confirmed}",
                        needle,
                        me[:10],
                        other,
                        notes=f"confirms: {confirmed}",
                        campaign=me[11:],
                    )
            lock_only(
                "confirms a confirmation run",
                "which is itself off the lock",
                "2026-12-07",
                old,
                notes="confirms: 2026-12-02-confirm-ok",
                campaign="confirm-chain",
            )
            lock_only(
                "confirms a run of the same day",
                "which is not earlier",
                "2026-12-02",
                old,
                notes="confirms: 2026-12-02-confirm-ok",
                campaign="confirm-same-day",
            )
    with tempfile.TemporaryDirectory() as empty:
        try:
            load_lock(os.path.join(empty, "none"))
            failures.append("load_lock: no clone was not refused")
        except ValueError as e:
            expect("no lock clone is refused", [str(e)], "no clone of swarm-routing/.github")
    # A history whose commit times are not monotonic (11-15, 11-25, then 11-20):
    # the version in force is the latest by UTC time, not the last in history.
    with tempfile.TemporaryDirectory() as skew:
        lock_repo_of(
            skew,
            [
                (old, "2026-11-15T10:00:00+00:00"),
                (new, "2026-11-25T10:00:00+00:00"),
                (other, "2026-11-20T10:00:00+00:00"),
            ],
        )
        history = lock_history(skew)
        expect(
            "a non-monotonic history is ordered by UTC time",
            [] if [x for _d, x, _c in history] == [old, other, new] else [str(history)],
            None,
        )
        expect(
            "a non-monotonic history: the latest version before the day",
            [] if lock_digests(history, "2026-11-26") == {new} else ["no"],
            None,
        )
        expect(
            "a non-monotonic history: every version on the day",
            [] if lock_digests(history, "2026-11-20") == {old, other} else ["no"],
            None,
        )
        # A shallow clone shows only its newest version: a run dated before it
        # would look like it predates the lock. It is refused, not exempted.
        with tempfile.TemporaryDirectory() as parent:
            shallow = os.path.join(parent, "shallow")
            r = subprocess.run(
                ["git", "clone", "-q", "--depth", "1", f"file://{skew}", shallow],
                capture_output=True,
                text=True,
                check=False,
            )
            if r.returncode:
                failures.append(f"git clone --depth 1: {r.stderr}")
            try:
                load_lock(shallow)
                failures.append("load_lock: a shallow clone was not refused")
            except ValueError as e:
                expect("a shallow lock clone is refused", [str(e)], "a shallow clone")


def self_test():
    failures = []

    def expect(name, errs, needle):
        hit = any(needle in e for e in errs) if needle else not errs
        if not hit:
            failures.append(f"{name}: expected {needle or 'no error'!r}, got {errs}")

    schema = load_json(SCHEMA_PATH)
    expect("schema uses only enforced keywords", unsupported_keywords(schema), None)
    example = load_json(EXAMPLE_PATH)
    expect("example manifest validates", manifest_errors(example), None)
    for v, c in known_marker_versions().items():
        expect(f"markers v{v} names its version", [] if c["version"] == v else ["x"], None)

    def fresh():
        return json.loads(json.dumps(example))

    arms, seeds = example["scenarios"][0]["arms"], example["seeds"]

    def case(name, needle, mutate=None, cell=None, extra_files=None, before=None):
        with tempfile.TemporaryDirectory() as root:
            m = fresh()
            m["preregistration"] = {"path": "plan.toml"}
            m["files"].append({"path": "plan.toml", "kind": "preregistration", "sha256": "0" * 64})
            extra_files = {"plan.toml": "reference = 'aodv'\n", **(extra_files or {})}
            if mutate:
                mutate(m)
            if before:
                before(root)
            text = cell(m) if cell else _cell(m, arms, seeds)
            run = _make_run(root, m, text, extra_files)
            expect(name, run_errors(run), needle)

    case("valid run", None)
    case(
        "an issue URL names no reference",
        "names no reference arm",
        lambda m: (
            m.update(preregistration={"url": "https://github.com/x/y/issues/1"}),
            m["files"].pop(),
        ),
        extra_files={"plan.toml": None},
    )
    case("a plan without reference", "names no `reference`", extra_files={"plan.toml": "x = 1\n"})
    case(
        "a reference not an arm", "is not an arm", extra_files={"plan.toml": "reference = 'olsr'\n"}
    )

    def drop(key):
        return lambda m: m.pop(key)

    def setp(path, value):
        def f(m):
            obj = m
            for k in path[:-1]:
                obj = obj[k]
            obj[path[-1]] = value

        return f

    # rule 11: the manifest and what it pins
    case("missing seeds", "missing required 'seeds'", drop("seeds"))
    case("missing commands", "missing required 'commands'", drop("commands"))
    case("unknown field", "unknown field 'imagee'", setp(["imagee"], "x"))
    case(
        "rolling base tag",
        "does not match",
        setp(["base_image", "ref"], "ghcr.io/swarm-routing/ns3-dev:latest-optimized"),
    )
    case(
        "base named ns3 (swarm-routing/.github#370)",
        None,
        setp(["base_image", "ref"], "ghcr.io/swarm-routing/ns3:3.48-optimized-1a2b3c4"),
    )
    case(
        "refreshed base image (swarm-routing/sim-containers#356)",
        None,
        setp(
            ["base_image", "ref"],
            "ghcr.io/swarm-routing/ns3-dev:3.48-optimized-eec083e-r51062269048-1",
        ),
    )
    case(
        "refreshed base image without its attempt",
        "does not match",
        setp(
            ["base_image", "ref"],
            "ghcr.io/swarm-routing/ns3-dev:3.48-optimized-eec083e-r51062269048",
        ),
    )
    case(
        "rolling base tag on ns3",
        "does not match",
        setp(["base_image", "ref"], "ghcr.io/swarm-routing/ns3:latest-optimized"),
    )
    case("short digest", "does not match", setp(["base_image", "digest"], "sha256:abc"))
    case(
        "base tag vs ns3_version",
        "tag names ns-3 3.48",
        setp(["base_image", "ns3_version"], "3.49"),
    )
    case(
        "rolling campaign tag",
        "rolling tag",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara-ns3-campaign:latest"),
    )
    case(
        "campaign tag with the profile suffix",
        None,
        setp(
            ["campaign_image", "ref"],
            "ghcr.io/swarm-routing/ara-ns3-campaign:0123456-bbbbbbb-optimized",
        ),
    )
    case(
        "campaign image named <repo>-dev (swarm-routing/.github#370)",
        None,
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara-dev:0123456-bbbbbbb-optimized"),
    )
    case(
        "<repo>-dev with another profile",
        "is not <commit7>-<basesha7>[-optimized]",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara-dev:0123456-bbbbbbb-debug"),
    )
    case(
        "<repo>-dev rolling tag",
        "rolling tag",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara-dev:latest"),
    )
    case(
        "release image named <repo> (swarm-routing/.github#370)",
        None,
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara:v1.0.0-optimized"),
    )
    case(
        "release image named <repo>, rolling",
        "rolling tag",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara:latest-optimized"),
    )
    case(
        "the base as the campaign image",
        "is the base image",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ns3:3.48-optimized-1a2b3c4"),
    )
    case(
        "campaign tag with another profile",
        "is not <commit7>-<basesha7>[-optimized]",
        setp(
            ["campaign_image", "ref"],
            "ghcr.io/swarm-routing/ara-ns3-campaign:0123456-bbbbbbb-debug",
        ),
    )
    case(
        "campaign tag names no module",
        "none of the modules' commits",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara-ns3-campaign:fffffff-bbbbbbb"),
    )
    case(
        "campaign digest is the base's",
        "same digest as the base",
        setp(["campaign_image", "digest"], example["base_image"]["digest"]),
    )
    case("short module commit", "does not match", setp(["modules", 0, "commit"], "0123456"))
    case("harness module absent", "is not in modules", setp(["harness", "module"], "aodv-bench"))
    case("unknown marker version", "has no schemas/markers", setp(["markers", "schema_version"], 9))
    case("preregistration absent", "missing required 'preregistration'", drop("preregistration"))
    case(
        "preregistration path unlisted",
        "is not a files entry",
        setp(["preregistration"], {"path": "plan.md"}),
    )
    # rule 13: optimized only
    case("debug profile", 'must be "optimized"', setp(["base_image", "profile"], "debug"))
    case(
        "debug base tag",
        "does not match",
        setp(["base_image", "ref"], "ghcr.io/swarm-routing/ns3-dev:3.48-debug-1a2b3c4"),
    )
    case(
        "release image not optimized",
        "is not <version>-optimized",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara-ns3:1.0.0-debug"),
    )
    case(
        "release image named <repo>, not optimized",
        "is not <version>-optimized",
        setp(["campaign_image", "ref"], "ghcr.io/swarm-routing/ara:v1.0.0-debug"),
    )
    # rule 6: >= 20 paired seeds, every arm, every seed
    case("19 seeds", "at least 20 required", setp(["seeds"], list(range(1, 20))))
    case(
        "seed missing in the data",
        "aodv: seeds missing 20",
        cell=lambda m: _cell(m, ["ara"], seeds) + _cell(m, ["aodv"], seeds[:-1]),
    )
    case(
        "seed run twice",
        "seed 3 again",
        cell=lambda m: _cell(m, arms, seeds, extra=["##RUN## 3 ara 1 2 3 4 5"]),
    )
    case(
        "seed not in the manifest",
        "seeds not in the manifest 21",
        cell=lambda m: _cell(m, arms, seeds, extra=["##RUN## 21 ara 1 2 3 4 5"]),
    )
    case(
        "cell without a scenario",
        "names no scenario of the manifest",
        lambda m: m["files"][0].pop("scenario"),
    )
    case("arm missing", "no ##RUN## rows for arm aodv", cell=lambda m: _cell(m, ["ara"], seeds))
    case(
        "extra arm",
        "data has arm olsr",
        cell=lambda m: _cell(m, arms + ["olsr"], seeds),
    )
    # rule 11: the scenario, the harness and the commands are the data's (#87)
    command = example["commands"][0]
    args = f"##ARGS## {command}"
    case("cell with its ##ARGS## line", None, cell=lambda m: _cell(m, arms, seeds, extra=[args]))
    case(
        "parameter differs from ##CONFIG##",
        "cells/paper-50n.txt:2: ##CONFIG## nNodes=50, the manifest's scenario paper-50n says "
        "nNodes=100",
        setp(["scenarios", 0, "parameters", "nNodes"], 100),
    )
    case(
        "parameter differs in the second seed slice only",
        "cells/paper-50n.txt:26: ##CONFIG## time=600, the manifest's scenario paper-50n says "
        "time=900",
        cell=lambda m: (
            _cell(m, ["ara"], seeds) + _cell(m, ["aodv"], seeds).replace("time=900", "time=600")
        ),
    )
    case(
        "##CONFIG## protocols are not the arms",
        "##CONFIG## protocols=ara,olsr, the manifest's scenario paper-50n has arms ara,aodv",
        cell=lambda m: _cell(
            m, arms, seeds, extra=["##CONFIG## scenario=paper protocols=ara,olsr"]
        ),
    )
    case(
        "attackers the manifest does not name",
        "##CONFIG## blackhole=24,25, the manifest's scenario paper-50n means blackhole=(none)",
        cell=lambda m: _cell(m, arms, seeds, extra=["##CONFIG## scenario=paper blackhole=24,25"]),
    )

    # an attacked scenario needs its control: the same scenario, no attacker
    control = {"cells/control.txt": _cell(fresh(), arms, seeds)}

    def with_control(edit, **changed):
        def mutate(m):
            plain = json.loads(json.dumps(m["scenarios"][0]))
            edit(m)
            plain["parameters"].update(changed)
            m["scenarios"].append({**plain, "name": "control"})
            entry = {"path": "cells/control.txt", "kind": "cell", "scenario": "control"}
            m["files"].append({**entry, "sha256": "0" * 64})

        return mutate

    def attacked(key, value, keys):
        """The manifest names attackers; the cell's scenario line carries `keys`."""
        return (
            setp(["scenarios", 0, "parameters", key], value),
            lambda m: _cell(
                m,
                arms,
                seeds,
                extra=attack_lines(drop=(lambda a, s: 3) if key == "grayhole" else None),
            ).replace("firstRun=1\n", f"firstRun=1{keys}\n", 1),
        )

    def attack_lines(drop=None, relay=lambda arm, seed: 5, skip=(), sent=" hopTx=900"):
        drop = drop or relay  # a blackhole drops all it is asked to forward
        return [
            line
            for arm in arms
            for s in seeds
            if (arm, s) not in skip
            for line in (
                f"##DROPID## {s} {arm}{sent} hopRx=800",
                f"##DIAG## {s} {arm} attack relayed={relay(arm, s)} dropped={drop(arm, s)}",
            )
        ]

    for name, needle, key, value, keys in (
        ("blackholes", None, "blackhole", "24,25", " blackhole=24,25"),
        ("grayholes", None, "grayhole", "24,25,0.5", " grayhole=24,25 grayholeDrop=0.5"),
        ("one blackhole", None, "blackhole", 24, " blackhole=24"),
        ("one blackhole as a float", None, "blackhole", 24.0, " blackhole=24"),
        ("other ids", "means blackhole=24,25", "blackhole", "24,25", " blackhole=24"),
        ("no attackers", "blackhole=(none), the manifest", "blackhole", "24,25", ""),
        (
            "another drop probability",
            "##CONFIG## grayholeDrop=0.2, the manifest's scenario paper-50n means grayholeDrop=0.5",
            "grayhole",
            "24,25,0.5",
            " grayhole=24,25 grayholeDrop=0.2",
        ),
        (
            "blackholes for grayholes",
            "##CONFIG## blackhole=24,25, the manifest's scenario paper-50n means blackhole=(none)",
            "grayhole",
            "24,25,0.5",
            " blackhole=24,25",
        ),
    ):
        edit, cell = attacked(key, value, keys)
        case(f"attacked cell: {name}", needle, with_control(edit), cell=cell, extra_files=control)
    first, last = arms[0], arms[-1]
    stray_seed = [
        line
        for a in arms
        for line in (
            f"##DROPID## 99 {a} hopTx=900 hopRx=800",
            f"##DIAG## 99 {a} attack relayed=5 dropped=5",
        )
    ]
    for name, needle, lines in (
        (
            "one seed without a drop",
            None,
            attack_lines(relay=lambda a, s: 0 if s == seeds[0] else 5),
        ),
        (
            "nothing dropped on one arm",
            f"{last}: not measurable: the attackers dropped nothing over all seeds",
            attack_lines(relay=lambda a, s: 0 if a == last else 5),
        ),
        (
            "a blackhole that forwards",
            f"{last}: not measurable: a blackhole forwarded data (seeds {seeds[0]})",
            attack_lines(drop=lambda a, s: 4 if (a, s) == (last, seeds[0]) else 5),
        ),
        ("no attack lines", f"{first}: not measurable: no attack line for seeds", []),
        (
            "an attack line missing for one seed",
            f"{first}: not measurable: no attack line for seeds {seeds[2]}",
            attack_lines(skip={(first, seeds[2])}),
        ),
        (
            "overheard frames",
            f"so they count overheard ones (seeds {seeds[1]})",
            attack_lines(relay=lambda a, s: 901 if (a, s) == (first, seeds[1]) else 5),
        ),
        ("a malformed attack line", "malformed attack line", attack_lines(drop=lambda a, s: "x")),
        (
            "a digit int() refuses",
            "malformed attack line",
            attack_lines(drop=lambda a, s: "\u00b2"),
        ),
        ("a second attack line", "a second attack line", attack_lines() * 2),
        (
            "two counts of the frames sent",
            f"{first} seed {seeds[0]}: two hopTx counts that differ",
            [*attack_lines(), f"##DROPID## {seeds[0]} {first} hopTx=901 hopRx=800"],
        ),
        (
            "the same count of the frames sent twice",
            None,
            [*attack_lines(), f"##DROPID## {seeds[0]} {first} hopTx=900 hopRx=800"],
        ),
        (
            "a drop only in a seed the run does not have",
            f"{last}: not measurable: the attackers dropped nothing over all seeds",
            attack_lines(relay=lambda a, s: 0) + stray_seed,
        ),
        (
            "attack lines for a seed the run does not have",
            f"{first}: not measurable: attack lines for seeds 99, not the manifest's",
            attack_lines() + stray_seed,
        ),
        (
            "no count of the frames sent",
            f"{first}: not measurable: no ##DROPID## hopTx count for seeds",
            attack_lines(sent=""),
        ),
        (
            "a malformed count of the frames sent",
            f"{first}: not measurable: no ##DROPID## hopTx count for seeds",
            attack_lines(sent=" hopTx=9x"),
        ),
    ):
        case(
            f"attacked cell: {name}",
            needle,
            with_control(setp(["scenarios", 0, "parameters", "blackhole"], "24,25")),
            extra_files=control,
            cell=lambda m, lines=lines: _cell(m, arms, seeds, extra=lines).replace(
                "firstRun=1\n", "firstRun=1 blackhole=24,25\n", 1
            ),
        )
    for kind, value, keys in (
        ("blackhole", "24,25", " blackhole=24,25"),
        ("grayhole", "24,25,0.5", " grayhole=24,25 grayholeDrop=0.5"),
    ):
        lines = attack_lines(
            relay=lambda a, s: 0 if (a, s) == (first, seeds[1]) else 5, drop=lambda a, s: 5
        )
        case(
            f"attacked cell: a {kind} that drops more than it relays",
            f"{first}: not measurable: the attackers dropped more packets than they were "
            f"asked to forward (seeds {seeds[1]})",
            with_control(setp(["scenarios", 0, "parameters", kind], value)),
            extra_files=control,
            cell=lambda m, lines=lines, keys=keys: _cell(m, arms, seeds, extra=lines).replace(
                "firstRun=1\n", f"firstRun=1{keys}\n", 1
            ),
        )
    hole = setp(["scenarios", 0, "parameters", "blackhole"], "24,25")

    def ran(old, new, text=control["cells/control.txt"]):
        assert old in text, old
        return {"cells/control.txt": text.replace(old, new, 1)}

    def attacked_cell(m, old="firstRun=1\n", new="firstRun=1 blackhole=24,25\n"):
        text = _cell(m, arms, seeds, extra=attack_lines())
        return text.replace("firstRun=1\n", "firstRun=1 blackhole=24,25\n", 1).replace(old, new, 1)

    half = f"##RUN## {seeds[10]} {first} "
    slice2 = "##CONFIG## scenario=paper nNodes=50 time=900 runs=10 firstRun=11"
    for name, needle, files in (
        ("another speed", "- against speed=1 (seeds", ran("firstRun=1\n", "firstRun=1 speed=1\n")),
        (
            "an attribute",
            "- against attr X=1 (seeds",
            ran("firstRun=1\n", "firstRun=1\n##CONFIG## attr X=1\n"),
        ),
        ("the same time as 900.0", None, ran("firstRun=1\n", "firstRun=1 time=900.0\n")),
        ("other seed slices", None, ran(half, f"{slice2}\n{half}")),
        (
            "another speed in one seed slice",
            f"- against speed=1 (seeds {_ranges(set(seeds[10:]))})",
            ran(half, f"{slice2} speed=1\n{half}"),
        ),
        ("the attackers only", None, control),
    ):
        case(
            f"attacked cell against its control: {name}",
            needle,
            with_control(hole),
            extra_files=files,
            cell=attacked_cell,
        )
    args_a = "##ARGS## routing-compare --protocols=ara,aodv --runs=20 --firstRun=1 --speed=10"
    args_b = "##ARGS## routing-compare --speed=10 --protocols=aodv,ara --runs=5 --blackhole=1"
    one_row = f"##CONFIG## scenario=paper\n##RUN## 1 {first} 9\n"
    expect(
        "settings: order, slice and attackers do not count",
        []
        if cell_settings([one_row + args_a]) == cell_settings([one_row + args_b])
        else ["differ"],
        None,
    )
    expect(
        "settings: the command line counts",
        []
        if cell_settings([one_row + args_a]) != cell_settings([one_row + args_a + " --speed=1"])
        else ["the same"],
        None,
    )
    case(
        "attacked cell against its control: a seed spelled 01",
        "- against attr X=1 (seeds 1)",
        with_control(hole),
        extra_files=ran(
            f"##RUN## {seeds[0]} {first} ",
            f"##CONFIG## scenario=paper nNodes=50 time=900 runs=1 firstRun=1\n"
            f"##CONFIG## attr X=1\n##RUN## 0{seeds[0]} {first} 95.1 18.4 258.5 12.51 6.06 27.79 "
            "2.5 120.5 7.7219\n##CONFIG## scenario=paper nNodes=50 time=900 runs=19 firstRun=2\n"
            "# was: ",
        ),
        cell=attacked_cell,
    )
    long = f"##CONFIG## x=1\n%s##RUN## {10**18} {first} 1\n"
    got = cell_settings([long % "##CONFIG## attr X=1\n"])
    expect("a 19-digit seed is compared", [] if list(got) == [(first, 10**18)] else [got], None)
    case(
        "attacked cell: a control with 50.0 nodes for 50",
        None,
        with_control(hole, nNodes=50.0),
        extra_files=control,
        cell=attacked_cell,
    )
    for name, edit, files in (
        ("no control", hole, None),
        ("a control with other parameters", with_control(hole, pause=30), control),
    ):
        case(
            f"attacked cell: {name}",
            "paper-50n: 0 control scenarios",
            edit,
            extra_files=files,
            cell=lambda m: _cell(m, arms, seeds, extra=attack_lines()).replace(
                "firstRun=1\n", "firstRun=1 blackhole=24,25\n", 1
            ),
        )
    case(
        "##CONFIG## protocols in another order",
        None,
        cell=lambda m: _cell(
            m, arms, seeds, extra=["##CONFIG## scenario=paper protocols=aodv,ara"]
        ),
    )
    case(
        "command not in commands",
        "##ARGS## 'routing-compare --scenario=paper --nNodes=7' is none of the manifest's "
        "1 commands",
        cell=lambda m: _cell(
            m, arms, seeds, extra=["##ARGS## routing-compare --scenario=paper --nNodes=7"]
        ),
    )
    case(
        "harness program differs",
        "##ARGS## runs routing-compare, the manifest's harness.program is something-else",
        setp(["harness", "program"], "something-else"),
        cell=lambda m: _cell(m, arms, seeds, extra=[args]),
    )
    case(
        "parameter ##CONFIG## lacks differs from ##ARGS##",
        "##ARGS## --speed=10, the manifest's scenario paper-50n says speed=1",
        setp(["scenarios", 0, "parameters", "speed"], 1),
        cell=lambda m: _cell(m, arms, seeds, extra=[args]),
    )
    case(
        "flag parameter absent from ##ARGS##",
        "##ARGS## has no --diag, the manifest's scenario paper-50n says diag=true",
        setp(["scenarios", 0, "parameters", "diag"], True),
        cell=lambda m: _cell(m, arms, seeds, extra=[args]),
    )

    def with_diag(m):
        m["scenarios"][0]["parameters"]["diag"] = True
        m["commands"] = [command + " --diag"]

    case(
        "flag parameter on ##ARGS##",
        None,
        with_diag,
        cell=lambda m: _cell(m, arms, seeds, extra=[f"{args} --diag"]),
    )

    def with_command(old, new):
        """The manifest's command and the cell's ##ARGS## line, both with `old` -> `new`."""
        changed = command.replace(old, new)
        assert changed != command, old
        return (
            lambda m: m.__setitem__("commands", [changed]),
            lambda m: _cell(m, arms, seeds, extra=[f"##ARGS## {changed}"]),
        )

    # a listed command is still compared with the scenario: what ##CONFIG## carries too
    edit, cell = with_command("--time=900", "--time=600")
    case(
        "##ARGS## contradicts a parameter ##CONFIG## carries",
        "##ARGS## --time=600, the manifest's scenario paper-50n says time=900",
        edit,
        cell=cell,
    )
    edit, cell = with_command("--protocols=ara,aodv", "--protocols=ara,olsr")
    case(
        "##ARGS## protocols are not the arms",
        "##ARGS## --protocols=ara,olsr, the manifest's scenario paper-50n has arms ara,aodv",
        edit,
        cell=cell,
    )
    edit, cell = with_command("--protocols=ara,aodv", "--protocols=aodv,ara")
    case("##ARGS## protocols in another order", None, edit, cell=cell)
    # quoted as the producer's shlex.split() reads it (#97)
    edit, cell = with_command("--time=900", '--time="900"')
    case("##ARGS## with a quoted value", None, edit, cell=cell)
    edit, cell = with_command("--time=900", '--time="900')
    case(
        "##ARGS## with an unbalanced quote", "malformed ##ARGS## line: No closing", edit, cell=cell
    )
    for name, value in (("quoted", '"900"'), ("with an unbalanced quote", '"900')):
        got = cell_settings([f"##CONFIG## x=1\n##ARGS## p --time={value}\n##RUN## 1 ara 1\n"])
        want = frozenset({"x=1", "--time=900" if name == "quoted" else '--time="900'})
        if got != {("ara", 1): want}:
            failures.append(f"cell_settings, a value {name}: got {got}")
    # the directory and the files
    with tempfile.TemporaryDirectory() as root:
        run = _make_run(root, fresh(), _cell(fresh(), arms, seeds))
        moved = os.path.join(root, "2026-11-21-ara-anchor")
        os.rename(run, moved)
        expect("directory name", run_errors(moved), "is not <date>-<campaign>")
    with tempfile.TemporaryDirectory() as root:
        run = _make_run(root, fresh(), _cell(fresh(), arms, seeds))
        with open(os.path.join(run, "cells", "paper-50n.txt"), "a", encoding="utf-8") as f:
            f.write("##RUN## 1 ara 0 0 0 0 0\n")
        expect("edited cell", run_errors(run), "sha256 differs")
    case("unlisted file", "in the directory but not in files", extra_files={"notes.txt": "x\n"})
    case(
        "listed file missing",
        "listed in files but missing",
        lambda m: m["files"].append(
            {"path": "cells/other.txt", "sha256": "0" * 64, "kind": "other"}
        ),
    )
    case(
        "supersedes a missing run",
        "run 2026-10-01-ara-anchor does not exist",
        setp(
            ["supersedes"],
            {
                "run": "2026-10-01-ara-anchor",
                "issue": "https://github.com/swarm-routing/benchmarks/issues/99",
            },
        ),
    )

    def older(root):
        old = fresh()
        old["date"] = "2026-10-01"
        _make_run(root, old, _cell(old, arms, seeds))

    case(
        "supersedes an existing run",
        None,
        setp(
            ["supersedes"],
            {
                "run": "2026-10-01-ara-anchor",
                "issue": "https://github.com/swarm-routing/benchmarks/issues/99",
            },
        ),
        before=older,
    )
    case(
        "supersedes without an issue",
        "missing required 'issue'",
        setp(["supersedes"], {"run": "2026-10-01-ara-anchor"}),
    )
    # the marker contract
    case(
        "unknown marker",
        "##ENERG## is not in marker contract v1",
        cell=lambda m: _cell(m, arms, seeds, extra=["##ENERG## 1 ara 3.2"]),
    )
    case(
        "malformed RUN",
        "at least 7 required",
        cell=lambda m: _cell(m, arms, seeds, extra=["##RUN## 4 ara 95.1"]),
    )
    case(
        "non-numeric RUN",
        "is not <run> <arm> <numbers...>",
        cell=lambda m: _cell(m, arms, seeds, extra=["##RUN## x ara 1 2 3 4 5"]),
    )
    case(
        "HARNESS version differs",
        "##HARNESS## version=2",
        cell=lambda m: _cell(m, arms, seeds, extra=["##HARNESS## version=2"]),
    )
    case(
        "HARNESS version agrees",
        None,
        cell=lambda m: _cell(m, arms, seeds, extra=["##HARNESS## version=1"]),
    )
    case("no PROV line", "no ##PROV## line", cell=lambda m: _cell(m, arms, seeds, prov=""))
    case(
        "PROV with a tag, no digest",
        "does not name the campaign-image digest",
        cell=lambda m: _cell(
            m,
            arms,
            seeds,
            prov=f"##PROV## base={m['base_image']['digest']} image=ghcr.io/x:tag "
            + " ".join(f"{x['name']}={x['commit']}" for x in m["modules"]),
        ),
    )
    case(
        "PROV misses a module",
        "does not name module commit 2222",
        cell=lambda m: _cell(
            m,
            arms,
            seeds,
            prov=f"##PROV## base={m['base_image']['digest']} image={m['campaign_image']['digest']} "
            + " ".join(f"{x['name']}={x['commit']}" for x in m["modules"][:-1]),
        ),
    )
    case(
        "PROV names a foreign commit",
        "names commit " + "9" * 40,
        cell=lambda m: (
            _cell(m, arms, seeds)
            + f"##PROV## base={m['base_image']['digest']} image={m['campaign_image']['digest']} "
            + " ".join(f"{x['name']}={x['commit']}" for x in m["modules"])
            + f" commit={'9' * 40}\n"
        ),
    )
    case(
        "PROV not key=value",
        "must all be key=value",
        cell=lambda m: _cell(m, arms, seeds, extra=["##PROV## loose words"]),
    )
    # `all`: a run without a manifest, a stray file
    with tempfile.TemporaryDirectory() as root:
        os.makedirs(os.path.join(root, "2026-11-20-no-manifest"))
        with open(os.path.join(root, "stray.txt"), "w", encoding="utf-8") as f:
            f.write("x\n")
        out = run_errors(os.path.join(root, "2026-11-20-no-manifest"))
        expect("run without a manifest", out, "no manifest.json")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = check_all(root)
        expect("all fails on both", [] if not ok and "stray.txt" in buf.getvalue() else ["x"], None)
    _legacy_self_test(expect)
    _suite_self_test(expect, failures, example, arms, seeds)
    _lock_self_test(expect, failures, example, arms)
    _verdict_self_test(expect, example)
    # rule 10: immutability against a merge base
    if shutil.which("git"):
        with tempfile.TemporaryDirectory() as repo:
            env_git = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]

            def g(*a):
                r = subprocess.run(["git", "-C", repo, *env_git, *a], capture_output=True)
                if r.returncode:
                    failures.append(f"git {a}: {r.stderr.decode()}")

            g("init", "-q", "-b", "main")
            os.makedirs(os.path.join(repo, "runs", "2026-11-20-a"))
            os.makedirs(os.path.join(repo, "legacy", "src", "c1"))
            os.makedirs(os.path.join(repo, "verdicts", "losses"))
            for rel, text in (
                ("runs/2026-11-20-a/c.txt", "1\n"),
                ("runs/2026-11-20-a/d.txt", "2\n"),
                ("legacy/src/c1/c1.txt", "1\n"),
                ("legacy/src/INDEX.md", "i\n"),
                ("verdicts/2026-11-20-a.json", "{}\n"),
                ("verdicts/losses/2026-11-20-a.json", "{}\n"),
            ):
                with open(os.path.join(repo, rel), "w", encoding="utf-8") as f:
                    f.write(text)
            g("add", "-A")
            g("commit", "-qm", "merged run")
            g("branch", "base")

            def scenario(name, needle, change):
                g("checkout", "-q", "-B", "pr", "base")
                change()
                g("add", "-A")
                g("commit", "-qm", name, "--allow-empty")
                expect(name, immutable_errors(repo, "base"), needle)

            def write(rel, text):
                os.makedirs(os.path.dirname(os.path.join(repo, rel)), exist_ok=True)
                with open(os.path.join(repo, rel), "w", encoding="utf-8") as f:
                    f.write(text)

            scenario("new run", None, lambda: write("runs/2026-11-21-b/c.txt", "x\n"))
            scenario("new verdict", None, lambda: write("verdicts/2026-11-21-b.json", "{}\n"))
            scenario("new losses", None, lambda: write("verdicts/losses/2026-11-21-b.json", "{}\n"))
            scenario(
                "a merged losses file edited",
                "edits a merged verdict",
                lambda: write("verdicts/losses/2026-11-20-a.json", "{ }\n"),
            )
            scenario("an aggregate changes", None, lambda: write("verdicts/index.json", "[]\n"))
            scenario(
                "edit a merged verdict",
                "edits a merged verdict",
                lambda: write("verdicts/2026-11-20-a.json", "{ }\n"),
            )
            scenario(
                "edit a merged file",
                "edits a merged file",
                lambda: write("runs/2026-11-20-a/c.txt", "changed\n"),
            )
            scenario(
                "delete a merged file",
                "deletes a merged file",
                lambda: os.remove(os.path.join(repo, "runs/2026-11-20-a/d.txt")),
            )
            scenario(
                "add to a merged run",
                "adds a file to merged run",
                lambda: write("runs/2026-11-20-a/e.txt", "x\n"),
            )
            scenario(
                "file directly in runs/",
                "holds only run directories",
                lambda: write("runs/README.md", "x\n"),
            )
            scenario("new legacy cell", None, lambda: write("legacy/src/c2/c2.txt", "x\n"))
            scenario(
                "regenerated legacy index",
                None,
                lambda: write("legacy/src/INDEX.md", "j\n"),
            )
            scenario(
                "edit a merged legacy cell",
                "edits a merged file",
                lambda: write("legacy/src/c1/c1.txt", "changed\n"),
            )
            scenario(
                "add to a merged legacy cell",
                "adds a file to merged legacy cell c1",
                lambda: write("legacy/src/c1/more.txt", "x\n"),
            )
            scenario(
                "file directly in a legacy source",
                "holds only cell directories",
                lambda: write("legacy/src/notes.md", "x\n"),
            )
    else:
        failures.append("git not found: the immutability cases did not run")

    for f in failures:
        print(f"FAIL {f}")
    print(f"validate_run self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--self-test", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    c = sub.add_parser("check")
    c.add_argument("runs", nargs="+")
    a = sub.add_parser("all")
    a.add_argument("root", nargs="?", default=os.path.join(REPO, "runs"))
    for s in (c, a):
        s.add_argument(
            "--ns3-lock",
            default=NS3_LOCK_DIR,
            help="a clone of swarm-routing/.github with ns3-image.lock's history "
            "(default: $NS3_IMAGE_LOCK_REPO, else the `make ns3-lock` cache)",
        )
    a.add_argument(
        "--suites", default=SUITES_DIR, help="the suites to check too (default: suites/)"
    )
    a.add_argument(
        "--verdicts", default=VERDICTS_DIR, help="the runs' verdict files (default: verdicts/)"
    )
    mf = sub.add_parser("manifest")
    mf.add_argument("file")
    lg = sub.add_parser("legacy", help="the pre-org archive under legacy/ (ADR-0003)")
    lg.add_argument("action", choices=["all", "check"])
    lg.add_argument("paths", nargs="*", help="all: the legacy root; check: cell directories")
    im = sub.add_parser("immutable")
    im.add_argument("--base", default="origin/main")
    im.add_argument("--repo", default=REPO)
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.cmd in ("check", "all"):
        try:
            lock = load_lock(args.ns3_lock)
        except ValueError as e:
            print(f"FAIL {e}", file=sys.stderr)
            return 1
    if args.cmd == "check":
        ok = True
        for r in args.runs:
            ok = report(r, run_errors(r, lock=lock)) and ok
        return 0 if ok else 1
    if args.cmd == "all":
        ok = check_all(args.root, lock)
        ok = verdicts_check_all(args.root, args.verdicts) and ok
        return 0 if suites_check_all(args.suites) and ok else 1
    if args.cmd == "manifest":
        try:
            m = load_json(args.file)
        except (OSError, ValueError) as e:
            return 0 if report(args.file, [f"not JSON ({e})"]) else 1
        return 0 if report(args.file, manifest_errors(m)) else 1
    if args.cmd == "legacy":
        if args.action == "all":
            return 0 if legacy_check_all(args.paths[0] if args.paths else LEGACY_DIR) else 1
        if not args.paths:
            p.error("legacy check needs at least one cell directory")
        ok = True
        for d in args.paths:
            ok = report(d, legacy_cell_errors(d)) and ok
        return 0 if ok else 1
    if args.cmd == "immutable":
        label = f"runs/ and legacy/ against {args.base}"
        return 0 if report(label, immutable_errors(args.repo, args.base)) else 1
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
