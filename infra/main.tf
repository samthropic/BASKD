locals {
  # prod keeps the plain name; any other environment gets a suffix, so a drill in staging
  # can never touch prod's service, image repository, secret or identity.
  name = var.environment == "prod" ? "baskd" : "baskd-${var.environment}"

  key_mount_dir = "/run/secrets/baskd"
  key_file      = "service-account.json"

  # HW3: the other teams' packages read these variables themselves. Each one is a secret
  # (key = the variable, value = the secret's name suffix). Only the chosen implementation's
  # variables are given to the container, so a secret without a version yet cannot break a
  # revision that does not use it.
  dropbox_secrets = {
    DROPBOX_APP_KEY       = "dropbox-app-key"
    DROPBOX_APP_SECRET    = "dropbox-app-secret"
    DROPBOX_REFRESH_TOKEN = "dropbox-refresh-token"
  }
  trello_secrets = {
    TRELLO_API_KEY = "trello-api-key"
    TRELLO_TOKEN   = "trello-token"
  }
  workflow_secrets = merge(local.dropbox_secrets, local.trello_secrets)
  # With user_auth (auth.tf) each user brings their own Dropbox and Trello access, and the
  # shared test accounts' credentials are not given to the service at all.
  workflow_secret_env = var.user_auth ? {} : merge(
    contains(["team3", "team1"], var.workflow_storage) ? local.dropbox_secrets : {},
    var.workflow_issues == "team4" ? local.trello_secrets : {},
  )
}

# APIs this stack needs. They stay enabled on destroy: the Calendar API key and other
# environments may still depend on them.
resource "google_project_service" "apis" {
  for_each = toset([
    "artifactregistry.googleapis.com",
    "cloudtrace.googleapis.com",
    "iam.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
  ])

  service            = each.value
  disable_on_destroy = false
}

# Where release images are pushed. Without it there is nothing for Cloud Run to pull.
resource "google_artifact_registry_repository" "images" {
  repository_id = local.name
  location      = var.region
  format        = "DOCKER"
  description   = "BASK'D release images (${var.environment})"

  depends_on = [google_project_service.apis]
}

# The identity the container runs as. It can read one secret and write traces, nothing else;
# it is not the identity that talks to Google Calendar (that one's key is in the secret).
resource "google_service_account" "runtime" {
  account_id   = "${local.name}-runtime"
  display_name = "BASK'D Cloud Run runtime (${var.environment})"

  depends_on = [google_project_service.apis]
}

