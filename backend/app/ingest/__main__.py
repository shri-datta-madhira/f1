"""Command-line entry point for data ingestion.

    python -m app.ingest --reference   # seasons, circuits, drivers, ...
    python -m app.ingest --events      # grand_prix + sessions
    python -m app.ingest --results     # race_results + quali_results
    python -m app.ingest --all         # everything, in dependency order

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
from app.ingest.results import ingest_results

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.ingest",
        description="Ingest Formula 1 data from the Jolpica API into the database.",
    )
    parser.add_argument("--reference", action="store_true", help="Reference catalogs.")
    parser.add_argument(
        "--events", action="store_true", help="grand_prix + sessions (needs reference)."
    )
    parser.add_argument(
        "--results", action="store_true", help="race + quali results (needs events)."
    )
    parser.add_argument("--all", action="store_true", help="All layers, in dependency order.")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    run_reference = args.reference or args.all
    run_events = args.events or args.all
    run_results = args.results or args.all
    if not (run_reference or run_events or run_results):
        parser.error("nothing to do — pass --reference, --events, --results, or --all")

    counts: dict[str, int] = {}
    with JolpicaClient() as client, SessionLocal() as session:
        try:
            if run_reference:
                counts.update(ingest_reference(client, session))
            if run_events:
                counts.update(ingest_events(client, session))
            if run_results:
                counts.update(ingest_results(client, session))
            session.commit()
        except Exception:
            session.rollback()
            raise

    log.info("ingest complete: %d total rows", sum(counts.values()))
    for name, count in counts.items():
        print(f"  {name:<16} {count:>7}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())