import sqlite3
from pathlib import Path


DATABASES = {
    "ads": "ads.sqlite",
    "scopes": "case_scopes.sqlite",
    "delivery": "delivery_report.sqlite",
    "outcomes": "outcome_reports.sqlite",
    "secondary": "secondary_reports.sqlite",
    "limits": "ad_limits.sqlite",
    "ab_tests": "ab_tests.sqlite",
    "video": "video_segment_metrics.sqlite",
}


class Database:
    def __init__(self, dataset_dir=None):
        self.dataset_dir = Path(dataset_dir) if dataset_dir else (
            Path(__file__).resolve().parents[2] / "dataset"
        )
        self.connections = {}

    def connect(self):
        for name, filename in DATABASES.items():
            path = (self.dataset_dir / filename).resolve()
            if not path.is_file():
                raise FileNotFoundError(f"Missing database: {path}")

            uri = path.as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True)
            connection.row_factory = sqlite3.Row
            self.connections[name] = connection

        return self

    def fetch_all(self, database, table):
        if database not in self.connections:
            raise ValueError(f"Unknown database: {database}")

        connection = self.connections[database]
        existing = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }

        if table not in existing:
            raise ValueError(f"Unknown table: {table}")

        return [
            dict(row)
            for row in connection.execute(f'SELECT * FROM "{table}"')
        ]

    def close(self):
        for connection in self.connections.values():
            connection.close()
        self.connections.clear()

    def __enter__(self):
        return self.connect()

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
