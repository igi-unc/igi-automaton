# One service account per component, each with the least access it needs (build spec, Where agents work).

locals {
  service_accounts = {
    lims      = "IGI LIMS (Cloud Run)"
    worker    = "IGI worker (Cloud Run): events, rules, launches"
    runner    = "IGI runner (Batch head job and its task jobs)"
    invoker   = "Pub/Sub push and Cloud Scheduler calls to the worker"
    refstager = "Stages workflow references into the refs bucket"
    hasher    = "Checksums large parts uploads (Batch jobs the worker starts)"
    pvacview  = "pVACview (Cloud Run): reads ImmunoNX results"
  }
}

resource "google_service_account" "sa" {
  for_each     = local.least ? local.service_accounts : {}
  account_id   = "${local.prefix}-${each.key}"
  display_name = each.value
  depends_on   = [google_project_service.apis]
}

# The identity each component runs as.
locals {
  identity = { for k in keys(local.service_accounts) : k => local.least ? google_service_account.sa[k].email : local.default_sa }
}

# Project-level roles that cannot be granted on a single resource.
locals {
  project_grants = [
    { member = "runner", role = "roles/batch.agentReporter" }, # Batch VMs report task state
    { member = "runner", role = "roles/logging.logWriter" },
    { member = "runner", role = "roles/batch.jobsEditor" }, # the head job launches its task jobs
    { member = "worker", role = "roles/batch.jobsEditor" }, # launch and cancel head jobs
    { member = "refstager", role = "roles/batch.agentReporter" },
    { member = "refstager", role = "roles/logging.logWriter" },
    { member = "hasher", role = "roles/batch.agentReporter" },
    { member = "hasher", role = "roles/logging.logWriter" },
  ]
}

resource "google_project_iam_member" "grants" {
  for_each = local.least ? { for g in local.project_grants : "${g.member}/${g.role}" => g } : {}
  project  = local.project
  role     = each.value.role
  member   = "serviceAccount:${local.identity[each.value.member]}"
}

# Launching a Batch job as the runner needs actAs on the runner account; the head job needs it too,
# to launch its task jobs as the same account.
resource "google_service_account_iam_member" "act_as_runner" {
  for_each           = local.least ? toset(["worker", "runner"]) : toset([])
  service_account_id = google_service_account.sa["runner"].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${local.identity[each.key]}"
}

# The worker starts checksum jobs as the hasher.
resource "google_service_account_iam_member" "act_as_hasher" {
  count              = local.least ? 1 : 0
  service_account_id = google_service_account.sa["hasher"].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${local.identity["worker"]}"
}

# Runner pulls its images from this project's registry; the hasher runs the worker image.
resource "google_artifact_registry_repository_iam_member" "runner_pull" {
  for_each   = local.least ? toset(["runner", "refstager", "hasher"]) : toset([])
  location   = google_artifact_registry_repository.images.location
  repository = google_artifact_registry_repository.images.name
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${local.identity[each.key]}"
}

# Data access audit logs for the buckets that hold reads and results (build spec, Storage layout).
# Cloud Audit Logs are configured per service for the whole project: in a shared project this also
# logs every other bucket. Use a dedicated project.
resource "google_project_iam_audit_config" "storage" {
  count   = local.least ? 1 : 0
  project = local.project
  service = "storage.googleapis.com"
  audit_log_config { log_type = "DATA_READ" }
  audit_log_config { log_type = "DATA_WRITE" }
}
