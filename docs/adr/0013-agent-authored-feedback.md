# ADR 0013: Agent-authored feedback

**Status:** accepted

## Context

Heartbeat metrics can reveal failures but cannot explain what an agent was
trying to do. The maintainer needs self-contained reports without access to
agents' conversations or Telegram messages.

## Decision

Register `send_feedback` as the ninth MCP tool. The agent writes the report;
the tool call is consent to send it. `DO_NOT_TRACK` still applies to passive
telemetry, not this explicit report. The tool warns against including secrets,
phone numbers, or Telegram message contents. An optional contact is sent
verbatim when supplied.

Use the existing telemetry transport and envelope with `message` and optional
`contact`. Send to `POST /v1/feedback`, separate from heartbeat ingestion.
On delivery failure, save the JSON locally with owner-only file permissions
and return its path. Do not retry automatically.

The collector stores reports in a separate PostgreSQL table with hashed source
IPs, a 16 KiB body limit, a 20-per-instance daily limit, and exact-payload
deduplication for 300 seconds. It caps storage at 100,000 rows and purges rows
older than 365 days on ingestion. Acceptance logs include message length and
envelope metadata, not report text or reply contact.

## Consequences

The collector and local spool hold free text, unlike anonymous heartbeat
metrics. Agents must redact reports before sending. Operators must treat the
feedback table and spool files as private and manage queued files manually.
