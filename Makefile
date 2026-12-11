# igi-automaton. Targets marked (WPn) arrive with that work package.
PY      ?= python3.11
VENV    ?= .venv
BIN     := $(VENV)/bin
ENV     ?=
# Environment files live outside the repository (docs/CONFIGURATION.md).
ENV_DIR ?= $(HOME)/.config/igi-automaton/environments
ENV_FILE = $(ENV_DIR)/$(ENV).yaml
TF      ?= terraform
TFDIR   := infra
# Each environment gets its own Terraform working data, so two environments never share a lock or plan.
export TF_DATA_DIR = $(CURDIR)/.terraform-env/$(ENV)
envget   = $(shell $(BIN)/python -c "from igi_automaton import contracts as C; e=C.load_yaml('$(ENV_FILE)'); print($(1))")

.PHONY: help venv hooks test check scan contracts env-check bootstrap init plan deploy destroy e2e stage-refs

help:
	@echo "make venv       create $(VENV) and install the package with dev tools"
	@echo "make hooks      install the pre-commit hooks into this clone"
	@echo "make test       contract and unit tests"
	@echo "make check      tests + the public-repository scanners (what CI runs)"
	@echo "make bootstrap ENV=<name> create the environment's Terraform state bucket (once)"
	@echo "make plan ENV=<name>     show what deploy would change"
	@echo "make deploy ENV=<name>   bring up the whole system in an environment"
	@echo "make e2e ENV=<name>      (WP9) run every acceptance scenario"
	@echo "make destroy ENV=<name>  sandbox environments only"
	@echo "make stage-refs ENV=<name> (WP6) stage RAFT references once per workflow version"

venv:
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -q --upgrade pip
	$(BIN)/pip install -q -e ".[dev,worker]"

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

env-check:
	@test -n "$(ENV)" || { echo "Give ENV=<name>: the file $(ENV_DIR)/<name>.yaml" >&2; exit 2; }
	@test -f "$(ENV_FILE)" || { echo "No environment file $(ENV_FILE) (docs/CONFIGURATION.md)" >&2; exit 2; }
	@$(BIN)/python -c "from igi_automaton import contracts as C; C.validate('config:environment', C.load_yaml('$(ENV_FILE)'))"

# The state bucket: private, versioned (state history), in the environment's region and project.
bootstrap: env-check
	@P=$(call envget,e['gcp']['project_id']); R=$(call envget,e['gcp']['region']); B=$(call envget,e['state_bucket']); \
	if gcloud storage buckets describe gs://$$B --project $$P >/dev/null 2>&1; then echo "state bucket exists"; else \
	gcloud storage buckets create gs://$$B --project $$P --location $$R --uniform-bucket-level-access \
	  --public-access-prevention --default-storage-class=STANDARD && \
	gcloud storage buckets update gs://$$B --versioning --update-labels=app=igi-automaton,component=tfstate; fi

init: env-check
	$(TF) -chdir=$(TFDIR) init -input=false -reconfigure \
	  -backend-config=bucket=$(call envget,e['state_bucket']) -backend-config=prefix=igi/$(ENV)

plan: init
	$(TF) -chdir=$(TFDIR) plan -input=false -var environment_file=$(ENV_FILE) -out=$(TF_DATA_DIR)/plan.out

deploy: plan
	$(TF) -chdir=$(TFDIR) apply -input=false $(TF_DATA_DIR)/plan.out

# Refuses anything but a sandbox (build spec: production is never torn down by a command).
destroy: init
	@test "$(call envget,e['kind'])" = sandbox || { echo "make destroy refuses a non-sandbox environment" >&2; exit 2; }
	$(TF) -chdir=$(TFDIR) destroy -input=false -var environment_file=$(ENV_FILE)

e2e stage-refs:
	@echo "'make $@' is not built yet (see the build spec, Work packages)." >&2; exit 2
