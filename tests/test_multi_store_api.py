"""tests/test_multi_store_api.py
================================
Storefront registry, per-store routing and the HTTP API.

Uses its own in-memory database (shared across threads with StaticPool so the
API's worker threads see the same data). No external calls are made.
"""

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import api
import stores
from models import Base, Event, Task


@pytest.fixture
def Session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine, autoflush=False, autocommit=False)
    engine.dispose()


@pytest.fixture
def db(Session):
    s = Session()
    yield s
    s.close()


@pytest.fixture
def client(Session, monkeypatch):
    monkeypatch.delenv("HERMES_API_KEY", raising=False)

    def _get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    api.app.dependency_overrides[api.get_db] = _get_db
    with TestClient(api.app) as c:
        yield c
    api.app.dependency_overrides.clear()


def _etsy(db, name="Etsy One", shop="PF-1", etsy="E-1"):
    return stores.create_store(db, name, "etsy", shop, etsy)


# ── Registry ─────────────────────────────────────────────────────────────────

def test_create_and_list_stores(db):
    _etsy(db)
    stores.create_store(db, "My Site", "shopify", "PF-2")
    names = [s.name for s in stores.list_stores(db)]
    assert names == ["Etsy One", "My Site"]


@pytest.mark.parametrize("kwargs,msg", [
    (dict(name="", platform="etsy", printify_shop_id="PF"), "name is required"),
    (dict(name="X", platform="ebay", printify_shop_id="PF"), "Unknown platform"),
    (dict(name="X", platform="etsy", printify_shop_id=""), "printify_shop_id is required"),
    (dict(name="X", platform="shopify", printify_shop_id="PF", etsy_shop_id="E"), "only applies to Etsy"),
])
def test_invalid_stores_rejected(db, kwargs, msg):
    with pytest.raises(stores.StoreError, match=msg):
        stores.create_store(db, **kwargs)


def test_duplicate_store_name_rejected(db):
    _etsy(db)
    with pytest.raises(stores.StoreError, match="already exists"):
        _etsy(db)


# ── Starting runs ────────────────────────────────────────────────────────────

def test_start_run_for_one_store_queues_start_event(db):
    store = _etsy(db)
    task = stores.start_run(db, store_id=store.id)
    assert json.loads(task.payload) == {"product_type": "t-shirt", "store_id": store.id}
    evt = db.query(Event).filter(Event.task_id == task.id).one()
    assert evt.event_type == "pipeline.start" and evt.status == "pending"
    assert json.loads(evt.payload)["store_id"] == store.id


def test_start_run_without_store_keeps_default_behavior(db):
    task = stores.start_run(db)
    assert json.loads(task.payload) == {"product_type": "t-shirt"}


def test_start_runs_creates_one_run_per_store(db):
    a, b = _etsy(db), stores.create_store(db, "My Site", "custom", "PF-2")
    tasks = stores.start_runs(db, [a.id, b.id, a.id], query="retro cats")
    assert [json.loads(t.payload)["store_id"] for t in tasks] == [a.id, b.id]
    assert all(json.loads(t.payload)["query"] == "retro cats" for t in tasks)


def test_start_runs_checks_every_store_before_starting_any(db):
    a = _etsy(db)
    with pytest.raises(stores.StoreError, match="not found"):
        stores.start_runs(db, [a.id, 999])
    assert db.query(Task).count() == 0


def test_inactive_store_cannot_start_runs(db):
    a = _etsy(db)
    stores.set_store_active(db, a.id, False)
    with pytest.raises(stores.StoreError, match="inactive"):
        stores.start_run(db, store_id=a.id)


# ── Routing ──────────────────────────────────────────────────────────────────

def test_run_routes_to_its_stores_printify_shop(db):
    a = _etsy(db, shop="PF-A")
    b = stores.create_store(db, "My Site", "shopify", "PF-B")
    ta, tb = stores.start_runs(db, [a.id, b.id])
    assert stores.printify_shop_id_for_task(ta.id, db=db) == "PF-A"
    assert stores.printify_shop_id_for_task(tb.id, db=db) == "PF-B"


def test_run_without_store_has_no_store_shop(db):
    task = stores.start_run(db)
    assert stores.printify_shop_id_for_task(task.id, db=db) is None


def test_run_tied_to_paused_store_refuses_to_publish(db):
    a = _etsy(db)
    task = stores.start_run(db, store_id=a.id)
    stores.set_store_active(db, a.id, False)
    with pytest.raises(stores.StoreError, match="inactive"):
        stores.printify_shop_id_for_task(task.id, db=db)


