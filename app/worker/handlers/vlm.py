"""VLM_PART / VLM_OVERALL 핸들러 — GPU 불필요, EC2 LLM 워커에서 돈다.

━━ VLM_PART 는 잡 1개가 전 부위를 처리한다 ━━

    job(VLM_PART) 1개
      → 원본·맵 다운로드 → 오버레이 2장 생성 → 수치 계산
      → Vision 1회 호출 → 부위 수만큼 part_diagnosis 행
      → VLM_OVERALL 잡 등록

부위마다 잡을 만들지 않는 이유는 app/prompts/part_diagnosis.py 모듈 주석 참고.
"부분 실패 허용"은 그대로 지켜진다 — 호출이 아니라 **응답 파싱** 단위로
부위별 채택/실패가 갈린다 (services/vlm.py 모듈 주석).

━━ VLM_OVERALL 은 VLM_PART 가 끝난 뒤에 등록된다 ━━

종합 진단의 입력은 부위별 진단 결과다. 그래서 POST 시점이 아니라 **VLM_PART
핸들러가 성공한 직후** 등록한다. 잡 큐에 의존성 개념이 없어도 순서가 인과적으로
보장되고, "선행 잡이 끝났나" 를 폴링하며 재시도 횟수를 태우는 대기 로직이
아예 필요 없어진다.
"""

from __future__ import annotations

import asyncio
import io
import logging
from typing import Any
from uuid import UUID

from PIL import Image

from app.config import settings
from app.schemas.enums import DomainStatus, JobKind, PhotoKind, ScoreSource, VlmInputType
from app.services import (
    db,
    diagnosis_repo,
    inbody_repo,
    part_pairing,
    photo_source,
    routine_mode,
    scoring,
    segmap,
    storage,
    vlm,
)
from app.services.routine_templates import CUT_NOTICE
from app.worker import queue
from app.worker.registry import register

log = logging.getLogger("worker.vlm")


class InputNotUsableError(RuntimeError):
    """입력 자체가 진단에 못 쓸 상태 — 다시 시도해도 같다.

    비교 대상 부위가 모자란 경우가 이에 해당한다. 사진이 바뀌지 않는 한
    재시도가 결과를 바꾸지 못하므로 즉시 종결시켜 사용자가 재촬영으로
    넘어가게 한다 (worker/run.py `_is_retryable`).
    """

    retryable = False


# --------------------------------------------------------------------------- #
# 입력 준비
# --------------------------------------------------------------------------- #


def _load_side(context: dict[str, Any], kind: PhotoKind) -> tuple[bytes, bytes, list[str]]:
    """한쪽(레퍼런스 또는 사용자)의 원본 JPEG·오버레이 JPEG·칠해진 부위를 만든다.

    ⚠️ 반환하는 '칠해진 부위' 이름은 **사용자 기준**으로 통일한다. 교차 세션에서
       레퍼런스는 미러 부위를 칠하지만, 호출부가 두 목록을 교집합으로 쓰기 때문에
       좌표계가 섞이면 멀쩡한 부위가 통째로 빠진다.
    """
    photo = context["photos"][str(kind)]
    seg = context["segmentations"][str(kind)]
    parts = context["parts"]
    cross = context.get("cross_paired", False)

    # 레퍼런스만 짝을 바꿔 칠한다. 사용자 쪽은 자기 이름 그대로.
    if kind == PhotoKind.REFERENCE and cross:
        parts = [
            {**p, "class_name": part_pairing.reference_class_for(p["class_name"], True)}
            for p in parts
        ]

    # 사진은 메모리(팟 경로) 또는 Storage(종전) — photo_source 가 정한다. 맵은 저장된다.
    # ⚠️ for_vlm=True: 팟 경로에서는 **얼굴을 가린 복사본**을 받는다 (services/face_mask).
    photo_bytes = photo_source.load(photo, for_vlm=True)
    map_bytes = storage.download(seg["storage_bucket"], seg["map_path"])

    image = segmap.fit_for_vlm(Image.open(io.BytesIO(photo_bytes)).convert("RGB"))

    # ⚠️ 오버레이는 **병합된 맵**으로 칠한다 (segmap.merge_map docstring 참고).
    #    A 가 저장하는 통계·is_valid 가 병합 후 픽셀 기준이므로, 그림도 같은
    #    병합을 태워야 VLM 이 받는 그림과 수치가 같은 몸을 말한다.
    seg_map = segmap.merge_map(
        segmap.load_map(map_bytes),
        seg["label_map"],
        {p["class_name"] for p in parts},
    )

    overlay, painted = segmap.build_overlay(
        photo=image,
        seg_map=seg_map,
        parts=[(p["class_name"], p["color_hex"] or "#888888") for p in parts],
        label_map=seg["label_map"],
    )
    # 레퍼런스가 미러명으로 칠해졌으면 사용자 기준으로 되돌려 돌려준다 (위 주석 참고)
    if kind == PhotoKind.REFERENCE and cross:
        painted = [part_pairing.mirror_class(n) for n in painted]
    return segmap.encode_jpeg(image), segmap.encode_jpeg(overlay), painted


