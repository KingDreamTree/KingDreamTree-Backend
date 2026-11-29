"""Create a small offline demo DB from seed_monthly_demo's local fixture export.

python -m scripts.create_demo_sqlite --fixture-dir tmp/monthly-demo-file
This file is NOT production Supabase; no external connection or AI call occurs.
"""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path


def create(directory: Path, update_examples: bool = False) -> dict:
    fixture = json.loads((directory / "fixture.json").read_text(encoding="utf-8"))
    # Accept only the explicitly marked fictional dataset before opening any DB.
    records = fixture["monthly_progress"]
    if len(records) != 3 or any(
        r.get("is_demo") is not True or r["analysis"]["overall"]["score_source"] != "DEMO"
        for r in records
    ):
        raise ValueError("시연용 예시 데이터만 허용합니다.")
    for photo in fixture["photo"]:
        photo_path = (directory / "photos" / photo["storage_path"]).resolve()
        photo_path.relative_to((directory / "photos").resolve())
        if not photo_path.is_file():
            raise ValueError("시연 사진이 없습니다.")
    database = directory / "history.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA foreign_keys=ON")
    try:
        with connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS demo_meta (name TEXT PRIMARY KEY, sha256 TEXT NOT NULL)"
            )
            digest = hashlib.sha256(json.dumps(fixture, sort_keys=True).encode()).hexdigest()
            previous = connection.execute(
                "SELECT sha256 FROM demo_meta WHERE name='refit-monthly-demo'"
            ).fetchone()
            if previous and previous[0] != digest:
                if not update_examples:
                    raise ValueError("기존 시연 데이터가 다릅니다. 덮어쓰지 않았습니다.")
                connection.row_factory = sqlite3.Row
                for row in records:
                    old = connection.execute(
                        "SELECT * FROM monthly_progress WHERE record_id=?", (row["record_id"],)
                    ).fetchone()
                    if (
                        not old
                        or old["is_demo"] != 1
                        or json.loads(old["analysis"])["overall"]["score_source"] != "DEMO"
                    ):
                        raise ValueError("기존 시연 예시 기록만 수정할 수 있습니다.")
                    if any(old[k] != v for k, v in row.items() if k != "analysis"):
                        raise ValueError("사진·점수·계정 연결이 다른 기록은 수정할 수 없습니다.")
                    if (
                        json.loads(old["analysis"])["overall"]["similarity_score"]
                        != row["analysis"]["overall"]["similarity_score"]
                    ):
                        raise ValueError("예시 총평 수정 중 점수는 변경하지 않습니다.")
                    connection.execute(
                        "UPDATE monthly_progress SET analysis=? WHERE record_id=? AND is_demo=1",
                        (json.dumps(row["analysis"], ensure_ascii=False), row["record_id"]),
                    )
                connection.execute(
                    "UPDATE demo_meta SET sha256=? WHERE name='refit-monthly-demo'", (digest,)
                )
                connection.row_factory = None
            if not previous:
                connection.execute("CREATE TABLE users (user_id TEXT PRIMARY KEY)")
                connection.execute(
                    "CREATE TABLE analysis_session (session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id), status TEXT NOT NULL)"
                )
                connection.execute(
                    "CREATE TABLE photo (photo_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES analysis_session(session_id), kind TEXT NOT NULL, storage_bucket TEXT NOT NULL, storage_path TEXT NOT NULL, width INTEGER NOT NULL, height INTEGER NOT NULL, capture_source TEXT NOT NULL)"
                )
                connection.execute(
                    """CREATE TABLE monthly_progress (
                    record_id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(user_id),
                    target_session_id TEXT NOT NULL REFERENCES analysis_session(session_id),
                    analysis_session_id TEXT NOT NULL UNIQUE REFERENCES analysis_session(session_id),
                    measured_at TEXT NOT NULL, reference_sha256 TEXT NOT NULL,
                    reference_photo_id TEXT REFERENCES photo(photo_id), user_photo_id TEXT REFERENCES photo(photo_id),
                    analysis TEXT NOT NULL CHECK(json_extract(analysis, '$.overall.score_source')='DEMO'),
                    is_demo INTEGER NOT NULL CHECK(is_demo=1), UNIQUE(user_id,target_session_id,measured_at))"""
                )
                for table in ("users", "analysis_session", "photo", "monthly_progress"):
                    for row in fixture[table]:
                        columns = ",".join(row)
                        values = [
                            json.dumps(v, ensure_ascii=False) if isinstance(v, dict) else v
                            for v in row.values()
                        ]
                        placeholders = ",".join("?" for _ in values)
                        connection.execute(
                            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", values
                        )
                connection.execute(
                    "INSERT INTO demo_meta VALUES ('refit-monthly-demo', ?)", (digest,)
                )
        rows = connection.execute(
            "SELECT measured_at, json_extract(analysis,'$.overall.similarity_score'), is_demo FROM monthly_progress ORDER BY measured_at"
        ).fetchall()
        if rows != [("2026-09-01", 62, 1), ("2026-10-01", 68, 1), ("2026-11-01", 74, 1)]:
            raise ValueError("예상하지 못한 시연 기록입니다.")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("DB 무결성 검사에 실패했습니다.")
        report = {
            "database": "SQLite, isolated offline demo only",
            "analysis_ran": False,
            "records": [{"date": r[0], "score": r[1], "is_demo": True} for r in rows],
            "photo_count": connection.execute("SELECT count(*) FROM photo").fetchone()[0],
            "app_connected": False,
            "supabase_applied": False,
        }
        (directory / "verification.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # Portable inserts for an EMPTY isolated PostgreSQL/Supabase DB after its migrations.
        statements = [
            "-- DEMO ONLY. Fictional scores/text; photos require separate Storage upload.",
            "BEGIN;",
        ]
        for table in ("users", "analysis_session", "photo", "monthly_progress"):
            for row in fixture[table]:
                values = []
                for value in row.values():
                    if isinstance(value, bool):
                        values.append("true" if value else "false")
                    else:
                        raw = (
                            json.dumps(value, ensure_ascii=False)
                            if isinstance(value, dict)
                            else str(value)
                        )
                        values.append("'" + raw.replace("'", "''") + "'")
                statements.append(
                    f"INSERT INTO public.{table} ({','.join(row)}) VALUES ({','.join(values)});"
                )
        statements.append("COMMIT;")
        (directory / "seed-postgres.sql").write_text("\n".join(statements), encoding="utf-8")
        return report
    finally:
        connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture-dir", type=Path, required=True)
    parser.add_argument(
        "--update-examples", action="store_true", help="기존 DEMO 기록의 예시 총평만 갱신"
    )
    args = parser.parse_args()
    print(json.dumps(create(args.fixture_dir, args.update_examples), ensure_ascii=False))