def test_printify_agent_creates_product_in_runs_store_shop():
    from agents import printify_agent

    draft = SimpleNamespace(id=1, title="Tee", description="Desc", tags_json="[]")
    asset = SimpleNamespace(id=2, image_path="/tmp/x.png")
    create = MagicMock(return_value={"id": "PROD-9"})
    with patch.object(printify_agent, "SessionLocal", MagicMock()), \
         patch.object(printify_agent, "get_latest_listing_draft_for_task", return_value=draft), \
         patch.object(printify_agent, "_get_asset_for_task", return_value=asset), \
         patch.object(printify_agent, "_select_variants", return_value=[1]), \
         patch.object(printify_agent, "upload_image", return_value={"id": "IMG"}), \
         patch.object(printify_agent, "create_product", create), \
         patch.object(printify_agent, "_record_product", return_value=5), \
         patch.object(printify_agent, "publish_event"), \
         patch.object(printify_agent, "printify_shop_id_for_task", return_value="PF-STORE"), \
         patch.object(printify_agent, "get_shop_id", side_effect=AssertionError("default shop used")):
        printify_agent.handle_printify(SimpleNamespace(task_id=7, payload={}))
    assert create.call_args.kwargs["shop_id"] == "PF-STORE"


def test_etsy_shops_to_poll_lists_active_etsy_stores_only(db):
    _etsy(db, "A", "PF-1", "E-1")
    off = _etsy(db, "B", "PF-2", "E-2")
    stores.set_store_active(db, off.id, False)
    stores.create_store(db, "Site", "shopify", "PF-3")
    assert stores.etsy_shop_ids_to_poll(db=db) == ["E-1"]


# ── API ──────────────────────────────────────────────────────────────────────

def test_api_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_api_store_crud(client):
    r = client.post("/stores", json={"name": "Etsy One", "platform": "etsy",
                                     "printify_shop_id": "PF-1", "etsy_shop_id": "E-1"})
    assert r.status_code == 201
    sid = r.json()["id"]
    assert client.get(f"/stores/{sid}").json()["name"] == "Etsy One"
    assert client.patch(f"/stores/{sid}", json={"active": False}).json()["active"] is False
    assert client.get("/stores", params={"active_only": True}).json() == []
    assert client.get("/stores/999").status_code == 404


def test_api_rejects_bad_store(client):
    r = client.post("/stores", json={"name": "X", "platform": "ebay", "printify_shop_id": "PF"})
    assert r.status_code == 400 and "Unknown platform" in r.json()["detail"]


def test_api_start_run_one_store(client):
    sid = client.post("/stores", json={"name": "A", "platform": "etsy", "printify_shop_id": "PF"}).json()["id"]
    r = client.post("/runs", json={"store_id": sid})
    assert r.status_code == 201
    runs = r.json()["runs"]
    assert len(runs) == 1 and runs[0]["store_name"] == "A" and runs[0]["status"] == "pending"

    status = client.get(f"/runs/{runs[0]['run_id']}").json()
    assert status["store"]["id"] == sid
    assert status["recent_events"][0]["event"] == "pipeline.start"


def test_api_start_runs_multiple_stores(client):
    a = client.post("/stores", json={"name": "A", "platform": "etsy", "printify_shop_id": "PF-A"}).json()["id"]
    b = client.post("/stores", json={"name": "B", "platform": "shopify", "printify_shop_id": "PF-B"}).json()["id"]
    r = client.post("/runs", json={"store_ids": [a, b], "query": "retro cats"})
    assert r.status_code == 201
    assert [run["store_name"] for run in r.json()["runs"]] == ["A", "B"]


@pytest.mark.parametrize("body", [{}, {"store_id": 1, "store_ids": [1]}])
def test_api_run_needs_exactly_one_store_field(client, body):
    assert client.post("/runs", json=body).status_code == 422


def test_api_run_unknown_store(client):
    r = client.post("/runs", json={"store_id": 42})
    assert r.status_code == 400 and "not found" in r.json()["detail"]


def test_api_unknown_run_404(client):
    assert client.get("/runs/123").status_code == 404


def test_api_key_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("HERMES_API_KEY", "s3cret")
    assert client.get("/stores").status_code == 401
    assert client.get("/stores", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/stores", headers={"X-API-Key": "s3cret"}).status_code == 200
    assert client.get("/health").status_code == 200
