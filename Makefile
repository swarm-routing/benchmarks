# Copyright (c) 2026 Daniel Joppi (https://github.com/swarm-routing)
# SPDX-License-Identifier: GPL-2.0-only
#
# benchmarks: the org's standard targets (swarm-routing/.github#11). Every org
# repo has these same target names, with this repo's own commands behind them;
# `org-sync check` verifies the names are present, never the recipes. Add
# repo-only targets at the end. `make help` lists everything with a `## ` note.

NS3_IMAGE ?= ghcr.io/swarm-routing/ns3-dev:latest-debug
PLATFORM  ?=
# container kind: the image's Dockerfile and its build arguments
DOCKERFILE ?= Dockerfile
BUILD_ARGS ?=
# What `make test` compares runs/ and legacy/ with (golden rule 10); CI uses the PR's base.
BASE      ?= origin/main

.DEFAULT_GOAL := help
.PHONY: help build test lint format check clean shell ci headers org-sync-check org-tools dist reader

help: ## list the targets
	@awk 'BEGIN{FS=":.*## "} /^[a-zA-Z0-9_-]+:.*## /{printf "  %-16s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

build: ## build what this repo ships
	@echo "make build: nothing to do in this repo (kind data)"

test: ns3-lock ## the fast tests CI runs on every PR
	python3 -I tools/validate_run.py --self-test
	python3 -I tools/validate_run.py manifest schemas/examples/manifest.example.json
	python3 -I tools/validate_run.py all
	python3 -I tools/validate_run.py legacy all
	python3 -I tools/import_anthocnet.py --self-test
	python3 -I tools/release/runs_notes.py --self-test
	python3 -I tools/release_run.py --self-test
	python3 -I tools/attack_fires.py --self-test
	python3 -I tools/validate_run.py immutable --base $(BASE)
	python3 -I tools/verdicts.py --self-test
	$(MAKE) --no-print-directory reader
	python3 -I tools/verdicts.py check --readers "$(READER_DIR)"
	python3 -I tools/overview.py --self-test
	python3 -I tools/overview.py check

lint: ## static checks, no changes
	actionlint
	@if command -v ruff >/dev/null; then $(MAKE) --no-print-directory org-tools && set -ex; \
	  ruff check --config "$(ORG_DIR)/ruff.toml" tools; \
	  ruff format --check --config "$(ORG_DIR)/ruff.toml" tools; \
	else echo "make lint: ruff not found, skipping the Python lint CI gates on (pip install ruff)" >&2; fi

format: ## apply the formatters
	@echo "make format: nothing to do in this repo (kind data)"

clean: ## remove build outputs
	rm -rf dist

shell: ## an interactive shell in the dev image with this repo at /src
	@command -v docker >/dev/null || { echo "make shell: docker not found (Docker Desktop, Colima, or docker.io)" >&2; exit 127; }
	docker run --rm -it -v "$(CURDIR):/src" -w /src $(if $(PLATFORM),--platform $(PLATFORM)) $(NS3_IMAGE) bash

headers: org-tools ## licence headers (org rule 1)
	"$(ORG_DIR)/tools/checks/check-headers.sh" --dual tools/ .

check: lint test headers org-sync-check ## everything CI gates on

ci: check ## exactly what CI runs

# The dataset release asset (#39) for swarm-routing/.github's reusable-release.yml,
# which sets RELEASE_VERSION; locally it defaults to the version in .cz.toml.
RELEASE_VERSION ?= $(shell sed -n 's/^version = "\(.*\)"$$/\1/p' .cz.toml)
dist: ns3-lock ## the release asset in dist/: benchmarks-<ver>.tar.gz (every run validated first)
	tools/release/dist.sh $(RELEASE_VERSION) dist

# The readers the verdicts are computed with (#89, #198): swarm-routing/sim-tools
# at each commit tools/verdicts.py pins, fetched shallow into READER_DIR/<tag>.
READER_DIR ?= $(HOME)/.cache/swarm-routing/sim-tools-readers
reader: ## fetch every pinned verdict reader (sim-tools) into READER_DIR/<tag>
	@set -e; pins=$$(python3 -I tools/verdicts.py pins); \
	printf '%s\n' "$$pins" | while read -r repo tag commit; do d="$(READER_DIR)/$$tag"; \
	  [ -d "$$d/.git" ] || { git init -q "$$d" && git -C "$$d" remote add origin "https://github.com/$$repo"; }; \
	  [ "$$(git -C "$$d" rev-parse -q --verify HEAD 2>/dev/null)" = "$$commit" ] || \
	    { git -C "$$d" fetch -q --depth 1 origin "$$commit" && git -C "$$d" checkout -q --detach FETCH_HEAD; } || exit 1; \
	done

