# Hermes MVP: Automated Print-on-Demand Pipeline

[![tests](https://github.com/jeancooks-io/ssd-hermes-mvp/actions/workflows/tests.yml/badge.svg)](https://github.com/jeancooks-io/ssd-hermes-mvp/actions/workflows/tests.yml)

Hermes is an agentic system that runs a print-on-demand t-shirt business with a human in the loop. A central orchestrator hands each step to a specialized AI agent: finding a product niche, checking that real shoppers want it, creating the design, listing the product, and fulfilling orders. Every decision that matters goes to the operator on Telegram, and nothing goes live without their approval.

Hermes can sell through several storefronts at once (multiple Etsy shops and your own e-commerce websites), managed through a small HTTP API.

## How it works

```mermaid
flowchart LR
    S[/API or CLI: pick one or more stores/] --> A[Niche discovery]
    A --> B[Research]
    B --> C{Demand validation}
    C -- weak demand --> X[Stop cleanly]
    C -- validated --> D[Design agent]
    D --> E{{Human review on Telegram}}
    E -- rejected, with reason --> O((Orchestrator))
    O -- feedback --> D
    E -- approved --> F[Asset generation]
    F --> G[Listing draft]
    G --> H{{Human review on Telegram}}
    H -- rejected --> G
    H -- approved --> I[Printify product in the run's store]
    I --> J[Published to that storefront]
    J -. sale .-> K[Etsy receipt poller]
    K --> L[Printify order fulfillment]
```

Each arrow is an event on the bus. The orchestrator (`orchestrator.py`) picks up each event and routes it to the agent that owns that step. It handles about 20 event types, including success and failure paths for every external API call.

- **Event bus:** each stage publishes an event (`pipeline.start`, `design.completed`, `listing.approved` and so on) to a SQLite-backed queue. The orchestrator polls that queue and sends each event to the agent that handles it. Every step is logged and can be audited or replayed.
- **Agents** (`agents/`) each handle one job: niche discovery, research, demand validation, design, asset generation, Etsy listing and Printify.
- **Demand validation** (`services/marketplace_signals.py`) checks each idea against marketplace signals before any design work starts. It has confidence thresholds and treats weak signals cautiously.
- **Human in the loop:** the Telegram bot lets the operator approve or reject niches, designs and listings, using slash commands or inline buttons. Every decision is recorded, and repeat clicks are ignored.
- **Design feedback loop:** when the operator rejects a design (`/reject_design <task_id> <reason>`), the reason is logged and the orchestrator sends the work back to the design agent along with the previous concept and the feedback. Each new version gets its own review. After `DESIGN_MAX_ATTEMPTS` rejections (default 3) the run stops cleanly.
- **Fulfillment:** `etsy_receipt_poller.py` watches every registered Etsy store for paid orders and creates the matching Printify order. Re-processing the same receipt never creates a duplicate order.

## Multiple storefronts

Each storefront is registered once. Printify handles publishing and printing for every store, so a store is defined by the Printify shop it is connected to:

| Field | Meaning |
|---|---|
| `name` | A label you choose, such as "Retro Tees (Etsy)" |
| `platform` | `etsy`, `shopify`, `woocommerce` or `custom` |
| `printify_shop_id` | The Printify shop connected to this storefront. Products for this store are created and published here. |
| `etsy_shop_id` | Etsy stores only. Lets the receipt poller pick up this shop's paid orders. |

When you start a run you choose **one store or several**. Choosing several starts a separate run for each store, so each gets its own product, its own approvals and its own listing. Runs started without a store keep the original single-store setup (`PRINTIFY_SHOP_ID`), so existing installs work unchanged.

What works today, and what's next:

- **Publishing** works for any storefront connected to Printify, because Printify publishes to the connected sales channel.
- **Automatic order pickup** is built for Etsy (all registered Etsy shops are polled). Other storefronts can plug in their own order source by emitting the same `etsy.sale_received`-style event; the Printify fulfillment step stays the same.
- All registered Etsy shops currently share one set of Etsy API credentials. Shops owned by different Etsy accounts would need per-store credentials.

## API

Start the API server:

```bash
uvicorn api:app --reload
```

Interactive documentation is then available at http://127.0.0.1:8000/docs. If `HERMES_API_KEY` is set, every request except `/health` must include it in an `X-API-Key` header.

| Method | Path | What it does |
|---|---|---|
| `GET` | `/health` | Check that the API is running |
| `GET` | `/stores` | List registered storefronts (`?active_only=true` to hide paused ones) |
| `POST` | `/stores` | Register a storefront |
| `GET` | `/stores/{id}` | Get one storefront |
| `PATCH` | `/stores/{id}` | Pause or resume a storefront (`{"active": false}`) |
| `POST` | `/runs` | Start runs for one store (`store_id`) or several (`store_ids`) |
| `GET` | `/runs/{id}` | A run's status, its store and recent activity |

Examples:

```bash
# Register an Etsy shop and your own website
curl -X POST localhost:8000/stores -H 'content-type: application/json' \
  -d '{"name": "Retro Tees (Etsy)", "platform": "etsy", "printify_shop_id": "111", "etsy_shop_id": "555"}'
curl -X POST localhost:8000/stores -H 'content-type: application/json' \
  -d '{"name": "My Own Store", "platform": "shopify", "printify_shop_id": "222"}'

# Start a run for one store, or for several at once
curl -X POST localhost:8000/runs -H 'content-type: application/json' -d '{"store_id": 1}'
curl -X POST localhost:8000/runs -H 'content-type: application/json' -d '{"store_ids": [1, 2]}'

# Skip niche discovery by giving a product idea
curl -X POST localhost:8000/runs -H 'content-type: application/json' \
  -d '{"store_id": 2, "query": "retro cat"}'

# Check on a run
curl localhost:8000/runs/1
```

## Adapting it

Because each stage is its own agent connected by events, Hermes adapts easily:

- **Existing Etsy stores:** register the store and start runs with a `query` to skip niche discovery and work from a known product idea. The listing, publishing and fulfillment agents run unchanged.
- **Your own e-commerce website** (outside Etsy, such as Shopify, WooCommerce or a custom storefront): connect it to Printify and register it as a store. Products publish there today; adding that platform's order feed is the one remaining step for automatic fulfillment.

## Tech stack

Python, FastAPI, SQLAlchemy + SQLite, python-telegram-bot, Pillow, and REST integrations with OpenRouter (LLM), Printify and the Etsy Open API v3.

## Project layout

| Path | What's in it |
|---|---|
| `orchestrator.py` | Main loop that routes events to agents |
| `api.py` | HTTP API for storefronts and runs |
| `stores.py` | Storefront registry and per-store routing |
| `bus.py`, `models.py`, `db.py` | Event bus, database models and connection |
| `agents/` | One module per pipeline stage |
| `services/` | Marketplace demand signals and image asset generation |
| `printify_client.py`, `etsy_client.py` | API clients |
| `telegram_bot.py`, `telegram_notifier.py`, `hermes_actions.py` | Human-in-the-loop approvals and notifications |
| `etsy_receipt_poller.py` | Live Etsy sale trigger for every registered Etsy store |
| `tests/` | 186 unit tests, with all external calls mocked |
| `live_e2e_test.py` | Full end-to-end smoke test against live APIs |

## Getting started

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env        # then fill in your own keys
python init_db.py           # create the local database
```

Run each of these in its own terminal:

```bash
python orchestrator.py      # event loop
python telegram_bot.py      # human-in-the-loop approval bot
uvicorn api:app             # optional: storefront and run API
```

Start a run from the command line instead of the API:

```bash
python start_pipeline.py                      # default store, niche discovery
python start_pipeline.py --store 1            # one registered store
python start_pipeline.py --store 1 --store 2  # one run per store
python start_pipeline.py --query "retro cat"  # skip niche discovery
```

Optional, for live Etsy orders:

```bash
python etsy_receipt_poller.py           # continuous polling of every Etsy store
python etsy_receipt_poller.py --once    # one poll cycle (cron-friendly)
```

## Testing

```bash
pip install pytest
python -m pytest tests                  # 186 unit tests, no API keys needed
python live_e2e_test.py                 # live end-to-end run (needs .env)
```

Tests always use a throwaway in-memory database and never touch your local `shiftstudio.db`.

## Configuration

Settings are read from environment variables, loaded from `.env`. See `.env.example` for the full list. Secrets are never committed: `.env` is in `.gitignore`.
