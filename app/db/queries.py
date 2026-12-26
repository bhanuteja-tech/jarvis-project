"""Source-level persistence helpers.

`upsert_jobs` is persistence/upsert behavior ONLY. It is explicitly NOT
cross-source deduplication (Phase 1 Step 6) and performs no semantic
matching of any kind: identity is strictly `(source, source_job_id)`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from app.db.models import JobORM
from app.models.job import Job

logger = logging.getLogger(__name__)

#: Columns compared to decide whether a re-fetched job actually changed.
#: `id`, `discovered_at` and `fetched_at` are excluded by design.
_CONTENT_COLUMNS: tuple[str, ...] = (
    "title",
    "company",
    "location",
    "description",
    "requirements",
    "responsibilities",
    "employment_type",
    "salary_min",
    "salary_max",
    "salary_currency",
    "salary_period",
    "job_url",
    "apply_url",
    "source_created_at",
    "source_updated_at",
    "extra",
)


@dataclass(frozen=True)
class UpsertStats:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0


def _to_orm_fields(job: Job) -> dict[str, Any]:
    salary = job.salary
    return {
        "id": job.id,
        "source": job.source,
        "source_job_id": job.source_job_id,
        "title": job.title,
        "company": job.company,
        "location": job.location,
        "description": job.description,
        "requirements": job.requirements,
        "responsibilities": job.responsibilities,
        "employment_type": job.employment_type,
        "salary_min": salary.min_amount if salary else None,
        "salary_max": salary.max_amount if salary else None,
        "salary_currency": salary.currency if salary else None,
        "salary_period": salary.period if salary else None,
        "job_url": job.job_url,
        "apply_url": job.apply_url,
        "source_created_at": job.source_created_at,
        "source_updated_at": job.source_updated_at,
        "discovered_at": job.discovered_at,
        "fetched_at": job.fetched_at,
        "extra": job.extra or None,
    }


def _row_signature(row: JobORM) -> tuple[Any, ...]:
    return tuple(getattr(row, column) for column in _CONTENT_COLUMNS)


def _values_signature(values: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(values[column] for column in _CONTENT_COLUMNS)


def upsert_jobs(session: Session, jobs: Iterable[Job]) -> UpsertStats:
    """Persist canonical jobs keyed by `(source, source_job_id)`.

    Batches the existing-row lookup into a single query (no N+1 SELECT loop):
    - new jobs are inserted with their own `discovered_at`;
    - changed jobs get their content columns and `fetched_at` updated while
      the original `discovered_at` is preserved;
    - identical jobs leave the row untouched;
    - duplicates within the same input batch are folded cleanly;
    - the session is committed on success.
    """
    job_list = list(jobs)
    if not job_list:
        return UpsertStats()

    # Batch fetch all existing rows matching any (source, source_job_id) in one query.
    keys = list({(j.source, j.source_job_id) for j in job_list})
    existing_map: dict[tuple[str, str], JobORM] = {}
    # Chunk IN-tuples to stay well below SQLite/Postgres parameter limits.
    chunk_size = 500
    for start in range(0, len(keys), chunk_size):
        chunk = keys[start : start + chunk_size]
        rows = session.execute(
            select(JobORM).where(
                tuple_(JobORM.source, JobORM.source_job_id).in_(chunk)
            )
        ).scalars()
        for row in rows:
            existing_map[(row.source, row.source_job_id)] = row

    stats_inserted = 0
    stats_updated = 0
    stats_unchanged = 0
    pending_new: dict[tuple[str, str], JobORM] = {}

    for job in job_list:
        key = (job.source, job.source_job_id)
        fields = _to_orm_fields(job)
        existing = existing_map.get(key) or pending_new.get(key)

        if existing is None:
            orm_obj = JobORM(**fields)
            session.add(orm_obj)
            pending_new[key] = orm_obj
            stats_inserted += 1
            continue

        content_changed = _row_signature(existing) != _values_signature(fields)
        if not content_changed:
            stats_unchanged += 1
            continue

        for column in _CONTENT_COLUMNS:
            setattr(existing, column, fields[column])
        existing.fetched_at = fields["fetched_at"]
        if key not in pending_new:
            stats_updated += 1

    session.commit()
    stats = UpsertStats(
        inserted=stats_inserted,
        updated=stats_updated,
        unchanged=stats_unchanged,
    )
    logger.info(
        "jobs persisted",
        extra={
            "operation": "upsert_jobs",
            "inserted": stats.inserted,
            "updated": stats.updated,
            "unchanged": stats.unchanged,
        },
    )
    return stats


__all__ = ["UpsertStats", "upsert_jobs"]
