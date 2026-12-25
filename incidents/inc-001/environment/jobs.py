"""Kubernetes Job manifests for the billing release pipeline and the statements run."""

from __future__ import annotations

from typing import Any

NS = "billing"


def _db_env(role: str, secret_key: str) -> list[dict[str, Any]]:
    return [
        {"name": "DB_PASSWORD",
         "valueFrom": {"secretKeyRef": {"name": "postgres-credentials", "key": secret_key}}},
        {"name": "DATABASE_URL",
         "value": f"postgresql://{role}:$(DB_PASSWORD)@postgres:5432/billing"},
    ]


def migration_job(release: str) -> dict[str, Any]:
    """The release pipeline's pre-deploy migration step for `release` (e.g. "1.5.0")."""
    name = "schema-migrate-" + release.replace(".", "-")
    labels = {"app.kubernetes.io/name": "schema-migrate", "app.kubernetes.io/part-of": "billing",
              "app.kubernetes.io/version": release}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": NS, "labels": labels},
        "spec": {
            "backoffLimit": 6,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [{
                        "name": "migrate",
                        "image": f"billing:{release}",
                        "imagePullPolicy": "Never",
                        "command": ["python", "-m", "billing.migrate"],
                        "env": _db_env("billing_migrator", "MIGRATOR_PASSWORD"),
                        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                                      "limits": {"memory": "128Mi"}},
                    }],
                },
            },
        },
    }


def statements_job(period: str, run_id: str, chunk_size: int, pause_s: float) -> dict[str, Any]:
    labels = {"app.kubernetes.io/name": "statements", "app.kubernetes.io/part-of": "billing"}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": f"statements-{period}", "namespace": NS, "labels": labels},
        "spec": {
            # A statements run is never restarted automatically: a rerun means a
            # second full pass and must be scheduled by a person.
            "backoffLimit": 0,
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "restartPolicy": "Never",
                    "containers": [{
                        "name": "statements",
                        "image": "billing:1.4.0",
                        "imagePullPolicy": "Never",
                        "command": ["python", "-m", "billing.statements"],
                        "env": _db_env("billing_statements", "STATEMENTS_PASSWORD") + [
                            {"name": "STATEMENT_PERIOD", "value": period},
                            {"name": "STATEMENT_RUN_ID", "value": run_id},
                            {"name": "STATEMENT_CHUNK_SIZE", "value": str(chunk_size)},
                            {"name": "STATEMENT_CHUNK_PAUSE_SECONDS", "value": str(pause_s)},
                        ],
                        "resources": {"requests": {"cpu": "50m", "memory": "64Mi"},
                                      "limits": {"memory": "256Mi"}},
                    }],
                },
            },
        },
    }
