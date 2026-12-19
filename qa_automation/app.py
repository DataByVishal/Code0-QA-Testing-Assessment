"""FastAPI backend for safe, read-only website QA checks."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urljoin, urlsplit, urlunsplit

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Route, sync_playwright


APP_DIR = Path(__file__).resolve().parent
DATABASE_PATH = Path(os.environ.get("QA_DATABASE_PATH", APP_DIR / "qa_automation.sqlite3"))
MAX_CASES = 100

app = FastAPI(title="Website QA Automation", version="1.0.0")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


class UnsafeTargetError(ValueError):
    """Raised when a target could reach a non-public or unsupported address."""


class RunRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


def _resolve_addresses(host: str) -> list[str]:
    try:
        return list(
            dict.fromkeys(
                result[4][0]
                for result in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            )
        )
    except socket.gaierror as exc:
        raise UnsafeTargetError(f"Unable to resolve website host: {host}") from exc


def validate_target(
    url: str, resolver: Callable[[str], list[str]] = _resolve_addresses
) -> str:
    """Normalize an HTTP(S) URL and reject hosts that are not publicly routable."""
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise UnsafeTargetError("The website URL is malformed.") from exc

    if parsed.scheme.lower() not in {"http", "https"} or not host:
        raise UnsafeTargetError("Enter a complete HTTP or HTTPS website URL.")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeTargetError("Website URLs must not contain embedded credentials.")

    addresses = [host] if _is_ip_address(host) else resolver(host)
    if not addresses:
        raise UnsafeTargetError("The website host did not resolve to an address.")
    if any(not _is_public_address(address) for address in addresses):
        raise UnsafeTargetError("Private, local, and reserved network addresses are not allowed.")

    netloc = host
    if ":" in host:
        netloc = f"[{host}]"
    if port is not None:
        netloc = f"{netloc}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, ""))


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _is_public_address(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_global
    except ValueError:
        return False


def _guard_route(route: Route) -> None:
    """Revalidate every browser request, including redirects and subresources."""
    try:
        validate_target(route.request.url)
    except UnsafeTargetError:
        route.abort()
    else:
        route.continue_()


def discover_page(page: Page) -> dict[str, Any]:
    """Read visible UI metadata without submitting forms or activating controls."""
    forms = page.locator("form").evaluate_all(
        """forms => forms.slice(0, 100).map(form => ({
            fields: Array.from(form.querySelectorAll("input, textarea, select"))
                .slice(0, 100).map(field => ({
                    name: field.getAttribute("name") || "",
                    id: field.id || "",
                    type: (field.getAttribute("type") || field.tagName).toLowerCase(),
                    label: field.getAttribute("aria-label") || "",
                    placeholder: field.getAttribute("placeholder") || "",
                    autocomplete: field.getAttribute("autocomplete") || "",
                    required: Boolean(field.required)
                })),
            label: form.getAttribute("aria-label") || "",
            action: form.getAttribute("action") || ""
        }))"""
    )
    buttons = page.locator("button, input[type=button], input[type=submit], [role=button]").evaluate_all(
        """buttons => buttons.slice(0, 100).map(button => ({
            label: (button.innerText || button.value || button.getAttribute("aria-label") || "").trim(),
            type: (button.getAttribute("type") || "").toLowerCase()
        }))"""
    )
    links = page.locator("a[href]").evaluate_all(
        """links => links.slice(0, 100).map(link => ({
            label: (link.innerText || link.getAttribute("aria-label") || "").trim(),
            href: link.href
        }))"""
    )
    return {"title": page.title(), "forms": forms, "buttons": buttons, "links": links}


def generate_test_cases(snapshot: dict[str, Any], base_url: str) -> list[dict[str, Any]]:
    """Create non-destructive checks from discovered forms, buttons, and links."""
    cases: list[dict[str, Any]] = [
        {
            "id": "page-load",
            "category": "availability",
            "title": "Website loads successfully",
            "locator_index": None,
            "expected": "The page responds with an HTTP status below 400.",
        }
    ]
    base = urlsplit(base_url)
    for index, form in enumerate(snapshot["forms"]):
        fields = form["fields"]
        identifiers = " ".join(
            [
                str(form.get("label", "")),
                str(form.get("action", "")),
                *(
                    str(field.get(key, ""))
                    for field in fields
                    for key in ("name", "id", "label", "placeholder", "autocomplete")
                ),
            ]
        ).lower()
        is_auth = any(word in identifiers for word in ("password", "login", "signin", "sign-in"))
        is_signup = any(
            word in identifiers
            for word in (
                "signup",
                "sign-up",
                "register",
                "create account",
                "new-password",
                "confirm",
            )
        )
        category = "signup" if is_signup else "login" if is_auth else "forms"
        cases.append(
            {
                "id": f"form-{index + 1}",
                "category": category,
                "title": f"{category.title()} form {index + 1} fields are visible",
                "locator_index": index,
                "expected": "The form and its input fields are visible; no data is submitted.",
            }
        )

    for index, button in enumerate(snapshot["buttons"]):
        label = button["label"] or f"Button {index + 1}"
        cases.append(
            {
                "id": f"button-{index + 1}",
                "category": "buttons",
                "title": f"{label[:80]} is visible",
                "locator_index": index,
                "expected": "The control is rendered and visible; it is not activated.",
            }
        )

    for index, link in enumerate(snapshot["links"]):
        try:
            target = urlsplit(urljoin(base_url, link["href"]))
            target_port = target.port or (443 if target.scheme == "https" else 80)
            base_port = base.port or (443 if base.scheme == "https" else 80)
        except ValueError:
            continue
        if (
            target.scheme not in {"http", "https"}
            or target.hostname != base.hostname
            or target_port != base_port
        ):
            continue
        label = link["label"] or f"Navigation link {index + 1}"
        cases.append(
            {
                "id": f"navigation-{index + 1}",
                "category": "navigation",
                "title": f"{label[:80]} points to this website",
                "locator_index": index,
                "expected": "The internal link has a destination on the inspected website.",
                "target": urlunsplit((target.scheme, target.netloc, target.path, target.query, "")),
            }
        )

    return cases[:MAX_CASES]


def execute_cases(page: Page, cases: list[dict[str, Any]], http_status: int) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for case in cases:
        passed = True
        message = case["expected"]
        try:
            if case["category"] == "availability":
                passed = http_status < 400
                message = f"Website returned HTTP {http_status}."
            elif case["category"] in {"forms", "login", "signup"}:
                form = page.locator("form").nth(case["locator_index"])
                passed = form.is_visible() and all(
                    field.is_visible()
                    for field in form.locator(
                        'input:not([type="hidden"]), textarea, select'
                    ).all()
                )
                message = "Form and fields are visible; no form was submitted."
            elif case["category"] == "buttons":
                control = page.locator(
                    "button, input[type=button], input[type=submit], [role=button]"
                ).nth(case["locator_index"])
                passed = control.is_visible()
                message = "Control is visible; it was not activated."
            elif case["category"] == "navigation":
                link = page.locator("a[href]").nth(case["locator_index"])
                passed = link.is_visible() and link.get_attribute("href") is not None
                message = "Internal navigation link is visible and has a destination."
        except (PlaywrightError, IndexError) as exc:
            passed = False
            message = f"Could not verify this element: {exc}"

        results.append(
            {
                **case,
                "status": "pass" if passed else "fail",
                "message": message,
            }
        )
    return results


def run_browser_checks(url: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Inspect one public website and run read-only visibility/availability checks."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            context.route("**/*", _guard_route)
            page = context.new_page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            if response is None:
                raise PlaywrightError("The browser did not receive an HTTP response.")
            status = response.status
            snapshot = discover_page(page)
            cases = generate_test_cases(snapshot, url)
            return snapshot, execute_cases(page, cases, status)
        finally:
            browser.close()


def _connect() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute(
        """CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            results TEXT NOT NULL
        )"""
    )
    return connection


@contextmanager
def _database() -> Iterator[sqlite3.Connection]:
    connection = _connect()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _save_run(
    url: str,
    title: str,
    snapshot: dict[str, Any],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    run_id = str(uuid.uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    passed = sum(result["status"] == "pass" for result in results)
    failed = len(results) - passed
    summary = {"total": len(results), "passed": passed, "failed": failed}
    status = "fail" if failed else "pass"
    with _database() as connection:
        connection.execute(
            """INSERT INTO runs (id, url, created_at, status, title, summary, snapshot, results)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_id,
                url,
                created_at,
                status,
                title,
                json.dumps(summary),
                json.dumps(snapshot),
                json.dumps(results),
            ),
        )
    return {
        "id": run_id,
        "url": url,
        "created_at": created_at,
        "status": status,
        "title": title,
        "summary": summary,
        "snapshot": snapshot,
        "results": results,
    }


