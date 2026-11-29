"""Monthly snapshots; no analysis jobs, session archival or routine writes on reads."""

from collections import defaultdict
from typing import Any
from uuid import UUID

from app.services import db, storage

TABLE = "monthly_progress"


def latest_target(user_id: UUID) -> str | None:
    rows = (
        db.get_client()
        .table(TABLE)
        .select("target_session_id")
        .eq("user_id", str(user_id))
        .order("measured_at", desc=True)
        .limit(1)
        .execute()
        .data
    )
    return rows[0]["target_session_id"] if rows else None


def list_records(user_id: UUID, target_id: UUID) -> list[dict[str, Any]]:
    # Most recent ten years, displayed oldest first. Never mix different targets in a graph.
    rows = (
        db.get_client()
        .table(TABLE)
        .select("*")
        .eq("user_id", str(user_id))
        .eq("target_session_id", str(target_id))
        .order("measured_at", desc=True)
        .limit(120)
        .execute()
        .data
    )
    return sorted(rows, key=lambda row: str(row["measured_at"]))


def get_record(user_id: UUID, record_id: UUID) -> dict[str, Any] | None:
    rows = (
        db.get_client()
        .table(TABLE)
        .select("*")
        .eq("user_id", str(user_id))
        .eq("record_id", str(record_id))
        .limit(1)
        .execute()
        .data
    )
    return rows[0] if rows else None


def photo_links(photo_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Reissue short-lived links. A missing image must not hide saved scores/summary."""
    if not photo_ids:
        return {}
    links = {}
    try:
        photos = (
            db.get_client()
            .table("photo")
            .select("photo_id,storage_bucket,storage_path")
            .in_("photo_id", list(set(photo_ids)))
            .execute()
            .data
        )
    except Exception:
        return links
    groups = defaultdict(list)
    for photo in photos:
        key = str(photo["photo_id"])
        links[key] = {"photo_id": key}
        if photo.get("storage_path"):
            groups[photo["storage_bucket"]].append(photo)
    for bucket, group in groups.items():
        for start in range(0, len(group), 30):
            batch = group[start : start + 30]
            try:
                expires = storage.expires_at()
                urls = storage.signed_urls(bucket, [p["storage_path"] for p in batch])
            except Exception:
                continue
            for photo in batch:
                url = urls.get(photo["storage_path"])
                links[str(photo["photo_id"])].update(
                    signed_url=url, signed_url_expires_at=expires if url else None
                )
    return links


def insert_snapshot(row: dict[str, Any]) -> dict[str, Any]:
    # INSERT, never upsert: duplicate month/session must not silently replace history.
    return db.get_client().table(TABLE).insert(row).execute().data[0]
