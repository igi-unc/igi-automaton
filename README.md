# igi-automaton

Cloud automation for the IGI: takes sequencing data from vendor upload to finished workflow results
on Google Cloud, with the [IGI LIMS](https://github.com/igi-unc/igi-lims) as the only user interface.
This repository holds the worker, trigger rules, runners, infrastructure code and end-to-end tests.
It keeps no state of its own: the LIMS holds all of it.

**This repository is public.** No participant data, secrets or environment details may enter it,
its history, issues or CI logs. Pre-commit and CI enforce this (`igi-check-sensitive`, gitleaks);
see [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

## Layout

| Path | What | Package |
| --- | --- | --- |
| `contracts/` | Schemas, OpenAPI, code list and templates every part is built against | WP0 |
| `config/workflows.yaml` | Trigger rules, gate policy, limits, timeouts | WP0 |
| `config/environment.example.yaml` | Shape of an environment file (the real ones live elsewhere) | WP0 |
| `src/igi_automaton/` | Python package: contract loading, the public-repository scanner; later the worker | WP0, WP4, WP5, WP8 |
| `infra/` | Terraform | WP1 |
| `worker/` | Cloud Run worker service | WP4, WP5, WP8 |
| `runners/` | One image per workflow engine | WP6, WP11 |
| `docs/` | Decisions, configuration, later guides | WP0, WP10 |

## Getting started

```bash
make venv      # Python 3.11+ virtual environment with dev tools
make hooks     # pre-commit: gitleaks + participant-data scanner
make check     # what CI runs
```

`make deploy ENV=<name>`, `make e2e` and `make destroy` arrive with WP1 and WP9.
