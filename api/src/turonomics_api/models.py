from datetime import datetime

from pydantic import BaseModel, field_validator  # field_validator used by EZPassToll / TuroTrip

# Aliased: the validators below share these names, and the shared rule is the
# one the registry also applies, so a hand-typed plate matches a parsed one.
from turonomics_api.plates import normalize_optional_plate as _normalize_optional
from turonomics_api.plates import normalize_plate as _normalize


class TuroTrip(BaseModel):
    trip_id: str
    start: datetime
    end: datetime
    license_plate: str

    @field_validator("license_plate")
    @classmethod
    def normalize_plate(cls, v: str) -> str:
        return _normalize(v)


class EZPassToll(BaseModel):
    # EZPass's own id for the crossing. Carried through so a statement can be
    # imported twice without counting a toll twice — the only natural key the
    # CSV offers, and reconciliation that inflates on re-upload is worse than
    # no reconciliation at all.
    txn_id: str | None = None
    timestamp: datetime
    plaza: str
    amount: float
    transponder_id: str | None = None  # None when tag/plate field contains a license plate
    license_plate: str | None = None   # None when tag/plate field contains a transponder
    # Which road the plaza code belongs to, and where a closed-system road was
    # entered. A numbered plaza ("15") is an NJ Turnpike interchange or a NY
    # Thruway exit depending on this, so locating it needs it.
    agency: str | None = None
    entry_plaza: str | None = None
    # When E-ZPass posted the crossing to the account, where the source says.
    # Not part of the crossing's identity (``fingerprint`` leaves it out), so a
    # read that carries it matches the row an older read left without it.
    posted_at: datetime | None = None

    @field_validator("license_plate")
    @classmethod
    def normalize_plate(cls, v: str | None) -> str | None:
        return _normalize_optional(v)

    @field_validator("transponder_id")
    @classmethod
    def normalize_transponder(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip() or None


class TollEntry(BaseModel):
    timestamp: datetime
    plaza: str
    amount: float
    transponder_id: str | None = None
    license_plate: str | None = None


class TripTollResult(BaseModel):
    trip_id: str
    start: datetime
    end: datetime
    license_plate: str
    tolls: list[TollEntry]
    total_toll_amount: float


class MatchResponse(BaseModel):
    trips: list[TripTollResult]
    unmatched_tolls: list[EZPassToll]
