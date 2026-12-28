"""Compare the domain catalog with the recent prompts and the saved memories."""

import hashlib
import json
from typing import TypedDict

from mem_construct.classification.domain.catalog import (
    BackgroundScopedRecord,
    BroadDomain,
    CrowdedDomain,
    automatic_scopes,
    background_scoped_records,
    broad_domains,
    crowded_domains,
)
from mem_construct.memory.application.store import Store
from mem_construct.memory.application.store_catalog import TaskLookup
from mem_construct.memory.domain.records import VERIFIABLE_STATUSES

# The number of recent tasks whose first prompts show how the catalog labels tasks.
RECENT_TASKS = 50
DOMAIN_HEALTH_WINDOWS = (10, RECENT_TASKS, 200)
# The recent tasks that show whether a domain is in use and whether an overlap has an
# effect. A smaller window makes a domain look unused and an overlap look harmless.
CATALOG_EVIDENCE_TASKS = max(DOMAIN_HEALTH_WINDOWS)


class CatalogScopeProblems(TypedDict):
    broad_domains: list[BroadDomain]
    crowded_domains: list[CrowdedDomain]
    background_scoped_records: list[BackgroundScopedRecord]


class CatalogSample(TypedDict):
    lookups: list[TaskLookup]
    active: list[list[str]]
    # The recent prompts and the claims, and the domains that the catalog gives each of them.
    texts: list[str]
    labels: list[list[str]]
    stored: list[tuple[int, list[str]]]


def sample_fingerprint(sample: CatalogSample) -> str:
    """Identify changes to the evidence without returning prompts or claims."""
    return hashlib.sha256(json.dumps(sample, sort_keys=True).encode()).hexdigest()


def catalog_sample(store: Store, recent: int = RECENT_TASKS) -> CatalogSample:
    """Compare current catalog matches on prompts and claims with saved record scopes."""
    # A reminder runs in Git hooks, so read the records without their delivery counts.
    records = [
        r for r in store.record_summaries() if r["status"] in VERIFIABLE_STATUSES
    ]
    lookups = store.recent_task_lookups(recent)
    texts = [row["prompt"] for row in lookups] + [r["text"] for r in records]
    stored = [(int(r["id"]), list(json.loads(r["scopes"]))) for r in records]
    return {
        "lookups": lookups,
        "active": [
            scopes for r, (_, scopes) in zip(records, stored) if r["status"] == "active"
        ],
        "texts": texts,
        "labels": [automatic_scopes(text, store.nodes) for text in texts],
        "stored": stored,
    }


def used_domains(sample: CatalogSample) -> set[str]:
    """Return the domains of the memories that are active or wait for the user."""
    return {key for _, scopes in sample["stored"] for key in scopes}


def catalog_scope_problems(
    store: Store, recent: int = RECENT_TASKS
) -> CatalogScopeProblems:
    """Find broad and crowded domains, and records that keep a background scope beside another."""
    sample = catalog_sample(store, recent)
    return {
        "broad_domains": broad_domains(store.nodes, sample["labels"]),
        "crowded_domains": crowded_domains(store.nodes, sample["active"]),
        "background_scoped_records": background_scoped_records(
            store.nodes, sample["stored"]
        ),
    }
