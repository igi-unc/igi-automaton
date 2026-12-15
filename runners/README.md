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

## cromwell

`runners/cromwell/Dockerfile` builds the head-job image around `igi-cromwell-runner`
(`src/igi_automaton/runner_cromwell.py`) for WDL workflows. It holds Cromwell and womtool (checksums pinned)
and the workflow's source tree at a release tag, checked against its commit. The first such workflow is
ImmunoNX: wustl-oncology analysis-wdls v1.6.0, `definitions/immuno.wdl`. The workflow's entry in
`config/workflows.yaml` names its WDL (`wdl`), an inputs template from the source tree (`inputs_template`),
its references folder in the refs bucket (`refs`), and its head machine and time limit (`head_machine_type`,
`run_hours`).

What one run does:

1. Builds the inputs from the template:
   - every `gs://` reference keeps its path under `gs://<refs>/<refs folder>/`;
   - reads, read groups and sample names come from the spec's tumor DNA, normal DNA and tumor RNA libraries;
   - recorded HLA alleles become clinical alleles.

   womtool checks the inputs against the WDL before any VM starts. The inputs are kept as
   `_run/cromwell_inputs.json`.
2. Runs Cromwell in single-workflow mode on the Google Batch backend. It uses the environment's network,
   private addresses and spot tasks, and puts executions under `<workflows_uri>cromwell-executions/`.
3. Rewrites `_run/status.json` and `_run/live.json` from Cromwell's job lines.
4. Keeps Cromwell's call-cache database as `<workflows_uri>cromwell-db.tgz`, every 10 minutes and at the
   end. A retry in the same project reuses the finished calls.
5. On success, copies each workflow output to `<results_uri><output name>/` and writes `outputs.json` and
   `versions.json`. The console log and Cromwell's metadata go to `_run/logs/`.

The references are copied once from the Griffith lab's public reference bucket (named in the template)
into the refs bucket: only the files the inputs template names (about 84 GB for ImmunoNX).

Build:

    gcloud builds submit --region <region> --config runners/cromwell/cloudbuild.yaml \
      --substitutions _IMAGE=<region>-docker.pkg.dev/<project>/<repository>/runner-cromwell:<tag> .

then pin the digest as `images.runner_cromwell` in the environment file.

The environment file also needs:

- `batch.zones`: the zones task VMs may use, inside the Batch region. Without them Cromwell asks for
  `us-central1-b`, which Batch refuses for a job in any other region.
- `images.cloud_sdk`: the Cloud CLI image Cromwell runs beside every task to copy its files. Cromwell 92's
  default (`cloud-sdk:461.0.0-alpine`) has been pruned from Google's registry, and Google's current Alpine
  image has no `python3`, which Cromwell's setup steps call. Build ours (Google's image plus python3, checked
  at build time) and pin its digest:

      gcloud builds submit --region <region> --config runners/cromwell/cloud-sdk/cloudbuild.yaml \
        --substitutions _IMAGE=<region>-docker.pkg.dev/<project>/<repository>/cromwell-cloud-sdk:<tag> \
        runners/cromwell/cloud-sdk
