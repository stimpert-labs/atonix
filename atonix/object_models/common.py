# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
from datetime import datetime
from typing import Annotated, Generic, TypeVar

from pydantic import BaseModel, ConfigDict, Field, PlainSerializer

from atonix._datetime import to_wire

T = TypeVar("T")

RequestDatetime = Annotated[datetime, PlainSerializer(to_wire, return_type=str, when_used="json")]
"""A datetime sent in a request body: serialized to UTC with a ``Z`` offset, naive taken as UTC."""


class BaseAtonixModel(BaseModel):
    """Base model with common configuration."""

    model_config = ConfigDict(populate_by_name=True)

    def update_from(self, other: "BaseAtonixModel") -> None:
        """Update fields from another instance of the same model."""
        for field in other.model_fields_set:
            setattr(self, field, getattr(other, field))


class APIResponse(BaseAtonixModel, Generic[T]):
    """Standard Atonix API Response wrapper."""

    success: bool = Field(alias="Success")
    status_code: int = Field(alias="StatusCode")
    count: int | None = Field(default=None, alias="Count")
    type_name: str | None = Field(default=None, alias="Type")
    results: list[T] = Field(default_factory=list, alias="Results")
