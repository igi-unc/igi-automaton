variable "environment_file" {
  description = "Path to the environment file (contracts/schemas/config/environment.schema.json). It lives outside the repository; `make` validates it before Terraform reads it."
  type        = string
}

variable "images" {
  description = "Container images by digest. Until WP2 to WP6 publish real images, a public placeholder keeps the services deployable."
  type = object({
    lims   = string
    worker = string
  })
  default = {
    lims   = "us-docker.pkg.dev/cloudrun/container/hello"
    worker = "us-docker.pkg.dev/cloudrun/container/hello"
  }
}

variable "tick_minutes" {
  description = "Scheduler tick for the worker (config/workflows.yaml timeouts.tick_minutes)."
  type        = number
  default     = 2
  validation {
    condition     = var.tick_minutes == floor(var.tick_minutes) && var.tick_minutes >= 1 && var.tick_minutes <= 59
    error_message = "tick_minutes must be a whole number from 1 to 59."
  }
}
