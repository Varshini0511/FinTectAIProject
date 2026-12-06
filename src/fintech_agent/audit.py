"""Append-only audit log for security-relevant agent actions.

Every sensitive tool attempt (block_card, file_dispute) is recorded whatever the
outcome, and so is every authorization denial (an attempt to touch another
customer's account). Routine reads are not audited; they would drown the signal.

Writes are best-effort: an audit-store outage must never break the customer's
conversation, so failures are logged and swallowed rather than raised.
"""

from __future__ import annotations

import logging

from psycopg.types.json import Jsonb

from . import db

log = logging.getLogger(__name__)

# outcome values
EXECUTED = "executed"
DENIED_AUTHZ = "denied_authorization"
DENIED_APPROVAL = "denied_approval"


def ensure_table() -> None:
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id              BIGSERIAL   PRIMARY KEY,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            session_account TEXT,
            tool            TEXT        NOT NULL,
            args            JSONB,
            outcome         TEXT        NOT NULL,
            result          TEXT
        )
        """
    )


def record(*, session_account: str | None, tool: str, args: dict, outcome: str, result: str) -> None:
    try:
        db.execute(
            "INSERT INTO audit_log (session_account, tool, args, outcome, result) VALUES (%s, %s, %s, %s, %s)",
            (session_account, tool, Jsonb(args), outcome, (result or "")[:500]),
        )
    except Exception:  # never let auditing take down the conversation
        log.exception("audit write failed for tool=%s outcome=%s", tool, outcome)


def recent(session_account: str, limit: int = 20) -> list[dict]:
    return db.query_all(
        "SELECT created_at, tool, args, outcome FROM audit_log "
        "WHERE session_account = %s ORDER BY id DESC LIMIT %s",
        (session_account, limit),
    )
