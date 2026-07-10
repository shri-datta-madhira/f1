"""Orchestration for the results layer: race_results + quali_results.

For each season already in the database it ingests three things and
attaches them to the sessions built by the event layer:

  * race results   -> the season's ``race`` sessions   (/{season}/results.json)
  * qualifying     -> the season's ``qualifying`` sessions (/{season}/qualifying.json)
  * sprint results -> the season's ``sprint`` sessions, per sprint round only
                      (/{season}/{round}/sprint.json)

Sprint results share the ``race_results`` table (it umbrellas both racing
session types), so they go through the same upsert against the sprint
session's id. Sprint is fetched per round, but only for rounds that
actually have a sprint session, so it costs ~30 requests total rather
than one per round across history.

Requires the reference and event layers first (drivers, constructors,
statuses, and sessions must exist). Does not commit — the caller owns the
transaction.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clients.jolpica import JolpicaClient
from app.ingest.events import get_or_create_qualifying_sessions
from app.ingest.schemas import (
    QualiResultsBlock,
    RaceResultsBlock,
    SprintResultsBlock,
    parse_catalog,
)
from app.ingest.upsert import IngestError, upsert_quali_results, upsert_race_results
from app.models.event import GrandPrix, Session as F1Session, SessionType, Status
from app.models.reference import Constructor, Driver, Season

log = logging.getLogger(__name__)


def _ref_map(session: Session, model, ref_col, id_col=None) -> dict[str, int]:
    id_col = id_col if id_col is not None else model.id
    rows = session.execute(select(ref_col, id_col)).all()
    return {ref: rid for ref, rid in rows}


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


def ingest_results(client: JolpicaClient, session: Session) -> dict[str, int]:
    """Ingest race, sprint, and qualifying results for every season.

    Returns processed-row counts. Raises IngestError if reference data
    (drivers) is missing.
    """
    driver_map = _ref_map(session, Driver, Driver.ergast_ref)
    constructor_map = _ref_map(session, Constructor, Constructor.ergast_ref)
    status_map = _ref_map(session, Status, Status.label, Status.id)
    if not driver_map:
        raise IngestError("no drivers in the database — run reference + event ingestion first")

    seasons = session.execute(select(Season.year).order_by(Season.year)).scalars().all()
    totals = {"race_results": 0, "quali_results": 0}

    for year in seasons:
        # Race results -> race sessions (season-level fetch).
        race_sessions = _session_id_map(session, year, SessionType.RACE)
        race_blocks: list[RaceResultsBlock] = []
        for page in client.paginate(f"{year}/results"):
            race_blocks.extend(parse_catalog(page, RaceResultsBlock))
        totals["race_results"] += upsert_race_results(
            session, race_blocks, race_sessions, driver_map, constructor_map, status_map
        )

        # Qualifying -> qualifying sessions (season-level fetch).
        quali_blocks: list[QualiResultsBlock] = []
        for page in client.paginate(f"{year}/qualifying"):
            quali_blocks.extend(parse_catalog(page, QualiResultsBlock))
        # Guarantee a qualifying session exists for every round that has
        # results. Pre-2006 the races feed carried no qualifying schedule, so
        # the event layer created no qualifying session; provisioning it here
        # (creation still owned by the event-layer helper) recovers ~1994-2005
        # qualifying that would otherwise have nowhere to attach.
        quali_rounds = {block.round for block in quali_blocks}
        quali_sessions = get_or_create_qualifying_sessions(session, year, quali_rounds)
        totals["quali_results"] += upsert_quali_results(
            session, quali_blocks, quali_sessions, driver_map, constructor_map
        )

        # Sprint results -> sprint sessions (per-round, sprint rounds only).
        sprint_sessions = _session_id_map(session, year, SessionType.SPRINT)
        for round_ in sprint_sessions:
            sprint_blocks: list[SprintResultsBlock] = []
            for page in client.paginate(f"{year}/{round_}/sprint"):
                sprint_blocks.extend(parse_catalog(page, SprintResultsBlock))
            totals["race_results"] += upsert_race_results(
                session, sprint_blocks, sprint_sessions, driver_map, constructor_map, status_map
            )

        log.info("season %d: results ingested", year)

    return totals