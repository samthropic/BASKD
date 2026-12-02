# HW3 Milestone 2: the Prepd agent service, a second Cloud Run service next to the API.
#
# Same image as the API (the package contains both apps); only the command differs. The
# agent service calls the API service with a Google identity token for its own service
# account, which is the only principal Terraform adds as an invoker for it. People reach the
# agent service over the internet and authenticate with Prepd access keys (Authorization:
# Bearer), checked by the app itself; Cloud Run IAM cannot be used for that because the CLI's
# Authorization header carries the access key. See DESIGN.md "HW3 Milestone 2: Prepd".
#
# Created only when `agent_image` is set. The Claude API key is a secret whose value is added
# with `gcloud secrets versions add` (infra/README.md), never through Terraform.

variable "agent_image" {
  description = "Image for the agent service, pinned by digest. Null: no agent service."
  type        = string
  default     = null

  validation {
    condition     = var.agent_image == null || can(regex("@sha256:[0-9a-f]{64}$", var.agent_image))
    error_message = "agent_image must be pinned by digest (...@sha256:<64 hex>)."
  }
}

variable "agent_keys" {
  description = "BASKD_AGENT_KEYS: comma-separated user:sha256 entries from `python -m baskd.agent.keys <user>`. Hashes only, never the keys."
  type        = string
  default     = ""
}

variable "agent_model" {
  description = "Claude model the agent uses."
  type        = string
  default     = "claude-opus-5-5"
}

locals {
  agent_name = "${local.name}-agent"
  agent_on   = var.agent_image != null && var.image != null
}

resource "google_service_account" "agent" {
  account_id   = "${local.name}-agent"
  display_name = "Prepd agent service runtime (${var.environment})"

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret" "agent_model_key" {
  secret_id = "${local.name}-agent-anthropic-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "agent_reads_model_key" {
  secret_id = google_secret_manager_secret.agent_model_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent.email}"
}

# The agent service may call the API service; it gets no other access to it or its secrets.
resource "google_cloud_run_v2_service_iam_member" "agent_calls_api" {
  count = local.agent_on ? 1 : 0

  name     = google_cloud_run_v2_service.api[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.agent.email}"
}

resource "google_cloud_run_v2_service" "agent" {
  count = local.agent_on ? 1 : 0

  name                = local.agent_name
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  lifecycle {
    ignore_changes = [client, client_version]
  }

  template {
    service_account                  = google_service_account.agent.email
    max_instance_request_concurrency = 10
    # A turn can take several model calls; the app stops itself at BASKD_AGENT_TIMEOUT_SECONDS.
    timeout = "180s"

    # Agent state is SQLite on the instance's disk: one instance, so every request sees the
    # same state. A new instance starts empty (known limitation, DESIGN.md P4).
    scaling {
      min_instance_count = 0
      max_instance_count = 1
    }

    containers {
      image   = var.agent_image
      command = ["sh", "-c"]
      args = [
        "exec uvicorn baskd.agent.app:create_agent_app --factory --host 0.0.0.0 --port $${PORT:-8000} --no-access-log",
      ]

      ports {
        container_port = 8000
      }

      env {
        name  = "BASKD_AGENT_API_URL"
        value = google_cloud_run_v2_service.api[0].uri
      }
      env {
        # The API service accepts identity tokens for its custom audience (main.tf).
        name  = "BASKD_AGENT_API_AUDIENCE"
        value = local.name
      }
      env {
        name  = "BASKD_AGENT_DB_PATH"
        value = "/tmp/prepd.sqlite3"
      }
      env {
        name  = "BASKD_AGENT_KEYS"
        value = var.agent_keys
      }
      env {
        name  = "BASKD_AGENT_MODEL"
        value = var.agent_model
      }
      env {
        name = "BASKD_AGENT_ANTHROPIC_API_KEY"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.agent_model_key.secret_id
            version = "latest"
          }
        }
      }

      startup_probe {
        http_get {
          path = "/health"
        }
      }
    }
  }

  depends_on = [google_secret_manager_secret_iam_member.agent_reads_model_key]
}

# Reachable by anyone on the internet; every route except /health requires a Prepd access key.
resource "google_cloud_run_v2_service_iam_member" "agent_public" {
  count = local.agent_on ? 1 : 0

  name     = google_cloud_run_v2_service.agent[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

output "agent_url" {
  description = "The Prepd agent service (PREPD_AGENT_URL)."
  value       = local.agent_on ? google_cloud_run_v2_service.agent[0].uri : null
}

output "agent_model_key_secret" {
  description = "Add the Claude API key here with `gcloud secrets versions add`."
  value       = google_secret_manager_secret.agent_model_key.secret_id
}
