# Event inputs (contracts/schemas/events): storage finalize events and Batch job state changes
# reach the worker by Pub/Sub push; the scheduler tick reaches it by HTTP. Every push is
# authenticated with an OIDC token for the invoker account. Undeliverable messages go to a
# dead-letter topic after 10 attempts instead of being retried forever.

resource "google_pubsub_topic" "t" {
  for_each   = toset(["storage-events", "batch-events", "dead-letter"])
  name       = "${local.prefix}-${each.key}"
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "dead_letter" {
  name                       = "${local.prefix}-dead-letter"
  topic                      = google_pubsub_topic.t["dead-letter"].id
  message_retention_duration = "604800s"
}

locals {
  # Storage events need a grant to Cloud Storage's agent; without it (shared_editor) the worker
  # finds uploads by listing the incoming bucket on each tick instead.
  push = merge(
    local.least ? { storage = { topic = "storage-events", path = "/events/storage" } } : {},
    { batch = { topic = "batch-events", path = "/events/batch" } },
  )
  pubsub_agent = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-pubsub.iam.gserviceaccount.com"
  gcs_agent    = "serviceAccount:service-${data.google_project.this.number}@gs-project-accounts.iam.gserviceaccount.com"
  batch_agent  = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-cloudbatch.iam.gserviceaccount.com"
}

resource "google_pubsub_subscription" "push" {
  for_each             = local.push
  name                 = "${local.prefix}-worker-${each.key}"
  topic                = google_pubsub_topic.t[each.value.topic].id
  ack_deadline_seconds = 600
  push_config {
    push_endpoint = "${google_cloud_run_v2_service.worker.uri}${each.value.path}"
    oidc_token {
      service_account_email = local.identity["invoker"]
      audience              = google_cloud_run_v2_service.worker.uri
    }
  }
  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }
  # Dead-lettering needs grants to the Pub/Sub agent (below); without them messages retry until
  # they expire, and the tick reconciles anything they carried.
  dynamic "dead_letter_policy" {
    for_each = local.least ? [1] : []
    content {
      dead_letter_topic     = google_pubsub_topic.t["dead-letter"].id
      max_delivery_attempts = 10
    }
  }
}

# Cloud Storage publishes finalize events for the incoming bucket only.
resource "google_pubsub_topic_iam_member" "gcs_publish" {
  count  = local.least ? 1 : 0
  topic  = google_pubsub_topic.t["storage-events"].id
  role   = "roles/pubsub.publisher"
  member = local.gcs_agent
}

resource "google_storage_notification" "incoming" {
  count          = local.least ? 1 : 0
  bucket         = google_storage_bucket.b["incoming"].name
  topic          = google_pubsub_topic.t["storage-events"].id
  payload_format = "JSON_API_V1"
  event_types    = ["OBJECT_FINALIZE"]
  depends_on     = [google_pubsub_topic_iam_member.gcs_publish]
}

# Batch publishes job state changes (the worker sets the topic on each job it launches).
resource "google_pubsub_topic_iam_member" "batch_publish" {
  count  = local.least ? 1 : 0
  topic  = google_pubsub_topic.t["batch-events"].id
  role   = "roles/pubsub.publisher"
  member = local.batch_agent
}

# Pub/Sub mints the push OIDC tokens and moves undeliverable messages to the dead-letter topic.
resource "google_service_account_iam_member" "pubsub_token" {
  count              = local.least ? 1 : 0
  service_account_id = google_service_account.sa["invoker"].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.pubsub_agent
}

resource "google_pubsub_topic_iam_member" "dead_letter_publish" {
  count  = local.least ? 1 : 0
  topic  = google_pubsub_topic.t["dead-letter"].id
  role   = "roles/pubsub.publisher"
  member = local.pubsub_agent
}

resource "google_pubsub_subscription_iam_member" "dead_letter_ack" {
  for_each     = local.least ? google_pubsub_subscription.push : {}
  subscription = each.value.id
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_agent
}

# The tick.
resource "google_cloud_scheduler_job" "tick" {
  name      = "${local.prefix}-worker-tick"
  region    = local.region
  schedule  = "*/${var.tick_minutes} * * * *"
  time_zone = "Etc/UTC"
  http_target {
    http_method = "POST"
    uri         = "${google_cloud_run_v2_service.worker.uri}/tick"
    body        = base64encode(jsonencode({ source = "scheduler" }))
    headers     = { "Content-Type" = "application/json" }
    oidc_token {
      service_account_email = local.identity["invoker"]
      audience              = google_cloud_run_v2_service.worker.uri
    }
  }
  depends_on = [google_project_service.apis]
}
