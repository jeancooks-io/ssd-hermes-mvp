"""Start a new Hermes run from the command line.

    python start_pipeline.py                      # default store, niche discovery
    python start_pipeline.py --store 1            # one registered store
    python start_pipeline.py --store 1 --store 3  # one run per store
    python start_pipeline.py --query "retro cat"  # skip niche discovery
"""

import argparse

from db import SessionLocal
from init_db import init_db
from stores import start_run, start_runs


def main():
    ap = argparse.ArgumentParser(description="Start a new Hermes product run.")
    ap.add_argument("--store", type=int, action="append", dest="stores",
                    help="Registered store id. Repeat to start one run per store.")
    ap.add_argument("--product-type", default="t-shirt")
    ap.add_argument("--query", default=None,
                    help="Product idea to research directly (skips niche discovery).")
    args = ap.parse_args()

    init_db()
    db = SessionLocal()
    try:
        if args.stores:
            tasks = start_runs(db, args.stores, product_type=args.product_type, query=args.query)
        else:
            tasks = [start_run(db, product_type=args.product_type, query=args.query)]
        for t in tasks:
            print(f"Started pipeline with task ID: {t.id}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
