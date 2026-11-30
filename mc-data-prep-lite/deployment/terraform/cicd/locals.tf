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

locals {
  cicd_services = [
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
    "aiplatform.googleapis.com",
    "secretmanager.googleapis.com",
    "serviceusage.googleapis.com",
    "bigquery.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "cloudtrace.googleapis.com",
    "telemetry.googleapis.com",
  ]

  deploy_project_services = [
    "aiplatform.googleapis.com",
    "migrationcenter.googleapis.com",
    "secretmanager.googleapis.com",
    "cloudbuild.googleapis.com",
    "run.googleapis.com",
    "storage.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "bigquery.googleapis.com",
    "bigquerystorage.googleapis.com",
    "bigqueryconnection.googleapis.com",
    "serviceusage.googleapis.com",
    "logging.googleapis.com",
    "cloudtrace.googleapis.com",
    "telemetry.googleapis.com",
  ]

  gcloud_project_id = trimspace(try(data.external.gcloud_config.result.project_id, ""))

  prod_project_id = coalesce(
    var.prod_project_id != null && trimspace(var.prod_project_id) != "" ? trimspace(var.prod_project_id) : null,
    local.gcloud_project_id != "" ? local.gcloud_project_id : null
  )

  staging_project_id = coalesce(
    var.staging_project_id != null && trimspace(var.staging_project_id) != "" ? trimspace(var.staging_project_id) : null,
    local.gcloud_project_id != "" ? local.gcloud_project_id : null
  )

  cicd_runner_project_id = coalesce(
    var.cicd_runner_project_id != null && trimspace(var.cicd_runner_project_id) != "" ? trimspace(var.cicd_runner_project_id) : null,
    local.gcloud_project_id != "" ? local.gcloud_project_id : null
  )

  deploy_project_ids = {
    prod    = local.prod_project_id
    staging = local.staging_project_id
  }

  all_project_ids = distinct([
    local.cicd_runner_project_id,
    local.prod_project_id,
    local.staging_project_id
  ])

}

