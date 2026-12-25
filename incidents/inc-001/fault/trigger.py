"""Fault trigger: the release pipeline starts the 1.5.0 pre-deploy migration.

Nothing is injected. Release 1.5.0 contains migration 0005, which drops and
recreates a foreign key on the (unused) invoice_drafts table. Dropping that
foreign key needs an ACCESS EXCLUSIVE lock on the referenced `accounts` table,
which the in-progress statements run holds ACCESS SHARE on.
"""

from __future__ import annotations

from typing import Any

from environment.jobs import migration_job

RELEASE = "1.5.0"


def manifest() -> dict[str, Any]:
    return migration_job(RELEASE)
