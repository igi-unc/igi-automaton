variable "environment_file" {
  description = "Path to the environment file (contracts/schemas/config/environment.schema.json). It lives outside the repository; `make` validates it before Terraform reads it."
  type        = string
}

variable "placeholder_image" {
  description = "Runs in place of any image the environment file does not name (its `images`)."
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}

variable "network" {
  description = "Address ranges of IGI's VPC: its subnet and the range reserved for Google services (Cloud SQL). They must not overlap any network this VPC is later peered with."
  type = object({
    subnet   = string
    services = string
  })
  default = {
    subnet   = "10.80.0.0/24"
    services = "10.81.0.0/20"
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
