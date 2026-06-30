"""Idempotent upserts for the five reference catalogs.

Each function takes parsed Pydantic objects (the typed boundary in
``schemas.py``) and writes them with PostgreSQL ``INSERT ... ON CONFLICT``.
That makes every ingest re-runnable: running it twice never duplicates a
row and always refreshes the API-sourced fields, so a crashed or repeated
backfill is always safe.

Transaction ownership: these functions ``execute`` but never ``commit``.
The caller (the ingest CLI) owns the session and the transaction
boundary, so it can wrap the whole reference chain in one unit of work
and roll back cleanly on failure. Mixing commits in here would take that
control away.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.ingest.schemas import (
    CircuitIn,
    ConstructorIn,
    DriverIn,
    SeasonIn,
    StatusIn,
)
from app.models.event import Status
from app.models.reference import Circuit, Constructor, Driver, Season


def _upsert(
    session: Session,
    model: type,
    rows: list[dict],
    *,
    index_elements: list[str],
    update_columns: list[str],
) -> int:
    """Bulk INSERT ... ON CONFLICT for one table. Returns rows processed.

    With ``update_columns`` we DO UPDATE those columns from the proposed
    row (``excluded``); with an empty list we DO NOTHING (used by tables
    whose only column is the conflict key, like ``seasons``). One
    statement handles the whole batch — far cheaper than row-by-row.
    """
    if not rows:
        return 0

    statement = insert(model).values(rows)
    if update_columns:
        statement = statement.on_conflict_do_update(
            index_elements=index_elements,
            set_={col: getattr(statement.excluded, col) for col in update_columns},
        )
    else:
        statement = statement.on_conflict_do_nothing(index_elements=index_elements)

    session.execute(statement)
    return len(rows)


def upsert_seasons(session: Session, seasons: Sequence[SeasonIn]) -> int:
    """seasons holds only its key (year), so conflicts DO NOTHING."""
    rows = [s.model_dump() for s in seasons]
    return _upsert(session, Season, rows, index_elements=["year"], update_columns=[])


def upsert_circuits(session: Session, circuits: Sequence[CircuitIn]) -> int:
    rows = [c.model_dump() for c in circuits]
    return _upsert(
        session,
        Circuit,
        rows,
        index_elements=["ergast_ref"],
        update_columns=["name", "locality", "country", "lat", "lng", "alt"],
    )


def upsert_drivers(session: Session, drivers: Sequence[DriverIn]) -> int:
    rows = [d.model_dump() for d in drivers]
    return _upsert(
        session,
        Driver,
        rows,
        index_elements=["ergast_ref"],
        update_columns=["permanent_number", "code", "forename", "surname", "dob", "nationality"],
    )


def upsert_constructors(session: Session, constructors: Sequence[ConstructorIn]) -> int:
    """color / logo_url are our hand-supplied branding, NOT from the API.

    They are deliberately absent from update_columns (and from the parsed
    row), so a re-ingest refreshes name/nationality but never clobbers
    branding we set ourselves.
    """
    rows = [c.model_dump() for c in constructors]
    return _upsert(
        session,
        Constructor,
        rows,
        index_elements=["ergast_ref"],
        update_columns=["name", "nationality"],
    )


def upsert_statuses(session: Session, statuses: Sequence[StatusIn]) -> int:
    """Keeps Jolpica's canonical statusId as the primary key."""
    rows = [s.model_dump() for s in statuses]
    return _upsert(
        session,
        Status,
        rows,
        index_elements=["id"],
        update_columns=["label"],
    )

# ---------------------------------------------------------------------------
# Event layer: grand_prix + sessions (foreign keys into the reference tables)
# ---------------------------------------------------------------------------
 
from collections.abc import Mapping  # noqa: E402
 
from app.ingest.schemas import RaceIn  # noqa: E402
from app.models.event import GrandPrix  # noqa: E402
from app.models.event import Session as SessionModel  # noqa: E402  (avoid orm Session clash)
 
 
class IngestError(RuntimeError):
    """A precondition for ingestion was not met (e.g. missing reference data)."""
 
 
def upsert_grand_prix(
    session: Session,
    races: Sequence[RaceIn],
    circuit_map: Mapping[str, int],
) -> int:
    """Upsert one grand_prix row per race, resolving circuit slug -> id.
 
    ``circuit_map`` is ``{circuits.ergast_ref: circuits.id}``, loaded once by
    the caller. A slug missing from it means the reference layer has not been
    run (or is stale) — we fail fast rather than insert a dangling FK.
    """
    rows = []
    for race in races:
        circuit_id = circuit_map.get(race.circuit_ref)
        if circuit_id is None:
            raise IngestError(
                f"circuit {race.circuit_ref!r} not found in the database; "
                "run reference ingestion first"
            )
        rows.append(
            {
                "season_year": race.season_year,
                "round": race.round,
                "circuit_id": circuit_id,
                "name": race.name,
                "race_date": race.race_date,
                "race_time": race.race_time,
            }
        )
    return _upsert(
        session,
        GrandPrix,
        rows,
        index_elements=["season_year", "round"],
        update_columns=["circuit_id", "name", "race_date", "race_time"],
    )
 
 
def upsert_sessions(
    session: Session,
    races: Sequence[RaceIn],
    grand_prix_id_map: Mapping[int, int],
) -> int:
    """Upsert every session for each race, resolving round -> grand_prix.id.
 
    ``grand_prix_id_map`` is ``{round: grand_prix.id}`` for the season, read
    back by the caller AFTER the grand_prix rows are written (their ids are
    generated on insert). openf1_session_key is intentionally never written
    here — it is populated later from OpenF1, so a re-ingest must not clobber
    it (same protection as constructor branding).
    """
    rows = []
    for race in races:
        grand_prix_id = grand_prix_id_map.get(race.round)
        if grand_prix_id is None:
            raise IngestError(f"no grand_prix id for {race.season_year} round {race.round}")
        for session_type, scheduled_start in race.session_specs():
            rows.append(
                {
                    "grand_prix_id": grand_prix_id,
                    "type": session_type,
                    "scheduled_start": scheduled_start,
                }
            )
    return _upsert(
        session,
        SessionModel,
        rows,
        index_elements=["grand_prix_id", "type"],
        update_columns=["scheduled_start"],
    )
 