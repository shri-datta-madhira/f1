"""Orchestration for ingesting the five reference catalogs.

Walks each catalog in order, paginating the Jolpica response, parsing
every page through the typed boundary, and upserting the result. It does
NOT commit — the caller (the CLI) owns the transaction, so the whole
reference chain is one unit of work that either lands completely or rolls
back.

The five catalogs have no foreign keys among themselves, so order is not
a correctness constraint here; it is simply the order the event tables
will later depend on (a race result needs its driver/constructor/circuit
rows to already exist).
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.clients.jolpica import JolpicaClient
from app.ingest.schemas import (
    CircuitIn,
    ConstructorIn,
    DriverIn,
    SeasonIn,
    StatusIn,
    parse_catalog,
)
from app.ingest.upsert import (
    upsert_circuits,
    upsert_constructors,
    upsert_drivers,
    upsert_seasons,
    upsert_statuses,
)

log = logging.getLogger(__name__)

# (endpoint path, parsing model, upsert function), in dependency order.
REFERENCE_CATALOGS = (
    ("seasons", SeasonIn, upsert_seasons),
    ("circuits", CircuitIn, upsert_circuits),
    ("drivers", DriverIn, upsert_drivers),
    ("constructors", ConstructorIn, upsert_constructors),
    ("status", StatusIn, upsert_statuses),
)


def ingest_reference(client: JolpicaClient, session: Session) -> dict[str, int]:
    """Fetch, parse, and upsert all reference catalogs. Returns row counts.

    The caller is responsible for committing the session.
    """
    counts: dict[str, int] = {}
    for path, model, upsert_fn in REFERENCE_CATALOGS:
        records: list = []
        for page in client.paginate(path):
            records.extend(parse_catalog(page, model))
        counts[path] = upsert_fn(session, records)
        log.info("parsed and upserted %d records from /%s", counts[path], path)
    return counts