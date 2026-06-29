"""Integration tests for reference-catalog upserts (hit a real database).

This is the project's FIRST database-hitting test — the trigger to split
CI into unit vs. integration jobs. It is marked ``integration`` so the
fast unit job can exclude it; run it locally against your Docker Postgres:

    docker compose up -d
    cd backend && .venv/bin/python -m pytest -m integration -q

It needs DATABASE_URL to point at a Postgres where the schema exists
(your migrated local DB). Each test runs inside a transaction that is
rolled back, so it never leaves rows behind.
"""

from __future__ import annotations

import os

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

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
from app.models.event import Status
from app.models.reference import Circuit, Constructor, Driver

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
        transaction.rollback()  # leave the database exactly as we found it
        connection.close()


# Jolpica-shaped fixtures (camelCase keys, all-string scalars, nested Location).
_SEASONS = {"SeasonTable": {"Seasons": [{"season": "2024"}, {"season": "2025"}]}}
_CIRCUITS = {
    "CircuitTable": {
        "Circuits": [
            {
                "circuitId": "_it_monza",
                "circuitName": "Monza",
                "Location": {
                    "lat": "45.6156",
                    "long": "9.28111",
                    "locality": "Monza",
                    "country": "Italy",
                },
            }
        ]
    }
}
_DRIVERS = {
    "DriverTable": {
        "Drivers": [
            {
                "driverId": "_it_hamilton",
                "permanentNumber": "44",
                "code": "HAM",
                "givenName": "Lewis",
                "familyName": "Hamilton",
                "dateOfBirth": "1985-01-07",
                "nationality": "British",
            },
            {"driverId": "_it_fangio", "givenName": "Juan", "familyName": "Fangio"},
        ]
    }
}
_CONSTRUCTORS = {
    "ConstructorTable": {
        "Constructors": [
            {"constructorId": "_it_ferrari", "name": "Ferrari", "nationality": "Italian"}
        ]
    }
}
_STATUSES = {"StatusTable": {"Status": [{"statusId": "1", "count": "100", "status": "Finished"}]}}


def test_reference_upserts_are_idempotent(session: Session) -> None:
    def run() -> None:
        upsert_seasons(session, parse_catalog(_SEASONS, SeasonIn))
        upsert_circuits(session, parse_catalog(_CIRCUITS, CircuitIn))
        upsert_drivers(session, parse_catalog(_DRIVERS, DriverIn))
        upsert_constructors(session, parse_catalog(_CONSTRUCTORS, ConstructorIn))
        upsert_statuses(session, parse_catalog(_STATUSES, StatusIn))

    run()
    run()  # second pass must not duplicate anything

    assert session.scalar(select(func.count()).where(Circuit.ergast_ref == "_it_monza")) == 1
    assert session.scalar(select(func.count()).where(Driver.ergast_ref == "_it_hamilton")) == 1
    assert session.scalar(select(func.count()).where(Constructor.ergast_ref == "_it_ferrari")) == 1


def test_constructor_branding_survives_reingest(session: Session) -> None:
    upsert_constructors(session, parse_catalog(_CONSTRUCTORS, ConstructorIn))
    session.execute(
        text("UPDATE constructors SET color = :c WHERE ergast_ref = :r"),
        {"c": "#E8002D", "r": "_it_ferrari"},
    )
    upsert_constructors(session, parse_catalog(_CONSTRUCTORS, ConstructorIn))  # re-ingest

    ferrari = session.scalar(select(Constructor).where(Constructor.ergast_ref == "_it_ferrari"))
    assert ferrari is not None
    assert ferrari.color == "#E8002D"  # our branding was not clobbered


def test_typed_casts_and_sparse_fields(session: Session) -> None:
    upsert_drivers(session, parse_catalog(_DRIVERS, DriverIn))

    hamilton = session.scalar(select(Driver).where(Driver.ergast_ref == "_it_hamilton"))
    assert hamilton is not None
    assert hamilton.permanent_number == 44
    assert str(hamilton.dob) == "1985-01-07"

    fangio = session.scalar(select(Driver).where(Driver.ergast_ref == "_it_fangio"))
    assert fangio is not None
    assert fangio.permanent_number is None
    assert fangio.code is None


def test_status_preserves_canonical_id(session: Session) -> None:
    upsert_statuses(session, parse_catalog(_STATUSES, StatusIn))
    status = session.get(Status, 1)
    assert status is not None
    assert status.label == "Finished"