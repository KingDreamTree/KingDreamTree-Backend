"""App feedback regressions; synthetic data and mocked external services only."""

import copy
import json
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.services import coach_chat, inbody_repo, routine_mode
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

    async def run_turn(self, replies, messages=None):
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
                contraindications=[],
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
