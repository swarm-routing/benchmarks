#!/usr/bin/env python3
# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: MIT OR GPL-2.0-only
"""The overview: the latest released verdict per protocol, family and metric, and its history (#25).

  overview.py write [--root DIR]   write verdicts/latest.json, verdicts/history.json
                                   (schemas/overview.schema.json) and OVERVIEW.md
  overview.py check [--root DIR]   fail unless the three are exactly what write
                                   would produce, byte for byte
  overview.py --self-test

Derived from the per-run verdict files and the runs index (#89), never from
raw cells and never from legacy/ (ADR-0003): it recomputes nothing a verdict
file does not already hold. One row per (family, protocol, reference, metric)
and run:
  - history.json holds every run's rows, superseded ones included (`current`
    false), sorted by key (family, protocol, reference, metric), then oldest
    first within each key;
  - latest.json holds, per key, the row of the newest current run (by date,
    then run name).
Each row names the run, its date, the protocol's module commit, the base and
campaign image digests, the ns-3 version, the trigger (the `trigger: ...` line
of the manifest's notes, or null) and the suite label, if any. OVERVIEW.md is
latest.json as tables, one per family, with the label next to the numbers,
after the protocols each suites/<name>.toml admits now (#23); a released
verdict stays after its protocol leaves the suites. Its last section, once a
run has attackers, is each arm's loss against its own control, from
verdicts/losses/ (#117): per attacked family and arm, the newest current run.
Stdlib only.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import tomllib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import validate_run  # noqa: E402  (this directory; dual-licensed)

REPO = validate_run.REPO
SCHEMA_PATH = os.path.join(REPO, "schemas", "overview.schema.json")
OUTPUTS = ("verdicts/latest.json", "verdicts/history.json", "OVERVIEW.md")
METRICS = {"pdr": ("dPDR", "pp"), "delay99": ("d delay99", "ms"), "nrl": ("dNRL", "")}


def _trigger(m):
    for line in str(m.get("notes", "")).splitlines():
        if line.startswith("trigger: "):
            return line[len("trigger: ") :]
    return None


def rows(root):
    """Every run's rows, oldest first."""
    runs_root = os.path.join(root, "runs")
    if not os.path.isdir(runs_root):
        return []
    index = validate_run.build_index(runs_root)
    out = []
    for entry in index["runs"]:
        m = validate_run.load_json(os.path.join(runs_root, entry["run"], validate_run.MANIFEST))
        v = validate_run.load_json(os.path.join(root, entry["verdict"]))
        commits = {x["name"]: x["commit"] for x in m["modules"]}
        family = {s["name"]: s["family"] for s in entry["scenarios"]}
        for c in v["comparisons"]:
            for metric, s in c["metrics"].items():
                out.append(
                    {
                        "family": family[c["scenario"]],
                        "protocol": c["arm"],
                        "reference": v["reference"],
                        "metric": metric,
                        "delta": s["delta"],
                        "ci95_lo": s["ci95_lo"],
                        "ci95_hi": s["ci95_hi"],
                        "p": s["p"],
                        "n": c["n"],
                        "verdict": c["verdict"],
                        "label": c.get("label"),
                        "run": entry["run"],
                        "date": entry["date"],
                        "current": not entry["superseded_by"],
                        "protocol_commit": commits.get(c["arm"]),
                        "ns3_version": m["base_image"]["ns3_version"],
                        "base_image_digest": entry["base_image"]["digest"],
                        "campaign_image_digest": entry["campaign_image"]["digest"],
                        "trigger": _trigger(m),
                    }
                )
    return out


def losses(root):
    """[(run, row)] of verdicts/losses/: per attacked family and arm, the newest current run's."""
    runs_root = os.path.join(root, "runs")
    latest = {}
    for entry in validate_run.build_index(runs_root)["runs"]:  # by name, so oldest first
        path = os.path.join(root, "verdicts", validate_run.LOSSES, f"{entry['run']}.json")
        if entry["superseded_by"] or not os.path.isfile(path):
            continue
        for x in validate_run.load_json(path)["losses"]:
            latest[x["scenario"], x["arm"]] = (entry["run"], x)
    return [latest[k] for k in sorted(latest)]