def _inbody_for(session_id: UUID) -> tuple[dict[str, Any] | None, str]:
    """진단에 쓸 인바디 1건과 그 사유.

    ⚠️ 인바디는 선행 조건이 아니다. OCR 이 아직 안 끝났어도 **기다리지 않는다** —
       사용자를 로딩 화면에 무한정 세우지 않기 위해서다. 대신 왜 없이 진행했는지를
       job.result 에 남겨 나중에 "인바디를 올렸는데 왜 반영이 안 됐지"에 답한다.
    """
    row = inbody_repo.latest_done(session_id)
    if row is not None:
        return inbody_repo.to_prompt_payload(row), "USED"

    # ⚠️ queue.all_settled() 를 쓰다가 그 함수가 제거되면서 **인바디 없는 사용자의
    #    진단이 통째로 죽었다** (AttributeError). 인바디가 있으면 위에서 반환해
    #    이 줄을 안 타므로, 조각 테스트로는 안 잡히고 전 구간 스모크에서 드러났다.
    #    find_open 은 좀비 잡을 걸러주므로 오히려 이쪽이 정확하다.
    if queue.find_open(session_id, JobKind.OCR_INBODY) is not None:
        return None, "SKIPPED_OCR_IN_PROGRESS"
    return None, "NONE"


# --------------------------------------------------------------------------- #
# VLM_PART
# --------------------------------------------------------------------------- #


def _diagnose_parts(job: dict[str, Any]) -> dict[str, Any]:
    # ⚠️ 퀵 모드(웹캠 — 세그멘테이션 없음)도 **같은 JobKind** 를 쓴다. 새 kind 는
    #    job.kind 의 DB CHECK 에 걸린다(실측 23514 — PostgREST 로는 DDL 을 못 돌린다).
    #    payload.mode 로 갈라도 워커 풀·배포 구성·좀비 회수가 전부 그대로 동작한다.
    if (job.get("payload") or {}).get("mode") == "quick":
        return _diagnose_parts_quick(job)

    session_id = UUID(str(job["session_id"]))
    context = diagnosis_repo.build_comparison_context(session_id)

    if not context["ready"]:
        raise ValueError("세그멘테이션이 아직 완료되지 않았습니다.")

    parts = context["parts"]
    if len(parts) < settings.min_comparable_parts:
        raise InputNotUsableError(
            f"비교 가능한 부위가 {len(parts)}개뿐입니다 "
            f"(최소 {settings.min_comparable_parts}개). 다시 촬영해주세요."
        )

    class_names = [p["class_name"] for p in parts]
    log.info("비교 대상 %d부위: %s", len(class_names), ", ".join(class_names))

    ref_photo, ref_overlay, ref_painted = _load_side(context, PhotoKind.REFERENCE)
    user_photo, user_overlay, user_painted = _load_side(context, PhotoKind.USER)

    # 오버레이에 실제로 칠해진 부위만 진단 대상으로 삼는다. 범례와 그림이
    # 어긋나면 VLM 이 없는 색을 찾다가 엉뚱한 부위를 지목한다.
    painted = [n for n in class_names if n in set(ref_painted) & set(user_painted)]
    if len(painted) < len(class_names):
        log.warning("맵에 없어 제외된 부위: %s", set(class_names) - set(painted))
    parts = [p for p in parts if p["class_name"] in painted]
    if len(parts) < settings.min_comparable_parts:
        raise InputNotUsableError("맵에서 비교 대상 부위를 충분히 찾지 못했습니다.")

    ref_segments_raw = context["segments"][str(PhotoKind.REFERENCE)]
    user_segments = context["segments"][str(PhotoKind.USER)]
    person_classes = context["person_classes"]
    names = [p["class_name"] for p in parts]
    cross = context.get("cross_paired", False)

    # ⚠️ 아래 계산들은 names(사용자 기준) 하나를 양쪽 공용 키로 쓴다. 그래서 레퍼런스
    #    세그먼트를 **사용자 기준 키로 재색인**해서 넘긴다 — 이렇게 해야 "사용자 왼팔"
    #    자리에 레퍼런스 오른팔 행이 들어가 공정한 비교가 된다.
    #    (좌우 대칭 지표는 자기 사진 안의 Left_/Right_ 접두사로 쌍을 찾는데, 재색인은
    #     그 쌍을 통째로 맞바꾸는 것이라 대칭값 자체는 바뀌지 않는다 — 부호만 뒤집힌다.)
    ref_segments = {
        name: ref_segments_raw[part_pairing.reference_class_for(name, cross)]
        for name in names
        if part_pairing.reference_class_for(name, cross) in ref_segments_raw
    }
    log.info("좌우 교차 짝짓기: %s", "예 (거울 매칭 촬영)" if cross else "아니오")

    metrics = segmap.compare_parts(ref_segments, user_segments, names, person_classes)
    inbody, inbody_source = _inbody_for(session_id)

    result = asyncio.run(
        vlm.diagnose_parts(
            reference_photo=ref_photo,
            reference_overlay=ref_overlay,
            user_photo=user_photo,
            user_overlay=user_overlay,
            parts=parts,
            metrics=metrics,
            reference_symmetry=segmap.symmetry(ref_segments, names, person_classes),
            user_symmetry=segmap.symmetry(user_segments, names, person_classes),
            inbody=inbody,
        )
    )

    # ref_segments 는 위에서 사용자 기준 키로 재색인됐다 — 교차 쌍이 그대로 저장된다
    rows = _to_diagnosis_rows(result, parts, ref_segments, user_segments)
    diagnosis_repo.replace_part_diagnoses(session_id, rows)

    # 부위 진단이 저장된 뒤에만 종합을 등록한다 (모듈 주석 참고).
    overall_job, created = queue.enqueue_once(session_id, JobKind.VLM_OVERALL)
    log.info("종합 진단 잡 %s (신규=%s)", overall_job["job_id"], created)

    return {
        "part_count": len(rows),
        "done": sum(1 for r in rows if r["status"] == DomainStatus.DONE),
        "failed": result["missing"],
        "inbody": inbody_source,
        "overall_job_id": str(overall_job["job_id"]),
    }


