# runners (WP6, WP11)

One container image per engine. Each takes one run spec (`contracts/schemas/run_spec.schema.json`)
and leaves `status.json`, `outputs.json` and `versions.json` in `<results_uri>_run/`. A runner never
calls the LIMS or Slack. `raft/` comes first (WP6).
