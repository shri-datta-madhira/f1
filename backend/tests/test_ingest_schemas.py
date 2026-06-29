"""Tests for the reference-catalog parsing boundary.

Fixtures use the real Jolpica response shapes (camelCase keys, all-string
scalars, nested Location) so these tests double as documentation of what
the API actually sends.
"""

from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from app.ingest.schemas import (
    CircuitIn,
    ConstructorIn,
    DriverIn,
    SeasonIn,
    StatusIn,
    parse_catalog,
)


def test_season_casts_year_to_int() -> None:
    season = SeasonIn.model_validate({"season": "1950", "url": "http://x"})
    assert season.year == 1950
    assert isinstance(season.year, int)


def test_circuit_lifts_location_and_casts_floats() -> None:
    raw = {
        "circuitId": "monza",
        "circuitName": "Autodromo Nazionale di Monza",
        "Location": {"lat": "45.6156", "long": "9.28111", "locality": "Monza", "country": "Italy"},
    }
    circuit = CircuitIn.model_validate(raw)
    assert circuit.ergast_ref == "monza"
    assert circuit.name == "Autodromo Nazionale di Monza"
    assert circuit.lat == pytest.approx(45.6156)
    assert circuit.lng == pytest.approx(9.28111)
    assert circuit.locality == "Monza"
    assert circuit.country == "Italy"
    assert circuit.alt is None  # Jolpica's Location omits altitude


def test_driver_modern_full_record() -> None:
    raw = {
        "driverId": "hamilton",
        "permanentNumber": "44",
        "code": "HAM",
        "givenName": "Lewis",
        "familyName": "Hamilton",
        "dateOfBirth": "1985-01-07",
        "nationality": "British",
    }
    driver = DriverIn.model_validate(raw)
    assert driver.ergast_ref == "hamilton"
    assert driver.permanent_number == 44
    assert driver.code == "HAM"
    assert driver.forename == "Lewis"
    assert driver.surname == "Hamilton"
    assert driver.dob == date(1985, 1, 7)


def test_driver_sparse_historical_record() -> None:
    # A 1950s driver: no permanent number, no code, name + nothing else.
    raw = {"driverId": "fangio", "givenName": "Juan", "familyName": "Fangio"}
    driver = DriverIn.model_validate(raw)
    assert driver.ergast_ref == "fangio"
    assert driver.permanent_number is None
    assert driver.code is None
    assert driver.dob is None
    assert driver.nationality is None


def test_constructor_ignores_unmodelled_fields() -> None:
    raw = {
        "constructorId": "ferrari",
        "url": "http://x",
        "name": "Ferrari",
        "nationality": "Italian",
    }
    constructor = ConstructorIn.model_validate(raw)
    assert constructor.ergast_ref == "ferrari"
    assert constructor.name == "Ferrari"
    assert constructor.nationality == "Italian"
    # color / logo_url are ours to supply later; not parsed from the API.
    assert not hasattr(constructor, "color")


def test_status_keeps_canonical_id_and_ignores_count() -> None:
    raw = {"statusId": "5", "count": "1234", "status": "Engine"}
    status = StatusIn.model_validate(raw)
    assert status.id == 5
    assert status.label == "Engine"


def test_parse_catalog_extracts_list_from_envelope() -> None:
    mrdata = {
        "DriverTable": {
            "Drivers": [
                {"driverId": "alonso", "givenName": "Fernando", "familyName": "Alonso"},
                {"driverId": "russell", "givenName": "George", "familyName": "Russell"},
            ]
        }
    }
    drivers = parse_catalog(mrdata, DriverIn)
    assert [d.ergast_ref for d in drivers] == ["alonso", "russell"]


def test_parse_catalog_empty_table_is_valid() -> None:
    # An era with no data returns 200 + empty table; parsing yields [].
    assert parse_catalog({"StatusTable": {"Status": []}}, StatusIn) == []
    assert parse_catalog({}, StatusIn) == []


def test_malformed_record_fails_loudly() -> None:
    # season missing -> the year field cannot be built; we do NOT skip it.
    with pytest.raises(ValidationError):
        parse_catalog({"SeasonTable": {"Seasons": [{"url": "http://x"}]}}, SeasonIn)