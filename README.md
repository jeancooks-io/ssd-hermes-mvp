# Hermes MVP: Automated Print-on-Demand Pipeline

[![tests](https://github.com/jeancooks-io/ssd-hermes-mvp/actions/workflows/tests.yml/badge.svg)](https://github.com/jeancooks-io/ssd-hermes-mvp/actions/workflows/tests.yml)

Hermes is an event-driven pipeline for running a print-on-demand t-shirt shop with a human in the loop. It finds a product niche, checks whether there is real demand, writes and generates a design, lists the product on Etsy through Printify, and sends paid Etsy orders to Printify for fulfillment. Every decision that matters is sent to Telegram, where a person approves or rejects it before the pipeline continues.

## How it works

```mermaid
flowchart LR
    A[Niche discovery] --> B[Research]
    B --> C{Demand validation}
    C -- weak demand --> X[Stop cleanly]
    C -- validated --> D[Design brief]
    D --> E{{Telegram approval}}
    E --> F[Asset generation]
    F --> G[Listing draft]
    G --> H{{Telegram approval}}
    H -- rejected --> G
    H -- approved --> I[Printify product]
    I --> J[Etsy listing]
    J -. sale .-> K[Etsy receipt poller]
    K --> L[Printify order fulfillment]
```

Each arrow is an event on the bus. The orchestrator (`orchestrator.py`) picks up each event and routes it to the agent that owns that step. It handles about 20 event types, including success and failure paths for every external API call.

- **Event bus:** each stage publishes an event (`pipeline.start`, `design.completed`, `listing.approved` and so on) to a SQLite-backed queue. The orchestrator polls that queue and sends each event to the agent that handles it. Every step is logged and can be audited or replayed.
- **Agents** (`agents/`) each handle one job: niche discovery, research, demand validation, design, asset generation, Etsy listing and Printify.
- **Demand validation** (`services/marketplace_signals.py`) checks each idea against marketplace signals before any design work starts. It has confidence thresholds and treats weak signals cautiously.
- **Human approval:** the Telegram bot lets an operator approve or reject niches, designs and listings, using slash commands or inline buttons. Every decision is recorded and idempotent.
- **Fulfillment:** `etsy_receipt_poller.py` watches for paid Etsy orders and creates the matching Printify order. Re-processing the same receipt never creates a duplicate order.

## Adapting it

As built, Hermes launches new products for a new print-on-demand shop, starting from niche discovery. Because each stage is its own agent connected by events, it adapts easily:

- **Existing Etsy stores:** skip niche discovery and start from a known product or query (already supported through the manual `pipeline.start` path). The listing, publishing and fulfillment agents run unchanged.
- **Your own e-commerce website** (outside Etsy, such as a Shopify or custom storefront): swap the Etsy listing agent and receipt poller for that platform's API. The orchestrator, approval gates and Printify fulfillment stay the same.

## Tech stack

Python, SQLAlchemy + SQLite, python-telegram-bot, Pillow, and REST integrations with OpenRouter (LLM), Printify and the Etsy Open API v3.

## Project layout

| Path | What's in it |
|---|---|
| `orchestrator.py` | Main loop that routes events to agents |
| `bus.py`, `models.py`, `db.py` | Event bus, database models and connection |
| `agents/` | One module per pipeline stage |
| `services/` | Marketplace demand signals and image asset generation |
| `printify_client.py`, `etsy_client.py` | API clients |
| `telegram_bot.py`, `telegram_notifier.py` | Approval surface and outbound notifications |
| `etsy_receipt_poller.py` | Live Etsy sale trigger |
| `tests/` | 154 unit tests, with all external calls mocked |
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
python telegram_bot.py      # approval bot
python start_pipeline.py    # kick off a new product run
```

Optional, for live Etsy orders:

```bash
python etsy_receipt_poller.py           # continuous polling
python etsy_receipt_poller.py --once    # one poll cycle (cron-friendly)
```

## Testing

```bash
pip install pytest
python -m pytest tests                  # 154 unit tests, no API keys needed
python live_e2e_test.py                 # live end-to-end run (needs .env)
```

## Configuration

Settings are read from environment variables, loaded from `.env`. See `.env.example` for the full list. Secrets are never committed: `.env` is in `.gitignore`.
