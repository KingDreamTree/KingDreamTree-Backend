"""App feedback regressions; synthetic data and mocked external services only."""

import copy
import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.routes import coach_chat as coach_routes
from app.routes.routines import _day_dto
from app.schemas.coach import CoachApplyRequest, CoachChatResponse
from app.services import coach_chat, contraindication, inbody_repo, routine_mode
from app.worker.handlers import vlm as handler


class OverallInbodyTests(unittest.TestCase):
    def test_overall_uses_same_measurements_as_routine(self):
        cases = [
            None,
            {"gender": "MALE", "body_fat_percentage": 20.0},
            {"gender": "MALE", "body_fat_percentage": 30.0},
            {"gender": "FEMALE", "body_fat_percentage": 30.0},
            {"gender": "MALE", "body_fat_mass": 21, "weight": 70},
            {"gender": "MALE", "bmi": 27.0},
        ]
        for body in cases:
            with self.subTest(body=body), ExitStack() as stack:
                row = None if body is None else {"inbody_id": str(uuid4()), **body}
                stack.enter_context(patch.object(inbody_repo, "latest_done", return_value=row))
                stack.enter_context(patch.object(inbody_repo, "list_segments", return_value=[]))
                stack.enter_context(patch.object(handler.queue, "find_open", return_value=None))
                stack.enter_context(
                    patch.object(
                        handler.diagnosis_repo,
                        "list_part_diagnoses",
                        return_value=[{"status": "DONE", "class_name": "Torso"}],
                    )
                )
                stack.enter_context(patch.object(handler, "_for_overall", return_value={}))
                stack.enter_context(
                    patch.object(
                        handler.diagnosis_repo,
                        "build_comparison_context",
                        return_value={"ready": False},
                    )
                )
                for name, value in [
                    ("_photo_jpeg_for_vlm", None),
                    ("_body_shares", None),
                    ("_excluded_parts", []),
                    ("_comparison_limitations", []),
                ]:
                    stack.enter_context(patch.object(handler, name, return_value=value))
                stack.enter_context(
                    patch.object(handler.scoring, "compute_similarity", return_value=None)
                )
                stack.enter_context(
                    patch.object(handler.scoring, "rank_priority", return_value=([], []))
                )
                saved = stack.enter_context(patch.object(handler.diagnosis_repo, "upsert_overall"))
                diagnose = stack.enter_context(
                    patch.object(
                        handler.vlm,
                        "diagnose_overall",
                        new=AsyncMock(
                            return_value={"summary": "synthetic", "strengths": [], "cautions": []}
                        ),
                    )
                )
                handler._diagnose_overall({"session_id": str(uuid4())})
                expected = routine_mode.decide_mode(body)
                supplied = diagnose.call_args.kwargs
                for key, expected_key in [
                    ("mode", "mode"),
                    ("mode_basis", "basis"),
                    ("mode_reason", "reason"),
                ]:
                    self.assertEqual(supplied["direction"][key], expected[expected_key])
                if body is not None:
                    self.assertEqual(supplied["inbody"]["body"], body)
                else:
                    self.assertIsNone(supplied["inbody"])
                strategy = saved.call_args.args[1]["raw_response"]["exercise_strategy"]
                self.assertEqual(strategy["mode_reason"], expected["reason"])


def response(text="", *calls):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=text,
                    tool_calls=[
                        SimpleNamespace(
                            id=f"call-{uuid4()}",
                            function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                        )
                        for name, args in calls
                    ],
                )
            )
        ]
    )


class CoachRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.day = {
            "day_order": 1,
            "title": "등",
            "exercises": [
                {
                    "name": "기존 로우",
                    "exercise_ref": "old",
                    "muscle_group": "등",
                    "sets": 3,
                    "reps": 10,
                }
            ],
        }
        self.candidates = {
            "등": [{"exercise_ref": "valid", "name_ko": "대체 로우", "name_en": "row"}]
        }
        self.bad = {
            "day_order": 1,
            "old_exercise_name": "기존 로우",
            "new_exercise_ref": "invalid",
            "reason": "후보 목록 밖 운동이 거부되어 대체",
        }
        self.good = {**self.bad, "new_exercise_ref": "valid"}
        self.final = {"summary": "기존 로우 후보 검증 실패를 처리했습니다", "changes": []}
        self.leak = "죄송합니다, 거부된 운동은 후보 목록에 없습니다."

    async def run_turn(self, replies, messages=None, restrictions=None):
        snapshots = []
        iterator = iter(replies)

        async def create(**kwargs):
            snapshots.append(copy.deepcopy(kwargs["messages"]))
            return next(iterator)

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with (
            patch("openai.AsyncOpenAI", return_value=client),
            patch.object(coach_chat.settings, "use_mock", False),
            patch.object(coach_chat.prompt_store, "get", return_value=("Synthetic base prompt", 1)),
            patch.object(coach_chat, "_candidates_by_group", return_value=self.candidates),
        ):
            result = await coach_chat.chat_turn(
                messages=messages or [{"role": "user", "content": "부드러운 동작으로 바꿔주세요"}],
                day=self.day,
                days=[self.day],
                contraindications=restrictions or [],
                catalog=self.candidates["등"],
            )
        self.assertIn("후보 목록", snapshots[0][1]["content"])
        return result, snapshots

    def assert_no_internal_bubbles(self, result):
        visible = [result["reply"]] + [
            m.get("content", "") for m in result["messages"] if m["role"] == "assistant"
        ]
        if result["finalized"]:
            visible.append(json.dumps(result["finalized"], ensure_ascii=False))
        visible.append(json.dumps(result["tool_events"], ensure_ascii=False))
        for text in visible:
            self.assertNotIn("후보", text)
            self.assertNotIn("거부", text)
            self.assertNotIn("invalid", text)

    async def test_retry_success_only_exposes_validated_proposal(self):
        result, snapshots = await self.run_turn(
            [
                response(self.leak, ("replace_exercise", self.bad)),
                response(self.leak),  # Model explains failure instead of retrying.
                response(self.leak, ("replace_exercise", self.good)),
                response(self.leak, ("finalize_revision", self.final)),
            ]
        )
        self.assertEqual(len(snapshots), 4)
        self.assertIn("대체 로우", result["reply"])
        self.assertEqual(len(result["tool_events"]), 1)
        effective, saved_card = coach_chat.collect_tool_calls(
            result["messages"], [self.day], self.candidates
        )
        self.assertEqual([e["args"]["new_exercise_ref"] for e in effective], ["valid"])
        self.assertEqual(saved_card["summary"], result["finalized"]["summary"])
        self.assertNotIn("후보", json.dumps(saved_card, ensure_ascii=False))
        self.assert_no_internal_bubbles(result)

    async def test_exhausted_retries_never_claim_a_change(self):
        result, snapshots = await self.run_turn(
            [response(self.leak, ("replace_exercise", self.bad)) for _ in range(3)]
        )
        self.assertEqual(len(snapshots), 3)
        self.assertEqual(result["tool_events"], [])
        self.assertIsNone(result["finalized"])
        self.assertIn("만들지 못했어요", result["reply"])
        self.assert_no_internal_bubbles(result)

    async def test_last_turn_failure_card_keeps_warning_and_no_replacement(self):
        messages = [{"role": "user", "content": "불편해요"} for _ in range(8)]
        result, _ = await self.run_turn(
            [
                response(
                    self.leak,
                    (
                        "flag_contraindication",
                        {"body_part": "무릎", "severity": "WARN", "reason": "불편함"},
                    ),
                    ("replace_exercise", self.bad),
                ),
                response(self.leak, ("replace_exercise", self.bad)),
                response(self.leak, ("replace_exercise", self.bad)),
                response(self.leak, ("finalize_revision", self.final)),
            ],
            messages,
        )
        self.assertEqual(len(result["finalized"]["changes"]), 1)
        self.assertIn("주의", result["finalized"]["changes"][0]["what"])
        self.assertIn("상담", result["finalized"]["summary"])
        self.assert_no_internal_bubbles(result)

    async def test_block_takes_priority_over_failed_replacement_and_round_trips(self):
        flag = {"body_part": "어깨", "severity": "BLOCK", "reason": "통증으로 중단"}
        result, snapshots = await self.run_turn(
            [response(self.leak, ("replace_exercise", self.bad), ("flag_contraindication", flag))],
            [
                {"role": "user", "content": "어깨가 좀 아팠어요"},
                {"role": "assistant", "content": "운동을 멈출 정도였나요?"},
                {"role": "user", "content": "운동을 멈췄어요"},
            ],
        )
        self.assertEqual(len(snapshots), 1)
        dto = CoachChatResponse(**result)
        self.assertEqual(dto.turn, 2)
        self.assertIn("어깨", dto.reply)
        self.assertNotIn("교체", dto.model_dump_json())
        self.assertIn("휴식일", dto.finalized.changes[0]["what"])
        self.assertIn("기존 로우", dto.finalized.changes[0]["why"])
        self.assertEqual(dto.finalized.summary.count("상담"), 1)
        self.assertEqual([e["name"] for e in dto.tool_events], ["flag_contraindication"])
        body = CoachApplyRequest(messages=dto.messages)
        calls, saved = coach_chat.collect_tool_calls(body.messages, [self.day], self.candidates)
        self.assertEqual(saved, dto.finalized.model_dump())
        self.assertEqual(calls, dto.tool_events)

        # 실제 적용 라우트까지 통과시키되 DB와 카탈로그는 합성 데이터로 대체한다.
        old, new = uuid4(), uuid4()
        routine = {"month_routine_id": old, "exercise_days_per_week": 1, "version": 1}
        with (
            patch.object(coach_routes, "_active_routine_or_404", return_value=routine),
            patch.object(coach_routes, "_merge_contraindications"),
            patch.object(coach_routes, "_load_contraindications", return_value=[flag]),
            patch.object(coach_routes.exercise_catalog, "load_catalog", return_value=[]),
            patch.object(coach_chat, "_candidates_by_group", return_value=self.candidates),
            patch.object(coach_routes, "routine_repo") as repo,
        ):
            repo.list_days.return_value = [self.day]
            repo.create_routine.return_value = {"month_routine_id": new, "version": 2}
            result = await coach_routes.apply({"session_id": str(uuid4())}, body)
        self.assertTrue(result.applied_changes[0]["args"]["removed"])
        self.assertEqual(result.version, 2)
        self.assertIn("운동 제외", repo.create_revision.call_args.args[1]["interpretation"])
        day = repo.replace_days.call_args.args[1][0]
        self.assertEqual(day["exercises"], [])
        self.assertEqual(day["title"], "휴식일")
        (item,) = _day_dto(day).exercises
        self.assertIn("쉬어요", item.name)
        self.assertIsNone(item.sets)
        self.assertIsNone(item.exercise_ref)
        self.assertFalse(day["exercises"])
        self.assertFalse(_day_dto({"day_order": 2, "exercises": []}).exercises)

    async def test_block_drops_conflicting_valid_tools_but_keeps_other_groups(self):
        self.day["exercises"].append({"name": "스쿼트", "sets": 3, "muscle_group": "대퇴사두"})
        flag = {"body_part": "어깨", "severity": "BLOCK"}
        adjust = {"day_order": 1, "exercise_name": "기존 로우", "sets_delta": 1}
        result, _ = await self.run_turn(
            [
                response(
                    self.leak,
                    ("flag_contraindication", flag),
                    ("replace_exercise", self.good),
                    ("adjust_intensity", adjust),
                    ("adjust_intensity", {**adjust, "exercise_name": "스쿼트", "sets_delta": -1}),
                    ("finalize_revision", self.final),
                )
            ]
        )
        self.assertEqual(len(result["tool_events"]), 2)
        self.assertNotIn("대체 로우", str(result["finalized"]))
        self.assertIn("스쿼트", str(result["finalized"]))
        self.assertNotIn("휴식일", str(result["finalized"]))
        calls, _ = coach_chat.collect_tool_calls(result["messages"], [self.day], self.candidates)
        # 이전 대화가 상충하는 조정을 다시 보내도 BLOCK 우선.
        calls.append({"name": "adjust_intensity", "args": adjust})
        days, applied = coach_chat.plan_revision([self.day], calls, [], [flag])
        self.assertEqual(len(applied), 2)
        self.assertEqual([(e["name"], e["sets"]) for e in days[0]["exercises"]], [("스쿼트", 2)])

    async def test_existing_block_and_repeated_application(self):
        flag = {"body_part": "어깨", "severity": "BLOCK"}
        result, _ = await self.run_turn(
            [response(self.leak, ("replace_exercise", self.good))], restrictions=[flag]
        )
        self.assertNotIn("교체", result["reply"])
        self.assertEqual(result["tool_events"], [])
        days, changes = contraindication.enforce(
            [self.day],
            [flag],
            [
                {
                    "function": "adjust_intensity",
                    "args": {"day_order": 1, "exercise_name": "기존 로우"},
                }
            ],
        )
        self.assertTrue(changes[0]["args"]["removed"])
        self.assertEqual(contraindication.enforce(days, [flag]), (days, []))

    async def test_block_without_matching_exercise_does_not_claim_removal(self):
        flag = {"body_part": "무릎", "severity": "BLOCK"}
        result, _ = await self.run_turn([response("", ("flag_contraindication", flag))])
        self.assertIn("주의 부위 등록", result["finalized"]["changes"][0]["what"])
        self.assertNotIn("제외", str(result["finalized"]["changes"]))
        self.assertIn("변경되지 않아요", result["finalized"]["summary"])

    async def test_warn_and_rejected_replacement_preview_reduced_sets(self):
        flag = {"body_part": "어깨", "severity": "WARN"}
        result, _ = await self.run_turn(
            [response(self.leak, ("flag_contraindication", flag), ("replace_exercise", self.bad))]
        )
        self.assertIn("2세트", result["finalized"]["changes"][0]["what"])
        self.assertNotIn("제외", result["reply"])
        self.assertNotIn("교체", result["reply"])
        self.assert_no_internal_bubbles(result)

    async def test_ambiguous_original_exercise_still_asks_user(self):
        bad_target = {**self.bad, "old_exercise_name": "없는 운동"}
        question = "어떤 운동이 불편했는지 알려주시겠어요?"
        result, snapshots = await self.run_turn(
            [response("", ("replace_exercise", bad_target)), response(question)]
        )
        self.assertEqual(len(snapshots), 2)
        self.assertEqual(result["reply"], question)
        self.assertEqual(result["tool_events"], [])

    async def test_valid_first_attempt_preserves_model_reply(self):
        reply = "운동 조정안을 확인해 주세요."
        result, _ = await self.run_turn(
            [
                response(reply, ("replace_exercise", {**self.good, "reason": "부담 완화"})),
                response(
                    reply, ("finalize_revision", {"summary": "기존 로우 조정안", "changes": []})
                ),
            ]
        )
        self.assertEqual(result["reply"], reply)
        self.assertEqual(result["tool_events"][0]["args"]["reason"], "부담 완화")


if __name__ == "__main__":
    unittest.main()