def _comparable_parts() -> list[dict[str, Any]]:
    """비교 대상 부위 마스터 (display_order 순).

    ⚠️ 세그 경로는 «두 사진 모두에서 유효한 부위»의 교집합을 쓰지만, 세그가 없는
       경로에는 그 교집합을 만들 재료가 없다. 그래서 마스터 전체를 후보로 주고
       **"볼 수 있는가"의 판단을 모델에게 맡긴다** — 못 보는 부위는 blocked_reason
       으로 돌아오고, 코드(_coerce_part)가 gap_level 을 null 로 강등한다.
       즉 «걸러내는 주체»만 픽셀에서 눈으로 바뀌고, 결과가 가는 곳은 같다.
    """
    return [p for p in db.list_body_parts() if p.get("is_comparable")]


def _diagnose_parts_quick(job: dict[str, Any]) -> dict[str, Any]:
    """부위별 진단 — **세그멘테이션 없이** 원본 2장을 VLM 이 직접 비교한다.

    세그 경로(_diagnose_parts)와 같은 것: 저장 테이블(part_diagnosis)·검증기
    (parse_part_response)·후속 종합(VLM_OVERALL)·화면. 그래서 사용자가 보는
    부위별 UX 는 두 경로가 동일하다.

    다른 것은 입력뿐이다 — 오버레이·세그 수치가 없고, «어느 부위를 볼 수 있는가»를
    모델이 이미지에서 직접 판단한다 (prompts/part_comparison.py 모듈 주석).
    """
    session_id = UUID(str(job["session_id"]))

    ref_photo = _photo_jpeg_for_vlm(session_id, PhotoKind.REFERENCE)
    user_photo = _photo_jpeg_for_vlm(session_id, PhotoKind.USER)
    if ref_photo is None or user_photo is None:
        # 근거가 사진뿐이라 재시도해도 같다 — 즉시 종결시켜 재촬영으로 보낸다.
        raise InputNotUsableError("부위별 비교에는 레퍼런스·사용자 사진이 모두 필요합니다.")

    parts = _comparable_parts()
    if len(parts) < settings.min_comparable_parts:
        raise InputNotUsableError("비교 대상 부위 마스터를 읽지 못했습니다.")

    inbody, inbody_source = _inbody_for(session_id)
    log.info("부위별 직접 비교 시작 — 후보 %d부위 · 인바디 %s", len(parts), inbody_source)

    result = asyncio.run(
        vlm.compare_parts_direct(
            reference_photo=ref_photo,
            user_photo=user_photo,
            parts=parts,
            inbody=inbody,
        )
    )

    # 세그가 없으므로 segment_id 는 양쪽 다 None 이다 (컬럼은 nullable).
    rows = _to_diagnosis_rows(result, parts, {}, {})
    diagnosis_repo.replace_part_diagnoses(session_id, rows)

    judged = [r for r in rows if r.get("gap_level")]
    log.info("부위 진단 저장 %d행 (등급 있는 부위 %d개)", len(rows), len(judged))

    # 부위 진단이 저장된 뒤에만 종합을 등록한다 (모듈 주석 참고).
    overall_job, created = queue.enqueue_once(session_id, JobKind.VLM_OVERALL)
    log.info("종합 진단 잡 %s (신규=%s)", overall_job["job_id"], created)

    return {
        "mode": "quick",
        "part_count": len(rows),
        "done": sum(1 for r in rows if r["status"] == DomainStatus.DONE),
        "judged": len(judged),
        "failed": result["missing"],
        "inbody": inbody_source,
        "overall_job_id": str(overall_job["job_id"]),
    }


