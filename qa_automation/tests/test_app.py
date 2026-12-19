from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from qa_automation import app as qa_app


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"""<!doctype html><title>Fixture</title>
        <form><input type="hidden" name="token"><input name="email">
        <input type="password" autocomplete="current-password"></form>
        <button type="button">Continue</button><a href="/account">Account</a>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def public_resolver(host: str) -> list[str]:
    assert host == "example.com"
    return ["93.184.216.34"]


def test_validate_target_normalizes_public_http_url():
    assert (
        qa_app.validate_target(" HTTPS://example.com?check=1 ", public_resolver)
        == "https://example.com/?check=1"
    )


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com",
        "https://user:password@example.com/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "not-a-url",
    ],
)
def test_validate_target_rejects_unsupported_or_local_urls(url):
    with pytest.raises(qa_app.UnsafeTargetError):
        qa_app.validate_target(url, public_resolver)


def test_validate_target_rejects_host_resolving_to_private_ip():
    with pytest.raises(qa_app.UnsafeTargetError, match="Private"):
        qa_app.validate_target("https://example.com", lambda host: ["93.184.216.34", "10.0.0.4"])


def test_generate_test_cases_covers_auth_forms_controls_and_internal_navigation():
    snapshot = {
        "title": "Sample",
        "forms": [
            {
                "fields": [
                    {"name": "email", "autocomplete": "email"},
                    {"name": "password", "autocomplete": "current-password"},
                ]
            },
            {
                "fields": [
                    {"name": "email", "autocomplete": "email"},
                    {"name": "password", "autocomplete": "new-password"},
                ]
            },
            {"fields": [{"name": "message", "type": "textarea"}]},
        ],
        "buttons": [{"label": "Save"}],
        "links": [
            {"label": "About", "href": "https://example.com/about"},
            {"label": "External", "href": "https://other.example/"},
        ],
    }

    cases = qa_app.generate_test_cases(snapshot, "https://example.com/")
    categories = [case["category"] for case in cases]
    assert categories == [
        "availability",
        "login",
        "signup",
        "forms",
        "buttons",
        "navigation",
    ]
    assert all("other.example" not in str(case) for case in cases)


def test_playwright_inspects_and_executes_read_only_checks(monkeypatch):
    server = HTTPServer(("127.0.0.1", 0), FixtureHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(qa_app, "validate_target", lambda target: target)
    try:
        snapshot, results = qa_app.run_browser_checks(
            f"http://127.0.0.1:{server.server_port}/"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert snapshot["title"] == "Fixture"
    assert {result["category"] for result in results} == {
        "availability",
        "login",
        "buttons",
        "navigation",
    }
    assert all(result["status"] == "pass" for result in results)


def test_run_api_persists_detail_history_and_dashboard_stats(tmp_path, monkeypatch):
    url = "https://example.com/"
    snapshot = {"title": "Example", "forms": [], "buttons": [], "links": []}
    results = [
        {
            "id": "page-load",
            "category": "availability",
            "title": "Website loads",
            "status": "pass",
            "message": "Website returned HTTP 200.",
        }
    ]
    monkeypatch.setattr(qa_app, "DATABASE_PATH", tmp_path / "runs.sqlite3")
    monkeypatch.setattr(qa_app, "validate_target", lambda target: url)
    monkeypatch.setattr(qa_app, "run_browser_checks", lambda target: (snapshot, results))

    with TestClient(qa_app.app) as client:
        created = client.post("/api/runs", json={"url": url})
        assert created.status_code == 201
        run = created.json()

        assert client.get(f"/api/runs/{run['id']}").json()["results"] == results
        assert client.get("/api/runs").json()["runs"][0]["id"] == run["id"]
        assert client.get("/api/stats").json() == {
            "total_runs": 1,
            "passed_runs": 1,
            "failed_runs": 0,
            "pass_rate": 100.0,
        }


def test_failed_case_marks_persisted_run_as_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(qa_app, "DATABASE_PATH", tmp_path / "runs.sqlite3")
    failed_case = {
        "id": "page-load",
        "category": "availability",
        "title": "Website loads",
        "status": "fail",
        "message": "Website returned HTTP 503.",
    }

    run = qa_app._save_run(
        "https://example.com/",
        "Example",
        {"title": "Example", "forms": [], "buttons": [], "links": []},
        [failed_case],
    )

    assert run["status"] == "fail"
    assert run["summary"] == {"total": 1, "passed": 0, "failed": 1}


def test_dashboard_and_static_assets_are_served():
    with TestClient(qa_app.app) as client:
        dashboard = client.get("/")
        stylesheet = client.get("/static/styles.css")
        script = client.get("/static/app.js")

    assert dashboard.status_code == 200
    assert "Run a website check" in dashboard.text
    assert stylesheet.status_code == 200
    assert ".stats-grid" in stylesheet.text
    assert script.status_code == 200
    assert "/api/runs" in script.text
