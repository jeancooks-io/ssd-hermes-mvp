# asset_repository.py

import json
import sqlite3
from pathlib import Path
from agents.asset_agent import AssetGenerationResult


DB_PATH = Path(__file__).resolve().parent / "shiftstudio.db"


def insert_asset_record(result: AssetGenerationResult) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        cursor = conn.cursor()

        cursor.execute(
            """
            INSERT INTO assets (
                task_id,
                storage_provider,
                image_path,
                metadata_path,
                mime_type,
                size_bytes,
                prompt,
                negative_prompt,
                model,
                metadata_json,
                created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                result.task_id,
                result.storage_provider,
                result.image_path,
                result.metadata_path,
                result.mime_type,
                result.size_bytes,
                result.prompt,
                result.negative_prompt,
                result.model,
                json.dumps(result.metadata),
                result.created_at,
            ),
        )

        return int(cursor.lastrowid)

print(f"[asset_repository] Using DB path: {DB_PATH}")