# Artifact Registry, secrets, the LIMS database and the two Cloud Run services.

resource "google_artifact_registry_repository" "images" {
  location      = local.region
  repository_id = local.env.artifact_registry.repository
  format        = "DOCKER"
  description   = "IGI LIMS, worker and runner images, referenced by digest."
  depends_on    = [google_project_service.apis]
}

# ---------------------------------------------------------------- secrets
# Internal secrets are generated here, so their values are also in Terraform state; the state
# bucket is private and access-restricted for that reason. Secrets from outside (the Slack bot
# token) are added by a person and never pass through Terraform.
#
# shared_editor mode: the Editor role cannot read secret values and no access can be granted, so
# no secrets are created and the generated values are passed as plain service settings, readable
# by anyone who can view the services. Sandbox with synthetic data only; switching to
# least_privilege regenerates them (make rotate) and moves them into Secret Manager.

resource "google_secret_manager_secret" "s" {
  for_each  = local.least ? local.secrets : {}
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "random_password" "api_token" {
  length  = 48
  special = false
}

resource "random_password" "secret_key" {
  length  = 64
  special = false
}

resource "random_password" "db" {
  length  = 40
  special = false
}

locals {
  db_url = "postgresql://lims:${random_password.db.result}@${google_sql_database_instance.lims.private_ip_address}:5432/lims?sslmode=require"
  generated = {
    lims_api_token    = random_password.api_token.result
    lims_secret_key   = random_password.secret_key.result
    lims_database_url = local.db_url
    environment       = file(var.environment_file)
  }
}

resource "google_secret_manager_secret_version" "generated" {
  for_each    = local.least ? local.generated : {}
  secret      = google_secret_manager_secret.s[each.key].id
  secret_data = each.value
}

locals {
  secret_access = [
    { secret = "lims_api_token", member = "lims" },
    { secret = "lims_secret_key", member = "lims" },
    { secret = "lims_database_url", member = "lims" },
    { secret = "lims_api_token", member = "worker" },
    { secret = "environment", member = "worker" },
  ]
  slack_access = local.slack_on && local.least ? [{ secret = "slack_bot_token", member = "worker" }] : []
}

resource "google_secret_manager_secret_iam_member" "access" {
  for_each  = local.least ? { for a in concat(local.secret_access, local.slack_access) : "${a.secret}/${a.member}" => a } : {}
  secret_id = google_secret_manager_secret.s[each.value.secret].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.identity[each.value.member]}"
}

# ---------------------------------------------------------------- LIMS database
# PostgreSQL on Cloud SQL with a private address only, reachable from IGI's VPC (network.tf);
# connections must use TLS.

resource "google_sql_database_instance" "lims" {
  name                = "${local.prefix}-lims"
  database_version    = "POSTGRES_16"
  region              = local.region
  deletion_protection = local.is_prod
  settings {
    tier              = local.db_tier
    edition           = "ENTERPRISE"
    availability_type = local.is_prod ? "REGIONAL" : "ZONAL"
    user_labels       = local.labels
    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = local.is_prod
    }
    ip_configuration {
      ipv4_enabled    = false
      private_network = google_compute_network.igi.id
      ssl_mode        = "ENCRYPTED_ONLY"
    }
    database_flags {
      name  = "cloudsql.iam_authentication"
      value = "on"
    }
  }
  depends_on = [google_service_networking_connection.services]
}

resource "google_sql_database" "lims" {
  name     = "lims"
  instance = google_sql_database_instance.lims.name
}

resource "google_sql_user" "lims" {
  name     = "lims"
  instance = google_sql_database_instance.lims.name
  password = random_password.db.result
}

# ---------------------------------------------------------------- Cloud Run

locals {
  lims_url = try(local.env.lims.url, google_cloud_run_v2_service.lims.uri)
  lims_secret_env = {
    LIMS_DATABASE_URL = "lims_database_url"
    LIMS_SECRET_KEY   = "lims_secret_key"
    # The worker's token. The LIMS calls it its write token: the automation API (WP2) accepts nothing else.
    LIMS_API_WRITE_TOKEN = "lims_api_token"
  }
}

