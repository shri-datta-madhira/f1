"""Integration tests for the results-layer upserts (hit a real database).

Marked ``integration`` so the fast unit job skips them; run locally:

    docker compose up -d
    cd backend && DATABASE_URL="postgresql+psycopg://f1:PW@localhost:5432/f1" \
        .venv/bin/python -m pytest -m integration -q

These seed their own minimal reference + event rows (with synthetic slugs
that real data never contains), exercise the upserts, and roll everything
back, leaving the database untouched.
"""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.ingest.schemas import QualiResultsBlock, RaceResultsBlock, parse_catalog
from app.ingest.upsert import IngestError, upsert_quali_results, upsert_race_results
from app.models.event import GrandPrix, QualiResults, RaceResults
from app.models.event import Session as F1Session
from app.models.event import SessionType, Status
from app.models.reference import Circuit, Constructor, Driver, Season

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


def _seed(session: Session) -> dict:
    """Seed minimal reference + event rows and return the ids ingestion needs."""
    if session.get(Season, 9999) is None:
        session.add(Season(year=9999))  # synthetic year unused by real data
    circuit = Circuit(ergast_ref="_it_circuit", name="Test Circuit")
    driver = Driver(ergast_ref="_it_driver", forename="Test", surname="Driver")
    constructor = Constructor(ergast_ref="_it_team", name="Test Team")
    session.add_all([circuit, driver, constructor])
    # statuses preserve canonical ids; guard against the real ones existing
    if session.get(Status, 1) is None:
        session.add(Status(id=1, label="Finished"))
    session.flush()
    gp = GrandPrix(
        season_year=9999, round=1, circuit_id=circuit.id, name="Test GP", race_date=date(9999, 1, 1)
    )
    session.add(gp)
    session.flush()
    race = F1Session(grand_prix_id=gp.id, type=SessionType.RACE)
    quali = F1Session(grand_prix_id=gp.id, type=SessionType.QUALIFYING)
    session.add_all([race, quali])
    session.flush()
    return {
        "round": 1,
        "race_session": race.id,
        "quali_session": quali.id,
        "driver": driver.id,
        "constructor": constructor.id,
    }


_RACE = {
    "RaceTable": {
        "Races": [
            {
                "season": "9999",
                "round": "1",
                "Results": [
                    {
                        "position": "1",
                        "points": "25",
                        "grid": "1",
                        "laps": "57",
                        "status": "Finished",
                        "Driver": {"driverId": "_it_driver"},
                        "Constructor": {"constructorId": "_it_team"},
                        "FastestLap": {"rank": "1"},
                    }
                ],
            }
        ]
    }
}
_QUALI = {
    "RaceTable": {
        "Races": [
            {
                "season": "9999",
                "round": "1",
                "QualifyingResults": [
                    {
                        "position": "1",
                        "Driver": {"driverId": "_it_driver"},
                        "Constructor": {"constructorId": "_it_team"},
                        "Q1": "1:30.1",
                        "Q2": "1:29.9",
                        "Q3": "1:29.1",
                    }
                ],
            }
        ]
    }
}


def test_race_results_resolve_fks_and_idempotent(session: Session) -> None:
    ids = _seed(session)
    blocks = parse_catalog(_RACE, RaceResultsBlock)
    args = (
        {ids["round"]: ids["race_session"]},
        {"_it_driver": ids["driver"]},
        {"_it_team": ids["constructor"]},
        {"Finished": 1},
    )
    upsert_race_results(session, blocks, *args)
    upsert_race_results(session, blocks, *args)  # idempotent

    row = session.scalar(select(RaceResults).where(RaceResults.session_id == ids["race_session"]))
    assert row is not None
    assert row.driver_id == ids["driver"]
    assert row.constructor_id == ids["constructor"]
    assert row.status_id == 1
    assert row.points == Decimal("25.00")
    assert row.fastest_lap_rank == 1
    assert (
        session.scalar(select(func.count()).where(RaceResults.session_id == ids["race_session"]))
        == 1
    )


def test_quali_results_handle_missing_q2_q3(session: Session) -> None:
    ids = _seed(session)
    quali = dict(_QUALI)
    quali["RaceTable"]["Races"][0]["QualifyingResults"][0].pop("Q2")
    quali["RaceTable"]["Races"][0]["QualifyingResults"][0].pop("Q3")
    blocks = parse_catalog(quali, QualiResultsBlock)
    upsert_quali_results(
        session,
        blocks,
        {ids["round"]: ids["quali_session"]},
        {"_it_driver": ids["driver"]},
        {"_it_team": ids["constructor"]},
    )
    row = session.scalar(select(QualiResults).where(QualiResults.session_id == ids["quali_session"]))
    assert row is not None
    assert row.q1 == "1:30.1"
    assert row.q2 is None and row.q3 is None


def test_unknown_status_fails_fast(session: Session) -> None:
    ids = _seed(session)
    blocks = parse_catalog(_RACE, RaceResultsBlock)
    with pytest.raises(IngestError):
        upsert_race_results(
            session,
            blocks,
            {ids["round"]: ids["race_session"]},
            {"_it_driver": ids["driver"]},
            {"_it_team": ids["constructor"]},
            {},  # empty status map -> "Finished" not found
        )


def test_shared_drive_duplicate_collapses_to_one_row(session: Session) -> None:
    """Regression: 1950s shared drives list one driver twice in a race, which
    collides on (session_id, driver_id). The within-batch dedup in _upsert must
    collapse them to one row rather than raising a CardinalityViolation.
    """
    ids = _seed(session)
    shared_drive = {
        "RaceTable": {
            "Races": [
                {
                    "season": "9999",
                    "round": "1",
                    "Results": [
                        {
                            "position": "1",
                            "points": "9",
                            "grid": "1",
                            "laps": "70",
                            "status": "Finished",
                            "Driver": {"driverId": "_it_driver"},
                            "Constructor": {"constructorId": "_it_team"},
                        },
                        {
                            "position": "2",
                            "points": "6",
                            "grid": "1",
                            "laps": "70",
                            "status": "Finished",
                            "Driver": {"driverId": "_it_driver"},  # same driver again
                            "Constructor": {"constructorId": "_it_team"},
                        },
                    ],
                }
            ]
        }
    }
    blocks = parse_catalog(shared_drive, RaceResultsBlock)
    # Must not raise, and must land exactly one row for this driver+session.
    upsert_race_results(
        session,
        blocks,
        {ids["round"]: ids["race_session"]},
        {"_it_driver": ids["driver"]},
        {"_it_team": ids["constructor"]},
        {"Finished": 1},
    )
    count = session.scalar(select(func.count()).where(RaceResults.session_id == ids["race_session"]))
    assert count == 1