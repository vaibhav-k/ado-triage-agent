# Azure DevOps Work Item Intake & Triage Agent

An automated intake, deduplication, and triage service for **Azure Boards**. It accepts raw requests from webhooks (Slack, Teams, support portals, monitoring alerts), checks Azure DevOps for existing duplicates via WIQL, classifies and enriches the work item using structured LLM output, and safely creates or links items with human-in-the-loop guardrails.

## Features

- **Authenticated webhook intake (`POST /webhooks/intake`)** – shared-secret token, constant-time comparison.
- **Idempotent delivery** – if `external_ref` is supplied, `(source, external_ref)` is stamped on the work item as a `ref:...` tag. Retries return `already_processed` instead of creating a second item; concurrent retries get `409`.
- **WIQL duplicate detection** – searches non-removed items changed within `ADO_DUPLICATE_LOOKBACK_DAYS` by title keywords (including short codes such as `502`).
- **Structured classification** – schema-validated `TriageDecision` (Bug / User Story / Task / Feature, priority, paths, repro steps / acceptance criteria).
- **Guardrails enforced in code, not just in the prompt** – P1, low confidence, an unknown `duplicate_of_id`, or area/iteration paths outside the project all force `needs-triage-approval` (bad paths/IDs are also corrected).
- **Safe duplicate handling** – only a *confident* duplicate is auto-commented on the existing item. An *uncertain* duplicate creates a new item flagged for approval with a **Related** link to the candidate.
- **Hardening** – all untrusted text is HTML-escaped before being written to work item history; the intake text is fenced as untrusted data in the LLM prompt; upstream errors are logged server-side and returned to callers as generic `502`/`500`.
- **`DRY_RUN=true` by default** – no writes to Azure DevOps until you opt in.

## Project layout

```
src/ado_triage_agent/   application code (main.py = app factory)
tests/                  pytest + respx test suite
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
   cp .env.example .env
   # Fill in ADO_*, OPENAI_API_KEY and a WEBHOOK_SECRET:
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

3. **Run** (note the `--factory` flag; settings are loaded when the app is created)
   ```bash
   uvicorn ado_triage_agent.main:create_app --factory --reload
   ```

4. **Send an intake**
   ```bash
   curl -X POST http://localhost:8000/webhooks/intake \
     -H "Content-Type: application/json" \
     -H "X-Webhook-Token: $WEBHOOK_SECRET" \
     -d '{"source":"support-portal","reporter":"alex@example.com","external_ref":"SUP-1042","raw_text":"Customers on Safari get a 502 Bad Gateway when applying a promo code at checkout."}'
   ```
   `Authorization: Bearer $WEBHOOK_SECRET` is accepted as an alternative.

### Response `action_taken`

| value | meaning |
|---|---|
| `dry_run` | Decision computed, nothing written |
| `created` | New work item created |
| `queued_for_approval` | New work item created, tagged `needs-triage-approval` |
| `linked_duplicate` | Confident duplicate; comment added to the existing item |
| `already_processed` | Same `(source, external_ref)` was already ingested |

## Docker

```bash
docker build -t ado-triage-agent .
docker run --rm -p 8000:8000 --env-file .env ado-triage-agent
```
The image runs as a non-root user, has a `/health` healthcheck, and does not contain your `.env`. Put the service behind TLS (reverse proxy / ingress) – the webhook secret travels in a request header.

## Tests

```bash
pytest
ruff check .
```
Azure DevOps calls are mocked with `respx`; the LLM is stubbed, and the guardrails are unit-tested directly.

## Required Azure DevOps PAT scopes

- Work Items: Read & write

## Known limitations

- Work item types are hard-coded for the **Agile** process (`User Story`). Scrum projects use `Product Backlog Item`, CMMI uses `Requirement`.
- Idempotency of the *confident-duplicate* path (comment on an existing item) is best-effort: a retry can add the comment twice. The in-flight guard is per-process, so run a single replica or add shared locking if you scale out.
- `description_html` / `repro_steps_html` come from the LLM and are passed to Azure DevOps, which sanitises HTML server-side.
