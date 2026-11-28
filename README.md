# Azure DevOps Work Item Intake & Triage Agent

An intake, deduplication and triage service for **Azure Boards**. It accepts raw requests from webhooks (Slack, Teams, support portals, monitoring alerts), searches Azure DevOps for likely duplicates with WIQL, classifies and enriches the request with **Azure OpenAI** structured output, and then creates or links work items behind human-in-the-loop guardrails.

## Features

- **Authenticated webhook intake** (`POST /webhooks/intake`): shared-secret token, constant-time comparison.
- **Idempotent delivery**: when `external_ref` is sent, `(source, external_ref)` is stamped on the work item as a `ref:...` tag. A retry returns `already_processed`; a concurrent retry gets `409`.
- **WIQL duplicate detection**: searches non-removed items changed within `ADO_DUPLICATE_LOOKBACK_DAYS` by title keywords (short codes such as `502` are kept).
- **Structured classification**: schema-validated `TriageDecision` (Bug / User Story / Task / Feature, priority, area and iteration paths, repro steps or acceptance criteria).
- **Guardrails enforced in code, not only in the prompt**: P1 priority, confidence below the threshold, an unknown `duplicate_of_id`, or paths outside the project all force `needs-triage-approval`. Bad IDs and paths are also corrected.
- **Tag allow-list** (`ALLOWED_TAGS`): the model is told to choose only from the list, and anything else is dropped in code.
- **Safe duplicate handling**: only a *confident* duplicate is auto-commented on the existing item. An *uncertain* one creates a new item flagged for approval, with a **Related** link to the candidate.
- **Hardening**: untrusted text is HTML-escaped before it is written to work item history, intake text is fenced as untrusted data in the prompt, and upstream failures are logged server-side and returned as a generic `502`/`500`.
- **`DRY_RUN=true` by default**: nothing is written to Azure DevOps until you opt in.

## How a request flows

1. Authenticate the caller and validate the body.
2. If `external_ref` is set, look for a work item already tagged `ref:<source>:<ref>`. If found, return `already_processed`.
3. Extract keywords and search Azure DevOps for candidate duplicates.
4. Ask Azure OpenAI for a structured decision, then apply the guardrails.
5. Dry run: return the decision. Otherwise comment on a confident duplicate, or create a work item (tagged `needs-triage-approval` when flagged).

## Project layout

```
src/ado_triage_agent/
  main.py           app factory, routes, error mapping
  service.py        intake orchestration
  triage_engine.py  keyword extraction, prompt, Azure OpenAI call, guardrails
  ado_client.py     Azure DevOps REST client (WIQL, create, comment, retries)
  security.py       webhook authentication
  config.py         environment-based settings
  models.py         request / decision / result models
tests/              pytest + respx test suite
Dockerfile, .dockerignore, .env.example, .gitignore, .gitattributes
```

## Quickstart

1. **Install**
   ```bash
   python -m venv .venv
   source .venv/bin/activate        # PowerShell: ./.venv/Scripts/Activate.ps1
   pip install -e ".[dev]"
   ```

2. **Configure**
   ```bash
   cp .env.example .env             # PowerShell: Copy-Item .env.example .env
   ```
   Fill in the values from the table below. Generate a webhook secret with:
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

3. **Run** (note `--factory`; settings are loaded when the app is created)
   ```bash
   uvicorn ado_triage_agent.main:create_app --factory --reload
   ```
   Open http://127.0.0.1:8000, which redirects to the interactive docs at `/docs`.

4. **Send an intake** (PowerShell: use `curl.exe`, not `curl`)
   ```bash
   curl -X POST http://localhost:8000/webhooks/intake \
     -H "Content-Type: application/json" \
     -H "X-Webhook-Token: $WEBHOOK_SECRET" \
     -d '{"source":"support-portal","reporter":"alex@example.com","external_ref":"SUP-1042","raw_text":"Customers on Safari get a 502 Bad Gateway when applying a promo code at checkout."}'
   ```
   `Authorization: Bearer $WEBHOOK_SECRET` is accepted as an alternative to `X-Webhook-Token`.

