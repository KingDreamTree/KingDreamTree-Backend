"""History ownership, immutable analysis snapshots and no external DB/AI access."""

import copy
import unittest
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from app.deps import get_user_id
from app.main import app
from app.services import db, progress_repo
from scripts.register_progress import build_snapshot


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        self.owner, self.target, self.session, self.record = [uuid4() for _ in range(4)]
        self.previous = app.dependency_overrides.copy()
        app.dependency_overrides[get_user_id] = lambda: self.owner
        self.addCleanup(self.restore)
        patch.object(
            db, "get_client", side_effect=AssertionError("Unexpected cloud access")
        ).start()
        self.client = TestClient(app)
        self.row = {
            "record_id": str(self.record),
            "user_id": str(self.owner),
            "target_session_id": str(self.target),
            "analysis_session_id": str(self.session),
            "measured_at": "2026-09-01",
            "reference_sha256": "a" * 64,
            "reference_photo_id": None,
            "user_photo_id": None,
            "is_demo": True,
            "analysis": {
                "overall": {
                    "status": "DONE",
                    "similarity_score": 62,
                    "score_source": "RULE",
                    "summary": "Stored summary",
                },
                "parts": [],
                "excluded": [],
                "disclaimer": "Stored disclaimer",
            },
        }

    def restore(self):
        app.dependency_overrides.clear()
        app.dependency_overrides.update(self.previous)

    def test_empty_history_does_not_create_session_or_run_analysis(self):
        with patch.object(progress_repo, "latest_target", return_value=None) as latest:
            response = self.client.get("/api/v1/progress")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"target_session_id": None, "items": []})
        latest.assert_called_once_with(self.owner)

    def test_history_uses_one_owned_target_and_keeps_null_scores(self):
        row2 = copy.deepcopy(self.row)
        row2["record_id"] = str(uuid4())
        row2["measured_at"] = "2026-10-01"
        row2["analysis"]["overall"]["similarity_score"] = None
        with (
            patch.object(progress_repo, "latest_target", return_value=str(self.target)),
            patch.object(db, "get_session", return_value={"user_id": str(self.owner)}),
            patch.object(progress_repo, "list_records", return_value=[self.row, row2]) as records,
        ):
            response = self.client.get("/api/v1/progress")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r["similarity_score"] for r in response.json()["items"]], [62, None])
        records.assert_called_once_with(self.owner, self.target)

    def test_another_users_target_is_not_read(self):
        with (
            patch.object(db, "get_session", return_value={"user_id": str(uuid4())}),
            patch.object(progress_repo, "list_records") as records,
        ):
            response = self.client.get(f"/api/v1/progress?target_session_id={self.target}")
        self.assertEqual(response.status_code, 404)
        records.assert_not_called()

    def test_detail_returns_saved_result_without_reanalysis(self):
        with patch.object(progress_repo, "get_record", return_value=self.row) as record:
            response = self.client.get(f"/api/v1/progress/{self.record}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["analysis"]["overall"]["summary"], "Stored summary")
        self.assertEqual(response.json()["analysis"]["overall"]["similarity_score"], 62)
        record.assert_called_once_with(self.owner, self.record)

    def test_foreign_or_missing_record_is_404(self):
        with patch.object(progress_repo, "get_record", return_value=None):
            self.assertEqual(self.client.get(f"/api/v1/progress/{self.record}").status_code, 404)

    def test_database_failure_is_not_an_empty_success(self):
        with patch.object(progress_repo, "latest_target", side_effect=RuntimeError("test offline")):
            response = self.client.get("/api/v1/progress")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "PROGRESS_UNAVAILABLE")

    def test_read_endpoints_require_bearer_and_openapi_documents_it(self):
        app.dependency_overrides.clear()
        self.assertEqual(self.client.get("/api/v1/progress").status_code, 401)
        self.assertEqual(self.client.get(f"/api/v1/progress/{self.record}").status_code, 401)
        schema = app.openapi()
        for path in ("/api/v1/progress", "/api/v1/progress/{record_id}"):
            self.assertEqual(schema["paths"][path]["get"]["security"], [{"RefitBearer": []}])
            self.assertIn("503", schema["paths"][path]["get"]["responses"])

    def test_snapshot_keeps_backend_score_summary_and_recommendations(self):
        target = {"session_id": str(self.target), "user_id": str(self.owner)}
        source = {"session_id": str(self.session), "user_id": str(self.owner)}
        ref = {"photo_id": str(uuid4()), "session_id": str(self.session)}
        target_photo = {"photo_id": str(uuid4()), "session_id": str(self.target)}
        result = copy.deepcopy(self.row["analysis"])
        result["overall"]["exercise_strategy"] = {"focus": ["Existing recommendation"]}
        snapshot = build_snapshot(
            target,
            source,
            target_photo,
            ref,
            ref,
            result,
            date(2026, 9, 1),
            True,
            b"same reference",
            b"same reference",
        )
        self.assertEqual(snapshot["analysis"], result)
        with self.assertRaises(ValueError):
            build_snapshot(
                target,
                source,
                target_photo,
                ref,
                ref,
                result,
                date(2026, 9, 1),
                True,
                b"same reference",
                b"different target",
            )
        with self.assertRaises(ValueError):
            build_snapshot(
                target,
                {**source, "user_id": str(uuid4())},
                target_photo,
                ref,
                ref,
                result,
                date(2026, 9, 1),
                True,
                b"same",
                b"same",
            )


if __name__ == "__main__":
    unittest.main()
