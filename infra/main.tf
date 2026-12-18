locals {
  env      = yamldecode(file(var.environment_file))
  project  = local.env.gcp.project_id
  region   = local.env.gcp.region
  prefix   = try(local.env.resource_prefix, "igi")
  is_prod  = local.env.kind == "production"
  buckets  = local.env.buckets
  vendors  = { for v in local.env.vendors : v.code => merge({ folder = lower(v.code), active = true }, v) }
  labels   = { app = "igi-automaton", env = local.env.name }
  db_tier  = try(local.env.lims.db_tier, "db-f1-micro")
  slack_on = try(local.env.slack.enabled, false)
  images   = { for k in ["lims", "worker"] : k => try(local.env.images[k], var.placeholder_image) }
  # pVACview runs only when its image is given (services/pvacview), opened through the LIMS's front proxy
  # (services/lims-front), which then takes the LIMS service's port.
  pvacview_image   = try(local.env.images.pvacview, null)
  lims_front_image = try(local.env.images.lims_front, null)
  lims_front       = local.pvacview_image != null
  lims_port        = 8000 # the LIMS container's own port behind the front proxy

  # iam_mode (environment schema): least_privilege grants each component only what it needs;
  # shared_editor (sandbox only) runs everything as the default Compute account and grants nothing.
  least      = try(local.env.iam_mode, "least_privilege") == "least_privilege"
  default_sa = format("%s-compute@%s", data.google_project.this.number, "developer.gserviceaccount.com")

  secrets = merge(
    { lims_api_token = local.env.lims.api_token_secret },
    { lims_secret_key = "${local.prefix}-lims-secret-key" },
    { lims_database_url = "${local.prefix}-lims-database-url" },
    { environment = "${local.prefix}-environment" },
    local.slack_on && local.least ? { slack_bot_token = local.env.slack.bot_token_secret } : {},
  )
}

data "google_project" "this" {
  project_id = local.project
}

# Services the system uses. Never disabled on destroy: in a shared project other work may rely on them.
resource "google_project_service" "apis" {
  for_each = toset([
    "artifactregistry.googleapis.com", "batch.googleapis.com", "cloudbuild.googleapis.com",
    "cloudscheduler.googleapis.com", "compute.googleapis.com", "iam.googleapis.com",
    "logging.googleapis.com", "pubsub.googleapis.com", "run.googleapis.com",
    "secretmanager.googleapis.com", "servicenetworking.googleapis.com", "sqladmin.googleapis.com",
    "storage.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}
