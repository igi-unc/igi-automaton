terraform {
  required_version = ">= 1.9"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.9"
    }
  }
  # State lives in the environment's state bucket (environment file: state_bucket).
  # `make init ENV=<name>` passes bucket and prefix; nothing about it is in this repository.
  backend "gcs" {}
}

provider "google" {
  project = local.project
  region  = local.region
  # Every resource carries these, so IGI's resources can be found and costed in a shared project.
  default_labels = local.labels
}