resource "google_cloud_run_v2_service" "lims" {
  name                = "${local.prefix}-lims"
  location            = local.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = local.is_prod
  # People reach the LIMS from browsers and it has its own sign-in (open decision 4), so Cloud Run's
  # invoker check is off for this service only. The worker keeps it on. Turning the check off needs
  # an IAM permission, so in shared_editor mode the LIMS is reached through `gcloud run services proxy`.
  invoker_iam_disabled = local.least

  template {
    service_account = local.identity["lims"]
    # pVACview's live connection (a websocket) passes through this service: let it last a working session.
    timeout = local.lims_front ? "3600s" : null
    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }
    vpc_access {
      egress = "PRIVATE_RANGES_ONLY"
      network_interfaces {
        network    = google_compute_network.igi.id
        subnetwork = google_compute_subnetwork.igi.id
      }
    }
    dynamic "containers" {
      # The front proxy (services/lims-front) takes the service's port: pVACview at /pvacview/ for people logged
      # in to the LIMS, everything else to the LIMS container on its own port.
      for_each = local.lims_front ? [1] : []
      content {
        name       = "front"
        image      = local.lims_front_image
        depends_on = ["lims"]
        ports {
          container_port = 8080
        }
        env {
          name  = "LIMS_PORT"
          value = tostring(local.lims_port)
        }
        env {
          name  = "PVACVIEW_UPSTREAM"
          value = one(google_cloud_run_v2_service.pvacview[*].uri)
        }
        resources {
          limits   = { cpu = "1", memory = "256Mi" }
          cpu_idle = true # CPU only while requests run, as for the LIMS alone
        }
      }
    }
    containers {
      name  = "lims"
      image = local.images.lims
      dynamic "env" {
        # All addresses: Cloud Run's startup probe does not come in over loopback. Only the front proxy's port is
        # reachable from outside the instance.
        for_each = local.lims_front ? { LIMS_BIND = "0.0.0.0:${local.lims_port}" } : {}
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "startup_probe" {
        # The front proxy starts once the LIMS answers (after bringing its schema up to date).
        for_each = local.lims_front ? [1] : []
        content {
          tcp_socket {
            port = local.lims_port
          }
          period_seconds    = 5
          failure_threshold = 48
        }
      }
      env {
        name  = "LIMS_ATTACHMENT_BUCKET"
        value = google_storage_bucket.b["attachments"].name
      }
      env {
        # The run page reads each run's live view (<results_uri>_run/live.json) with the service's identity.
        name  = "LIMS_RUN_FILES"
        value = "gcs"
      }
      dynamic "env" {
        # Run pages of ImmunoNX runs link to pVACview at /pvacview/; the LIMS answers the front proxy's
        # /pvacview-auth with an ID token for the pVACview service. None without a pVACview service.
        for_each = local.lims_front ? {
          LIMS_PVACVIEW_URL      = "/pvacview/"
          LIMS_PVACVIEW_AUDIENCE = one(google_cloud_run_v2_service.pvacview[*].uri)
        } : {}
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        # Base of the links in Slack notices. Without it the LIMS uses the URL the worker called.
        for_each = try(local.env.lims.url, null) == null ? {} : { LIMS_PUBLIC_URL = local.env.lims.url }
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.least ? local.lims_secret_env : {}
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s[env.value].secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = local.least ? {} : local.lims_secret_env
        content {
          name  = env.key
          value = local.generated[env.value]
        }
      }
    }
  }
  lifecycle {
    precondition {
      condition     = !local.lims_front || local.lims_front_image != null
      error_message = "images.pvacview needs images.lims_front: pVACview is opened through the LIMS's front proxy."
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.access, google_secret_manager_secret_version.generated]
}

resource "google_cloud_run_v2_service" "worker" {
  name                = "${local.prefix}-worker"
  location            = local.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = local.is_prod

  template {
    service_account = local.identity["worker"]
    timeout         = "900s"
    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }
    dynamic "volumes" {
      for_each = local.least ? [1] : []
      content {
        name = "environment"
        secret {
          secret = google_secret_manager_secret.s["environment"].secret_id
          items {
            version = "latest"
            path    = "environment.yaml"
          }
        }
      }
    }
    containers {
      image = local.images.worker
      dynamic "volume_mounts" {
        for_each = local.least ? [1] : []
        content {
          name       = "environment"
          mount_path = "/config"
        }
      }
      # The environment file holds no secret; in shared_editor mode it is passed inline.
      env {
        name  = local.least ? "IGI_ENVIRONMENT_FILE" : "IGI_ENVIRONMENT_YAML"
        value = local.least ? "/config/environment.yaml" : local.generated.environment
      }
      env {
        name  = "IGI_BATCH_EVENTS_TOPIC"
        value = google_pubsub_topic.t["batch-events"].id
      }
      env {
        name  = "IGI_RUNNER_SERVICE_ACCOUNT"
        value = local.identity["runner"]
      }
      env {
        name  = "IGI_HASHER_SERVICE_ACCOUNT"
        value = local.identity["hasher"]
      }
      env {
        name  = "IGI_POLL_INCOMING"
        value = local.least ? "0" : "1"
      }
      dynamic "env" {
        for_each = local.least ? [1] : []
        content {
          name = "IGI_LIMS_API_TOKEN"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s["lims_api_token"].secret_id
              version = "latest"
            }
          }
        }
      }
      dynamic "env" {
        for_each = local.least ? [] : [1]
        content {
          name  = "IGI_LIMS_API_TOKEN"
          value = local.generated.lims_api_token
        }
      }
      env {
        name  = "IGI_LIMS_URL"
        value = local.lims_url
      }
      dynamic "env" {
        for_each = local.slack_on && local.least ? ["slack"] : []
        content {
          name = "IGI_SLACK_BOT_TOKEN"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s["slack_bot_token"].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.access, google_secret_manager_secret_version.generated]
}

# Only the invoker account (Pub/Sub push and the scheduler) may call the worker.
resource "google_cloud_run_v2_service_iam_member" "worker_invoker" {
  count    = local.least ? 1 : 0
  name     = google_cloud_run_v2_service.worker.name
  location = local.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.identity["invoker"]}"
}

