# runners (WP6, WP11)

One container image per engine. Each takes one run spec (`contracts/schemas/run_spec.schema.json`)
and leaves `status.json`, `outputs.json` and `versions.json` in `<results_uri>_run/`. A runner never
calls the LIMS or Slack. `raft/` comes first (WP6).

## raft

`runners/raft/Dockerfile` builds the head-job image around `igi-raft-runner`
(`src/igi_automaton/runner_raft.py`). The worker starts one Batch job per run attempt on a standard VM
with `--spec <results_uri>_run/run_spec.json`; RAFT's Nextflow tasks run as further Batch jobs (spot by
default, `maxSpotAttempts = 5`).

What one run does:

1. Copies each input read file (server side) to `<workflows_uri>fastqs/` under its original name, checking
   the MD5 recorded at promotion.
2. Writes the RAFT manifest (`raft_manifest.build`) and the `igi_batch` Nextflow profile from the
   environment file's `batch` settings, then runs `raft run` with `--project-bucket <workflows_uri>`,
   `--references-bucket gs://<refs>/raft` and `--fastqs-bucket` on the copied reads. The RAFT project is
   `igi-<participant>-<workflow>`, one per participant and workflow, so a re-run reuses its engine cache.
3. Rewrites `_run/status.json` at least every minute: phase `engine`, task count, last line.
4. On success, phase `summarizing`: copies the project's `outputs/` to `results_uri`, then writes
   `outputs.json` (URI, MD5, size, kind, library) and `versions.json`, and exits 0.
5. Keeps the logs in `_run/logs/`, every 10 minutes while it runs and once more at the end, whether the run
   succeeds or fails: `raft-console.log` (everything RAFT and Nextflow printed) and Nextflow's own files from the
   project's `logs/` folder (`.nextflow.log`, trace, report, timeline, DAG). A failed task's `.command.log` and
   `.command.err` stay in its work folder under `workflows_uri`; `.nextflow.log` names that folder.

RAFT can hang on a dead gitlab.com connection before Nextflow starts; a setup that prints nothing for
20 minutes is killed and retried (three attempts). The engine has a wall-clock limit (`IGI_RUN_HOURS`,
default 48).

Build (Cloud Build, from the repository root):

    gcloud builds submit --region <region> --config runners/raft/cloudbuild.yaml \
      --substitutions _IMAGE=<region>-docker.pkg.dev/<project>/<repository>/runner-raft:<tag> .

then pin the digest as `images.runner_raft` in the environment file.
