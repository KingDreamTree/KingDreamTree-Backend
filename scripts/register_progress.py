"""Snapshot an ALREADY completed analysis. Default is read-only; never run inference.

Run as `python -m scripts.register_progress --help` from the backend root.
No fabricated scores, session archival, routine changes, or photo uploads.
"""

import argparse
import asyncio
import hashlib
from datetime import date
from uuid import UUID

from app.config import settings
from app.routes.analysis import get_analysis
from app.services import db, progress_repo, storage


def build_snapshot(
    target: dict,
    source: dict,
    target_photo: dict,
    reference: dict,
    user_photo: dict,
    result: dict,
    measured_at: date,
    is_demo: bool,
    target_bytes: bytes,
    reference_bytes: bytes,
) -> dict:
    """Pure validation; never recalculate a score or rewrite recommendations."""
    if str(target["user_id"]) != str(source["user_id"]):
        raise ValueError("목표와 분석은 같은 계정의 기록이어야 합니다.")
    if str(target_photo["session_id"]) != str(target["session_id"]):
        raise ValueError("목표 사진의 세션이 일치하지 않습니다.")
    if any(str(p["session_id"]) != str(source["session_id"]) for p in (reference, user_photo)):
        raise ValueError("분석 사진의 세션이 일치하지 않습니다.")
    if not target_bytes or not reference_bytes or target_bytes != reference_bytes:
        raise ValueError("매월 동일한 목표 사진을 사용해야 합니다. 저장된 목표 사진이 다릅니다.")
    if not result.get("overall") or result["overall"].get("status") != "DONE":
        raise ValueError("기존 백엔드에서 분석을 완료한 뒤 등록해주세요.")
    score = result["overall"].get("similarity_score")
    if score is not None and (isinstance(score, bool) or not 0 <= score <= 100):
        raise ValueError("저장된 유사도 점수가 올바르지 않습니다.")
    return {
        "user_id": str(source["user_id"]),
        "target_session_id": str(target["session_id"]),
        "analysis_session_id": str(source["session_id"]),
        "measured_at": measured_at.isoformat(),
        "reference_sha256": hashlib.sha256(target_bytes).hexdigest(),
        "reference_photo_id": str(reference["photo_id"]),
        "user_photo_id": str(user_photo["photo_id"]),
        "analysis": result,
        "is_demo": is_demo,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target-session-id", type=UUID, required=True)
    parser.add_argument("--session-id", type=UUID, required=True)
    parser.add_argument("--measured-at", type=date.fromisoformat, required=True)
    parser.add_argument("--demo", action="store_true", help="AI 생성 사진 등 시연 자료 표시")
    parser.add_argument(
        "--apply", action="store_true", help="검증 후 기록 1건 INSERT. 생략하면 조회만"
    )
    args = parser.parse_args()
    target, source = db.get_session(args.target_session_id), db.get_session(args.session_id)
    if not target or not source:
        parser.error("목표 세션 또는 분석 세션이 없습니다.")
    if str(target["user_id"]) != str(source["user_id"]):
        parser.error("다른 계정의 기록은 연결할 수 없습니다.")
    target_photo = db.get_photo(args.target_session_id, "REFERENCE")
    reference = db.get_photo(args.session_id, "REFERENCE")
    own = db.get_photo(args.session_id, "USER")
    if not all(p and p.get("storage_path") for p in (target_photo, reference, own)):
        parser.error("목표와 사용자 사진이 Storage에 저장되어 있어야 합니다.")
    result = await get_analysis(source)
    row = build_snapshot(
        target,
        source,
        target_photo,
        reference,
        own,
        result.model_dump(mode="json"),
        args.measured_at,
        args.demo,
        storage.download(target_photo["storage_bucket"], target_photo["storage_path"]),
        storage.download(reference["storage_bucket"], reference["storage_path"]),
    )
    records = progress_repo.list_records(UUID(source["user_id"]), args.target_session_id)
    if any(r["reference_sha256"] != row["reference_sha256"] for r in records):
        parser.error("이미 등록된 목표 사진이 변경되었습니다. 다른 목표로 기록을 분리해주세요.")
    if any(
        str(r["measured_at"])[:7] == row["measured_at"][:7]
        or r["analysis_session_id"] == row["analysis_session_id"]
        for r in records
    ):
        parser.error("같은 달 또는 같은 분석이 이미 등록되어 있습니다. 덮어쓰지 않았습니다.")
    print(
        f"검증 완료: {args.measured_at:%Y-%m}, 기존 분석 점수 {row['analysis']['overall']['similarity_score']}"
    )
    if not args.apply:
        print("조회만 수행했습니다. 저장하려면 분리된 DB 설정을 확인한 뒤 --apply를 사용하세요.")
        return
    # User requested an isolated demo: this tool cannot write to a shared Supabase project.
    from urllib.parse import urlparse

    if urlparse(settings.supabase_url).hostname not in ("localhost", "127.0.0.1", "::1"):
        parser.error(
            "현재 시연 도구는 로컬 Supabase에서만 저장합니다. 공유 DB는 변경하지 않습니다."
        )
    progress_repo.insert_snapshot(row)
    print("월별 분석 기록 1건을 저장했습니다. 기존 세션과 루틴은 변경하지 않았습니다.")


if __name__ == "__main__":
    asyncio.run(main())