# The Calendar service-account key. Terraform creates only the empty secret: the key itself
# is added with `gcloud secrets versions add` (README step 2), so it never enters the
# Terraform state, the repository or CI output.
resource "google_secret_manager_secret" "calendar_key" {
  secret_id = "${local.name}-calendar-key"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "runtime_reads_key" {
  secret_id = google_secret_manager_secret.calendar_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

# HW3: the test accounts' Dropbox and Trello credentials. As with the Calendar key, Terraform
# creates only empty secrets; the values are added with scripts/add_workflow_secrets.sh, so
# they never enter the Terraform state, the repository or CI output.
resource "google_secret_manager_secret" "workflow" {
  for_each  = local.workflow_secrets
  secret_id = "${local.name}-${each.value}"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "runtime_reads_workflow" {
  for_each  = google_secret_manager_secret.workflow
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.runtime.email}"
}

# Lets the app export its spans to Cloud Trace (BASKD_GCP_PROJECT). Write-only: it cannot
# read traces back. Logs need no role: Cloud Run collects stdout itself.
resource "google_project_iam_member" "runtime_writes_traces" {
  project = var.project_id
  role    = "roles/cloudtrace.agent"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

# The service itself. Created only once an image digest is supplied (README step 3).
resource "google_cloud_run_v2_service" "api" {
  count = var.image == null ? 0 : 1

  name     = local.name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  # Lets `terraform destroy` remove the service (documented teardown).
  deletion_protection = false

  # Callers mint identity tokens for this audience instead of a URL, so one token works on the
  # service URL and on a release candidate's tagged URL (deploy.yml smoke-checks the candidate
  # before it gets traffic).
  custom_audiences = [local.name]

  # Terraform owns the service's configuration; the deploy workflow owns which image runs and
  # where traffic goes. `var.image` only seeds the first revision, so a release does not make
  # the next `terraform plan` want to roll the service back to that image.
  # template.revision is not ignored: ignoring it made Terraform resend the last deployed
  # revision's name with a changed template, which Cloud Run rejects (409, #44).
  lifecycle {
    precondition {
      condition     = var.workflow_issues != "team4" || var.trello_list_id != null
      error_message = "workflow_issues = \"team4\" needs trello_list_id."
    }

    ignore_changes = [
      client,
      client_version,
      traffic,
      template[0].labels,
      template[0].annotations,
      template[0].containers[0].image,
    ]
  }

  template {
    service_account                  = google_service_account.runtime.email
    max_instance_request_concurrency = var.concurrency
    timeout                          = "30s"

    scaling {
      min_instance_count = 0
      max_instance_count = var.max_instances
    }

    containers {
      image = var.image

      ports {
        container_port = 8000
      }

      env {
        name  = "BASKD_PROVIDER"
        value = "google"
      }
      env {
        name  = "BASKD_GOOGLE_CALENDAR_ID"
        value = var.calendar_id
      }
      env {
        name  = "BASKD_GOOGLE_CREDENTIALS_FILE"
        value = "${local.key_mount_dir}/${local.key_file}"
      }
      env {
        name  = "BASKD_GOOGLE_TIMEOUT_SECONDS"
        value = tostring(var.google_timeout_seconds)
      }
      # Level 3 telemetry: Cloud Logging's JSON line format, and traces to this project.
      env {
        name  = "BASKD_LOG_FORMAT"
        value = "json"
      }
      env {
        name  = "BASKD_GCP_PROJECT"
        value = var.project_id
      }
      # HW3: which team's implementation backs storage and the issue tracker. Changing these
      # is the whole implementation swap; the next deploy rolls it out (docs/DEPLOYMENT.md).
      env {
        name  = "BASKD_WORKFLOW_STORAGE"
        value = var.workflow_storage
      }
      env {
        name  = "BASKD_WORKFLOW_ISSUES"
        value = var.workflow_issues
      }
      # Level 4 (auth.tf): set only with user_auth.
      dynamic "env" {
        for_each = local.api_user_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.api_user_secret_env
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
      dynamic "env" {
        for_each = var.workflow_issues == "team4" && !var.user_auth ? [var.trello_list_id] : []
        content {
          name  = "TRELLO_LIST_ID"
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.workflow_secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.workflow[env.key].secret_id
              version = "latest"
            }
          }
        }
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        # Spans are exported in the background after the response is sent. With CPU only
        # during requests, the last request's trace would wait for the next request. Cost:
        # an idle instance is billed until Cloud Run stops it (about 15 minutes).
        cpu_idle = false
      }

      # /health never calls Google, so a Google outage cannot fail these probes and make
      # Cloud Run restart healthy instances in a loop. A bad configuration still fails
      # fast: the app refuses to start (settings.py), and the startup probe never passes.
      startup_probe {
        http_get {
          path = "/health"
        }
        period_seconds    = 2
        failure_threshold = 15
      }
      liveness_probe {
        http_get {
          path = "/health"
        }
        period_seconds = 30
      }

      volume_mounts {
        name       = "calendar-key"
        mount_path = local.key_mount_dir
      }
      dynamic "volume_mounts" {
        for_each = local.user_auth ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
    }

    dynamic "volumes" {
      for_each = local.user_auth ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.agent[0].connection_name]
        }
      }
    }

    volumes {
      name = "calendar-key"
      secret {
        secret = google_secret_manager_secret.calendar_key.secret_id
        items {
          version = "latest"
          path    = local.key_file
        }
      }
    }
  }

  depends_on = [
    google_secret_manager_secret_iam_member.runtime_reads_key,
    google_secret_manager_secret_iam_member.runtime_reads_workflow,
    google_secret_manager_secret_iam_member.auth_readers,
  ]
}

# Who may call it. Private by default; we deploy with `domain:nyu.edu` (docs/DEPLOYMENT.md §4).
resource "google_cloud_run_v2_service_iam_member" "invokers" {
  for_each = var.image == null ? toset([]) : toset(var.invokers)

  name     = google_cloud_run_v2_service.api[0].name
  location = var.region
  role     = "roles/run.invoker"
  member   = each.value
}