def _call_meta(raw: dict[str, Any]) -> dict[str, Any]:
    """호출 식별 정보만 뽑는다. ⚠️ 프롬프트 전문·API 키는 절대 넣지 않는다."""
    return {
        "id": raw.get("id"),
        "model": raw.get("model"),
        "usage": raw.get("usage"),
        "created": raw.get("created"),
    }


def _to_diagnosis_rows(
    result: dict[str, Any],
    parts: list[dict[str, Any]],
    ref_segments: dict[str, Any],
    user_segments: dict[str, Any],
) -> list[dict[str, Any]]:
    """검증 결과 → part_diagnosis 행. 못 쓴 부위는 FAILED 행으로 남긴다.

    ⚠️ raw_response 에는 **그 부위의 응답 항목 + 호출 메타데이터**를 넣는다.
       한 번의 호출이 전 부위를 처리하므로 전체 응답을 부위마다 복사하면 같은
       blob 이 부위 수만큼 중복된다. 항목 원문이 남아 있으면 프롬프트 튜닝의
       재현 목적(work-b.md §6)은 그대로 달성된다.
    """
    meta = _call_meta(result.get("raw_response") or {})
    # 어느 프롬프트 버전으로 만든 결과인가 (prompt_store.compose 태그). mock 이면 None.
    prompt_version = result.get("prompt_version")
    by_name = {p["class_name"]: p for p in parts}
    rows: list[dict[str, Any]] = []

    def ids(name: str) -> dict[str, Any]:
        return {
            "reference_segment_id": (ref_segments.get(name) or {}).get("segment_id"),
            "user_segment_id": (user_segments.get(name) or {}).get("segment_id"),
        }

    for item in result["results"]:
        name = item["class_name"]
        blocked = item["blocked_reason"]
        rows.append(
            {
                "class_name": name,
                **ids(name),
                "vlm_input_type": str(VlmInputType.HIGHLIGHT),
                "differences": item["differences"],
                # 판단 불가인데 설명이 비어 있으면 화면에 빈칸이 뜬다. 사용자는
                # "왜 이 부위만 결과가 없지"를 알 수 있어야 한다.
                "assessment": item["assessment"]
                or (f"이 부위는 판단하지 못했습니다: {blocked}" if blocked else None),
                "gap_level": item["gap_level"],
                "priority": item["priority"],
                "confidence": item["confidence"],
                # ⚠️ blocked_reason 은 part_diagnosis 에 컬럼이 없다(스키마 §9).
                #    스키마를 늘리는 대신 item 원문에 남겨 F09 가 여기서 되읽는다.
                "raw_response": {"item": item, "call": meta},
                "prompt_version": prompt_version,
                "status": str(DomainStatus.DONE),
            }
        )

    for name in result["missing"]:
        if name not in by_name:
            continue
        rows.append(
            {
                "class_name": name,
                **ids(name),
                "vlm_input_type": str(VlmInputType.HIGHLIGHT),
                "assessment": "이 부위는 진단 결과를 받지 못했습니다.",
                "raw_response": {"item": None, "call": meta},
                "prompt_version": prompt_version,
                "status": str(DomainStatus.FAILED),
            }
        )

    return rows


# --------------------------------------------------------------------------- #
# VLM_OVERALL
# --------------------------------------------------------------------------- #


