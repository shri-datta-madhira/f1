"""Command-line entry point for data ingestion.

    python -m app.ingest --reference
"""

from __future__ import annotations

import argparse
import logging

from app.clients.jolpica import JolpicaClient
from app.database import SessionLocal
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
        help="Ingest the five reference catalogs: seasons, circuits, drivers, "
        "constructors, statuses.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if not args.reference:
        parser.error("nothing to do — pass --reference")

    with JolpicaClient() as client, SessionLocal() as session:
        try:
            counts = ingest_reference(client, session)
            session.commit()
        except Exception:
            session.rollback()
            raise

    log.info("reference ingest complete: %d total rows", sum(counts.values()))
    for name, count in counts.items():
        print(f"  {name:<13} {count:>5}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())