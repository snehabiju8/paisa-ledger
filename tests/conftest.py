import json
import os
from collections import defaultdict
from pathlib import Path

import pytest

# Tests always run against the dedicated test database and the offline LLM mock.
os.environ.setdefault("DATABASE_URL", "postgresql://ledger_app:app@localhost:5544/paisa_test")
os.environ.setdefault(
    "OWNER_DATABASE_URL", "postgresql://ledger_owner:owner@localhost:5544/paisa_test"
)
# Superuser, only to create the scratch databases some tests need.
os.environ.setdefault(
    "ADMIN_DATABASE_URL", "postgresql://postgres:postgres@localhost:5544/postgres"
)
os.environ["LLM_PROVIDER"] = "mock"

import httpx  # noqa: E402
import psycopg  # noqa: E402

from app.main import app as fastapi_app  # noqa: E402

REPORT_PATH = Path(os.environ.get("REQ_REPORT", ".reports/req-results.json"))


# --- requirement traceability -------------------------------------------------
# Every test may carry @pytest.mark.req("R7", "M2.stampede"). We record the outcome
# per requirement ID; scripts/check_requirements.py turns that into the
# traceability matrix in docs/requirements-traceability.md.

_req_results: dict[str, dict] = defaultdict(lambda: {"passed": 0, "failed": 0, "tests": []})
_req_by_nodeid: dict[str, tuple[str, ...]] = {}


def pytest_collection_modifyitems(items):
    for item in items:
        ids = tuple(i for m in item.iter_markers("req") for i in m.args)
        if ids:
            _req_by_nodeid[item.nodeid] = ids


def pytest_runtest_logreport(report):
    ids = _req_by_nodeid.get(report.nodeid)
    if not ids:
        return
    failed = report.failed  # a failure in setup/teardown counts too
    passed = report.when == "call" and report.passed
    if not (failed or passed):
        return
    for rid in ids:
        r = _req_results[rid]
        r["failed" if failed else "passed"] += 1
        if report.nodeid not in r["tests"]:
            r["tests"].append(report.nodeid)


def pytest_sessionfinish(session):
    if not _req_by_nodeid:
        return
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(dict(_req_results), indent=2, sort_keys=True))


# --- fixtures -----------------------------------------------------------------


def _set_rules(enabled: bool) -> None:
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        conn.execute(
            "UPDATE risk_rules SET enabled = %s WHERE code <> 'RISK_CHECK_FALLBACK'",
            (enabled,),
        )


@pytest.fixture(scope="session", autouse=True)
def fraud_rules_off():
    """The other tests fire many payments from one wallet on purpose, which the rules would
    hold. tests/test_risk_rules.py switches them back on for itself."""
    _set_rules(False)
    yield
    _set_rules(True)


@pytest.fixture
def clear_held_transfers():
    """Clear accumulated held transfers before review-queue tests."""
    with psycopg.connect(os.environ["OWNER_DATABASE_URL"], autocommit=True) as conn:
        database = conn.execute("SELECT current_database()").fetchone()[0]
        if database != "paisa_test":
            raise RuntimeError(
                f"clear_held_transfers refuses to run outside paisa_test (got {database})"
            )
        with conn.transaction():
            conn.execute("SELECT set_config('app.actor', 'test_cleanup', true)")
            conn.execute("SELECT set_config('app.reason', 'test cleanup', true)")
            conn.execute("UPDATE transfers SET status = 'rejected' WHERE status = 'held'")


@pytest.fixture(scope="session")
async def app():
    async with fastapi_app.router.lifespan_context(fastapi_app):
        yield fastapi_app


@pytest.fixture(scope="session")
async def client(app):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
