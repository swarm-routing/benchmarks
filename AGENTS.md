# AGENTS.md — guide for AI coding agents

Operational guide for LLM agents working in `swarm-routing/benchmarks`. Read this
before changing anything. Org-wide conventions:
[`swarm-routing/.github` CONTRIBUTING.md](https://github.com/swarm-routing/.github/blob/main/CONTRIBUTING.md). Shape and rules mirror
[AntHocNet's AGENTS.md](https://github.com/swarm-routing/AntHocNet/blob/main/AGENTS.md), the source repository.

## What this repo is

**Status: the format and its validator are in place (#3); one run recorded, landed by hand. This repository records released versions only ([ADR-0002](docs/adr/0002-benchmarks-records-released-versions.md)); change tests stay in each protocol repository. Pre-org AntHocNet cells are being imported into `legacy/`, one family per PR, from AntHocNet release tags ([ADR-0003](docs/adr/0003-pre-org-results-are-a-frozen-legacy-archive.md), #7; static-mesh at v2.6.1 first). Planned (swarm-routing/.github#156): release-triggered runs (#24), suites (#23), the generated overview (#25).** Immutable benchmark datasets for the org: the raw marker lines of every
20-seed run (`##CONFIG##`, `##RUN##`, `##PROV##`, …), paired statistical
verdicts, and the reproducibility manifest of each run: the base `ns3-dev`
image by tag and digest, the campaign image by digest, every module commit,
the harness, the scenarios, the seeds and the exact commands
(swarm-routing/.github#107).

```
runs/<yyyy-mm-dd>-<campaign>/   one run: manifest.json + every file it lists (immutable once merged)
  manifest.json                 against schemas/manifest.schema.json
  cells/<cell>.txt              raw marker lines, one file per cell (or per seed slice of one)
  <preregistration>             the plan, when it is a file and not a pinned URL
verdicts/                       (planned) paired comparison tables, recomputed from runs/ by ns3-tool
legacy/<source>/<cell>/         a pre-org cell (ADR-0003): the file a release tag published + manifest.json; verdicts never read it
legacy/<source>/INDEX.md        generated from the cells' manifests (import_anthocnet.py index); never edit by hand
suites/<name>.toml              a suite (ADR-0002, #23): families, seeds, reference arm, base image, admitted protocols; a run pins one by its preregistration URL at a commit
schemas/manifest.schema.json    the run manifest (JSON Schema; schema_version 1)
schemas/legacy-manifest.schema.json   the legacy cell manifest (its own schema_version 1; provenance pre-org)
schemas/markers/v<N>.json       the marker-line contract versions the data may use (v1: routing-bench today)
schemas/examples/               an example manifest that validates (made-up digests and commits)
tools/validate_run.py           the validator CI runs (+ test_validate_run.py): runs, legacy cells, immutability — MIT OR GPL-2.0-only
tools/import_anthocnet.py       imports one family of AntHocNet's results/cells/ from a release tag into legacy/anthocnet/ (+ test_import_anthocnet.py) — MIT OR GPL-2.0-only
tools/release_run.py            a release trigger's payload -> one ns3-campaign plan per protocol, from suites/global.toml (#24; release-run.yml) — MIT OR GPL-2.0-only
tools/release/                  the dataset release (#39): dist.sh (`make dist`: benchmarks-<ver>.tar.gz), runs_notes.py
                                (Commitizen's pre-bump hook: the runs a release adds, with their pins, into CHANGELOG.md) — MIT OR GPL-2.0-only
.cz.toml, CITATION.cff          SemVer releases through swarm-routing/.github's reusable-release.yml (release.yml); type: dataset
.github/workflows/runs.yml      every PR: self-test, every run validates, no merged run changed, ruff, headers
```

## Build & verify

The step-by-step version for people (prerequisites, every command, the CI
map, troubleshooting) is [`docs/development.md`](docs/development.md).

```bash
python3 -I tools/validate_run.py --self-test        # every check, on fixtures in a temp dir
python3 -I tools/validate_run.py all                # every run under runs/
python3 -I tools/validate_run.py check runs/<dir>   # one run
python3 -I tools/validate_run.py manifest schemas/examples/manifest.example.json
python3 -I tools/validate_run.py legacy all         # every legacy cell and each generated INDEX.md (ADR-0003)
python3 -I tools/validate_run.py immutable --base origin/main   # golden rule 10 (runs/ and legacy/)
python3 -I tools/import_anthocnet.py --self-test    # the importer, on a fixture AntHocNet repository
git clone -q --depth 1 --branch v0.1.0 https://github.com/swarm-routing/ns3-tools ../ns3-tools-v0.1.0   # the pin in AntHocNet's ns3-tools.lock
python3 -I tools/import_anthocnet.py --src ../AntHocNet --tag v2.6.1 --family static-mesh \
    --ns3-tools ../ns3-tools-v0.1.0/python          # one family from a release tag (README "Legacy (pre-org) data")
ruff check tools && ruff format --check tools       # the org ruff.toml, as reusable-python-ci.yml
make check                                          # lint (actionlint, ruff), test (self-tests, the example manifest, every run and legacy cell, immutable --base $(BASE), default origin/main), headers, org-sync check
python3 -I tools/release/runs_notes.py --self-test  # the release notes' runs section, on a fixture repo
python3 -I tools/release_run.py --self-test         # a release trigger's payload and the plans it generates
make dist                                           # benchmarks-<ver>.tar.gz in dist/, deterministic
```

Releases are SemVer and cut deliberately (README "Releases"): a run PR is
titled `feat(runs): ...` (a minor), a fix is a patch (a docs change that
should ship is `fix(docs): ...`; `docs:` alone releases nothing), a
manifest or marker schema_version change is a breaking change (a major). A
version's scope is the issues carrying its `release:vX.Y.Z` label; when they
are done, dispatch `release.yml` with mode `bump` and merge the bump PR.

A full check enforces the schema; that the directory is `<date>-<campaign>`;
that every file is listed with its sha256; that every cell parses under the
marker contract the manifest names (an unknown or truncated `##NAME##` fails);
that each arm of each scenario ran exactly the manifest's seeds (>= 20);
that each cell's `##CONFIG##` and `##ARGS##` lines agree with the manifest's
scenario parameters, arms, `harness.program` and `commands` (#87; `##ARGS##`
is optional in marker contract v1, and a seed slice without one has its
command and the parameters `##CONFIG##` lacks unchecked: README "A manifest
records"); and
that every `##PROV##` line names the base digest, the campaign-image digest and
every module commit, and nothing else. The schema keywords the validator
interprets are a fixed set: a new keyword in the schema fails the self-test
until the validator enforces it. A change to the manifest's fields bumps its
`schema_version`; a change to the marker contract is a new
`schemas/markers/v<N>.json` (ns3-tools golden rule 11). Before a verdict is
committed, recompute it with the `ns3-tool` readers from
`swarm-routing/ns3-tools` (golden rule 12).

Legacy cells are not runs (ADR-0003): they keep the defects they were
published with, declared in the manifest (`validate_run.py legacy` recomputes
the defects and the swarm-routing/AntHocNet#460 `invalid` entry and requires
them equal), and no verdict or overview reads `legacy/`. Import only from a
release tag, only through `tools/import_anthocnet.py`, one family per PR; a
newer record that replaces a legacy number names it in its own `supersedes`.

## Golden rules (invariants — do not break)

Org-wide (1–9), then this repo's own.

<!-- org-sync:begin org-rules -->
1. **Licensing per directory, as AntHocNet** ([`LICENSING.md`](LICENSING.md);
   AntHocNet [LICENSING.md](https://github.com/swarm-routing/AntHocNet/blob/main/LICENSING.md),
   [ADR-0028](https://github.com/swarm-routing/AntHocNet/blob/main/docs/adr/0028-core-is-dual-licensed.md)). A
   simulator-free `core/` and the standalone tooling are `MIT OR GPL-2.0-only`;
   ns-3 modules, the site, docs and data are `GPL-2.0-only`. Every original
   `.h`/`.hpp`/`.cc`/`.cpp`/`.go`/`.py`/`.sh` starts with
   `// Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)` +
   `// SPDX-License-Identifier: <MIT OR GPL-2.0-only | GPL-2.0-only>` (`#`
   comments where needed), matching its directory in `LICENSING.md`; an
   outside contributor may add their own `Copyright (c) <year> <Name>` line
   beneath the org line, never replace it, and signs off every commit (DCO,
   CONTRIBUTING "Outside contributions"). CI (`reusable-licence-check.yml`)
   checks the SPDX line, and the org line's place when a header names more
   than one holder; a header with a single, other holder (a replaced org line,
   or third-party code) passes it, so review catches that. A new directory
   gets its row in `LICENSING.md` in the same PR.
2. **The licence boundary only goes one way.** GPL code may use the dual
   parts; dual code never pulls GPL-only code in: a `core/` file includes only
   the C++ standard library, other `core/` files and the dual-licensed `core/`
   of a dependency pinned by commit and declared as the `core-deps` input of
   every workflow that runs the licence check (one calling
   `reusable-licence-check.yml`, or one calling `reusable-ns3-ci.yml`, which
   forwards it; workflow file names differ per repo), each with the same pin,
   with `core-roots` naming the repo's own `core/`
   (without it the check skips core includes; a protocol's `core/` on
   swarm-core's; CI checks it, `check-headers --core-dep`), and a dual script imports no GPL-only code. Code coming from AntHocNet keeps its
   licence: its `core/`/`tools/` (dual) may land in dual or GPL paths here; its
   `ns3/` modules and `web/` (GPL-2.0-only) only in GPL paths. Third-party code
   (AntHocNet's vendored `aomdv`/`gpsr`, IITP RAS) lands only in GPL paths with
   its provenance recorded. Write clean implementations against public ns-3
   interfaces rather than copying ns-3's `src/aodv`/`src/olsr`.
3. **Wire formats are POD + versioned.** Control headers are
   simulator-independent POD structs with bounds-checked little-endian
   readers/writers, a leading version byte, and deterministic roundtrip + fuzz
   tests. Changing a field or its units bumps the version byte.
4. **No contrib module named `core`** (collides with ns-3's `src/core`). The
   shared module is `swarm-core` (`#include "ns3/swarm-core-module.h"`), and
   every protocol builds on it, AntHocNet included: `core/` on its `core/`, the
   ns-3 adapter on `SwarmRoutingBase` (swarm-routing/swarm-adapter-ns3#14).
5. **Determinism.** A fixed `--seed=<N>` gives byte-identical output. All
   randomness through the simulator's seeded streams or an injected RNG port;
   never libc `rand()`, wall-clock time, or unordered-container iteration order
   in anything that reaches an output.
6. **Comparisons are paired.** Per-seed deltas across >= 20 seeds, emitting the
   canonical `##CONFIG##`, `##RUN##`, `##BENCH##`, `##DIAG##` lines. A
   comparator arm (a protocol we did not design) counts only after its three
   gates: a fidelity sheet from its paper, the per-PR delivery smoke, and an
   anchor reproducing the paper's own trend.
7. **Keep bounded structures bounded** (visited paths, dedup histories, queues
   carry a configured cap).
8. **CI hygiene.** Actions pinned by full commit SHA with a `# vX.Y.Z` comment;
   buildx caches scoped per profile; transient artifacts `retention-days` <= 7.
   Every job that runs steps has a `timeout-minutes` cap (a job that only
   calls a reusable workflow cannot take one: the called workflow's jobs carry it), and every apt, npm or installer step
   its own, sized from recent green runs; `apt-get update` runs with
   `--error-on=any` inside a shell retry. Ubuntu mirror outages are the usual
   cause of a red run.
9. **Nothing shipped depends on `.claude/`.** Skills hold procedures; scripts
   that anything shipped needs live in `tools/` (AntHocNet ADR-0014).
<!-- org-sync:end org-rules -->
10. **Committed data is immutable.** Never edit or delete a merged run; a correction is a new run that names the one it supersedes (and an issue explaining why).
11. **Every run has a manifest** pinning the immutable `ns3:<ver>-<profile>-<sha7>` image (`ns3-dev:` before swarm-routing/.github#370; never a rolling `latest` tag), each protocol's commit, the scenario, the seeds and the exact command. No manifest, no merge.
12. **Verdicts are recomputable** from the raw data by a script; no hand-edited numbers.
13. **Benchmarks run on the `optimized` image**; CI legs use `debug`/`sanitized`.

## Conventions

<!-- org-sync:begin conventions -->
- Issues follow the org taxonomy ([CONTRIBUTING.md](https://github.com/swarm-routing/.github/blob/main/CONTRIBUTING.md#issues), from
  [AntHocNet ADR-0013](https://github.com/swarm-routing/AntHocNet/blob/main/docs/adr/0013-track-bugs-and-findings-as-issues.md)): one type label
  (`bug`/`enhancement`/`chore`/`documentation`/`verification`, plus `epic` for
  umbrellas), area label(s) (`protocol`/`adapter`/`ns3`/`benchmark`/
  `observability`/`packaging`/`ci`/`learn-site`/`literature`), one `model:*`
  suggestion (a model on the Claude Pro plan), one `priority:P1|P2|P3` on
  non-epic issues (none on an epic), and a `release:vX.Y.Z` label only when
  a release in the repository's ladder (`docs/roadmap.md`, else the org
  ROADMAP's release train) gates the issue: that label set is the version's
  scope, released when its issues are done (CONTRIBUTING "Cutting a
  release"). Labels come from `.github`'s `labels.json`, applied to every
  repository as soon as it changes (never deleting one); a release version
  it lacks is added there (and to CONTRIBUTING's label table), or, in a
  repository that keeps its own release labels (AntHocNet), created with
  `gh label create release:vX.Y.Z`.
- Issue bodies: **Context** (evidence, numbers, links) · **Scope** ·
  **Acceptance criteria** (checkboxes) · **Depends on** (cross-repo form
  `swarm-routing/<repo>#N`) · **References**. Children of an epic say "Part of
  #N" and are linked as sub-issues. Comments you post end with the Claude Code
  footer.
- Issues migrated from AntHocNet carry `migrated` and start with *Migrated from
  `danieljoppi/AntHocNet#N`*.
- Epics are listed in a public repository's README `## Epics` and the org
  [ROADMAP](https://github.com/swarm-routing/.github/blob/main/ROADMAP.md#epics),
  generated from the `epic` issues by `.github`'s `tools/epics/epics.py`. An
  open epic is Planned (no sub-issue closed) or In progress (some closed); it
  is Done or Dropped only once the epic itself is closed (completed or not
  planned). The lists follow the issues with no hand step: an issue change
  that can move them makes the org-managed `epics-changed.yml` run org-bot's
  `epics` task, which opens the refresh PRs. Never edit a generated section
  by hand; private repositories keep none.
<!-- org-sync:end conventions -->

## Git workflow

<!-- org-sync:begin git-workflow -->
- Branch from `main` (`claude/<short-topic>`), one focused change per PR.
- **Always open a PR to `main`** once the branch is pushed — every change is
  tracked through one.
- **PRs are squash-merged** (the only merge method enabled). The PR title is
  the commit on `main`: a lowercase Conventional Commit, `type(scope)!:
  subject`, type one of `feat fix docs style refactor perf test build ci
  chore revert`, subject starting lowercase.
- Push with `git push -u origin <branch>`; merge when CI is green.
- **`main` takes no direct push**, in any repo: its ruleset requires a PR and
  the required checks, not an up-to-date branch. Bots push `bot/<name>`
  branches and open PRs; a release is the bump PR from `bot/release`, tagged
  after it merges (CONTRIBUTING "Cutting a release").
- A PR behind `main` may merge as it is. Update it
  (`gh api -X PUT "repos/<owner>/<repo>/pulls/<n>/update-branch"`, the PR's
  base repository) only when `main` changed what it touches (a template, a
  workflow, a required check), then merge after its CI. Never update a
  merge-queue PR by hand: enable auto-merge and the queue tests it on the
  latest `main` (CONTRIBUTING "Merge when CI is green"). Never force-push a
  branch someone else pushed. A behind `bot/release` PR: dispatch the release
  `bump` again.
- **Settings are code.** Settings, rulesets, required checks and the Actions
  allowlist change only by a PR to the repo's `[settings]` in
  `.github/org-sync.toml` or to `templates/rulesets/` in
  `swarm-routing/.github`, never in the UI or by a direct API write. A
  rulesets change applies on merge, a `[settings]` change on its push through
  the org-managed `settings-apply.yml` (swarm-routing/.github#569). A required
  check runs on every PR (no `paths:` filter; skip work inside a gate job) and
  is named exactly as its check run. A new third-party action goes into
  `defaults.json` `selected_actions` (`templates/rulesets/`) in swarm-routing/.github
  before or with the workflow that uses it, or `repo-settings` refuses the repo.
<!-- org-sync:end git-workflow -->

<!-- org-sync:begin skills -->
## Agent skills

The org's procedures ship as the Claude Code plugin **`swarm-routing`**
([`swarm-routing/skills`](https://github.com/swarm-routing/skills)), which this
repository's `.claude/settings.json` enables; other agents install the same
skills with `npx skills add swarm-routing/skills` ([skills.sh](https://skills.sh)).
A skill is the procedure; its script does the work without it (golden rule 9),
so an agent without the skill, or a session that does not read this
repository's settings, starts from the script. Plugin missing (it was
`org-repo` before 2026-11-09)? Run `claude plugin marketplace update
swarm-routing` and start a new session.

| Task | Script (any agent; in `swarm-routing/.github` unless named) | Skill |
|------|--------------------|-------|
| Bring this repository onto the org templates, or fix their drift | `tools/org-sync/org_sync.py` | `org-repo` |
| Write or review a protocol's paper-fidelity sheet (`docs/fidelity.md`) | `tools/fidelity/fidelity.py` | `fidelity-sheet` |
| Check a diff against the org golden rules before a PR or a review | `tools/protocol-review/check_invariants.py` | `protocol-review` |
| Bring the README, AGENTS/CLAUDE/CONTEXT and docs/ to the org standard | `tools/docs-review/check_docs.py` | `docs-review` |
| Find new papers on a topic, or confirm a reference (free sources only) | `tools/lit-search/lit_search.py` | `lit-search` |
| Give a repository its docs/references.bib, or review it (every paper and org release it relies on, confirmed from its record) | `tools/fidelity/fidelity.py` (bib), `tools/zenodo/zenodo.py` | `references` |
| Take open pull requests from review to merge (CI, review threads, merge) | `tools/pr-status/pr_status.py` | `pr-shepherd` |
| Measure what a session loads from the agent files, or where a finished session's tokens went | `swarm-routing/skills` `tools/token-audit/token_audit.py` | `token-audit` |
| Register a repository for the OpenSSF Best Practices badge, or check its answers | `cmd/bestpractices` (Go) | `bestpractices` |
| Check or bump the release a repository builds on (`swarm-core.lock`, `ns3-tools.lock`) | `tools/checks/release_lock.py`, `tools/checks/check-swarm-core-pin.py` | `dependency-bump` |
| Cut a release on the maintainer's request, and its aftercare | `tools/release/release_check.py`, `tools/zenodo/zenodo.py` | `release` |
| Record a reviewed SonarQube Cloud false positive or accepted finding | `tools/sonar-triage/sonar_triage.py` | `sonar-triage` |
| Coordinate workers across repositories with tickets, PRs and handoff records | `tools/issues/handoff.py`, `tools/status/status.py`, `tools/issues/criteria.py` | `orchestrate` |

A skill only this repository uses lives in its own `.claude/skills/`; one two
repositories need moves to the plugin. Skills that file, cite and extract
papers stay in the maintainer's private library; a public skill may point to
them, never carry their content.
<!-- org-sync:end skills -->

<!-- org-sync:begin agent-defaults -->
## Working defaults

Condensed from [andrej-karpathy-skills](https://github.com/forrestchang/andrej-karpathy-skills).

- **Assumptions:** state the ones that matter. Ask only when the choice
  belongs to the maintainer (a default, a published number, a cell, the
  scope), with your recommendation and its reason, never the options alone.
  Otherwise pick the sensible option, say which, and keep going: long
  unattended runs, like campaigns, depend on that.
- **Simplicity:** the least code that solves the task. No speculative
  features, configurability or abstractions for one use.
- **Surgical diffs:** every changed line traces to the request. Match the
  surrounding style. Mention unrelated dead code rather than deleting it, and
  remove only the orphans your own change created. Update the doc or ADR of a
  documented decision you change.
- **Verifiable goals:** a bug gets a reproducing test first; a refactor passes
  before and after. Finish when the check passes, not when the code looks right.

## Session habits

- **Handoffs are always a ticket**: work in flight at a session's end, or a
  handoff asked for, is an issue from the *Handoff* template (label
  `handoff`), never a file in the repo; a session continuing a handoff
  updates that issue. Continued work starts from the newest open `handoff`
  issue for it, a new task from the request; close the issue, and any older
  one it superseded, when its work is done ([AntHocNet ADR-0013](https://github.com/swarm-routing/AntHocNet/blob/main/docs/adr/0013-track-bugs-and-findings-as-issues.md) item 5).
- **Attach only the repositories the task needs**: every request loads each
  attached repository's agent files.
- **Start from the record, not from memory:** the matching `handoff` issue,
  then the issue's acceptance criteria, then `main`. Check a claim against its
  source before it goes into an issue or a PR.
- **Script what repeats**: a check or lookup run more than a few times
  becomes a script in `tools/` that prints a summary; read the verdict, not
  the raw data (AntHocNet ADR-0014).
- **Automate what can be automated** (org CONTRIBUTING invariant 8): a step
  stays manual only when no API or permission exists for it, or the
  maintainer reserves the decision; list it in swarm-routing/.github#568.
- **Measure before cutting or adding agent text** with the `token-audit`
  skill (`swarm-routing/skills` `tools/token-audit/token_audit.py`). MCP
  servers, plugins, token habits and the long form of each pitfall below:
  [`docs/agents.md`](https://github.com/swarm-routing/.github/blob/main/docs/agents.md)
  in swarm-routing/.github (ADR-0005).

## Response style — caveman (token economy)

Answer in tight, low-filler prose: no hedging, pleasantries or preamble; same
information, fewer output tokens. **The record stays full:** code, commands,
paths, error text and benchmark numbers byte-for-byte, and commit messages,
PR bodies, ADRs, `docs/` and issue threads detailed (AntHocNet's AC_BE_NQOS /
A2 investigation was recoverable only from thorough threads). Caveman the
chat, not the record.

## Agent pitfalls

- **Before every push, run `make check`** (none: the "Build & verify"
  commands; `make pre-push TITLE='…'` where it exists) **and check the PR
  title** (Git workflow): a skipped step costs a CI round
  (swarm-routing/.github#586).
- `gh api … -F body=@file` reads the file; `-f body=@file` posts the literal
  text `@file`.
- When the permission system refuses a command (a merge, say), stop and report
  it. Never retry it another way, and never ask another agent to run it.
- Edit files with the editor tools, never a shell heredoc or `sed -i`, and
  touch one repository per command (swarm-routing/.github#578).
- Stage files by name, never `git add -A`; keep build output in `.gitignore`
  (swarm-routing/.github#644).
- A Go test reads only files under `cmd/` or `internal/` (`testdata/`)
  (swarm-routing/.github#587).
- Clean up only your own directory, never a shared one
  (swarm-routing/.github#644).
- Search an output the harness saved to a file (`grep`, `head`, `sed -n`),
  never read it whole; wait on a PR with `pr_status.py wait` or `wait
  --merged`, not by subscribing to its activity (swarm-routing/.github#794).
- A PR body's `Closes #N` closes the issue on merge; write `Part of #N` while
  acceptance criteria remain open.
- Before saying a tool or check is missing, look at `main` (`git fetch`,
  `origin/main`), not a stale local checkout.
- Write another repository's issue in full, `swarm-routing/<repo>#N`, also in
  a list or range: a bare `#N` links to the repository the text is in
  (swarm-routing/.github#277). An ns-3 item is its GitLab URL (or link text
  `nsnam/ns-3-dev#N`); text bound for ns-3's GitLab names ours by full GitHub
  URL (CONTRIBUTING "ns-3 bugs (RCAPA)").
- An issue called done in `ROADMAP.md` or an AGENTS.md is not evidence: read
  its acceptance criteria (swarm-routing/.github#274).
- Change text inside `org-sync:begin/end` markers only through
  `swarm-routing/.github` `templates/`, then org-bot's refresh PRs; never add
  such commits to an unrelated PR (swarm-routing/.github#236).
- With a merge queue, merge by enabling auto-merge (squash); a direct merge is
  refused (HTTP 405). Only the required checks (`gh api
  'repos/{owner}/{repo}/rules/branches/main'`) gate a merge; a report-only
  check (`codecov/patch`, Sonar) is triaged, not waited on. Merge an outside
  contributor's PR only after `dco` passed on its head, and never push to it
  (swarm-routing/.github#288; CONTRIBUTING "Merge when CI is green").
- `review / coderabbit` is required (swarm-routing/.github#294), so
  auto-merge may be enabled at once; still fix or answer every CodeRabbit
  thread before resolving it, and call a PR thread-free only after
  `pulls/N/comments` and the reviews show none. Where the gate is not
  required yet, wait with `pr_status.py gate REPO#N`
  (swarm-routing/.github#238).
- Never add a `Signed-off-by` trailer, for the maintainer or anyone else
  (CONTRIBUTING "Outside contributions").
- Never delete a stale branch or ask the maintainer to: org-bot's daily
  `branch-sweep` does (swarm-routing/.github#595).
- Releases are cut on request only, once the version's `release:vX.Y.Z`
  issues and its ladder exit criteria are done; never approve a gated publish;
  recover a failed publish with "Re-run all jobs"; read a DOI from Zenodo,
  never type it; never dispatch the site's `release-sync.yml` by hand
  (swarm-routing/.github#571; CONTRIBUTING "Cutting a release").
- Cite a paper by its `https://doi.org/<DOI>` link, read from its record
  (`lit-search`), or a DOI-less work by its publisher's page; never point into
  or name the private paper library.
- Never dismiss a security alert or handle a leaked secret: both are the
  maintainer's; review `security-autofix.yml`'s PRs like any other
  (swarm-routing/.github#629; CONTRIBUTING "Security alerts").
- A suspected bug gets its RCAPA ticket before any investigation, pausing
  other work: ns-3 in swarm-routing/sim-tools (`NS3-NNN`; `rcapa`,
  `ns3-upstream`, `verification`, `ns3`), a published-library regression in
  its repository (`<PREFIX>-NNN`; `rcapa`, `bug`). The API sets no form
  labels: open it with swarm-routing/.github `tools/rcapa/rcapa.py open`. Log
  each step on it (`rcapa.py log`); the doc and register row come from it.
  Workarounds link the ID; upstream reports go only through
  swarm-routing/ns3-upstream-report; `git tag --contains` decides, never
  memory (CONTRIBUTING "RCAPA"; swarm-routing/.github#952).
<!-- org-sync:end agent-defaults -->

## Where to look

| You want to… | Go to |
|--------------|-------|
| Data format and methodology to follow | AntHocNet `docs/benchmarks/{metrics,methodology}.md`, `results/` |
| The run layout, the manifest, how a run gets here, a correction | README "Adding a run", `schemas/manifest.schema.json`, `tools/validate_run.py` |
| The marker contract versions | `schemas/markers/`; the emitter: `swarm-routing/ns3-tools` `ns3/routing-bench/`, its versioned contract: swarm-routing/ns3-tools#3 |
| The pre-org AntHocNet cells: why they are apart, what their manifest records, how to import a family | `docs/adr/0003-pre-org-results-are-a-frozen-legacy-archive.md`, README "Legacy (pre-org) data", `legacy/anthocnet/INDEX.md`, `tools/import_anthocnet.py`; #7 |
| Why the manifest records digests and every commit | swarm-routing/.github#107 (campaign images built once, cells pulled by digest) |
| Parsers and statistics | `swarm-routing/ns3-tools` (`ns3-tool compare`) |
| The org's invariants, labels, issue shape | [`swarm-routing/.github` CONTRIBUTING.md](https://github.com/swarm-routing/.github/blob/main/CONTRIBUTING.md) |
| The reference implementation and its history | [`swarm-routing/AntHocNet`](https://github.com/swarm-routing/AntHocNet) (`AGENTS.md`, `CONTEXT.md`, `docs/adr/`) |
| Pick up open work | this repo's issues — highest open `priority:P*` first; newest open `handoff` issue for work in flight |
