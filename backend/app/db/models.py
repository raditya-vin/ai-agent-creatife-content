from dataclasses import dataclass
from datetime import datetime
import sqlite3


@dataclass(frozen=True)
class MediaAsset:
    id: str
    original_filename: str
    content_type: str
    size_bytes: int
    storage_key: str
    created_at: datetime
    asset_url: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "MediaAsset":
        return cls(
            id=row["id"],
            original_filename=row["original_filename"],
            content_type=row["content_type"],
            size_bytes=row["size_bytes"],
            storage_key=row["storage_key"],
            created_at=datetime.fromisoformat(row["created_at"]),
            asset_url=row["asset_url"] if "asset_url" in row.keys() else None,
        )
