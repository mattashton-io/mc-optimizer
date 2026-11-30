# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

variable "project_name" {
  type        = string
  description = "Project name used as a base for resource naming"
  default     = "mc-data-prep-lite"
}

variable "project_id" {
  type        = string
  description = "Google Cloud Project ID for resource deployment. Defaults to active `gcloud config get-value project` when null or empty."
  default     = null
}

variable "region" {
  type        = string
  description = "Google Cloud region for resource deployment."
  default     = "us-central1"
}

variable "migration_center_group_id" {
  type        = string
  description = "Target Migration Center group ID for server assignment."
  default     = "all-servers"
}

variable "preference_set_ids" {
  type        = string
  description = "Comma-separated list of pre-configured preference set IDs for Migration Center."
  default     = "1yr-CUD-rightsized,3yr-CUD-rightsized,1yr-CUD-like-for-like,3yr-CUD-like-for-like"
}

variable "telemetry_logs_filter" {
  type        = string
  description = "Log Sink filter for capturing telemetry data. Captures logs with the `traceloop.association.properties.log_type` attribute set to `tracing`."
  default     = "labels.service_name=\"mc-data-prep-lite\" labels.type=\"agent_telemetry\""
}

variable "feedback_logs_filter" {
  type        = string
  description = "Log Sink filter for capturing feedback data. Captures logs where the `log_type` field is `feedback`."
  default     = "jsonPayload.log_type=\"feedback\" jsonPayload.service_name=\"mc-data-prep-lite\""
}

variable "app_sa_roles" {
  description = "List of roles to assign to the application service account"
  type        = list(string)
  default = [
    "roles/aiplatform.user",
    "roles/migrationcenter.admin",
    "roles/secretmanager.secretAccessor",
    "roles/storage.admin",
    "roles/bigquery.dataEditor",
    "roles/bigquery.jobUser",
    "roles/logging.logWriter",
    "roles/cloudtrace.agent",
    "roles/serviceusage.serviceUsageConsumer",
  ]
}
