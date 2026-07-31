import json
from pathlib import Path
import sys

import pytest


BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND_DIR))

import database  # noqa: E402
import main  # noqa: E402


@pytest.fixture
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "receipts.db")
    database.init_db()


def make_rule(name="rule-a"):
    return database.create_alert_rule(
        name=name, trigger="ANY", channel="webhook",
        config=json.dumps({"url": "https://example.test/hook"}),
    )


def test_deliveries_include_rule_name_and_channel(isolated_database):
    rule = make_rule()
    database.record_alert_delivery(rule["id"], "s1", "r1", "CONTRADICTED", "sent")

    [row] = main.list_alert_deliveries()

    assert row["rule_name"] == "rule-a"
    assert row["channel"] == "webhook"
    assert row["status"] == "sent"


def test_failed_deliveries_keep_their_error(isolated_database):
    rule = make_rule()
    database.record_alert_delivery(rule["id"], "s1", "r1", "TAMPERED", "failed", error="boom")

    [row] = main.list_alert_deliveries()
    assert (row["status"], row["error"]) == ("failed", "boom")


def test_deliveries_survive_rule_deletion(isolated_database):
    rule = make_rule()
    database.record_alert_delivery(rule["id"], "s1", "r1", "TAMPERED", "sent")
    database.delete_alert_rule(rule["id"])

    [row] = main.list_alert_deliveries()
    assert row["rule_name"] is None and row["rule_id"] == rule["id"]


def test_deliveries_filter_by_rule(isolated_database):
    a, b = make_rule("a"), make_rule("b")
    database.record_alert_delivery(a["id"], "s1", "r1", "ANY", "sent")
    database.record_alert_delivery(b["id"], "s2", "r2", "ANY", "sent")

    rows = main.list_alert_deliveries(rule_id=b["id"])
    assert [r["session_id"] for r in rows] == ["s2"]


def test_deliveries_route_is_not_shadowed_by_rule_lookup():
    routes = [r.path for r in main.app.routes]
    assert routes.index("/alerts/deliveries") < routes.index("/alerts/{rule_id}")
