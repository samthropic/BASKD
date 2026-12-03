# HW3 Level 5: what an operator watches for the Prepd agent service, and what pages them.
#
# The agent service writes no request log of its own (it runs with --no-access-log and keeps
# its run records in its database), so these use Cloud Run's and Cloud SQL's built-in metrics:
#   run.googleapis.com/request_count               by response_code_class
#   run.googleapis.com/request_latencies           all routes together (no per-route label)
#   run.googleapis.com/container/instance_count, max_request_concurrencies, cpu/memory
#   cloudsql.googleapis.com/database/postgresql/num_backends
# Per-operation latency (reads vs. agent turns vs. approvals) is measured by
# scripts/load_prepd.py, not here; docs/READINESS.md §1 says why and who owns closing the gap.
#
# Created only with the agent service (agent_image set).

variable "agent_error_ratio_threshold" {
  description = "Page when this share of the agent service's answers are 5xx over 5 minutes."
  type        = number
  default     = 0.05
}

locals {
  agent_service_filter = "resource.type=\"cloud_run_revision\" resource.label.\"service_name\"=\"${local.agent_name}\""
  agent_requests       = "metric.type=\"run.googleapis.com/request_count\" ${local.agent_service_filter}"
  agent_db_filter      = "resource.type=\"cloudsql_database\" resource.label.\"database_id\"=\"${var.project_id}:${local.agent_name}\""
  readiness_url        = "https://github.com/${var.github_repository}/blob/main/docs/READINESS.md"

  agent_charts = [
    {
      title    = "Agent answers per minute, by response class (2xx/4xx/5xx)"
      filter   = local.agent_requests
      aligner  = "ALIGN_DELTA"
      reducer  = "REDUCE_SUM"
      group_by = ["metric.label.\"response_code_class\""]
    },
    {
      title    = "Agent latency p95 (ms), all routes: agent turns dominate"
      filter   = "metric.type=\"run.googleapis.com/request_latencies\" ${local.agent_service_filter}"
      aligner  = "ALIGN_DELTA"
      reducer  = "REDUCE_PERCENTILE_95"
      group_by = []
    },
    {
      title    = "Agent saturation: concurrent requests per instance (limit 10), p99"
      filter   = "metric.type=\"run.googleapis.com/container/max_request_concurrencies\" ${local.agent_service_filter}"
      aligner  = "ALIGN_DELTA"
      reducer  = "REDUCE_PERCENTILE_99"
      group_by = []
    },
    {
      title    = "Agent instances (max 1)"
      filter   = "metric.type=\"run.googleapis.com/container/instance_count\" ${local.agent_service_filter}"
      aligner  = "ALIGN_MAX"
      reducer  = "REDUCE_SUM"
      group_by = ["metric.label.\"state\""]
    },
    {
      title    = "Agent CPU utilisation, p99"
      filter   = "metric.type=\"run.googleapis.com/container/cpu/utilizations\" ${local.agent_service_filter}"
      aligner  = "ALIGN_DELTA"
      reducer  = "REDUCE_PERCENTILE_99"
      group_by = []
    },
    {
      title    = "Agent database connections (db-f1-micro allows 25)"
      filter   = "metric.type=\"cloudsql.googleapis.com/database/postgresql/num_backends\" ${local.agent_db_filter}"
      aligner  = "ALIGN_MEAN"
      reducer  = "REDUCE_SUM"
      group_by = []
    },
  ]
}