## Configuration

Settings are read from environment variables or `.env`.

| Variable | Required | Description |
|---|---|---|
| `ADO_ORG_URL` | yes | `https://dev.azure.com/<org>` |
| `ADO_PROJECT` | yes | Exact project name (spaces are fine) |
| `ADO_PAT` | yes | Personal access token, scope **Work Items: Read & write** |
| `ADO_DEFAULT_AREA_PATH` | yes | Fallback area path (the project name is always valid) |
| `ADO_DEFAULT_ITERATION_PATH` | yes | Fallback iteration path |
| `AZURE_OPENAI_ENDPOINT` | yes | `https://<resource>.openai.azure.com` |
| `AZURE_OPENAI_API_KEY` | yes | Key from the resource's *Keys and Endpoint* page |
| `AZURE_OPENAI_DEPLOYMENT` | yes | The **deployment name** (not the model name); the model must support structured outputs |
| `WEBHOOK_SECRET` | yes | Shared secret callers must send, at least 16 characters |
| `ADO_API_VERSION` | no | Default `7.1` |
| `ADO_DUPLICATE_LOOKBACK_DAYS` | no | Default `180` |
| `ADO_MAX_CANDIDATES` | no | Default `10` |
| `AZURE_OPENAI_API_VERSION` | no | Default `2024-10-21`; reasoning models may need a newer preview version |
| `AZURE_OPENAI_TEMPERATURE` | no | Unset by default. Leave unset for reasoning models (o-series, gpt-5), which reject custom values |
| `AZURE_OPENAI_TIMEOUT_SECONDS` / `AZURE_OPENAI_MAX_RETRIES` | no | Defaults `60` / `2` |
| `ALLOWED_TAGS` | no | Comma-separated tag allow-list, case-insensitive. Empty means no restriction |
| `AUTO_APPLY_CONFIDENCE_THRESHOLD` | no | Default `0.80`; lower confidence forces approval |
| `DRY_RUN` | no | Default `true` |

The agent's own tags (`triaged-by-agent`, `needs-triage-approval`, `ref:...`) are always added, regardless of `ALLOWED_TAGS`.

## Response `action_taken`

| Value | Meaning |
|---|---|
| `dry_run` | Decision computed, nothing written |
| `created` | New work item created |
| `queued_for_approval` | New work item created and tagged `needs-triage-approval` |
| `linked_duplicate` | Confident duplicate: a comment was added to the existing item |
| `already_processed` | The same `(source, external_ref)` was already ingested |

Errors: `401` bad or missing token, `409` the same `external_ref` is already being processed, `422` invalid body, `502` Azure DevOps or the model failed, `500` unexpected error. Details are in the server log, not the response.

## Docker

```bash
docker build -t ado-triage-agent .
docker run --rm -p 8000:8000 --env-file .env ado-triage-agent
```
The image runs as a non-root user, has a `/health` healthcheck, and does not contain your `.env`. Put the service behind TLS, since the webhook secret travels in a request header.

## Development

```bash
pytest
ruff check .
mypy src tests
```
Azure DevOps calls are mocked with `respx`, and the LLM is stubbed. The guardrails are unit-tested directly.

## Required Azure DevOps PAT scope

- Work Items: Read & write

## Known limitations

- Work item types are hard-coded for the **Agile** process (`User Story`). Scrum projects use `Product Backlog Item`, CMMI uses `Requirement`.
- Idempotency for the *confident duplicate* path (comment on an existing item) is best-effort: a retry can add the comment twice. The in-flight guard is per process, so run a single replica or add shared locking if you scale out.
- `description_html` and `repro_steps_html` come from the model and are passed to Azure DevOps, which sanitises HTML server-side.
- Dry runs do not write the `ref:` tag, so idempotency only applies after a real create.
