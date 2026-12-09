# IGI's own VPC. Cloud SQL has a private address only (organisations commonly forbid public IPs on
# Cloud SQL; ours does): private services access peers Google's service network with this VPC,
# and the Cloud Run services reach the database through Direct VPC egress. Batch VMs (WP6) use the
# same subnet.

resource "google_compute_network" "igi" {
  name                    = "${local.prefix}-net"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "igi" {
  name                     = "${local.prefix}-${local.region}"
  network                  = google_compute_network.igi.id
  region                   = local.region
  ip_cidr_range            = var.network.subnet
  private_ip_google_access = true # reach Google APIs without external IPs
}

resource "google_compute_global_address" "services" {
  name          = "${local.prefix}-private-services"
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  network       = google_compute_network.igi.id
  address       = split("/", var.network.services)[0]
  prefix_length = tonumber(split("/", var.network.services)[1])
}

resource "google_service_networking_connection" "services" {
  network                 = google_compute_network.igi.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.services.name]
  # Removing the peering can fail while Google still holds the database's address; abandon it
  # on destroy instead, and the network's deletion cleans up.
  deletion_policy = "ABANDON"
}