def lost(rows_):
    """The overview's loss section (#117)."""
    out = [
        "## Loss under attack",
        "",
        "Each arm in an attacked family minus the same arm in the control family,",
        "paired seed by seed, with its 95% interval: a negative dPDR is delivery lost",
        "to the attackers. An arm's delay and NRL cover the packets it still",
        "delivered. Every number comes from `verdicts/losses/`.",
        "",
        "**Points lost are not a measure of robustness between arms.** Each arm starts",
        "from its own delivery without attackers, and these differ: an arm that",
        "delivers less has less to lose. Ranking the arms needs a paired test of the",
        "difference between two losses, which is not done here. The attackers only drop",
        "data they are asked to forward; no other attack is measured.",
        "",
        f"| Family | Control | Protocol | n | {_head()} | Run |",
        "|---|---|---|---|" + "---|" * len(METRICS) + "---|",
    ]
    for run, x in rows_:
        name = x["arm"] + (f" ({_cell(x['label'])})" if x.get("label") else "")
        out.append(
            f"| {x['scenario']} | {x['control']} | {name} | {x['n']} "
            f"| {' | '.join(_metrics(x['metrics']))} | `{run}` |"
        )
    return out + [""]


def _head():
    return " | ".join(
        f"{name}{f' ({unit})' if unit else ''} [95% CI]" for name, unit in METRICS.values()
    )


def _metrics(ms):
    return [
        f"{_num(ms[k]['delta'])} [{_num(ms[k]['ci95_lo'])}, {_num(ms[k]['ci95_hi'])}]"
        if k in ms
        else "n/a"
        for k in METRICS
    ]


def _key(r):
    return (r["family"], r["protocol"], r["reference"], r["metric"])


def documents(root):
    """{relative path: text} of the three outputs."""
    hist = sorted(rows(root), key=lambda r: (*_key(r), r["date"], r["run"]))
    latest = {}
    for r in hist:
        if r["current"]:
            latest[_key(r)] = r  # history is oldest first: the last current row wins
    late = [latest[k] for k in sorted(latest)]
    return {
        "verdicts/latest.json": _json({"schema_version": 1, "rows": late}),
        "verdicts/history.json": _json({"schema_version": 1, "rows": hist}),
        "OVERVIEW.md": markdown(late, suites(root), losses(root)),
    }


def suites(root):
    """[(name, reference, stock, [(arm, label)])] of every suites/<name>.toml."""
    d = os.path.join(root, "suites")
    out = []
    for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        if f.endswith(".toml"):
            with open(os.path.join(d, f), "rb") as fh:
                s = tomllib.load(fh)
            adm = [(a, e.get("label")) for a, e in sorted(s.get("admitted", {}).items())]
            out.append((s["name"], s["reference"], s.get("stock", []), adm))
    return out


def gated(suite_list):
    """The overview's admitted-protocols section: who the suites gate (#23)."""
    out = [
        "## Admitted protocols",
        "",
        "The table lists who the suites admit now, after the three gates of golden",
        'rule 6 (README "Suites"). A run that pins a suite is checked against that',
        "suite as it stood then, so its protocol was admitted when it ran. The number",
        "tables keep every released verdict: a protocol keeps its numbers after it",
        "leaves the suites.",
        "",
        "| Suite | Reference | Stock arms | Admitted |",
        "|---|---|---|---|",
    ]
    for name, ref, stock, adm in suite_list:
        who = ", ".join(_cell(a) + (f" ({_cell(lab)})" if lab else "") for a, lab in adm)
        arms = ", ".join(_cell(a) for a in stock) or "-"
        out.append(f"| `{_cell(name)}` | {_cell(ref)} | {arms} | {who} |")
    return out + [""]


def _cell(value):
    """A suite value as one Markdown table cell: `|` escaped, line breaks a space."""
    return " ".join(str(value).splitlines()).replace("|", "\\|")


def _json(doc):
    return json.dumps(doc, indent=2) + "\n"


def _num(x):
    return f"{x:+.2f}"