resource "google_monitoring_dashboard" "agent" {
  count = local.agent_on ? 1 : 0

  dashboard_json = jsonencode({
    displayName = "Prepd agent (${var.environment})"
    mosaicLayout = {
      columns = 12
      tiles = concat(
        [
          for i, chart in local.agent_charts : merge(
            (i % 2) == 0 ? {} : { xPos = 6 },
            floor(i / 2) == 0 ? {} : { yPos = floor(i / 2) * 4 },
            {
              width  = 6
              height = 4
              widget = {
                title = chart.title
                xyChart = {
                  dataSets = [{
                    plotType   = "LINE"
                    targetAxis = "Y1"
                    timeSeriesQuery = {
                      timeSeriesFilter = {
                        filter = chart.filter
                        aggregation = merge(
                          {
                            alignmentPeriod    = "60s"
                            perSeriesAligner   = chart.aligner
                            crossSeriesReducer = chart.reducer
                          },
                          length(chart.group_by) > 0 ? { groupByFields = chart.group_by } : {},
                        )
                      }
                    }
                  }]
                }
              }
            },
          )
        ],
        [{
          yPos   = 12
          width  = 12
          height = 2
          widget = {
            title = "Runbook"
            text = {
              style   = {}
              format  = "MARKDOWN"
              content = "Kill switches, rollback and the agent incident runbook: [docs/READINESS.md](${local.readiness_url}). Task outcomes per user are in the agent database's `runs` and `proposals` tables."
            }
          }
        }],
      )
    }
  })

  depends_on = [google_project_service.apis]
}

# A user-visible failure: the agent answers 5xx (model unavailable, calendar check failed, a
# bug) for more than 5% of requests over 5 minutes. Turning a kill switch on also answers 503,
# so expect this alert then and acknowledge it (docs/READINESS.md §4.1).
resource "google_monitoring_alert_policy" "agent_errors" {
  count = local.agent_on ? 1 : 0

  display_name = "Prepd agent (${var.environment}): more than ${format("%g", var.agent_error_ratio_threshold * 100)}% of answers are 5xx"
  combiner     = "OR"

  conditions {
    display_name = "5xx share over 5 minutes"
    condition_threshold {
      filter             = "${local.agent_requests} metric.label.\"response_code_class\"=\"5xx\""
      denominator_filter = local.agent_requests
      comparison         = "COMPARISON_GT"
      threshold_value    = var.agent_error_ratio_threshold
      duration           = "0s"

      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_SUM"
      }
      denominator_aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = [for channel in google_monitoring_notification_channel.email : channel.id]

  alert_strategy {
    auto_close = "1800s"
  }

  documentation {
    mime_type = "text/markdown"
    subject   = "Prepd agent ${var.environment}: users are getting errors"
    content = join("\n", [
      "More than ${format("%g", var.agent_error_ratio_threshold * 100)}% of the agent service's answers were 5xx over the last 5 minutes.",
      "",
      "1. Was a kill switch just turned on? Then this is expected (503 agent_disabled / writes_disabled).",
      "2. [Agent dashboard](https://console.cloud.google.com/monitoring/dashboards/builder/${basename(google_monitoring_dashboard.agent[0].id)}?project=${var.project_id}) and [agent logs](https://console.cloud.google.com/run/detail/${var.region}/${local.agent_name}/logs?project=${var.project_id}).",
      "3. Runbook, first action per cause (model outage, provider outage, bad release): [docs/READINESS.md §4](${local.readiness_url}#4-operational-controls).",
    ])
  }
}

# Saturation: the database has few connections to give (25 on db-f1-micro). The store holds
# one per instance, so more than 10 means something other than the service is connected, or
# instances are piling up.
resource "google_monitoring_alert_policy" "agent_db_connections" {
  count = local.agent_on ? 1 : 0

  display_name = "Prepd agent (${var.environment}): database connections above 10 of 25"
  combiner     = "OR"

  conditions {
    display_name = "num_backends > 10 for 5 minutes"
    condition_threshold {
      filter          = "metric.type=\"cloudsql.googleapis.com/database/postgresql/num_backends\" ${local.agent_db_filter}"
      comparison      = "COMPARISON_GT"
      threshold_value = 10
      duration        = "300s"

      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_MEAN"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = [for channel in google_monitoring_notification_channel.email : channel.id]

  documentation {
    mime_type = "text/markdown"
    subject   = "Prepd agent ${var.environment}: database connections rising"
    content   = "Expected: 1 connection per agent instance (max 1 instance). See [docs/READINESS.md §3](${local.readiness_url}#3-capacity-across-the-request-path)."
  }
}
