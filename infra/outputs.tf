output "lims_url" {
  value = local.lims_url
}

output "pvacview_url" {
  description = "Where people open pVACview (through the LIMS), or null without a pVACview service."
  value       = local.pvacview_image == null ? null : local.pvacview_url
}

output "worker_url" {
  value = google_cloud_run_v2_service.worker.uri
}

output "image_repository" {
  value = "${local.region}-docker.pkg.dev/${local.project}/${google_artifact_registry_repository.images.repository_id}"
}

output "service_accounts" {
  description = "The identity each component runs as."
  value       = local.identity
}

output "vendor_service_accounts" {
  description = "A person issues each vendor's credential for these (docs/CONFIGURATION.md)."
  value       = { for k, v in google_service_account.vendor : k => v.email }
}

output "batch_events_topic" {
  value = google_pubsub_topic.t["batch-events"].id
}