def markdown(late, suite_list=(), loss_rows=()):
    out = [
        "<!-- Generated by tools/overview.py from verdicts/ and suites/ (#25, #23). Do not edit by hand. -->",
        "",
        "# Overview",
        "",
        "The latest released verdict per protocol and family: the protocol minus the",
        'reference arm, paired seed by seed, with its 95% interval (README "Verdicts").',
        "Every number comes from `verdicts/latest.json`; the history is",
        "`verdicts/history.json`.",
        "",
    ]
    if suite_list:
        out += gated(suite_list)
    if not late and not loss_rows:
        return "\n".join([*out, "No run is recorded yet.", ""])
    by = {}
    for r in late:
        by.setdefault(r["family"], {}).setdefault((r["protocol"], r["reference"]), {})[
            r["metric"]
        ] = r
    head = _head()
    for family in sorted(by):
        out += [
            f"## {family}",
            "",
            f"| Protocol | vs | n | {head} | Verdict | Run | Commit | Image |",
            "|---|---|---|" + "---|" * len(METRICS) + "---|---|---|---|",
        ]
        for (proto, ref), ms in sorted(by[family].items()):
            any_row = next(iter(ms.values()))
            cells = _metrics(ms)
            name = proto + (f" ({any_row['label']})" if any_row["label"] else "")
            commit = (any_row["protocol_commit"] or "")[:7]
            out.append(
                f"| {name} | {ref} | {any_row['n']} | {' | '.join(cells)} | {any_row['verdict']} "
                f"| `{any_row['run']}` | `{commit}` | ns-3 {any_row['ns3_version']} "
                f"`{any_row['campaign_image_digest'][7:19]}` |"
            )
        out.append("")
    if loss_rows:
        out += lost(loss_rows)
    return "\n".join(out)


def drift(root):
    errs = []
    for rel, text in documents(root).items():
        path = os.path.join(root, rel)
        if not os.path.isfile(path):
            errs.append(f"{rel}: missing")
            continue
        with open(path, encoding="utf-8") as f:
            if f.read() != text:
                errs.append(f"{rel}: not the generated one (hand-edited or stale)")
    schema = validate_run.load_json(SCHEMA_PATH)
    for rel in OUTPUTS[:2]:
        path = os.path.join(root, rel)
        if os.path.isfile(path):
            errs += [
                f"{rel}: {e}"
                for e in validate_run.schema_errors(
                    validate_run.load_json(path), schema, schema, "overview"
                )
            ]
    return errs


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--self-test", action="store_true")
    sub = p.add_subparsers(dest="cmd")
    for name in ("write", "check"):
        sub.add_parser(name).add_argument("--root", default=REPO)
    args = p.parse_args(argv)
    if args.self_test:
        return self_test()
    if args.cmd == "write":
        for rel, text in documents(args.root).items():
            path = os.path.join(args.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            print(path)
        return 0
    if args.cmd == "check":
        return 0 if validate_run.report("overview (#25)", drift(args.root)) else 1
    p.print_help()
    return 2


# --- self-test ---------------------------------------------------------------


def _write(root, rel, doc):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc if isinstance(doc, str) else json.dumps(doc))


def _run(root, name, date, pdr, supersedes=None, notes=None, label=None):
    m = validate_run.load_json(validate_run.EXAMPLE_PATH)
    m.update(date=date, campaign=name[11:])
    if supersedes:
        m["supersedes"] = {
            "run": supersedes,
            "issue": "https://github.com/swarm-routing/benchmarks/issues/1",
        }
    if notes:
        m["notes"] = notes
    _write(root, f"runs/{name}/manifest.json", m)
    comps = [
        {
            "scenario": s["name"],
            "arm": a,
            **({"label": label} if label else {}),
            "n": 20,
            "metrics": {"pdr": {"delta": pdr, "ci95_lo": pdr - 1, "ci95_hi": pdr + 1, "p": None}},
            "verdict": "PAIRED-IMPROVED",
        }
        for s in m["scenarios"]
        for a in s["arms"]
        if a != "aodv"
    ]
    _write(root, f"verdicts/{name}.json", {"reference": "aodv", "comparisons": comps})


