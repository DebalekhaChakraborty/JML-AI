# JML AI

JML AI is a Joiner / Mover / Leaver automation assistant built with Google ADK. It helps HR, IAM, and IT teams turn natural-language lifecycle requests into validated access recommendations, approval workflows, provisioning plans, and governance checks.

The project is designed for demo and POC environments where provisioning can run safely in simulated mode by default, with optional Microsoft Graph and ServiceNow integrations enabled through local environment variables.

## What It Does

- Parses joiner, mover, and leaver requests from chat.
- Recommends access packages from role, department, location, and employment context.
- Validates required fields and asks for missing information.
- Scores SoD and privileged-access risk before execution.
- Creates approval records for low-confidence or higher-risk requests.
- Executes simulated provisioning by default.
- Optionally integrates with Microsoft Graph for Entra ID actions.
- Optionally creates and updates thin ServiceNow tickets.
- Runs governance checks for mover drift, leaver compliance, and SOP generation.

## Repository Layout

```text
.
|-- jml_chat/                 # ADK app and root agent
|   |-- data/knowledge/       # Public access-package and SoD rule fixtures
|   |-- planner/              # JML reasoning composer
|   |-- test_cases/           # Demo request payloads
|   `-- tools/                # Parser, validator, approval, risk, provisioning, governance tools
|-- README.md
`-- .gitignore
```

Runtime stores under `jml_chat/data/requests`, `approvals`, `executions`, and `audit` are generated locally and intentionally ignored so private request history does not get committed.

## Prerequisites

- Python 3.10+
- Google ADK runtime
- Vertex AI / Gemini access for reasoning
- Optional Microsoft Graph application credentials for live Entra ID execution
- Optional ServiceNow credentials for ticket creation and work notes

## Local Setup

Install the Python dependencies used by your ADK environment, then run:

```bash
cd jml_chat
python server_with_upload.py
```

The server loads `jml_chat/.env` when present. Keep this file local only.

Common environment variables:

```env
GOOGLE_GENAI_USE_VERTEXAI=true
GOOGLE_CLOUD_PROJECT=<project-id>
GOOGLE_CLOUD_LOCATION=us-central1

USE_AZURE_AD=false
LOW_CONFIDENCE_THRESHOLD=0.7
JML_ADMIN_GROUP=JML Admin

SNOW_INSTANCE_NAME=
SNOW_USER=
SNOW_PASSWORD=
```

## Demo Commands

Use these from the ADK chat UI with app `jml_chat`:

```text
run_test joiner_finance_analyst
run_test mover_sod_conflict
run_test leaver_disable_user
approve <request_id>
run_governance mover_anomaly
run_governance leaver_compliance
resolve_leaver_compliance <request_id>
run_governance sop_generator <request_id>
```

Natural-language examples:

```text
Create a joiner for L2 IT Support in India starting Monday. Name is Aarav Tester. UPN aarav.tester@example.onmicrosoft.com. Manager Ashok Giri.
We need to move Aarav Tester to Finance Analyst in Finance effective today.
Aarav Tester has resigned. End date 2026-02-16.
```

## Execution Modes

Provisioning is simulated by default.

To enable live Microsoft Graph actions, set `USE_AZURE_AD=true` and configure the Graph app registration values in `jml_chat/.env`. Extension attribute keys are read from:

```env
LEAVER_END_DATE_EXTENSION_KEY=extension_<appIdNoDashes>_employmentEndDate
JOINER_START_DATE_EXTENSION_KEY=extension_<appIdNoDashes>_employmentStartDate
MOVER_HISTORY_EXTENSION_KEY=extension_<appIdNoDashes>_moverHistory
```

ServiceNow integration is optional and limited to creating tickets, adding work notes, and closing tickets. If `SNOW_*` variables are not set, ServiceNow behavior is skipped or simulated.

## Safety Notes

- Do not commit `.env`, client secrets, tokens, tenant IDs, or generated request history.
- Use simulated provisioning for portfolio demos.
- Keep live Entra ID and ServiceNow execution behind explicit environment configuration and approval gates.
