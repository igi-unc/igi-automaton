# igi-automaton. Targets marked (WPn) arrive with that work package.
PY      ?= python3.11
VENV    ?= .venv
BIN     := $(VENV)/bin
ENV     ?=

.PHONY: help venv hooks test check scan contracts deploy e2e destroy stage-refs

help:
	@echo "make venv       create $(VENV) and install the package with dev tools"
	@echo "make hooks      install the pre-commit hooks into this clone"
	@echo "make test       contract and unit tests"
	@echo "make check      tests + the public-repository scanners (what CI runs)"
	@echo "make deploy ENV=<name>   (WP1) bring up the whole system in an environment"
	@echo "make e2e ENV=<name>      (WP9) run every acceptance scenario"
	@echo "make destroy ENV=<name>  (WP1) sandbox environments only"
	@echo "make stage-refs ENV=<name> (WP6) stage RAFT references once per workflow version"

venv:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -q --upgrade pip
	$(BIN)/pip install -q -e ".[dev]"

hooks: venv
	$(BIN)/pre-commit install

test:
	$(BIN)/pytest

scan:
	$(BIN)/igi-check-sensitive --all --redact
	@if command -v gitleaks >/dev/null; then gitleaks git --redact --no-banner .; \
	 else echo "gitleaks not on PATH: skipped locally (CI runs it)"; fi

check: test scan

contracts: test

deploy e2e destroy stage-refs:
	@echo "'make $@' is not built yet (see the build spec, Work packages)." >&2; exit 2
