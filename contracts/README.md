# Contracts (WP0)

The four contracts let the work packages be built in parallel: the LIMS API, the runner interface,
the event inputs and the notification format. WP0 owns them. **Every other package changes a
contract only through WP0**: propose the change in a pull request that touches `contracts/` only,
with the reason, and wait for it to merge.

| File | Contract | Written by | Read by |
| --- | --- | --- | --- |
| `openapi/lims-automation.yaml` | LIMS API additions | igi-lims (WP2) | worker (WP4, WP5, WP8) |
| `schemas/run_spec.schema.json` | Run spec | worker (WP5) | runners (WP6, WP11) |
| `schemas/run_status.schema.json`, `run_outputs`, `run_versions` | Runner results in `<results_uri>_run/` | runners | worker |
| `schemas/run_live.schema.json` | The live console and task view, `<results_uri>_run/live.json` | runners | LIMS run page |
| `schemas/events/*.schema.json` | Pub/Sub push bodies and the scheduler tick | GCP | worker |
| `schemas/config/*.schema.json` | `config/workflows.yaml`, environment files, `library_types.yaml` | people | worker, deploy (WP1) |
| `library_types.yaml` | The `library_type` code list with its v2.3 assay tags | WP0 | LIMS, worker, manifest builder |
| `notifications/templates.yaml` | Slack templates | WP0 | notifier (WP8), LIMS |
| `examples/` | One or more valid examples per schema; `examples/invalid/<schema>__<why>.json` must fail | WP0 | CI |

`make test` checks every schema against JSON Schema 2020-12, validates every example, checks that
invalid examples fail, validates the OpenAPI document and its examples, and checks that the files
agree with each other and with the build spec.

## Versioning

Each document carries `schema_version`. Adding an optional field is compatible. Removing or renaming
a field, adding a required one or narrowing a value is a breaking change: bump `schema_version`, and
the producer and the consumer move together.

## Conventions

- **No sample IDs.** Tubes are named by six-digit LIMS number. No contract field can carry a sample
  ID, and the Slack templates accept typed fields only.
- **Opaque ids.** `dlv-000042` delivery, `wrk-000184` workflow run, `tsk-000017` task, `byp-000007` bypass,
  `png-000031` ping (notification), `lib-000014` library (its data: output ID `SQ00014`). The API keeps
  numeric `library_id`s and the field names `run_id`, `delivery_id`, ...; IDs before 2026-12-16 used
  `d-0042`, `r-`, `t-`, `b-`, `n-`, which the LIMS still resolves.
- **Idempotency key.** SHA-256 of canonical JSON
  `{"library_ids": [sorted ints], "params": {...}, "version": "...", "workflow": "..."}` with
  sorted keys, no whitespace, UTF-8 (`igi_automaton.contracts.idempotency_key`; test vector in
  `tests/test_contracts.py`). The attempt number is not part of the key: the worker never creates a
  run whose key exists, and a retry from the LIMS is the next attempt of the same key.
- **QC per library** goes through the existing `POST /api/samples/<lims_number>/qc`, with each
  result's `library` set to `L<library_id>`. The same-person verdict is the check named by
  `gate.identity_check`; pass / fail / not_assessed stand for PASS / FAIL / NA.
- **Batch events are wake-ups.** The worker reads the job's state from the Batch API and never acts on
  the state in the message. The attribute key names in `events/batch_event` are unverified; WP1
  confirms them on a real job in the sandbox.
- **Storage events** carry the object generation. The worker verifies and promotes exactly that
  generation and computes MD5 by reading the object.

## Additions beyond the build spec's endpoint table

The spec's table cannot keep the worker stateless on its own: the worker would need to remember
delivery files, timeouts, Slack threads and reminders. These are added and marked `x-addition: true`:

| Endpoint | Why |
| --- | --- |
| `GET /api/deliveries?state=`, `GET /api/deliveries/{id}` | Re-evaluate deliveries on the tick and after each event. |
| `PATCH /api/deliveries/{id}` | Worker-owned delivery states (receiving, incomplete, awaiting_association). |
| `GET /api/libraries?state=` | Find confirmed libraries waiting for QC. |
| `GET /api/runs/{id}` | Reconcile one run after a Batch event. |
| `GET /api/tasks?state=` | Reminders every 24 hours, at most three. |
| `POST /api/notifications`, `PATCH /api/notifications/{id}` | Claim each notice once (no duplicates when events repeat), resolve mentions, keep Slack threads. |

## Interpretations pending the human lead

See `docs/DECISIONS.md`, items W1 to W5.
