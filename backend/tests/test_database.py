import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from app.db.database import connect_database, initialize_database


class DatabaseTests(unittest.TestCase):
    def test_existing_media_metadata_schema_and_rows_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "content.db"
            database_url = "sqlite:///" + path.as_posix()

            with closing(sqlite3.connect(path)) as connection, connection:
                connection.execute(
                    """
                    CREATE TABLE media_assets (
                        id VARCHAR(36) NOT NULL PRIMARY KEY,
                        original_filename VARCHAR(255) NOT NULL,
                        content_type VARCHAR(100) NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        storage_key VARCHAR(512) NOT NULL UNIQUE,
                        created_at DATETIME NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO media_assets VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "existing-id",
                        "portrait.png",
                        "image/png",
                        1234,
                        "existing-object.png",
                        "2026-12-08T01:00:00+00:00",
                    ),
                )

            initialize_database(database_url)
            with closing(connect_database(database_url)) as connection:
                asset = connection.execute(
                    "SELECT * FROM media_assets WHERE id = ?", ("existing-id",)
                ).fetchone()

            self.assertEqual(asset["original_filename"], "portrait.png")
            self.assertEqual(asset["storage_key"], "existing-object.png")
            self.assertEqual(asset["size_bytes"], 1234)

    def test_rejects_non_sqlite_database_url_explicitly(self):
        with self.assertRaisesRegex(ValueError, "sqlite3 backend"):
            connect_database("postgresql://localhost/content")

    def test_connection_from_worker_thread_is_usable_by_async_route_thread(self):
        with tempfile.TemporaryDirectory() as directory:
            database_url = "sqlite:///" + (Path(directory) / "thread.db").as_posix()
            initialize_database(database_url)
            with ThreadPoolExecutor(max_workers=1) as executor:
                connection = executor.submit(connect_database, database_url).result()
            try:
                self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
