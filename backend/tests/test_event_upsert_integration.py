"""Integration tests for the event-layer upserts (hit a real database).

Marked ``integration`` so the fast unit job skips them; run locally:

    docker compose up -d
    cd backend && DATABASE_URL="postgresql+psycopg://f1:PW@localhost:5432/f1" \
        .venv/bin/python -m pytest -m integration -q

These seed a SYNTHETIC season (9999) and a synthetic circuit slug that
real data never contains, so they never collide with ingested data, and
every assertion is scoped to the seeded rows. Everything rolls back.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.ingest.schemas import RaceIn, parse_catalog
from app.ingest.upsert import IngestError, upsert_grand_prix, upsert_sessions
from app.models.event import GrandPrix, SessionType
from app.models.event import Session as F1Session
from app.models.reference import Circuit, Season

pytestmark = pytest.mark.integration

# Synthetic season that real F1 data never contains, so seeding cannot collide.
_YEAR = 9999
_ROUND = 1


@pytest.fixture
def session():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set; integration test needs a live database")
    engine = create_engine(url)
    connection = engine.connect()
    transaction = connection.begin()
    db = Session(bind=connection)
    try:
        yield db
    finally:
        db.close()
        transaction.rollback()
        connection.close()


def _seed(session: Session) -> int:
    """Ensure the synthetic season exists and seed a throwaway circuit."""
    if session.get(Season, _YEAR) is None:
        session.add(Season(year=_YEAR))
    circuit = Circuit(ergast_ref="_it_silverstone", name="Silverstone")
    session.add(circuit)
    session.flush()
    return circuit.id


_MODERN = {
    "RaceTable": {
        "Races": [
            {
                "season": str(_YEAR),
                "round": "1",
                "raceName": "_it British Grand Prix",
                "Circuit": {"circuitId": "_it_silverstone", "circuitName": "Silverstone"},
                "date": "9999-07-07",
                "time": "14:00:00Z",
                "FirstPractice": {"date": "9999-07-05", "time": "11:30:00Z"},
                "Qualifying": {"date": "9999-07-06", "time": "14:00:00Z"},
            }
        ]
    }
}


def _ids_for_season(session: Session, year: int) -> dict[int, int]:
    rows = session.execute(
        select(GrandPrix.round, GrandPrix.id).where(GrandPrix.season_year == year)
    ).all()
    return {r: i for r, i in rows}


def test_grand_prix_resolves_circuit_and_is_idempotent(session: Session) -> None:
    circuit_id = _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    circuit_map = {"_it_silverstone": circuit_id}

    upsert_grand_prix(session, races, circuit_map)
    upsert_grand_prix(session, races, circuit_map)  # second pass must not duplicate

    gp = session.scalar(
        select(GrandPrix).where(GrandPrix.season_year == _YEAR, GrandPrix.round == 1)
    )
    assert gp is not None
    assert gp.circuit_id == circuit_id
    assert session.scalar(select(func.count()).where(GrandPrix.season_year == _YEAR)) == 1


def test_sessions_two_phase_and_idempotent(session: Session) -> None:
    circuit_id = _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    upsert_grand_prix(session, races, {"_it_silverstone": circuit_id})

    gp_ids = _ids_for_season(session, _YEAR)  # read back the generated id
    upsert_sessions(session, races, gp_ids)
    upsert_sessions(session, races, gp_ids)  # idempotent

    gp_id = gp_ids[1]
    sessions = session.scalars(select(F1Session).where(F1Session.grand_prix_id == gp_id)).all()
    types = {s.type for s in sessions}
    assert types == {SessionType.RACE, SessionType.FP1, SessionType.QUALIFYING}


def test_openf1_key_survives_reingest(session: Session) -> None:
    circuit_id = _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    upsert_grand_prix(session, races, {"_it_silverstone": circuit_id})
    gp_ids = _ids_for_season(session, _YEAR)
    upsert_sessions(session, races, gp_ids)

    gp_id = gp_ids[1]
    race_session = session.scalar(
        select(F1Session).where(
            F1Session.grand_prix_id == gp_id, F1Session.type == SessionType.RACE
        )
    )
    race_session.openf1_session_key = 999999
    session.flush()

    upsert_sessions(session, races, gp_ids)  # re-ingest must not clobber the key
    session.refresh(race_session)
    assert race_session.openf1_session_key == 999999


def test_missing_circuit_fails_fast(session: Session) -> None:
    _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    with pytest.raises(IngestError):
        upsert_grand_prix(session, races, {})  # empty map -> slug not found


def test_get_or_create_qualifying_session_provisions_when_missing(session: Session) -> None:
    """Regression: pre-2006 rounds have qualifying results but no qualifying
    session from the schedule. The event-layer helper must provision one on
    demand (null scheduled_start) so those results can attach.
    """
    from app.ingest.events import get_or_create_qualifying_sessions

    circuit_id = _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    upsert_grand_prix(session, races, {"_it_silverstone": circuit_id})
    gp_ids = _ids_for_season(session, _YEAR)
    # Only a race session exists (mimic the pre-2006 gap: no qualifying session).
    upsert_sessions(session, races, gp_ids)
    session.execute(
        F1Session.__table__.delete().where(
            F1Session.grand_prix_id == gp_ids[_ROUND], F1Session.type == SessionType.QUALIFYING
        )
    )
    before = session.scalar(
        select(func.count())
        .select_from(F1Session)
        .where(F1Session.grand_prix_id == gp_ids[_ROUND], F1Session.type == SessionType.QUALIFYING)
    )
    assert before == 0

    result = get_or_create_qualifying_sessions(session, _YEAR, {_ROUND})

    assert _ROUND in result
    provisioned = session.get(F1Session, result[_ROUND])
    assert provisioned.type == SessionType.QUALIFYING
    assert provisioned.scheduled_start is None  # no schedule for this era


def test_get_or_create_qualifying_session_is_idempotent(session: Session) -> None:
    """Calling the provisioner twice must not create a second qualifying
    session for the same round (ON CONFLICT DO NOTHING)."""
    from app.ingest.events import get_or_create_qualifying_sessions

    circuit_id = _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    upsert_grand_prix(session, races, {"_it_silverstone": circuit_id})
    gp_ids = _ids_for_season(session, _YEAR)

    first = get_or_create_qualifying_sessions(session, _YEAR, {_ROUND})
    second = get_or_create_qualifying_sessions(session, _YEAR, {_ROUND})

    assert first[_ROUND] == second[_ROUND]  # same session id, not a new one
    count = session.scalar(
        select(func.count())
        .select_from(F1Session)
        .where(F1Session.grand_prix_id == gp_ids[_ROUND], F1Session.type == SessionType.QUALIFYING)
    )
    assert count == 1