"""Command-line entry point for data ingestion.

    python -m app.ingest --reference          # seasons, circuits, drivers, ...
    python -m app.ingest --events             # grand_prix + sessions
    python -m app.ingest --reference --events # both, in dependency order

Opens one Jolpica client and one database session, runs the requested
ingestion(s), and commits once on success or rolls back on any failure.
This is the only layer that creates a session and owns the transaction
boundary; everything beneath it takes the session as an argument.
"""

from __future__ import annotations

import argparse
import logging

from app.clients.jolpica import JolpicaClient
from app.database import SessionLocal
from app.ingest.events import ingest_events
from app.ingest.reference import ingest_reference

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.ingest",
        description="Ingest Formula 1 data from the Jolpica API into the database.",
    )
    parser.add_argument(
        "--reference",
        action="store_true",
        help="Ingest reference catalogs: seasons, circuits, drivers, constructors, statuses.",
    )
    parser.add_argument(
        "--events",
        action="store_true",
        help="Ingest the event layer: grand_prix and sessions (requires reference data).",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if not (args.reference or args.events):
        parser.error("nothing to do — pass --reference and/or --events")

    counts: dict[str, int] = {}
    with JolpicaClient() as client, SessionLocal() as session:
        try:
            if args.reference:
                counts.update(ingest_reference(client, session))
            if args.events:
                counts.update(ingest_events(client, session))
            session.commit()
        except Exception:
            session.rollback()
            raise

    log.info("ingest complete: %d total rows", sum(counts.values()))
    for name, count in counts.items():
        print(f"  {name:<13} {count:>6}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())