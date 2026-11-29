"""Monthly history reads only. Existing analysis and routine APIs keep their behavior."""

import logging
from uuid import UUID

from fastapi import APIRouter

from app.deps import UserId
from app.errors import ApiError, not_found
from app.schemas.error import ErrorResponse
from app.schemas.progress import ProgressDetail, ProgressHistory, ProgressRecord
from app.services import db, progress_repo

log = logging.getLogger(__name__)
router = APIRouter(tags=["progress"])
ERRORS = {
    404: {"model": ErrorResponse, "description": "본인 소유 기록 또는 목표를 찾을 수 없음"},
    503: {"model": ErrorResponse, "description": "변화 기록 저장소를 조회할 수 없음"},
}


def unavailable() -> ApiError:
    return ApiError(
        503, "PROGRESS_UNAVAILABLE", "변화 기록을 불러오지 못했어요. 잠시 후 다시 확인해주세요."
    )


def record_fields(row: dict, links: dict) -> dict:
    overall = row["analysis"].get("overall") or {}
    return {
        "record_id": row["record_id"],
        "target_session_id": row["target_session_id"],
        "analysis_session_id": row["analysis_session_id"],
        "measured_at": row["measured_at"],
        "similarity_score": overall.get("similarity_score"),
        "score_source": overall.get("score_source") or "RULE",
        "summary": overall.get("summary"),
        "is_demo": row["is_demo"],
        "user_photo": links.get(str(row.get("user_photo_id"))),
    }


@router.get(
    "/progress",
    response_model=ProgressHistory,
    responses=ERRORS,
    summary="동일 목표 기준 월별 점수·총평 기록 (최신 120개월)",
)
def history(user_id: UserId, target_session_id: UUID | None = None) -> ProgressHistory:
    """목표를 생략하면 가장 최근 기록의 목표를 선택한다. 다른 목표끼리는 합산하지 않는다."""
    try:
        target = (
            str(target_session_id) if target_session_id else progress_repo.latest_target(user_id)
        )
        if target is None:
            return ProgressHistory()
        owned = db.get_session(UUID(target))
        if not owned or str(owned["user_id"]) != str(user_id):
            raise not_found("목표")
        rows = progress_repo.list_records(user_id, UUID(target))
    except ApiError:
        raise
    except Exception:
        log.exception("Monthly history read failed")
        raise unavailable() from None
    links = progress_repo.photo_links(
        [str(r["user_photo_id"]) for r in rows if r.get("user_photo_id")]
    )
    return ProgressHistory(
        target_session_id=target,
        items=[ProgressRecord(**record_fields(row, links)) for row in rows],
    )


@router.get(
    "/progress/{record_id}",
    response_model=ProgressDetail,
    responses=ERRORS,
    summary="저장된 월별 분석 결과·점수·사진 조회",
)
def detail(record_id: UUID, user_id: UserId) -> ProgressDetail:
    """현재 활성 세션을 변경하지 않고 저장 당시의 결과를 읽는다. 조회 시 AI를 호출하지 않는다."""
    try:
        row = progress_repo.get_record(user_id, record_id)
    except Exception:
        log.exception("Monthly record read failed")
        raise unavailable() from None
    if row is None:
        raise not_found("변화 기록")
    links = progress_repo.photo_links(
        [str(row[key]) for key in ("reference_photo_id", "user_photo_id") if row.get(key)]
    )
    return ProgressDetail(
        **record_fields(row, links),
        reference_photo=links.get(str(row.get("reference_photo_id"))),
        analysis=row["analysis"],
    )
