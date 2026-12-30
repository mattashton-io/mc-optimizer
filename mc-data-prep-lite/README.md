# mc-data-prep-lite

Simple ReAct agent
Agent generated with `agents-cli` version `0.4.0`

## Project Structure

```
mc-data-prep-lite/
├── app/         # Core agent code
│   ├── agent.py               # Main agent logic
│   ├── agent_runtime_app.py    # Agent Runtime application logic
│   └── app_utils/             # App utilities and helpers
├── tests/                     # Unit, integration, and load tests
├── GEMINI.md                  # AI-assisted development guide
└── pyproject.toml             # Project dependencies
```

> 💡 **Tip:** Use [Gemini CLI](https://github.com/google-gemini/gemini-cli) for AI-assisted development - project context is pre-configured in `GEMINI.md`.

## Requirements

Before you begin, ensure you have:
- **uv**: Python package manager (used for all dependency management in this project) - [Install](https://docs.astral.sh/uv/getting-started/installation/) ([add packages](https://docs.astral.sh/uv/concepts/dependencies/) with `uv add <package>`)
- **agents-cli**: Agents CLI - Install with `uv tool install google-agents-cli`
- **Google Cloud SDK**: For GCP services - [Install](https://cloud.google.com/sdk/docs/install)

## Connecting to Google Cloud (No `.env` Required)

When using **Vertex AI** (the default), you do **not** need a `.env` file or `GEMINI_API_KEY`. The agent automatically defaults to `GOOGLE_GENAI_USE_VERTEXAI=True` and `GOOGLE_CLOUD_LOCATION=global`, and resolves your target GCP project dynamically.

1. **Authenticate and select your target GCP project** (include the `drive.file` scope so generated reports automatically upload to the authenticated GCP user's Google Drive):
   ```bash
   gcloud auth login
   gcloud auth application-default login \
     --scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/drive.file"
   gcloud config set project <your-project-id>
   gcloud auth application-default set-quota-project <your-project-id>
   ```
2. **Ensure required APIs are enabled** on the target project:
   ```bash
   gcloud services enable \
     aiplatform.googleapis.com \
     migrationcenter.googleapis.com \
     storage.googleapis.com \
     drive.googleapis.com \
     bigquery.googleapis.com \
     geminidataanalytics.googleapis.com \
     --project=<your-project-id>
   ```
   - Vertex AI API (`aiplatform.googleapis.com`)
   - Migration Center API (`migrationcenter.googleapis.com`)
   - Cloud Storage API (`storage.googleapis.com`)
   - Google Drive API (`drive.googleapis.com`) — required for automatic report uploads to the authenticated user's Google Drive.
   - BigQuery API (`bigquery.googleapis.com`) & Gemini Data Analytics API (`geminidataanalytics.googleapis.com`) — required for loading vetted RVTools tables into BigQuery and running the Gemini-powered BigQuery Data Agent.
3. **Automatic Google Drive Report Delivery**:
   - All report tools (`export_comprehensive_assessment_pdf`, `generate_migration_center_tco_report`, `export_specs_snapshot`, `export_import_job_diff`) **automatically upload** generated reports (PDF, Markdown, CSV) to the authenticated GCP user's Google Drive alongside Cloud Storage.
   - **Optional environment variables**:
     - `AUTO_UPLOAD_TO_DRIVE=true` (default; set to `false` to disable automatic Drive uploads).
     - `GOOGLE_DRIVE_FOLDER_ID=<folder-id>` (optional; pin uploads to a specific My Drive or Shared Drive folder—supports `supportsAllDrives=true`).
   - **Argolis / Cloud Identity note**: Your GCP user account must have Google Drive enabled/licensed in its Google Workspace org. If Drive scope is missing, uploads skip gracefully and still succeed to Cloud Storage.
   - **Remote deployments (Agent Engine / Cloud Run)**: ADC resolves to the runtime service account remotely. To upload to the signed-in end user's Drive, pass the user's OAuth access token (with `drive.file` scope) in ADK session state (`tool_context.state["drive_access_token"]`).
4. **Project resolution order**:
   1. Explicit environment variables (`GCP_PROJECT_ID`, `GOOGLE_CLOUD_PROJECT`, or `CLOUDSDK_CORE_PROJECT`) — leave these unset/commented out in any local `.env` so `gcloud config` controls the active project.
   2. Active `gcloud` CLI project (`gcloud config get-value project`).
   3. Application Default Credentials (ADC).
5. **Switching projects**:
   Run `gcloud config set project <other-project-id>` (and `set-quota-project`), then restart `agents-cli playground`. Each project automatically uses its own isolated GCS bucket (`gs://<project-id>-mc-data-prep`) and writes every report run to a unique timestamped folder (`exports/<scope>-<YYYYMMDD-HHMMSS>/`).

## Quick Start

Install `agents-cli` and its skills if not already installed:

```bash
uvx google-agents-cli setup
```

Install required packages:

```bash
agents-cli install
```

Test the agent with a local web server:

```bash
agents-cli playground
```

You can also use features from the [ADK](https://adk.dev/) CLI with `uv run adk`.

## Commands

| Command              | Description                                                                                 |
| -------------------- | ------------------------------------------------------------------------------------------- |
| `agents-cli install` | Install dependencies using uv                                                         |
| `agents-cli playground` | Launch local development environment                                                  |
| `agents-cli lint`    | Run code quality checks                                                               |
| `agents-cli eval`    | Evaluate agent behavior (generate, grade, analyze, and more — see `agents-cli eval --help`) |
| `uv run pytest tests/unit tests/integration` | Run unit and integration tests                                                        |
| `agents-cli deploy`  | Deploy agent to Agent Runtime                                                                |
| `agents-cli publish gemini-enterprise` | Register deployed agent to Gemini Enterprise                    |

## 🛠️ Project Management

| Command | What It Does |
|---------|--------------|
| `agents-cli scaffold enhance` | Add CI/CD pipelines and Terraform infrastructure |
| `agents-cli infra cicd` | One-command setup of entire CI/CD pipeline + infrastructure |
| `agents-cli scaffold upgrade` | Auto-upgrade to latest version while preserving customizations |

---

## Development

Edit your agent logic in `app/agent.py` and test with `agents-cli playground` - it auto-reloads on save.

## Deployment

```bash
gcloud config set project <your-project-id>
agents-cli deploy
```

To add CI/CD and Terraform, run `agents-cli scaffold enhance`.
To set up your production infrastructure, run `agents-cli infra cicd`.

## Observability

Built-in telemetry exports to Cloud Trace, BigQuery, and Cloud Logging.
