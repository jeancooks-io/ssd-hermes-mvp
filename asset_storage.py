# asset_storage.py

from __future__ import annotations

import json
import mimetypes
import os
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ASSET_ROOT = Path(os.getenv("ASSET_ROOT", "./storage/generated_assets"))


@dataclass
class SavedAsset:
    storage_provider: str
    image_path: str
    metadata_path: str
    filename: str
    mime_type: str
    size_bytes: int
    created_at: str
    metadata: dict[str, Any]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def save_asset(
    task_id: int,
    image_bytes: bytes,
    ext: str = "png",
    metadata: dict[str, Any] | None = None,
) -> SavedAsset:
    metadata = metadata or {}
    ext = ext.lower().lstrip(".")
    created_at = _utc_now_iso()

    task_dir = ASSET_ROOT / f"task_{task_id}"
    task_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    filename = f"design_{timestamp}.{ext}"
    image_path = task_dir / filename
    metadata_path = task_dir / f"{filename}.json"

    image_path.write_bytes(image_bytes)

    mime_type = mimetypes.guess_type(str(image_path))[0] or f"image/{ext}"
    payload = {
        "task_id": task_id,
        "filename": filename,
        "image_path": str(image_path),
        "mime_type": mime_type,
        "size_bytes": image_path.stat().st_size,
        "created_at": created_at,
        "metadata": metadata,
    }

    metadata_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return SavedAsset(
        storage_provider="local",
        image_path=str(image_path),
        metadata_path=str(metadata_path),
        filename=filename,
        mime_type=mime_type,
        size_bytes=image_path.stat().st_size,
        created_at=created_at,
        metadata=metadata,
    )