# One-off LIMS administration in the LIMS image and environment (the database is reachable only
# from IGI's VPC). Each execution passes its own command, e.g.
#   gcloud run jobs execute <prefix>-lims-admin --region <region> --wait \
#     --args=flask,--app,app,create-user,<username>,--name,<Name>,--initials,<XX>,--role,admin,--password,<temporary>
# The default command only brings the schema up to date.
resource "google_cloud_run_v2_job" "lims_admin" {
  name                = "${local.prefix}-lims-admin"
  location            = local.region
  deletion_protection = local.is_prod

  template {
    task_count = 1
    template {
      service_account = local.identity["lims"]
      max_retries     = 0
      timeout         = "600s"
      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = google_compute_network.igi.id
          subnetwork = google_compute_subnetwork.igi.id
        }
      }
      containers {
        image = local.images.lims
        args  = ["flask", "--app", "app", "init-db"]
        env {
          name  = "LIMS_ATTACHMENT_BUCKET"
          value = google_storage_bucket.b["attachments"].name
        }
        dynamic "env" {
          for_each = local.least ? local.lims_secret_env : {}
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.s[env.value].secret_id
                version = "latest"
              }
            }
          }
        }
        dynamic "env" {
          for_each = local.least ? {} : local.lims_secret_env
          content {
            name  = env.key
            value = local.generated[env.value]
          }
        }
      }
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.access, google_secret_manager_secret_version.generated]
}

# ---------------------------------------------------------------- pVACview

# pVACtools' Shiny app for browsing pVACseq candidates (services/pvacview), reading the results bucket
# through a read-only mount. It has no sign-in of its own, so Cloud Run's invoker check stays on. People open
# it at <LIMS>/pvacview/: the LIMS's front proxy passes their requests on, with the LIMS's identity, once the
# LIMS says they are logged in. Nobody needs the invoker role on it.
locals {
  pvacview_url = "${trimsuffix(local.lims_url, "/")}/pvacview/"
}

# The LIMS's identity calls pVACview (in shared_editor mode the default Compute account already can).
resource "google_cloud_run_v2_service_iam_member" "pvacview_lims" {
  count    = local.least && local.lims_front ? 1 : 0
  name     = google_cloud_run_v2_service.pvacview[0].name
  location = local.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${local.identity["lims"]}"
}

resource "google_cloud_run_v2_service" "pvacview" {
  count               = local.pvacview_image == null ? 0 : 1
  name                = "${local.prefix}-pvacview"
  location            = local.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = local.is_prod

  template {
    service_account       = local.identity["pvacview"]
    execution_environment = "EXECUTION_ENVIRONMENT_GEN2" # Cloud Storage volumes need it
    # A Shiny session lives in one instance's memory, over one websocket: keep a browser on its instance,
    # and let the connection last a working session.
    session_affinity = true
    timeout          = "3600s"
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    volumes {
      name = "results"
      gcs {
        bucket    = google_storage_bucket.b["results"].name
        read_only = true
      }
    }
    containers {
      image = local.pvacview_image
      resources {
        limits = { cpu = "2", memory = "4Gi" }
      }
      volume_mounts {
        name       = "results"
        mount_path = "/results"
      }
      startup_probe {
        tcp_socket {
          port = 8080
        }
        period_seconds    = 5
        failure_threshold = 24 # R loads its packages for up to two minutes
      }
    }
  }
}
