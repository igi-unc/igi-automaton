# Vendor upload access (build spec, Decisions made > Vendor upload): each vendor has its own
# folder and credential, with create and delete rights there and nothing else.
# Terraform creates the account and its access. Issuing the credential is a person's step
# (docs/CONFIGURATION.md); no key is created here, so none is ever in Terraform state.

# None of this exists in shared_editor mode: there are no vendor credentials in such a sandbox.

resource "google_project_iam_custom_role" "vendor_upload" {
  count       = local.least ? 1 : 0
  role_id     = replace("${local.prefix}_vendor_upload", "-", "_")
  title       = "IGI vendor upload"
  description = "Create and delete objects; granted only on one vendor's folder of the incoming bucket."
  permissions = ["storage.objects.create", "storage.objects.delete"]
}

resource "google_service_account" "vendor" {
  for_each     = local.least ? local.vendors : {}
  account_id   = "${local.prefix}-vnd-${lower(replace(each.key, "/[^A-Za-z0-9]/", ""))}"
  display_name = "IGI vendor upload ${each.key}"
  disabled     = !each.value.active
}

resource "google_storage_bucket_iam_member" "vendor_folder" {
  for_each = local.least ? local.vendors : {}
  bucket   = google_storage_bucket.b["incoming"].name
  role     = google_project_iam_custom_role.vendor_upload[0].name
  member   = "serviceAccount:${google_service_account.vendor[each.key].email}"
  condition {
    title       = "only-${each.value.folder}"
    description = "Objects under this vendor's folder only."
    expression  = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.b["incoming"].name}/objects/${each.value.folder}/\")"
  }
}
