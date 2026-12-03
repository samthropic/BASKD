# HW3 Level 4.1: per-user sign-in and provider connections.
#
# With `user_auth = true` the API service runs in BASKD_AUTH_MODE=user: every request must
# carry a user assertion signed by the agent service, and uses that user's own Google
# Calendar, Dropbox and Trello connections. The shared test accounts (calendar key, Dropbox
# and Trello tokens) are then no longer handed to the service at all.
#
# Who can read which secret is the point of this file:
#
#   secret                         agent service   API service
#   assertion-private-key          reads           -      (API has only the public key)
#   google-oauth-client-secret     reads (sign-in) reads (Calendar connect)
#   token-encryption-keys          -               reads  (agent never sees provider tokens)
#   dropbox-app-secret             -               reads  (main.tf's secret: same Dropbox app)
#   connections-database-url       -               reads  (own database and database user)
#
# As everywhere in this stack, Terraform creates empty secrets; a person adds the values with
# `gcloud secrets versions add` (docs/HUMAN_STEPS.md section 9). Set `user_auth = true` only
# after every secret has a version, or the new revision cannot start.

variable "user_auth" {
  description = "Level 4: per-user sign-in and provider connections (BASKD_AUTH_MODE=user). Needs agent_image and agent_database, and a version in every secret this file creates."
  type        = bool
  default     = false
}

variable "assertion_public_key" {
  description = "PEM public key (EC P-256) matching the agent's assertion-private-key secret. Not a secret. From `python -m baskd.identity <dir>`."
  type        = string
  default     = ""
}

variable "google_oauth_client_id" {
  description = "Client id of the Google OAuth client (type Web application) used for sign-in and for connecting Calendar."
  type        = string
  default     = ""
}

variable "dropbox_app_key" {
  description = "App key of the Dropbox app users connect."
  type        = string
  default     = ""
}

variable "trello_api_key" {
  description = "API key of the Trello Power-Up users authorize. Public by design."
  type        = string
  default     = ""
}

variable "oauth_redirect_uri" {
  description = "Loopback address the prepd client listens on; registered exactly with Google and Dropbox."
  type        = string
  default     = "http://127.0.0.1:8765/callback"

  validation {
    condition     = can(regex("^http://(127\\.0\\.0\\.1|localhost):[0-9]+/", var.oauth_redirect_uri))
    error_message = "oauth_redirect_uri must be a loopback address with a port (the terminal client receives the redirect)."
  }
}

variable "signup_allowlist" {
  description = "Who may create a Prepd account: emails and @domains, comma separated. Empty: anyone Google's consent screen lets through."
  type        = string
  default     = ""
}

locals {
  user_auth = local.agent_on && var.user_auth

  # secret name suffix => which runtime identities may read it
  auth_secrets = {
    "assertion-private-key"      = ["agent"]
    "google-oauth-client-secret" = ["agent", "api"]
    "token-encryption-keys"      = ["api"]
    "connections-database-url"   = ["api"]
  }
  auth_readers = merge([
    for secret, readers in local.auth_secrets : {
      for reader in readers : "${secret}/${reader}" => { secret = secret, reader = reader }
    }
  ]...)
  auth_identities = {
    agent = google_service_account.agent.email
    api   = google_service_account.runtime.email
  }

  api_user_env = local.user_auth ? {
    BASKD_AUTH_MODE              = "user"
    BASKD_ASSERTION_PUBLIC_KEY   = var.assertion_public_key
    BASKD_GOOGLE_OAUTH_CLIENT_ID = var.google_oauth_client_id
    BASKD_DROPBOX_APP_KEY        = var.dropbox_app_key
    BASKD_TRELLO_API_KEY         = var.trello_api_key
    BASKD_OAUTH_REDIRECT_URI     = var.oauth_redirect_uri
  } : {}
  # Values are secret ids. The Dropbox app secret is the one main.tf already manages (and the
  # API already reads): one Dropbox app serves both modes, and a second secret of the same name
  # cannot be created.
  api_user_secret_env = local.user_auth ? {
    BASKD_TOKEN_ENCRYPTION_KEYS      = google_secret_manager_secret.auth["token-encryption-keys"].secret_id
    BASKD_GOOGLE_OAUTH_CLIENT_SECRET = google_secret_manager_secret.auth["google-oauth-client-secret"].secret_id
    BASKD_DROPBOX_APP_SECRET         = google_secret_manager_secret.workflow["DROPBOX_APP_SECRET"].secret_id
    BASKD_DATABASE_URL               = google_secret_manager_secret.auth["connections-database-url"].secret_id
  } : {}

  agent_user_env = local.user_auth ? {
    BASKD_AGENT_GOOGLE_CLIENT_ID   = var.google_oauth_client_id
    BASKD_AGENT_OAUTH_REDIRECT_URI = var.oauth_redirect_uri
    BASKD_AGENT_SIGNUP_ALLOWLIST   = var.signup_allowlist
    # Cloud Run's front end appends the caller's address; the login rate limit keys on it.
    BASKD_AGENT_TRUST_FORWARDED_FOR = "true"
  } : {}
  agent_user_secret_env = local.user_auth ? {
    BASKD_AGENT_ASSERTION_PRIVATE_KEY = "assertion-private-key"
    BASKD_AGENT_GOOGLE_CLIENT_SECRET  = "google-oauth-client-secret"
  } : {}
}

resource "google_secret_manager_secret" "auth" {
  for_each  = local.auth_secrets
  secret_id = "${local.name}-${each.key}"

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "auth_readers" {
  for_each = local.auth_readers

  secret_id = google_secret_manager_secret.auth[each.value.secret].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.auth_identities[each.value.reader]}"
}

# The API's connection store: its own database and user on the agent's instance, so the
# agent's database user cannot read the (encrypted) provider tokens and the API's cannot read
# conversations. The password is set out of band, as for the agent (infra/README.md).
resource "google_sql_database" "connections" {
  count = local.agent_on ? 1 : 0

  name     = "connections"
  instance = google_sql_database_instance.agent[0].name
}

resource "google_sql_user" "connections" {
  count = local.agent_on ? 1 : 0

  name     = "baskd_api"
  instance = google_sql_database_instance.agent[0].name

  lifecycle {
    ignore_changes = [password]
  }
}

resource "google_project_iam_member" "api_sql_client" {
  count = local.agent_on ? 1 : 0

  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

check "user_auth_is_complete" {
  assert {
    condition = !var.user_auth || (
      var.agent_image != null && var.agent_database &&
      var.assertion_public_key != "" && var.google_oauth_client_id != ""
    )
    error_message = "user_auth needs agent_image, agent_database = true, assertion_public_key and google_oauth_client_id."
  }
}

output "auth_secrets" {
  description = "Secrets that need a version before user_auth = true (docs/HUMAN_STEPS.md section 9)."
  value       = [for secret in google_secret_manager_secret.auth : secret.secret_id]
}
