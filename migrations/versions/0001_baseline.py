"""Baseline: the schema as it was on 9 Oct 2026.

Revision ID: 0001
Revises:
Create Date: 2026-10-09

This revision changes nothing. The live database is *stamped* at 0001,
which only records that it already has this schema.

Schema at this point (created by the startup code in online_backend.py,
sha256 1588F2EF50971CC965978DEE4310157954BFD3FDC511F7F08CCF3180CB209170,
functions init_db() and the init_*_schema() helpers, lines 696-1190):
  10 tables in public: devices, google_identities, paystack_rejected_payments,
  paystack_transactions, phone_sessions, rate_limit_events, refresh_tokens,
  revoked_tokens, subscriptions, users. 32 indexes, 9 sequences.
  No functions, triggers, enum types or row level security.

Fresh database: start the backend once so its startup code creates the
tables, then stamp 0001 and run upgrade head.
"""

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
