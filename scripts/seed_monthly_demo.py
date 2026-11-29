"""Seed three explicitly fictional history records in the isolated LOCAL demo DB.

Default: validate local image files and print a plan without DB/AI calls.
Use --apply only after preparing the refit-monthly-demo Supabase stack.
No inference, job creation, routine changes, or production writes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from pathlib import Path
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, UUID, uuid5

from PIL import Image

from app.schemas.analysis import AnalysisResponse

DEMO_NOTICE = "시연용 예시 데이터입니다. 점수·총평·운동 제안은 실제 AI 분석 결과가 아닙니다."
MONTHS = (
    (
        "2026-09",
        "2026-09-generated.png",
        62,
        "목표 레퍼런스에 비해 복부와 허리의 윤곽이 부드럽고, 어깨와 가슴의 입체감에는 차이가 보여요. 전신 근력 운동을 꾸준히 이어가며 상체의 볼륨과 몸통의 균형을 함께 만들어가는 방향을 제안해요.",
    ),
    (
        "2026-10",
        "2026-10-original.jpg",
        68,
        "목표 레퍼런스와 비교하면 상체와 하체의 전반적인 균형은 비슷하지만, 복부의 선명도와 어깨·가슴의 볼륨에는 아직 차이가 있어요. 상체 근력 운동과 코어 운동을 균형 있게 구성하고, 무리 없이 지속할 수 있는 운동 습관을 유지해보세요.",
    ),
    (
        "2026-11",
        "2026-11-generated.png",
        74,
        "목표 레퍼런스의 상체 균형과 비교적 가까운 실루엣을 보이며, 허리 윤곽도 드러나는 모습이에요. 목표의 어깨·가슴 볼륨과 복부의 선명도에는 여전히 차이가 있어요. 현재의 운동 습관을 유지하며 상체 근력과 코어 안정성을 함께 다져가는 방향을 제안해요.",
    ),
)


def demo_id(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, "refit-monthly-demo/" + name))


def analysis_example(score: int, summary: str) -> dict:
    return AnalysisResponse.model_validate(
        {
            "overall": {
                "status": "DONE",
                "similarity_score": score,
                "score_source": "DEMO",
                "score_rationale": "시연을 위해 정한 예시 점수",
                "summary": summary + " " + DEMO_NOTICE,
                "exercise_strategy": {
                    "focus": ["예시 운동: 스쿼트", "예시 운동: 벽 푸시업"],
                    "next_cycle": "화면 구성 확인용이며 개인별 운동 처방이 아닙니다.",
                },
            },
            "parts": [],
            "excluded": [],
            "disclaimer": DEMO_NOTICE,
        }
    ).model_dump(mode="json")


def require_demo_environment(url: str, client) -> None:
    parsed = urlparse(url)
    if parsed.hostname != "127.0.0.1" or parsed.port != 56321 or parsed.scheme != "http":
        raise ValueError("이 도구는 http://127.0.0.1:56321 시연 DB에만 저장합니다.")
    rows = client.table("refit_demo_environment").select("name").execute().data
    if rows != [{"name": "refit-monthly-demo"}]:
        raise ValueError("전용 시연 DB 표시가 없습니다. 저장을 중단했습니다.")


def export_fixture(assets: Path, destination: Path) -> None:
    """Export a local-only fixture and photos, independent of Docker/credentials."""
    destination.mkdir(parents=True, exist_ok=True)
    owner, target = demo_id("user"), demo_id("target")
    reference = assets / "target-reference.png"
    fixture = {
        "users": [{"user_id": owner}],
        "analysis_session": [],
        "photo": [],
        "monthly_progress": [],
    }
    fixture["analysis_session"].append(
        {"session_id": target, "user_id": owner, "status": "ARCHIVED"}
    )

    def photo(name: str, session_id: str, kind: str, file: Path) -> str:
        identifier = demo_id(name)
        relative = f"{owner}/{session_id}/{file.name}"
        copied = destination / "photos" / relative
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, copied)
        with Image.open(file) as img:
            width, height = img.size
        fixture["photo"].append(
            {
                "photo_id": identifier,
                "session_id": session_id,
                "kind": kind,
                "storage_bucket": "photos",
                "storage_path": relative,
                "width": width,
                "height": height,
                "capture_source": "UPLOAD",
            }
        )
        return identifier

    photo("target/photo", target, "REFERENCE", reference)
    for month, filename, score, summary in MONTHS:
        source = demo_id(month + "/session")
        fixture["analysis_session"].append(
            {"session_id": source, "user_id": owner, "status": "ARCHIVED"}
        )
        reference_photo = photo(month + "/reference", source, "REFERENCE", reference)
        user_photo = photo(month + "/user", source, "USER", assets / filename)
        fixture["monthly_progress"].append(
            {
                "record_id": demo_id(month + "/record"),
                "user_id": owner,
                "target_session_id": target,
                "analysis_session_id": source,
                "measured_at": month + "-01",
                "reference_sha256": hashlib.sha256(reference.read_bytes()).hexdigest(),
                "reference_photo_id": reference_photo,
                "user_photo_id": user_photo,
                "analysis": analysis_example(score, summary),
                "is_demo": True,
            }
        )
    (destination / "fixture.json").write_text(
        json.dumps(fixture, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def seed(assets: Path) -> dict:
    from app.config import settings
    from app.services import db, progress_repo, storage

    # Check destination BEFORE constructing the client or making any request.
    parsed = urlparse(settings.supabase_url)
    if (parsed.scheme, parsed.hostname, parsed.port) != ("http", "127.0.0.1", 56321):
        raise ValueError("전용 로컬 시연 DB 설정이 필요합니다. 원격 DB에는 저장하지 않습니다.")
    client = db.get_client()
    require_demo_environment(settings.supabase_url, client)
    owner, target = demo_id("user"), demo_id("target")

    def ensure(table: str, key: str, row: dict) -> dict:
        found = client.table(table).select("*").eq(key, row[key]).execute().data
        if found:
            if any(found[0].get(k) != v for k, v in row.items()):
                raise ValueError(f"기존 시연 {table} 값이 다릅니다. 덮어쓰지 않았습니다.")
            return found[0]
        return client.table(table).insert(row).execute().data[0]

    ensure("users", "user_id", {"user_id": owner})

    def session(identifier: str) -> None:
        ensure(
            "analysis_session",
            "session_id",
            {
                "session_id": identifier,
                "user_id": owner,
                "status": "ARCHIVED",
            },
        )

    def photo(identifier: str, session_id: str, kind: str, file: Path) -> str:
        photo_id = demo_id(identifier)
        path = f"{owner}/{session_id}/{file.name}"
        with Image.open(file) as img:
            width, height = img.size
            mime = Image.MIME[img.format]
        row = {
            "photo_id": photo_id,
            "session_id": session_id,
            "kind": kind,
            "storage_bucket": settings.bucket_photos,
            "storage_path": path,
            "width": width,
            "height": height,
            "capture_source": "UPLOAD",
        }
        found = client.table("photo").select("photo_id").eq("photo_id", photo_id).execute().data
        if not found:
            # A failed partial run may have left this deterministic demo object;
            # only this tool's dedicated user's path is used.
            storage.upload(settings.bucket_photos, path, file.read_bytes(), mime, upsert=True)
        ensure("photo", "photo_id", row)
        return photo_id

    reference = assets / "target-reference.png"
    session(target)
    photo("target/photo", target, "REFERENCE", reference)
    reference_hash = hashlib.sha256(reference.read_bytes()).hexdigest()
    records = []
    for month, filename, score, summary in MONTHS:
        source = demo_id(month + "/session")
        session(source)
        reference_photo = photo(month + "/reference", source, "REFERENCE", reference)
        user_photo = photo(month + "/user", source, "USER", assets / filename)
        row = {
            "record_id": demo_id(month + "/record"),
            "user_id": owner,
            "target_session_id": target,
            "analysis_session_id": source,
            "measured_at": month + "-01",
            "reference_sha256": reference_hash,
            "reference_photo_id": reference_photo,
            "user_photo_id": user_photo,
            "analysis": analysis_example(score, summary),
            "is_demo": True,
        }
        existing = progress_repo.get_record(UUID(owner), UUID(row["record_id"]))
        if existing:
            if any(existing.get(k) != v for k, v in row.items()):
                raise ValueError("기존 월별 예시 기록이 다릅니다. 덮어쓰지 않았습니다.")
        else:
            progress_repo.insert_snapshot(row)
        records.append({"month": month, "record_id": row["record_id"], "score": score})
    return {
        "is_demo": True,
        "analysis_ran": False,
        "user_id": owner,
        "target_session_id": target,
        "records": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--export-dir", type=Path, help="오프라인 시연 DB용 fixture·사진 저장 위치")
    args = parser.parse_args()
    if args.apply and args.export_dir:
        parser.error("--apply와 --export-dir는 함께 사용할 수 없습니다.")
    for filename in ("target-reference.png", *(m[1] for m in MONTHS)):
        with Image.open(args.assets_dir / filename) as img:
            img.verify()
    if args.export_dir:
        export_fixture(args.assets_dir, args.export_dir)
        print("시연 fixture·사진을 로컬로 복사했습니다. 아직 DB에 적용하지 않았습니다.")
        return
    if not args.apply:
        print(
            json.dumps(
                {
                    "mode": "plan_only",
                    "notice": DEMO_NOTICE,
                    "months": [m[0] for m in MONTHS],
                    "scores": [m[2] for m in MONTHS],
                    "database_contacted": False,
                    "analysis_ran": False,
                },
                ensure_ascii=False,
            )
        )
        return
    print(json.dumps(seed(args.assets_dir), ensure_ascii=False))


if __name__ == "__main__":
    main()
