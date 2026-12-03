"""
The QueryDesk ticketing service (contract v1.1, openapi.yaml in querydesk-docs).

A separate service from the orchestrator, in the same repo and image. It stores
SRs in its own Postgres database, enforces the status state machine, records
every change in a status history and reports it to the orchestrator through a
signed webhook outbox. The orchestrator reaches it only over HTTP.

It shares two pure modules with the orchestrator rather than copying them:
querydesk.services.catalog (categories.json, the single source of truth) and
querydesk.services.notifications.signing (the webhook signature both sides use).
Settings come from querydesk.core.config, the only reader of the environment.
"""
