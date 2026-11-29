"""Read-only localhost preview of the dedicated SQLite demo, never production API.

python -m scripts.serve_monthly_demo
"""

import json
import sqlite3
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "tmp/monthly-demo-file"
WEB = ROOT.parent / "android-monthly-progress/.expo/progress-preview-dist"


def connect():
    connection = sqlite3.connect((DEMO / "history.sqlite3").as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    if not connection.execute("SELECT 1 FROM demo_meta WHERE name='refit-monthly-demo'").fetchone():
        connection.close()
        raise ValueError("Dedicated demo DB required")
    return connection


def photo_link(identifier):
    return (
        {
            "photo_id": identifier,
            "signed_url": f"/demo-photos/{identifier}",
            "signed_url_expires_at": None,
        }
        if identifier
        else None
    )


def record(row, detail=False):
    analysis = json.loads(row["analysis"])
    overall = analysis["overall"]
    if row["is_demo"] != 1 or overall["score_source"] != "DEMO":
        raise ValueError("Only explicitly fictional records may be served")
    result = {
        key: row[key]
        for key in ("record_id", "target_session_id", "analysis_session_id", "measured_at")
    }
    result.update(
        similarity_score=overall["similarity_score"],
        score_source="DEMO",
        summary=overall["summary"],
        is_demo=True,
        user_photo=photo_link(row["user_photo_id"]),
    )
    if detail:
        result.update(reference_photo=photo_link(row["reference_photo_id"]), analysis=analysis)
    return result


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def json_response(self, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        route = urlsplit(self.path).path
        if not route.startswith(("/demo-api/", "/demo-photos/")):
            return super().do_GET()
        connection = connect()
        try:
            if route == "/demo-api/progress":
                rows = connection.execute(
                    "SELECT * FROM monthly_progress ORDER BY measured_at"
                ).fetchall()
                return self.json_response(
                    {
                        "target_session_id": rows[0]["target_session_id"] if rows else None,
                        "items": [record(row) for row in rows],
                    }
                )
            if route.startswith("/demo-api/progress/"):
                row = connection.execute(
                    "SELECT * FROM monthly_progress WHERE record_id=?", (route.rsplit("/", 1)[1],)
                ).fetchone()
                if row:
                    return self.json_response(record(row, detail=True))
            elif route.startswith("/demo-photos/"):
                row = connection.execute(
                    "SELECT storage_path FROM photo WHERE photo_id=?", (route.rsplit("/", 1)[1],)
                ).fetchone()
                if row:
                    file = (DEMO / "photos" / row["storage_path"]).resolve()
                    file.relative_to((DEMO / "photos").resolve())
                    body = file.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", self.guess_type(str(file)))
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
            self.send_error(404)
        finally:
            connection.close()


if __name__ == "__main__":
    with connect() as connection:
        print(
            f"Read-only demo ready: {connection.execute('SELECT count(*) FROM monthly_progress').fetchone()[0]} records",
            flush=True,
        )
    server = ThreadingHTTPServer(("127.0.0.1", 9188), partial(Handler, directory=str(WEB)))
    print("http://127.0.0.1:9188 (fictional demo data only)", flush=True)
    server.serve_forever()