def self_test():
    failures = []

    def expect(name, got, want):
        if got != want:
            failures.append(f"{name}: expected {want!r}, got {got!r}")

    schema = validate_run.load_json(SCHEMA_PATH)
    expect("schema uses only enforced keywords", validate_run.unsupported_keywords(schema), [])
    with tempfile.TemporaryDirectory() as root:
        os.makedirs(os.path.join(root, "runs"))
        docs = documents(root)
        expect("empty latest", json.loads(docs["verdicts/latest.json"])["rows"], [])
        expect("empty overview", "No run is recorded yet." in docs["OVERVIEW.md"], True)
    with tempfile.TemporaryDirectory() as root:
        _run(root, "2026-01-01-a", "2026-01-01", 1.0)
        _run(
            root,
            "2026-02-01-b",
            "2026-02-01",
            2.0,
            notes="x\ntrigger: protocol-release tag=v1.0.0",
            label="anchor: written infeasibility verdict",
        )
        _run(root, "2026-03-01-c", "2026-03-01", 9.0)
        _run(root, "2026-03-02-d", "2026-03-02", 3.0, supersedes="2026-03-01-c")
        _write(root, "legacy/src/c1/manifest.json", "not read\n")
        docs = documents(root)
        late = json.loads(docs["verdicts/latest.json"])["rows"]
        hist = json.loads(docs["verdicts/history.json"])["rows"]
        expect(
            "latest is the newest current run",
            [(r["run"], r["delta"]) for r in late],
            [("2026-03-02-d", 3.0)],
        )
        expect(
            "history keeps every run",
            [r["run"] for r in hist],
            ["2026-01-01-a", "2026-02-01-b", "2026-03-01-c", "2026-03-02-d"],
        )
        expect("superseded is not current", [r["current"] for r in hist], [True, True, False, True])
        expect("trigger from the notes", hist[1]["trigger"], "protocol-release tag=v1.0.0")
        expect("label kept", hist[1]["label"], "anchor: written infeasibility verdict")
        for rel in OUTPUTS[:2]:
            expect(
                f"{rel} validates",
                validate_run.schema_errors(json.loads(docs[rel]), schema, schema),
                [],
            )
        expect(
            "overview row",
            "| ara | aodv | 20 | +3.00 [+2.00, +4.00] | n/a | n/a | PAIRED-IMPROVED | `2026-03-02-d`"
            in docs["OVERVIEW.md"],
            True,
        )
        expect("no attackers, no loss section", "Loss under attack" in docs["OVERVIEW.md"], False)
        stat = {"delta": -20.0, "ci95_lo": -21.0, "ci95_hi": -19.0, "p": 0.1}
        for run, delta in (("2026-01-01-a", -5.0), ("2026-02-01-b", -20.0), ("2026-03-01-c", -9.0)):
            x = {"scenario": "hole", "control": "grid-rwp", "arm": "aodv", "n": 20}
            x["metrics"] = {"pdr": {**stat, "delta": delta}}
            _write(root, f"verdicts/losses/{run}.json", {"losses": [x]})
        text = documents(root)["OVERVIEW.md"]
        expect(
            "the loss of the newest current run",
            [ln for ln in text.splitlines() if ln.startswith("| hole")],
            [
                "| hole | grid-rwp | aodv | 20 | -20.00 [-21.00, -19.00] | n/a | n/a "
                "| `2026-02-01-b` |"
            ],
        )
        only = markdown([], (), losses(root))
        expect("losses without a comparison", "| hole | grid-rwp | aodv |" in only, True)
        expect("losses are a run", "No run is recorded yet." in only, False)
        shutil.rmtree(os.path.join(root, "verdicts", "losses"))
        expect(
            "no suites, no admitted section", "## Admitted protocols" in docs["OVERVIEW.md"], False
        )
        _write(
            root,
            "suites/global.toml",
            'name = "global"\nreference = "aodv"\nstock = ["olsr"]\n'
            '[admitted.anthocnet]\nrepo = "a/b"\n'
            '[admitted.ara]\nrepo = "a/c"\nlabel = "anchor: written infeasibility verdict"\n',
        )
        docs = documents(root)
        expect(
            "the suites' gate",
            "| `global` | aodv | olsr | anthocnet, ara (anchor: written infeasibility verdict) |"
            in docs["OVERVIEW.md"],
            True,
        )
        expect("current admissions stated", "who the suites admit now" in docs["OVERVIEW.md"], True)
        expect(
            "released verdicts kept stated",
            "a protocol keeps its numbers after it\nleaves the suites." in docs["OVERVIEW.md"],
            True,
        )
        _write(
            root,
            "suites/odd.toml",
            'name = "odd"\nreference = "aodv"\n'
            '[admitted.ara]\nrepo = "a/c"\nlabel = "anchor: x | y\\nz"\n',
        )
        expect(
            "a suite value's | and line break stay in one cell",
            "| `odd` | aodv | - | ara (anchor: x \\| y z) |" in documents(root)["OVERVIEW.md"],
            True,
        )
        os.remove(os.path.join(root, "suites", "odd.toml"))
        expect("drift: missing", any("missing" in e for e in drift(root)), True)
        for rel, text in docs.items():
            _write(root, rel, text)
        expect("no drift", drift(root), [])
        _write(root, "OVERVIEW.md", docs["OVERVIEW.md"].replace("+3.00", "+3.10", 1))
        expect(
            "hand edit", drift(root), ["OVERVIEW.md: not the generated one (hand-edited or stale)"]
        )

    for f in failures:
        print(f"FAIL {f}")
    print(f"overview self-test: {'FAILED' if failures else 'ok'} ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