def _excluded_parts(session_id: UUID, diagnosed: set[str]) -> list[str]:
    """비교 대상 마스터에는 있는데 **진단 행조차 없는** 부위.

    미검출(사진에 안 잡힘)이나 교집합 탈락(한쪽만 유효)으로 F08 에 들어가지도
    못한 부위들이다. F09 에 알려주지 않으면 LLM 이 본 적 없는 부위를 근거로
    쓴다 — 실연동에서 "하체 균형이 좋습니다"가 나왔는데 하체는 검출조차
    안 된 상태였다 (A 발견).

    ⚠️ 한글 이름을 괄호로 붙여 준다. cautions 는 사용자에게 그대로 보이는
       문장인데, 영문 코드만 주면 "Left_Lower_Leg는 확인할 수 없었습니다"가
       화면에 그대로 떴다 (실측 2026-08-15). F09 프롬프트가 괄호 안 이름을
       쓰라고 지시한다.
    """
    try:
        rows = (
            db.get_client()
            .table("body_part")
            .select("class_name,name_ko")
            .eq("is_comparable", True)
            .order("display_order")
            .execute()
            .data
        )
    except Exception:  # noqa: BLE001 — 부가 정보다. 실패해도 진단은 진행한다.
        log.warning("비교 대상 마스터를 읽지 못해 excluded 를 생략합니다.")
        return []
    return [
        f"{r['class_name']}({r['name_ko']})" if r.get("name_ko") else r["class_name"]
        for r in rows
        if r["class_name"] not in diagnosed
    ]


def _for_overall(row: dict[str, Any]) -> dict[str, Any]:
    """part_diagnosis 행 → F09 프롬프트 입력.

    ⚠️ blocked_reason 은 컬럼이 아니라 raw_response.item 에 있다(_to_diagnosis_rows).
       되읽지 않으면 판단 불가 부위가 "격차 미상"으로 섞여 들어가 점수를 왜곡한다.
    """
    item = (row.get("raw_response") or {}).get("item") or {}
    return {
        "class_name": row["class_name"],
        "gap_level": row.get("gap_level"),
        "priority": row.get("priority"),
        "confidence": row.get("confidence"),
        "assessment": row.get("assessment"),
        "differences": row.get("differences") or [],
        "blocked_reason": item.get("blocked_reason"),
    }


#: 부위가 비교에서 빠지거나 흐릿해진 사유 → 사용자·심사위원이 읽는 문장.
_LIMIT_MESSAGE = {
    "TOO_SMALL": "{name}: 옷에 가려 외곽선이 충분히 드러나지 않았습니다",
    "TOO_SMALL_RATIO": "{name}: 사진에서 너무 작게 잡혀 형태를 비교하기 어렵습니다",
    "TRUNCATED": "{name}: 화면에서 잘려 전체 형태를 확인할 수 없습니다",
    "NOT_DETECTED": "{name}: 사진에서 부위가 검출되지 않았습니다",
    "NOT_COMPARABLE": "{name}: 비교 대상 부위가 아닙니다",
    "MOSTLY_CLOTHING": "{name}: 대부분 옷에 가려져 있어 비교에서 뺐습니다",
}


def _comparison_limitations(rows: list[dict[str, Any]], session_id: UUID) -> list[str]:
    """이번 비교에서 **무엇을 못 봤는지**를 데이터에서 만든다.

    두 종류를 합친다:
      1. 진단은 됐지만 판단 불가로 끝난 부위 (gap_level 이 null)
      2. 아예 비교 대상에 못 든 부위 (한쪽에서만 유효하거나 미검출)

    ⚠️ LLM 에게 만들게 하지 않는다. "왜 이 부위는 비교를 못 했나"는 DB 가 아는
       사실이고, 문장으로 지어내면 근거가 그 문장뿐이 된다.
    """
    master = {row["class_name"]: row for row in db.list_body_parts()}
    out: list[str] = []

    for row in rows:
        if row.get("gap_level"):
            continue
        name = master.get(row["class_name"], {}).get("name_ko") or row["class_name"]
        out.append(f"{name}: 사진에서 형태를 확인하지 못해 비교하지 않았습니다")

    context = diagnosis_repo.build_comparison_context(session_id)
    diagnosed = {r["class_name"] for r in rows}
    for item in context.get("excluded") or []:
        if item["class_name"] in diagnosed:
            continue  # 카드가 있으면 그쪽이 사유를 이미 말한다
        template = _LIMIT_MESSAGE.get(item.get("reason") or "", "{name}: 비교하지 못했습니다")
        out.append(template.format(name=item.get("name_ko") or item["class_name"]))

    return out


