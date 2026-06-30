"""The typed boundary between Jolpica's JSON and our database.

Jolpica returns every scalar as a STRING and uses camelCase keys
(``circuitId``, ``givenName``). These models are where that ends. Each
one:

  * renames API fields to our snake_case domain columns (via ``alias``),
  * casts strings to real types (``int`` / ``date`` / ``float``),
  * marks genuinely-absent fields optional (old drivers have no
    permanent number; some circuits have no altitude).

Validation happens HERE, at the edge. A malformed record raises a
precise ``ValidationError`` naming the bad field, instead of surfacing
three layers later as an opaque database error. Past this boundary the
rest of the pipeline deals only in typed Python objects.

Why ``float`` for coordinates but (later) ``Decimal`` for points:
latitude/longitude are physical measurements where tiny binary rounding
is irrelevant, so ``float`` is the conventional, correct choice.
Championship points are exact quantities where 25.5 must equal 25.5 for
tie-breaking, so those will be ``Decimal``. Same project, different
correctness needs.
"""

from __future__ import annotations

from datetime import date
from typing import Any, ClassVar, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

_CONFIG = ConfigDict(populate_by_name=True, extra="ignore")


class _CatalogModel(BaseModel):
    """Base for top-level catalog records.

    ``table_key`` / ``record_key`` locate the records inside the MRData
    envelope: ``MRData[table_key][record_key]`` is the list to parse.
    Declared as ``ClassVar`` so Pydantic treats them as metadata, not
    fields.
    """

    model_config = _CONFIG
    table_key: ClassVar[str]
    record_key: ClassVar[str]


class SeasonIn(_CatalogModel):
    """``/seasons.json`` -> our ``seasons`` table (just the year)."""

    table_key = "SeasonTable"
    record_key = "Seasons"

    year: int = Field(alias="season")


class CircuitIn(_CatalogModel):
    """``/circuits.json`` -> our ``circuits`` table.

    Jolpica nests coordinates under a ``Location`` object; the
    before-validator lifts those four fields up to the top level so the
    upsert is a flat attribute copy. ``alt`` is optional because
    Jolpica's Location object (lat, long, locality, country) does not
    include altitude.
    """

    table_key = "CircuitTable"
    record_key = "Circuits"

    ergast_ref: str = Field(alias="circuitId")
    name: str = Field(alias="circuitName")
    lat: float
    lng: float
    locality: str | None = None
    country: str | None = None
    alt: int | None = None

    @model_validator(mode="before")
    @classmethod
    def _lift_location(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("Location"), dict):
            loc = data["Location"]
            data = {
                **data,
                "lat": loc.get("lat"),
                "lng": loc.get("long"),  # Jolpica spells it "long"
                "locality": loc.get("locality"),
                "country": loc.get("country"),
                "alt": loc.get("alt"),
            }
        return data


class DriverIn(_CatalogModel):
    """``/drivers.json`` -> our ``drivers`` table.

    forename/surname are always present; everything else is sparse across
    history (permanent numbers are a 2014+ concept, three-letter codes
    are modern, and a few early drivers have no recorded birth date).
    """

    table_key = "DriverTable"
    record_key = "Drivers"

    ergast_ref: str = Field(alias="driverId")
    forename: str = Field(alias="givenName")
    surname: str = Field(alias="familyName")
    permanent_number: int | None = Field(default=None, alias="permanentNumber")
    code: str | None = None
    dob: date | None = Field(default=None, alias="dateOfBirth")
    nationality: str | None = None


class ConstructorIn(_CatalogModel):
    """``/constructors.json`` -> our ``constructors`` table.

    Only the three API-sourced fields are parsed. ``color`` and
    ``logo_url`` are supplied by us (the APIs carry no historical
    branding), so they are left untouched on ingest.
    """

    table_key = "ConstructorTable"
    record_key = "Constructors"

    ergast_ref: str = Field(alias="constructorId")
    name: str
    nationality: str | None = None


class StatusIn(_CatalogModel):
    """``/status.json`` -> our ``statuses`` table.

    Keeps Jolpica's numeric ``statusId`` as our primary key (the v3
    sample data uses these canonical ids: 1=Finished, 5=Engine,
    11=+1 Lap) and ``status`` as the unique label. The ``count`` field is
    a filter-scoped occurrence tally, not data we store.
    """

    table_key = "StatusTable"
    record_key = "Status"

    id: int = Field(alias="statusId")
    label: str = Field(alias="status")


T = TypeVar("T", bound=_CatalogModel)


