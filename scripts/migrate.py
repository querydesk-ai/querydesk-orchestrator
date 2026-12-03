"""
Apply migrations/*.sql to the orchestrator's Postgres (POSTGRES_DSN), or
migrations/ticketing/*.sql to the ticketing service's (TICKETING_POSTGRES_DSN)
with --service ticketing, in file name order, each in its own transaction.
Applied files are tracked in each database's schema_migrations, so a second
run is a no-op. Plain SQL: no Alembic, no ORM.

An applied migration is never edited: add a new numbered file instead.

Usage:
    uv run scripts/migrate.py            # apply what's pending
    uv run scripts/migrate.py --status   # list applied and pending, change nothing
    uv run scripts/migrate.py --service ticketing   # the ticketing service's database
"""

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Allow running as a plain script without an editable install (src/ layout).
sys.path.insert(0, str(ROOT / "src"))

import asyncpg  # noqa: E402

from querydesk.core.config import settings  # noqa: E402

# Each service: its migrations folder, its DSN setting and that setting's env name.
SERVICES = {
    "orchestrator": (ROOT / "migrations", "postgres_dsn", "POSTGRES_DSN"),
    "ticketing": (
        ROOT / "migrations" / "ticketing",
        "ticketing_postgres_dsn",
        "TICKETING_POSTGRES_DSN",
    ),
}

_TRACKING = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename   text        PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


async def migrate(status_only: bool, service: str = "orchestrator") -> int:
    migrations_dir, dsn_setting, env_name = SERVICES[service]
    dsn = getattr(settings, dsn_setting)
    if not dsn:
        print(f"{env_name} missing from .env")
        return 1

    files = sorted(migrations_dir.glob("*.sql"))
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(_TRACKING)
        applied = {
            r["filename"] for r in await conn.fetch("SELECT filename FROM schema_migrations")
        }
        pending = [f for f in files if f.name not in applied]

        for f in files:
            print(f"  {'applied' if f.name in applied else 'pending'}  {f.name}")
        if status_only:
            return 0
        if not pending:
            print("Nothing to apply.")
            return 0

        for f in pending:
            async with conn.transaction():
                await conn.execute(f.read_text(encoding="utf-8"))
                await conn.execute("INSERT INTO schema_migrations (filename) VALUES ($1)", f.name)
            print(f"Applied {f.name}")
        return 0
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--status", action="store_true", help="list migrations, apply nothing")
    parser.add_argument("--service", choices=sorted(SERVICES), default="orchestrator")
    args = parser.parse_args()
    sys.exit(asyncio.run(migrate(args.status, args.service)))


if __name__ == "__main__":
    main()