#: 실루엣 서술에 쓸 묶음. 부위 9개를 그대로 주면 모델이 무엇이 큰지 못 고른다.
_SHARE_GROUPS = {
    "몸통": ("Torso",),
    "팔": ("Left_Upper_Arm", "Left_Lower_Arm", "Right_Upper_Arm", "Right_Lower_Arm"),
    "하체": ("Left_Upper_Leg", "Left_Lower_Leg", "Right_Upper_Leg", "Right_Lower_Leg"),
}


def _body_shares(session_id: UUID) -> dict[str, Any]:
    """상체·하체 면적 비중을 묶어서 낸다 — **실루엣 서술의 방향을 고정하려고.**

    ⚠️ 이게 없으면 모델이 방향을 뒤집는다. 실측(2026-08-18): 몸통 +13%,
       하체 −2% 인데 "하체 비중이 더 높게 나타납니다" 라고 썼다.
       눈으로만 보면 어느 쪽이 더 큰지 헷갈리므로 숫자로 못 박는다.

    ⚠️ 분모는 «비교 대상 부위 전체»다 (segmap.compare_parts 규칙). 촬영 거리·
       해상도가 상쇄되므로 두 사진을 그대로 견줄 수 있다.
    """
    context = diagnosis_repo.build_comparison_context(session_id)
    if not context["ready"] or not context["parts"]:
        return {}
    names = [p["class_name"] for p in context["parts"]]
    metrics = segmap.compare_parts(
        context["segments"][str(PhotoKind.REFERENCE)],
        context["segments"][str(PhotoKind.USER)],
        names,
        context["person_classes"],
    )
    rows = metrics.get("parts") or {}

    out: dict[str, Any] = {}
    for label, members in _SHARE_GROUPS.items():
        present = [m for m in members if m in rows]
        if not present:
            continue
        ref = sum(rows[m]["reference"]["area_share"] for m in present)
        usr = sum(rows[m]["user"]["area_share"] for m in present)
        if ref <= 0:
            continue
        out[label] = {"reference": ref, "user": usr, "delta": (usr - ref) / ref * 100}
    return out


