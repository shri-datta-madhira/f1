"""Orchestration for the event layer: grand_prix + sessions.

For each season already in the database, this fetches the race calendar,
upserts the weekends, reads their generated ids back, then upserts each
weekend's sessions against those ids. It requires the reference layer
(seasons + circuits) to exist first, since grand_prix carries foreign
keys into both. Like the reference orchestration, it does not commit —
the caller owns the transaction.

The two-phase shape (write weekends, read ids, write sessions) exists
because sessions.grand_prix_id points at an auto-generated primary key:
the id does not exist until the grand_prix row is inserted.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.clients.jolpica import JolpicaClient
from app.ingest.schemas import RaceIn, parse_catalog
from app.ingest.upsert import IngestError, upsert_grand_prix, upsert_sessions
from app.models.event import GrandPrix, SessionType
from app.models.event import Session as F1Session
from app.models.reference import Circuit, Season

log = logging.getLogger(__name__)


def _circuit_id_map(session: Session) -> dict[str, int]:
    """{circuits.ergast_ref: circuits.id} for resolving race -> circuit FKs."""
    rows = session.execute(select(Circuit.ergast_ref, Circuit.id)).all()
    return {ergast_ref: circuit_id for ergast_ref, circuit_id in rows}


def _grand_prix_id_map(session: Session, season_year: int) -> dict[int, int]:
    """{round: grand_prix.id} for one season, read after the weekends are written."""
    rows = session.execute(
        select(GrandPrix.round, GrandPrix.id).where(GrandPrix.season_year == season_year)
    ).all()
    return {round_: grand_prix_id for round_, grand_prix_id in rows}


def get_or_create_qualifying_sessions(
    session: Session, season_year: int, rounds: set[int]
) -> dict[int, int]:
    """Guarantee a ``qualifying`` session exists for each given round.

    Session creation is owned here, in the event layer — not in the results
    layer that calls this. The races feed only carries a Qualifying schedule
    block from ~2006 onward, so for 1994-2005 no qualifying session was created
    from the schedule even though qualifying RESULTS exist. This provisions the
    missing sessions on demand (with a null scheduled_start, since the feed gave
    no time) so those results have somewhere to attach.

    Returns ``{round: qualifying_session_id}`` for the requested rounds.
    """
    if not rounds:
        return {}

    grand_prix_id_map = _grand_prix_id_map(session, season_year)
    rows = [
        {
            "grand_prix_id": grand_prix_id_map[round_],
            "type": SessionType.QUALIFYING,
            "scheduled_start": None,  # schedule not provided for this era
        }
        for round_ in sorted(rounds)
        if round_ in grand_prix_id_map
    ]
    if rows:
        # ON CONFLICT DO NOTHING: a qualifying session created earlier (from a
        # post-2006 schedule) is left exactly as it is, times intact.
        statement = (
            insert(F1Session)
            .values(rows)
            .on_conflict_do_nothing(index_elements=["grand_prix_id", "type"])
        )
        session.execute(statement)

    return _session_id_map(session, season_year, SessionType.QUALIFYING)


def _session_id_map(
    session: Session, season_year: int, session_type: SessionType
) -> dict[int, int]:
    """{round: session_id} for one season and one session type."""
    rows = session.execute(
        select(GrandPrix.round, F1Session.id)
        .join(F1Session, F1Session.grand_prix_id == GrandPrix.id)
        .where(GrandPrix.season_year == season_year, F1Session.type == session_type)
    ).all()
    return {round_: session_id for round_, session_id in rows}


def ingest_events(client: JolpicaClient, session: Session) -> dict[str, int]:
    """Ingest grand_prix and sessions for every season in the database.

    Returns processed-row counts. Requires reference data; raises
    IngestError if no circuits are present.
    """
    circuit_map = _circuit_id_map(session)
    if not circuit_map:
        raise IngestError("no circuits in the database — run reference ingestion first")

    seasons = session.execute(select(Season.year).order_by(Season.year)).scalars().all()
    totals = {"grand_prix": 0, "sessions": 0}

    for year in seasons:
        races: list[RaceIn] = []
        for page in client.paginate(f"{year}/races"):
            races.extend(parse_catalog(page, RaceIn))
        if not races:
            continue

        totals["grand_prix"] += upsert_grand_prix(session, races, circuit_map)
        grand_prix_id_map = _grand_prix_id_map(session, year)
        totals["sessions"] += upsert_sessions(session, races, grand_prix_id_map)
        log.info("season %d: %d weekends ingested", year, len(races))

    return totals