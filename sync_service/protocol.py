"""Validated JSON contracts for the desktop and mini program."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from learning_assistant.domain.models import ReviewRating


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")


Timestamp = Annotated[int, Field(ge=0, le=253402300799)]
Counter = Annotated[int, Field(ge=0, le=2**31 - 1)]
Text = Annotated[str, Field(max_length=4000)]


class Card(Message):
    word: str = Field(min_length=1, max_length=512)
    meanings: list[Annotated[str, Field(max_length=2000)]] = Field(max_length=6)
    explanation: Text
    sentence: Text
    translation: Text


class Schedule(Message):
    due_at: Timestamp
    interval_days: Annotated[int, Field(ge=0, le=36500)]
    streak: Counter
    lapses: Counter
    last_reviewed_at: Timestamp | None


class Event(Message):
    event_id: UUID
    instance_id: UUID


class Put(Event):
    kind: Literal["put"]
    round_id: UUID
    card: Card
    schedule: Schedule


class Remove(Event):
    kind: Literal["remove"]


class Rating(Message):
    instance_id: UUID
    round_id: UUID
    rating: ReviewRating


class DesktopRating(Rating):
    event_id: UUID
    kind: Literal["review"]
    reviewed_at: Timestamp


Operation = Annotated[Put | Remove | DesktopRating, Field(discriminator="kind")]


class Exchange(Message):
    operations: list[Operation] = Field(max_length=50)
    cursor: int = Field(ge=0, le=2**63 - 1)


class Pair(Message):
    installation_id: UUID
    mode: Literal["bind", "restore"] = "bind"


class PairCode(Message):
    code: str = Field(pattern=r"^[0-9a-fA-F]{12}$")


class Claim(PairCode):
    confirm_replace: bool = Field(default=False, strict=True)


class FinishPair(Message):
    verification_code: str = Field(pattern=r"^[0-9]{6}$")
    expected_profile_id: UUID | None = None


class AddressProof(Message):
    profile_id: UUID
    installation_id: UUID
    origin: str = Field(min_length=1, max_length=2048)
    nonce: str = Field(pattern=r"^[0-9a-f]{64}$")


class Restore(Message):
    after: UUID | None = None


class Login(Message):
    code: str = Field(min_length=1, max_length=256)


class SessionSummary(Message):
    id: UUID
    created_at: Timestamp
    expires_at: Timestamp
    current: bool


class SessionList(Message):
    sessions: list[SessionSummary]