def _serialize_run(row: sqlite3.Row, include_details: bool = False) -> dict[str, Any]:
    run = {
        "id": row["id"],
        "url": row["url"],
        "created_at": row["created_at"],
        "status": row["status"],
        "title": row["title"],
        "summary": json.loads(row["summary"]),
    }
    if include_details:
        run["snapshot"] = json.loads(row["snapshot"])
        run["results"] = json.loads(row["results"])
    return run


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    """Serve the responsive application dashboard."""
    return (APP_DIR / "templates" / "index.html").read_text(encoding="utf-8")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/runs", status_code=201)
def create_run(request: RunRequest) -> dict[str, Any]:
    try:
        url = validate_target(request.url)
    except UnsafeTargetError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        snapshot, results = run_browser_checks(url)
        title = snapshot["title"] or url
    except (PlaywrightError, UnsafeTargetError) as exc:
        title = url
        snapshot = {"title": "", "forms": [], "buttons": [], "links": []}
        results = [
            {
                "id": "page-load",
                "category": "availability",
                "title": "Website loads successfully",
                "locator_index": None,
                "expected": "The page responds with an HTTP status below 400.",
                "status": "fail",
                "message": f"Unable to inspect website: {exc}",
            }
        ]
    return _save_run(url, title, snapshot, results)


@app.get("/api/runs")
def list_runs(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    with _database() as connection:
        rows = connection.execute(
            "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return {"runs": [_serialize_run(row) for row in rows]}


@app.get("/api/runs/{run_id}")
def get_run(run_id: str) -> dict[str, Any]:
    with _database() as connection:
        row = connection.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    return _serialize_run(row, include_details=True)


@app.get("/api/stats")
def get_stats() -> dict[str, Any]:
    with _database() as connection:
        row = connection.execute(
            """SELECT COUNT(*) AS total,
                      SUM(CASE WHEN status = 'pass' THEN 1 ELSE 0 END) AS passed,
                      SUM(CASE WHEN status = 'fail' THEN 1 ELSE 0 END) AS failed
               FROM runs"""
        ).fetchone()
    total = row["total"] or 0
    passed = row["passed"] or 0
    failed = row["failed"] or 0
    return {
        "total_runs": total,
        "passed_runs": passed,
        "failed_runs": failed,
        "pass_rate": round(passed / total * 100, 1) if total else 0,
    }
