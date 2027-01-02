"""Profile fields shared by single-record and spreadsheet input."""

from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def _nonblank(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("A nonblank value is required")
    return value


ProfileText = Annotated[str, Field(pattern=r"^[^\x00]*$")]
RequiredText = Annotated[ProfileText, AfterValidator(_nonblank)]


class ProfileFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grade_level: ProfileText | None = None
    kindergarten: ProfileText | None = None
    class_name: ProfileText | None = None
    age: Annotated[int, Field(strict=True, ge=-(2**31), lt=2**31)] | None = None
    gender: ProfileText | None = None
    notes: ProfileText | None = None


class ParticipantCreate(ProfileFields):
    participant_code: RequiredText
    name: RequiredText