def _photo_jpeg_for_vlm(session_id: UUID, kind: PhotoKind) -> bytes | None:
    """원본 사진을 VLM 전송 크기로. 없으면 None.

    ⚠️ 세그멘테이션 경로(_load_side)를 쓰지 않는다 — 저긴 segmentation 행과
       라벨 맵이 필수다. 퀵은 photo 행만으로 산다. 리사이즈는 같은 헬퍼
       (segmap.fit_for_vlm)를 태워 두 모드가 같은 화질 규칙을 갖게 한다.
    """
    photo = db.get_photo(session_id, kind)
    if photo is None:
        return None
    raw = photo_source.load(photo, for_vlm=True)  # 팟 경로: 얼굴을 가린 복사본
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img = segmap.fit_for_vlm(img)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _diagnose_overall(job: dict[str, Any]) -> dict[str, Any]:
    """종합 진단 — **세그 유무와 무관하게 이 한 경로**를 탄다 (2026-08-20).

    입력이 part_diagnosis 행 + 사진 2장뿐이라 세그멘테이션을 요구하지 않는다.
    그래서 웹캠 경로도 부위 진단만 만들어 놓으면(_diagnose_parts_quick) 점수·
    우선순위·개선 방향이 전부 사진 경로와 **같은 규칙**으로 계산된다.

    ⚠️ 종전에는 여기서 payload.mode=="quick" 을 보고 전체 형태만 비교하는 별도
       경로로 갈라졌다. 그 경로는 부위 카드·점수·우선순위가 전부 없어서 화면이
       "부위별 진단이 없는 반쪽 결과"를 보여줬다 — 웹캠으로 들어온 사용자만
       다른 서비스를 쓰는 셈이었다. 부위 진단을 세그 없이 만들 수 있게 되면서
       (prompts/part_comparison.py) 그 분기가 필요 없어져 통합했다.
    """
    session_id = UUID(str(job["session_id"]))
    rows = diagnosis_repo.list_part_diagnoses(session_id)
    if not rows:
        raise ValueError("부위별 진단이 없습니다. 분석을 다시 시작해주세요.")

    done = [r for r in rows if r["status"] == DomainStatus.DONE]
    failed = [r["class_name"] for r in rows if r["status"] == DomainStatus.FAILED]

    if not done:
        # 전 부위가 실패했다. 종합할 재료가 없으므로 FAILED 를 남기고 끝낸다 —
        # 여기서 억지로 요약을 만들면 근거 없는 문장이 화면에 뜬다.
        diagnosis_repo.upsert_overall(
            session_id,
            # ⚠️ 실패해도 RULE 이다. 이 시스템에 VLM 이 점수를 내는 경로는 없다 —
            #    성공은 RULE, 실패는 VLM 이면 "실패했을 때만 AI가 점수를 냈다"는
            #    읽을 수 없는 기록이 남는다.
            {"status": str(DomainStatus.FAILED), "score_source": str(ScoreSource.RULE)},
        )
        raise ValueError("모든 부위의 진단이 실패해 종합할 수 없습니다.")

    inbody, inbody_source = _inbody_for(session_id)
    overall_input = [_for_overall(r) for r in done]

    # ── 원본 두 장을 종합에도 넣는다 (2026-08-17) ──────────────────────────────
    # 부위 9개를 각각 정확히 봐도 "상체는 가까운데 하체가 얇다" 같은 **부위 사이의
    # 관계**는 어느 카드에도 안 나온다. 등급의 합계에는 비율이 없기 때문이다.
    #
    # ⚠️ 전처리는 F08 과 **같은 헬퍼**(_load_side → segmap.fit_for_vlm)를 쓴다.
    #    여기서 따로 리사이즈하면 두 호출이 다른 그림을 보게 되고, 그 차이는
    #    "왜 부위 진단과 종합이 다른 말을 하지?"로 나타난다.
    # ⚠️ 사진을 못 구해도 종합을 실패시키지 않는다. 부위 진단은 멀쩡한데 요약만
    #    비는 상태가 더 나쁘다 — 텍스트 전용으로 되돌아간다(폴백).
    # ⚠️ 세그가 없는 경로(웹캠)도 여기로 온다. 그때는 _load_side 를 쓸 수 없으므로
    #    (세그 행·라벨 맵이 필수) **원본 사진으로 되돌아간다** — 리사이즈는 같은
    #    헬퍼(segmap.fit_for_vlm)를 태우므로 두 경로가 같은 화질 규칙을 갖는다.
    #    사진을 아예 못 구했을 때만 텍스트 전용이다.
    ref_photo = user_photo = None
    try:
        context = diagnosis_repo.build_comparison_context(session_id)
        if context["ready"]:
            ref_photo, _, _ = _load_side(context, PhotoKind.REFERENCE)
            user_photo, _, _ = _load_side(context, PhotoKind.USER)
        else:
            ref_photo = _photo_jpeg_for_vlm(session_id, PhotoKind.REFERENCE)
            user_photo = _photo_jpeg_for_vlm(session_id, PhotoKind.USER)
    except Exception:  # noqa: BLE001
        log.warning(
            "종합 진단용 사진을 준비하지 못했습니다 — 텍스트 전용으로 진행합니다", exc_info=True
        )

    log.info("종합 진단 입력: 사진 %s", "2장" if ref_photo and user_photo else "없음(폴백)")

    # 점수는 코드가 계산한다 (score_source=RULE). VLM 은 격차 "판정"까지만 하고
    # 판정→점수 합산은 규칙이다 — "68점이 왜 68점인가"에 공식으로 답하기 위해서.
    # 근거·공식은 app/services/scoring.py 모듈 docstring.
    scored = scoring.compute_similarity(overall_input)
    score = scored["score"] if scored else None

    # ⚠️ 우선순위도 **코드가 정한다** (2026-08-17). 종전에는 VLM 이 priority_parts 를
    #    보내고 코드는 이름만 검증했다. 그런데 이 목록은 화면 문구로만 쓰이는 게
    #    아니라 루틴의 볼륨 가중 대상이 된다 — LLM 이 정하면 같은 진단에서 매번 다른
    #    부위가 보강되고 "왜 이 부위인가"에 답할 근거가 남지 않는다.
    priority_parts, priority_rationale = scoring.rank_priority(overall_input)
    log.info("우선 부위(규칙): %s", priority_rationale)

    # ⚠️ 비교 한계도 **규칙으로** 만든다. 어느 부위가 왜 빠졌는지는 DB 가 알고 있다 —
    #    LLM 에게 물으면 그럴듯한 문장이 나오지만 근거는 그 문장뿐이다.
    #    심사에서 "왜 이 부위는 비교를 못 했나"에 데이터로 답하기 위한 필드다.
    limitations = _comparison_limitations(rows, session_id)

    # ── 개선 방향도 **규칙이 정한다** (2026-08-17) ────────────────────────────
    # ⚠️ decide_mode 는 인바디만 받는 순수 함수이고 "같은 인바디면 항상 같은 결과"라고
    #    docstring 이 보증한다. ROUTINE_GEN 이 나중에 다시 호출해도 같은 값이 나오므로
    #    루틴 로직은 건드리지 않는다 — 여기서는 **설명에 쓸 근거**를 미리 얻는 것뿐이다.
    # ⚠️ "감량이 먼저인가 근력이 먼저인가"는 체성분 판단이라 사진으로 할 수 없다.
    #    이미 체지방률로 판정하는 규칙이 있으므로 그 결과를 승계한다.
    # _inbody_for returns the nested prompt payload; mode selection consumes
    # the same flat body measurements as ROUTINE_GEN.
    mode_info = routine_mode.decide_mode(inbody.get("body") if inbody is not None else None)
    direction = scoring.decide_direction(
        mode_info, overall_input, blocked_count=len(rows) - len(done)
    )
    cut_notice = CUT_NOTICE if str(mode_info.get("mode")) == "CUT" else None
    shares = _body_shares(session_id)
    log.info(
        "개선 방향(규칙): %s · 모드 %s(%s)",
        direction["priority"],
        direction["mode"],
        direction["mode_basis"],
    )

    result = asyncio.run(
        vlm.diagnose_overall(
            results=overall_input,
            failed=failed,
            inbody=inbody,
            score=score,
            # 검출조차 안 된 비교 대상 — 없으면 LLM 이 본 적 없는 부위를 칭찬한다.
            excluded=_excluded_parts(session_id, {r["class_name"] for r in rows}),
            reference_photo=ref_photo,
            user_photo=user_photo,
            priority_parts=priority_parts,
            direction=direction,
            cut_notice=cut_notice,
            shares=shares,
        )
    )

    diagnosis_repo.upsert_overall(
        session_id,
        {
            "similarity_score": score,
            "score_source": str(ScoreSource.RULE),
            "score_rationale": scored["rationale"] if scored else None,
            "summary": result["summary"],
            # ⚠️ VLM 이 보낸 값이 아니라 규칙이 정한 값이다 (위 rank_priority).
            "priority_parts": priority_parts,
            "strengths": result["strengths"],
            "cautions": result["cautions"],
            "prompt_version": result.get("prompt_version"),
            # breakdown 을 함께 박제 — 심사·디버깅 때 "이 점수가 어떻게 나왔나"를
            # 부위 단위까지 재구성할 수 있다.
            "raw_response": {
                "llm": result.get("raw_response"),
                "score_breakdown": scored["breakdown"] if scored else None,
                # 심사·디버깅용 — "왜 이 부위가 우선인가"에 공식으로 답한다.
                "priority_rationale": priority_rationale,
                # ⚠️ 전용 컬럼이 아니라 여기 담는다. 컬럼을 만들려면 DDL 이 필요한데
                #    이 코드에서 실행할 경로가 없다 (PostgREST 는 CRUD 만, 접속
                #    문자열도 없다). 마이그레이션 파일은 db/migrations 에 두었고,
                #    적용하면 그때 컬럼으로 승격하면 된다 — 읽는 쪽(routes/analysis)
                #    한 곳만 바꾸면 되도록 키 이름을 컬럼명과 같게 맞춰둔다.
                "silhouette": result.get("silhouette"),
                "key_differences": result.get("key_differences") or [],
                "confidence": result.get("confidence"),
                "comparison_limitations": limitations,
                # ── 전체 프로필 · 방향 · 전략 (2026-08-17) ──
                # ⚠️ priority·mode·mode_reason 은 **규칙 값**이다. LLM 이 보낸 게 아니다.
                "user_profile": result.get("user_profile"),
                "reference_profile": result.get("reference_profile"),
                "realistic_direction": {
                    "priority": direction["priority"],
                    "reason": direction["reason"],
                    "summary": result.get("direction_summary"),
                },
                "exercise_strategy": {
                    "mode": direction["mode"],
                    "mode_basis": direction["mode_basis"],
                    "mode_reason": direction["mode_reason"],
                    "focus": result.get("strategy_focus") or [],
                    "next_cycle": result.get("next_cycle"),
                },
            },
            "status": str(DomainStatus.DONE),
        },
    )

    return {
        "similarity_score": score,
        "judged": len(done),
        "failed": len(failed),
        "inbody": inbody_source,
        # 잡 결과에 남겨 "이번 종합이 사진을 봤는가"를 나중에 되짚을 수 있게 한다.
        "photos": "2" if ref_photo and user_photo else "0",
        "direction": direction["priority"],
        "mode": direction["mode"],
        "confidence": result.get("confidence"),
    }


register(JobKind.VLM_PART, _diagnose_parts)
register(JobKind.VLM_OVERALL, _diagnose_overall)
