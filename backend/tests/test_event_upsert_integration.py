"""Integration tests for the event-layer upserts (hit a real database).

Marked ``integration`` so the fast unit job skips them; run locally:

    docker compose up -d
    cd backend && DATABASE_URL="postgresql+psycopg://f1:PW@localhost:5432/f1" \
        .venv/bin/python -m pytest -m integration -q

Each test seeds its own reference rows (a season + circuit), exercises the
upserts, and rolls everything back, so the database is left untouched.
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
    """Ensure the season exists and seed a throwaway circuit; return its id.

    Season 2024 is owned by real reference data, so we upsert-or-skip it
    rather than blindly insert (which would collide on the PK). The circuit
    uses a synthetic slug that real data never contains.
    """
    if session.get(Season, 2024) is None:
        session.add(Season(year=2024))
    circuit = Circuit(ergast_ref="_it_silverstone", name="Silverstone")
    session.add(circuit)
    session.flush()
    return circuit.id


_MODERN = {
    "RaceTable": {
        "Races": [
            {
                "season": "2024",
                "round": "1",
                "raceName": "_it British Grand Prix",
                "Circuit": {"circuitId": "_it_silverstone", "circuitName": "Silverstone"},
                "date": "2024-07-07",
                "time": "14:00:00Z",
                "FirstPractice": {"date": "2024-07-05", "time": "11:30:00Z"},
                "Qualifying": {"date": "2024-07-06", "time": "14:00:00Z"},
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
        select(GrandPrix).where(GrandPrix.season_year == 2024, GrandPrix.round == 1)
    )
    assert gp is not None
    assert gp.circuit_id == circuit_id
    assert session.scalar(select(func.count()).where(GrandPrix.season_year == 2024)) == 1


def test_sessions_two_phase_and_idempotent(session: Session) -> None:
    circuit_id = _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    upsert_grand_prix(session, races, {"_it_silverstone": circuit_id})

    gp_ids = _ids_for_season(session, 2024)  # read back the generated id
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
    gp_ids = _ids_for_season(session, 2024)
    upsert_sessions(session, races, gp_ids)

    # Simulate an OpenF1 key landing later, then a re-ingest of the schedule.
    gp_id = gp_ids[1]
    race_session = session.scalar(
        select(F1Session).where(
            F1Session.grand_prix_id == gp_id, F1Session.type == SessionType.RACE
        )
    )
    race_session.openf1_session_key = 9999
    session.flush()

    upsert_sessions(session, races, gp_ids)  # re-ingest must not clobber the key
    session.refresh(race_session)
    assert race_session.openf1_session_key == 9999


def test_missing_circuit_fails_fast(session: Session) -> None:
    _seed(session)
    races = parse_catalog(_MODERN, RaceIn)
    with pytest.raises(IngestError):
        upsert_grand_prix(session, races, {})  # empty map -> slug not found