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

variable "agent_database" {
  description = "Give the agent service its Cloud SQL database (BASKD_AGENT_DATABASE_URL). Set true only after the database-url secret has a version (infra/README.md); false keeps SQLite on the instance."
  type        = bool
  default     = false
}

variable "agent_background" {
  description = "Run background tasks (/v1/tasks): CPU stays allocated between requests and one instance is always up, so the in-process worker keeps polling. Needs agent_database (tasks must outlive the instance). Costs an always-on instance (DESIGN.md P12)."
  type        = bool
  default     = false
}

variable "agent_database_tier" {
  description = "Cloud SQL machine type for the agent's database."
  type        = string
  default     = "db-f1-micro"
}

variable "agent_model" {
  description = "Claude model the agent uses."
  type        = string
  default     = "claude-opus-5-5"
}

locals {
  agent_name = "${local.name}-agent"
  agent_on   = var.agent_image != null && var.image != null
  agent_db   = local.agent_on && var.agent_database
  agent_bg   = local.agent_db && var.agent_background
}

# The agent's state (conversations, pending proposals, run records) lives in Cloud SQL so it
# survives restarts and scale-to-zero. Created with the agent service; the service uses it once
# `agent_database` is true. The password never passes through Terraform: the user is created
# with `gcloud sql users create` (Cloud SQL refuses a PostgreSQL user without a password),
# imported, and the password is stored, inside the connection URL, in the secret below
# (infra/README.md "Agent database").
resource "google_project_service" "sqladmin" {
  service            = "sqladmin.googleapis.com"
  disable_on_destroy = false
}

resource "google_sql_database_instance" "agent" {
  count = local.agent_on ? 1 : 0

  name             = "${local.name}-agent"
  database_version = "POSTGRES_16"
  region           = var.region
  # The data is users' pending work; removing it takes a deliberate change (teardown steps).
  deletion_protection = true

  settings {
    tier              = var.agent_database_tier
    edition           = "ENTERPRISE"
    availability_type = "ZONAL"
    disk_size         = 10
    disk_autoresize   = false

    # Public IP with no authorised networks: only the Cloud SQL connector (IAM-checked,
    # encrypted) can reach it, which is how Cloud Run connects.
    ip_configuration {
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled    = true
      start_time = "08:00"
    }
  }

  depends_on = [google_project_service.sqladmin]
}

resource "google_sql_database" "agent" {
  count = local.agent_on ? 1 : 0

  name     = "prepd"
  instance = google_sql_database_instance.agent[0].name
}

resource "google_sql_user" "agent" {
  count = local.agent_on ? 1 : 0

  name     = "prepd"
  instance = google_sql_database_instance.agent[0].name

  # Created with gcloud and imported (README): creating it here fails without a password, and
  # Terraform must not reset or store one.
  lifecycle {
    ignore_changes = [password]
  }
}

resource "google_secret_manager_secret" "agent_database_url" {
  secret_id = "${local.name}-agent-database-url"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "agent_reads_database_url" {
  secret_id = google_secret_manager_secret.agent_database_url.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent.email}"
}

# Lets the agent's identity open connections through the Cloud SQL connector.
resource "google_project_iam_member" "agent_sql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.agent.email}"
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

    precondition {
      condition     = !var.agent_background || var.agent_database
      error_message = "agent_background needs agent_database: background tasks must survive the instance."
    }
  }

  template {
    service_account                  = google_service_account.agent.email
    max_instance_request_concurrency = 10
    # A turn can take several model calls; the app stops itself at BASKD_AGENT_TIMEOUT_SECONDS.
    timeout = "180s"

    # One instance: approvals take an in-process lock as well as the database's
    # compare-and-set. Without the database (agent_database = false) state is SQLite on the
    # instance and a new instance starts empty.
    #
    # Background runs (agent_bg) keep that one instance up: the worker that polls the tasks
    # table lives in it. Without them the service scales to zero.
    scaling {
      min_instance_count = local.agent_bg ? 1 : 0
      max_instance_count = 1
    }

    dynamic "volumes" {
      for_each = local.agent_db ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.agent[0].connection_name]
        }
      }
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

      # Importing the model SDK and the provider clients is slow on a throttled CPU; the
      # default 30 s probe window failed two rollouts on Dec 2. Boost CPU while starting.
      resources {
        limits = {
          cpu    = "1"
          memory = "1Gi"
        }
        startup_cpu_boost = true
        # Background runs work between requests, which a request-only CPU would throttle to
        # near zero; leases would then expire mid-run and tasks would crawl.
        cpu_idle = !local.agent_bg
      }

      dynamic "volume_mounts" {
        for_each = local.agent_db ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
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
      dynamic "env" {
        for_each = local.agent_db ? [1] : []
        content {
          # postgresql://prepd:<password>@/prepd?host=/cloudsql/<connection name>
          name = "BASKD_AGENT_DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.agent_database_url.secret_id
              version = "latest"
            }
          }
        }
      }
      # Level 4 (auth.tf): set only with user_auth.
      dynamic "env" {
        for_each = local.agent_user_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.agent_user_secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.auth[env.value].secret_id
              version = "latest"
            }
          }
        }
      }
      env {
        name  = "BASKD_AGENT_BACKGROUND"
        value = tostring(local.agent_bg)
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
        period_seconds    = 5
        timeout_seconds   = 3
        failure_threshold = 24
      }
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.agent_reads_model_key,
    google_secret_manager_secret_iam_member.agent_reads_database_url,
    google_secret_manager_secret_iam_member.auth_readers,
    google_project_iam_member.agent_sql_client,
  ]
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

output "agent_database_connection_name" {
  description = "Cloud SQL connection name for BASKD_AGENT_DATABASE_URL's host=/cloudsql/<this>."
  value       = local.agent_on ? google_sql_database_instance.agent[0].connection_name : null
}

output "agent_model_key_secret" {
  description = "Add the Claude API key here with `gcloud secrets versions add`."
  value       = google_secret_manager_secret.agent_model_key.secret_id
}