def parse_catalog(mrdata: dict[str, Any], model: type[T]) -> list[T]:
    """Extract and validate every record of one catalog from an MRData dict.

    Reads ``MRData[model.table_key][model.record_key]`` and validates
    each element into ``model``. An empty or missing table yields ``[]``
    (a valid result for eras with no data), but a present-but-malformed
    record raises ``ValidationError`` — we never silently drop bad rows.
    """
    table = mrdata.get(model.table_key) or {}
    records = table.get(model.record_key) or []
    return [model.model_validate(record) for record in records]

# ---------------------------------------------------------------------------
# Event layer: races.json -> grand_prix + its sessions
# ---------------------------------------------------------------------------
 
from datetime import datetime, time, timezone  # noqa: E402
from typing import Annotated  # noqa: E402
 
from pydantic import BeforeValidator  # noqa: E402
 
from app.models.event import SessionType  # noqa: E402
 
 
def _coerce_time(value: Any) -> Any:
    """Jolpica times look like '15:00:00Z' (always UTC). Strip the trailing
    Z and parse to a naive time; UTC is reapplied when we build the
    timezone-aware scheduled_start.
    """
    if isinstance(value, str):
        return time.fromisoformat(value.removesuffix("Z"))
    return value
 
 
_TimeField = Annotated[time | None, BeforeValidator(_coerce_time)]
 
 
class _SessionTime(BaseModel):
    """An embedded {date, time} object for one session in a weekend."""
 
    model_config = _CONFIG
    date: date
    time: _TimeField = None
 
 
# Jolpica key (as a parsed attribute) -> our SessionType. SecondPractice and
# ThirdPractice appear only on normal weekends; on sprint weekends Jolpica
# sends SprintQualifying (2024+) or SprintShootout (2023) in the renamed slot
# instead. Only keys actually present produce a session, so the two formats
# never collide.
_OPTIONAL_SESSIONS: tuple[tuple[str, SessionType], ...] = (
    ("first_practice", SessionType.FP1),
    ("second_practice", SessionType.FP2),
    ("third_practice", SessionType.FP3),
    ("qualifying", SessionType.QUALIFYING),
    ("sprint", SessionType.SPRINT),
    ("sprint_qualifying", SessionType.SPRINT_QUALIFYING),
    ("sprint_shootout", SessionType.SPRINT_QUALIFYING),
)
 
 
class RaceIn(_CatalogModel):
    """``/{season}/races.json`` -> one ``grand_prix`` row plus its sessions.
 
    The circuit slug is lifted out of the nested ``Circuit`` object so the
    upsert can resolve it to a ``circuits.id``. Session start times are
    parsed from the embedded schedule objects, which only recent seasons
    carry; older races yield just the race itself.
    """
 
    table_key = "RaceTable"
    record_key = "Races"
 
    season_year: int = Field(alias="season")
    round: int
    name: str = Field(alias="raceName")
    circuit_ref: str
    race_date: date = Field(alias="date")
    race_time: _TimeField = Field(default=None, alias="time")
 
    first_practice: _SessionTime | None = Field(default=None, alias="FirstPractice")
    second_practice: _SessionTime | None = Field(default=None, alias="SecondPractice")
    third_practice: _SessionTime | None = Field(default=None, alias="ThirdPractice")
    qualifying: _SessionTime | None = Field(default=None, alias="Qualifying")
    sprint: _SessionTime | None = Field(default=None, alias="Sprint")
    sprint_qualifying: _SessionTime | None = Field(default=None, alias="SprintQualifying")
    sprint_shootout: _SessionTime | None = Field(default=None, alias="SprintShootout")
 
    @model_validator(mode="before")
    @classmethod
    def _lift_circuit_ref(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("Circuit"), dict):
            data = {**data, "circuit_ref": data["Circuit"].get("circuitId")}
        return data
 
    def session_specs(self) -> list[tuple[SessionType, datetime | None]]:
        """Every session this weekend as (type, scheduled_start in UTC).
 
        The race always exists; practice/qualifying/sprint appear only when
        Jolpica carries their schedule. scheduled_start is None when only a
        date is known (no time) — the date remains on the grand_prix row.
        """
        specs: list[tuple[SessionType, datetime | None]] = [
            (SessionType.RACE, self._as_utc(self.race_date, self.race_time))
        ]
        for attr, session_type in _OPTIONAL_SESSIONS:
            embedded: _SessionTime | None = getattr(self, attr)
            if embedded is not None:
                specs.append((session_type, self._as_utc(embedded.date, embedded.time)))
        return specs
 
    @staticmethod
    def _as_utc(day: date, clock: time | None) -> datetime | None:
        if clock is None:
            return None
        return datetime.combine(day, clock, tzinfo=timezone.utc)
 