# The history of swarm-routing/.github's ns3-image.lock (#211): validate_run.py
# checks each run's image against the lock as it stood on the run's date. A
# blobless clone of .github's main: every commit, file contents fetched on use.
# NS3_LOCK_DIR defaults to $NS3_IMAGE_LOCK_REPO, the validator's own default, so
# `make ns3-lock` and a direct validator run read the same clone; a shallow
# clone reused here is deepened (the validator refuses one).
NS3_LOCK_DIR ?= $(or $(NS3_IMAGE_LOCK_REPO),$(HOME)/.cache/swarm-routing/ns3-image-lock)
export NS3_IMAGE_LOCK_REPO := $(NS3_LOCK_DIR)
.PHONY: ns3-lock
ns3-lock: ## fetch the history of swarm-routing/.github's ns3-image.lock into NS3_LOCK_DIR
	@set -e; [ -d "$(NS3_LOCK_DIR)/.git" ] || { git init -q "$(NS3_LOCK_DIR)" && git -C "$(NS3_LOCK_DIR)" remote add origin https://github.com/swarm-routing/.github; }; \
	deep=; [ "$$(git -C "$(NS3_LOCK_DIR)" rev-parse --is-shallow-repository)" != true ] || deep=--unshallow; \
	git -C "$(NS3_LOCK_DIR)" fetch -q --filter=blob:none $$deep origin main && git -C "$(NS3_LOCK_DIR)" update-ref --no-deref HEAD FETCH_HEAD

# org-sync:begin org-tools
# The org tooling (check-headers, org-sync): a shallow clone, refreshed to ORG_REF,
# by default the template commit .github/org-sync.lock pins, as CI checks (#586).
ORG_DIR   ?= $(HOME)/.cache/swarm-routing/dotgithub
ORG_REF   ?= $(or $(shell sed -nE 's/^commit = "([0-9a-f]{40})"[[:space:]]*$$/\1/p' .github/org-sync.lock 2>/dev/null),main)
# make pre-push TITLE='type(scope): subject': the PR title rule of reusable-pr-title.yml
export TITLE
TITLE_RE  := ^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([a-z0-9._/-]+\))?!?: [^A-Z ](.*[^ ])?$$

.PHONY: org-tools org-sync-check pre-push

org-tools:  # the same templates CI checks against: refreshed to ORG_REF every time
	@[ -d "$(ORG_DIR)/.git" ] || { git init -q "$(ORG_DIR)" && git -C "$(ORG_DIR)" remote add origin https://github.com/swarm-routing/.github; }
	@git -C "$(ORG_DIR)" fetch -q --depth 1 origin $(ORG_REF) && git -C "$(ORG_DIR)" checkout -q --detach FETCH_HEAD

org-sync-check: org-tools ## org-managed files match the org templates
	python3 -I "$(ORG_DIR)/tools/org-sync/org_sync.py" check .

pre-push: check ## before every push: make check, then TITLE='type(scope): subject' (the PR title)
	@[ -n "$$TITLE" ] || { echo "make pre-push: pass TITLE='<the PR title>'" >&2; exit 2; }
	@printf '%s\n' "$$TITLE" | grep -Eq '$(TITLE_RE)' || { echo "PR title is not a lowercase Conventional Commit: $$TITLE" >&2; exit 1; }
	@echo "pre-push: ok ($$TITLE)"

.PHONY: doctor
doctor: ## this machine's tools against the versions CI runs (the org's tools/versions.env, go.mod), and the hosts the network steps need
	@$(MAKE) -s org-tools || echo "doctor: could not refresh $(ORG_DIR) (offline?): using it as it is" >&2
	@"$(ORG_DIR)/tools/doctor/doctor.sh" .

# ruff as reusable-python-ci.yml runs it (#997): the repository's own ruff config,
# else the org ruff.toml (from ORG_DIR); `ruff-setup` refreshes ORG_DIR and warns
# when the local ruff is not the org's RUFF_VERSION (tools/versions.env)
RUFF_CONFIG = $(if $(wildcard ruff.toml .ruff.toml)$(shell grep -qs '^\[tool\.ruff' pyproject.toml && echo own),,--config "$(ORG_DIR)/ruff.toml")
.PHONY: ruff-setup
ruff-setup:
	@$(MAKE) -s org-tools || echo "ruff-setup: could not refresh $(ORG_DIR) (offline?): using it as it is" >&2
	@want=$$(sed -n 's/^RUFF_VERSION=//p' "$(ORG_DIR)/tools/versions.env"); have=$$(ruff --version 2>/dev/null | cut -d' ' -f2); \
	  [ "$$have" = "$$want" ] || echo "ruff-setup: ruff $${have:-not found}, CI runs $$want: pip install ruff==$$want" >&2
# org-sync:end org-tools
