"""api.py — Hermes HTTP API for managing storefronts and starting runs.

Run it with:

    uvicorn api:app --reload

Interactive docs are then at http://127.0.0.1:8000/docs.

If HERMES_API_KEY is set, every request except /health must send it in the
X-API-Key header.

Endpoints
---------
GET    /health                     liveness check
GET    /stores                     list registered storefronts
POST   /stores                     register a storefront
GET    /stores/{store_id}          one storefront
PATCH  /stores/{store_id}          pause or resume a storefront
POST   /runs                       start runs for one store or several
GET    /runs/{run_id}              run status and recent activity
"""

import hmac
import json
import os
from contextlib import asynccontextmanager
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from db import SessionLocal
from init_db import init_db
from models import Event, Task
import stores as store_registry

@asynccontextmanager
async def lifespan(_app):
    init_db()
    yield


app = FastAPI(
    title="Hermes API",
    description="Manage storefronts and start Hermes product runs.",
    version="1.0.0",
    lifespan=lifespan,
)


# ── Dependencies ─────────────────────────────────────────────────────────────

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def require_api_key(x_api_key: Optional[str] = Header(default=None)):
    expected = os.getenv("HERMES_API_KEY")
    if expected and not (x_api_key and hmac.compare_digest(x_api_key, expected)):
        raise HTTPException(status_code=401, detail="Missing or invalid X-API-Key header.")


# ── Schemas ──────────────────────────────────────────────────────────────────

class StoreIn(BaseModel):
    name: str = Field(..., examples=["Retro Tees on Etsy"])
    platform: str = Field(..., description="etsy, shopify, woocommerce or custom", examples=["etsy"])
    printify_shop_id: str = Field(..., description="The Printify shop connected to this storefront.")
    etsy_shop_id: Optional[str] = Field(None, description="Etsy stores only; enables order pickup.")


class StoreOut(BaseModel):
    id: int
    name: str
    platform: str
    printify_shop_id: str
    etsy_shop_id: Optional[str]
    active: bool


class StoreUpdate(BaseModel):
    active: bool


class RunRequest(BaseModel):
    store_id: Optional[int] = Field(None, description="Start a run for one store.")
    store_ids: Optional[List[int]] = Field(None, description="Start one run per store.")
    product_type: str = "t-shirt"
    query: Optional[str] = Field(None, description="Product idea to research directly (skips niche discovery).")


class RunOut(BaseModel):
    run_id: int
    store_id: Optional[int]
    store_name: Optional[str]
    status: str


class RunsOut(BaseModel):
    runs: List[RunOut]


# ── Routes ───────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/stores", response_model=List[StoreOut], dependencies=[Depends(require_api_key)])
def list_stores(active_only: bool = False, db=Depends(get_db)):
    return [store_registry.store_to_dict(s) for s in store_registry.list_stores(db, active_only)]


@app.post("/stores", response_model=StoreOut, status_code=201, dependencies=[Depends(require_api_key)])
def create_store(body: StoreIn, db=Depends(get_db)):
    try:
        store = store_registry.create_store(
            db, body.name, body.platform, body.printify_shop_id, body.etsy_shop_id
        )
    except store_registry.StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return store_registry.store_to_dict(store)


@app.get("/stores/{store_id}", response_model=StoreOut, dependencies=[Depends(require_api_key)])
def get_store(store_id: int, db=Depends(get_db)):
    store = store_registry.get_store(db, store_id)
    if not store:
        raise HTTPException(status_code=404, detail=f"Store {store_id} not found.")
    return store_registry.store_to_dict(store)


@app.patch("/stores/{store_id}", response_model=StoreOut, dependencies=[Depends(require_api_key)])
def update_store(store_id: int, body: StoreUpdate, db=Depends(get_db)):
    try:
        store = store_registry.set_store_active(db, store_id, body.active)
    except store_registry.StoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return store_registry.store_to_dict(store)


@app.post("/runs", response_model=RunsOut, status_code=201, dependencies=[Depends(require_api_key)])
def start_runs(body: RunRequest, db=Depends(get_db)):
    if body.store_id is not None and body.store_ids:
        raise HTTPException(status_code=422, detail="Send store_id or store_ids, not both.")
    store_ids = [body.store_id] if body.store_id is not None else (body.store_ids or [])
    if not store_ids:
        raise HTTPException(status_code=422, detail="Choose a store with store_id or store_ids.")

    try:
        tasks = store_registry.start_runs(
            db, store_ids, product_type=body.product_type, query=body.query
        )
    except store_registry.StoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    runs = []
    for t in tasks:
        sid = json.loads(t.payload).get("store_id")
        store = store_registry.get_store(db, sid)
        runs.append(RunOut(run_id=t.id, store_id=sid, store_name=store.name, status=t.status))
    return RunsOut(runs=runs)


@app.get("/runs/{run_id}", dependencies=[Depends(require_api_key)])
def get_run(run_id: int, db=Depends(get_db)):
    task = db.query(Task).filter(Task.id == run_id).first()
    if not task:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")

    payload = json.loads(task.payload) if task.payload else {}
    store_id = payload.get("store_id")
    store = store_registry.get_store(db, store_id) if store_id is not None else None
    events = (
        db.query(Event)
        .filter(Event.task_id == run_id)
        .order_by(Event.id.desc())
        .limit(20)
        .all()
    )
    return {
        "run_id": task.id,
        "status": task.status,
        "product_type": payload.get("product_type"),
        "query": payload.get("query"),
        "store": store_registry.store_to_dict(store) if store else None,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "recent_events": [
            {"event": e.event_type, "status": e.status, "at": e.created_at} for e in events
        ],
    }
