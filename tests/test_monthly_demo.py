"""The fixture tool must never write to a remote or unmarked database."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.seed_monthly_demo import analysis_example, require_demo_environment, seed


class MonthlyDemoTests(unittest.TestCase):
    def test_remote_url_rejected_before_client_creation(self):
        from app.config import settings
        from app.services import db

        with (
            patch.object(settings, "supabase_url", "https://example.supabase.co"),
            patch.object(db, "get_client") as client,
        ):
            with self.assertRaises(ValueError):
                seed(Path("does-not-exist"))
            client.assert_not_called()

    def test_unmarked_local_database_rejected(self):
        client = Mock()
        client.table.return_value.select.return_value.execute.return_value.data = []
        with self.assertRaises(ValueError):
            require_demo_environment("http://127.0.0.1:56321", client)

    def test_example_is_explicitly_not_an_inference_result(self):
        result = analysis_example(62, "예시 기록")
        self.assertEqual(result["overall"]["score_source"], "DEMO")
        self.assertIn("실제 AI 분석 결과가 아닙니다", result["disclaimer"])


if __name__ == "__main__":
    unittest.main()
