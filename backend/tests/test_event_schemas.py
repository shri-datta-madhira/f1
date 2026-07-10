"""Tests for RaceIn parsing and session derivation."""

from __future__ import annotations

from datetime import date, datetime, time, timezone

from app.ingest.schemas import RaceIn, parse_catalog
from app.models.event import SessionType

UTC = timezone.utc


def _race(**over):
    base = {
        "season": "2024",
        "round": "8",
        "raceName": "Monaco Grand Prix",
        "Circuit": {"circuitId": "monaco", "circuitName": "Circuit de Monaco"},
        "date": "2024-05-26",
        "time": "13:00:00Z",
    }
    base.update(over)
    return base


def test_basic_fields_and_circuit_lift():
    r = RaceIn.model_validate(_race())
    assert r.season_year == 2024 and r.round == 8
    assert r.name == "Monaco Grand Prix"
    assert r.circuit_ref == "monaco"  # lifted out of nested Circuit
    assert r.race_date == date(2024, 5, 26)
    assert r.race_time == time(13, 0, 0)  # 'Z' stripped


def test_old_race_date_only_yields_just_the_race():
    # 1950: a date, no time, no session schedule.
    r = RaceIn.model_validate(
        {
            "season": "1950",
            "round": "1",
            "raceName": "British Grand Prix",
            "Circuit": {"circuitId": "silverstone", "circuitName": "Silverstone"},
            "date": "1950-05-13",
        }
    )
    assert r.race_time is None
    specs = r.session_specs()
    assert specs == [(SessionType.RACE, None)]  # race only, no known time


def test_normal_weekend_full_schedule():
    r = RaceIn.model_validate(
        _race(
            FirstPractice={"date": "2024-05-24", "time": "13:30:00Z"},
            SecondPractice={"date": "2024-05-24", "time": "17:00:00Z"},
            ThirdPractice={"date": "2024-05-25", "time": "12:30:00Z"},
            Qualifying={"date": "2024-05-25", "time": "16:00:00Z"},
        )
    )
    types = [t for t, _ in r.session_specs()]
    assert types == [
        SessionType.RACE,
        SessionType.FP1,
        SessionType.FP2,
        SessionType.FP3,
        SessionType.QUALIFYING,
    ]
    # scheduled_start is timezone-aware UTC
    race_start = dict(r.session_specs())[SessionType.RACE]
    assert race_start == datetime(2024, 5, 26, 13, 0, tzinfo=UTC)
    fp1_start = dict(r.session_specs())[SessionType.FP1]
    assert fp1_start == datetime(2024, 5, 24, 13, 30, tzinfo=UTC)


def test_sprint_weekend_2024_uses_sprint_qualifying():
    # Sprint weekend: FP1, SprintQualifying, Sprint, Qualifying, Race (no FP2/FP3).
    r = RaceIn.model_validate(
        _race(
            FirstPractice={"date": "2024-04-19", "time": "11:30:00Z"},
            SprintQualifying={"date": "2024-04-19", "time": "15:30:00Z"},
            Sprint={"date": "2024-04-20", "time": "11:00:00Z"},
            Qualifying={"date": "2024-04-20", "time": "15:00:00Z"},
        )
    )
    types = [t for t, _ in r.session_specs()]
    assert SessionType.SPRINT_QUALIFYING in types
    assert SessionType.SPRINT in types
    assert SessionType.FP2 not in types and SessionType.FP3 not in types
    assert len(types) == 5


def test_sprint_weekend_2023_shootout_maps_to_sprint_qualifying():
    r = RaceIn.model_validate(
        _race(
            FirstPractice={"date": "2023-04-28", "time": "10:30:00Z"},
            SprintShootout={"date": "2023-04-29", "time": "14:30:00Z"},
            Sprint={"date": "2023-04-29", "time": "20:30:00Z"},
            Qualifying={"date": "2023-04-28", "time": "14:00:00Z"},
        )
    )
    types = [t for t, _ in r.session_specs()]
    # 2023's "Sprint Shootout" normalizes to the same SPRINT_QUALIFYING type.
    assert types.count(SessionType.SPRINT_QUALIFYING) == 1
    assert SessionType.SPRINT in types


def test_parse_catalog_over_races_envelope():
    mrdata = {"RaceTable": {"Races": [_race(), _race(round="9", raceName="Canadian Grand Prix")]}}
    races = parse_catalog(mrdata, RaceIn)
    assert [r.round for r in races] == [8, 9]