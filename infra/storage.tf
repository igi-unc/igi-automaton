# Buckets (build spec, Storage layout). Uniform bucket-level access, public access prevented,
# one region. Objects in the data bucket may carry sample IDs (PHI) in their names.

locals {
  bucket_spec = {
    incoming    = { versioning = false }
    data        = { versioning = false }
    workflows   = { versioning = false }
    results     = { versioning = false }
    refs        = { versioning = false }
    attachments = { versioning = true }
  }
}

resource "google_storage_bucket" "b" {
  for_each                    = local.bucket_spec
  name                        = local.buckets[each.key]
  location                    = local.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  # A sandbox may be destroyed with its (synthetic) contents; production buckets never are.
  force_destroy = !local.is_prod
  labels        = { component = each.key }

  versioning {
    enabled = each.value.versioning
  }

  # The data bucket keeps every verified file. In production a retention policy stops deletion
  # and replacement; Terraform never locks it (irreversible: a person decides).
  dynamic "retention_policy" {
    for_each = each.key == "data" && try(local.env.data_retention_days, null) != null ? [1] : []
    content {
      retention_period = local.env.data_retention_days * 86400
      is_locked        = false
    }
  }

  depends_on = [google_project_service.apis]
}

# ---------------------------------------------------------------- who may do what (least access)
# Worker: verifies and promotes uploads, writes run specs, reads runner status, cleans workflows.
# Runner: reads reads and references, works in workflows, publishes to its own results prefix.
# Hasher: reads one upload, writes its checksum record (data/checksums/). LIMS: attachments only. Vendors: create and delete in their own incoming folder (vendors.tf).

locals {
  bucket_grants = [
    { bucket = "incoming", member = "worker", role = "roles/storage.objectAdmin" }, # read, then delete after promotion
    { bucket = "data", member = "worker", role = "roles/storage.objectCreator" },   # create only: no one deletes
    { bucket = "data", member = "worker", role = "roles/storage.objectViewer" },    # check the copy
    { bucket = "data", member = "runner", role = "roles/storage.objectViewer" },
    { bucket = "incoming", member = "hasher", role = "roles/storage.objectViewer" },
    { bucket = "data", member = "hasher", role = "roles/storage.objectCreator" }, # checksums/ records
    { bucket = "data", member = "hasher", role = "roles/storage.objectViewer" },  # is the record there yet
    { bucket = "workflows", member = "runner", role = "roles/storage.objectAdmin" },
    { bucket = "workflows", member = "worker", role = "roles/storage.objectAdmin" }, # retention clean-up
    { bucket = "results", member = "runner", role = "roles/storage.objectCreator" }, # create only
    { bucket = "results", member = "runner", role = "roles/storage.objectViewer" },  # resume: read its own status
    { bucket = "results", member = "worker", role = "roles/storage.objectCreator" }, # run_spec.json
    { bucket = "results", member = "worker", role = "roles/storage.objectViewer" },  # status, outputs
    { bucket = "refs", member = "runner", role = "roles/storage.objectViewer" },
    { bucket = "refs", member = "refstager", role = "roles/storage.objectAdmin" },
    { bucket = "attachments", member = "lims", role = "roles/storage.objectAdmin" },
    { bucket = "results", member = "pvacview", role = "roles/storage.objectViewer" }, # mounted read-only
  ]
}

resource "google_storage_bucket_iam_member" "grants" {
  for_each = local.least ? { for g in local.bucket_grants : "${g.bucket}/${g.member}/${g.role}" => g } : {}
  bucket   = google_storage_bucket.b[each.value.bucket].name
  role     = each.value.role
  member   = "serviceAccount:${local.identity[each.value.member]}"
}

# The LIMS run page shows each run's live view: read access to <results_uri>_run/live.json and nothing else in
# the results bucket (an IAM condition on the object name; the bucket has uniform bucket-level access).
resource "google_storage_bucket_iam_member" "lims_run_live" {
  count  = local.least ? 1 : 0
  bucket = google_storage_bucket.b["results"].name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${local.identity["lims"]}"
  condition {
    title       = "run-live-view-only"
    description = "The LIMS reads only the runner's live view of each run"
    expression  = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.b["results"].name}/objects/\") && resource.name.endsWith(\"/_run/live.json\")"
  }
}
