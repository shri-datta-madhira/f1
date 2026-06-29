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