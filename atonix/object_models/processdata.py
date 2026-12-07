# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
from datetime import datetime

from pydantic import AliasChoices, AliasPath, Field

from atonix.object_models.common import BaseAtonixModel


class Server(BaseAtonixModel):
    """Process Data Server."""

    server_id: str = Field(alias="Id")
    name: str = Field(alias="Name")
    asset_id: str = Field(alias="AssetId")


class Archive(BaseAtonixModel):
    """Process Data Archive."""

    name: str = Field(alias="Name")
    interval: int = Field(alias="Interval")


class Tag(BaseAtonixModel):
    """Tag Definition."""

    tag_id: str | None = Field(default=None, validation_alias=AliasChoices("Id", "TagId"), serialization_alias="Id")
    name: str | None = Field(default=None, validation_alias=AliasChoices("Name", "TagName"), serialization_alias="Name")
    description: str | None = Field(default=None, alias="Description")
    eng_unit: str | None = Field(default=None, alias="EngUnit")
    source: str | None = Field(default=None, alias="Source")
    qualifier: str | None = Field(default=None, alias="Qualifier")
    create_date: datetime | None = Field(default=None, alias="CreateDate")
    change_date: datetime | None = Field(default=None, alias="ChangeDate")


class TagData(BaseAtonixModel):
    """
    One tag's time series, as returned by a process data read or passed to a write.

    A read reports success per tag: ``http_code`` and ``error`` describe this tag's result.
    A tag that failed (for example an unknown tag ID or a permissions problem) comes back
    with a non-2xx ``http_code`` and no data. Check ``ok`` before using the series, or pass
    ``raise_on_tag_error=True`` to ``get_data_for_range`` to raise ``TagDataError`` instead.
    """

    tag_id: str = Field(alias="TagId")
    http_code: int | None = Field(default=None, alias="HttpCode")
    error: str | None = Field(default=None, alias="Error")
    timestamps: list[datetime] | None = Field(
        default=None, alias="Timestamps", validation_alias=AliasPath("Data", "Timestamps")
    )
    values: list[float] | None = Field(default=None, alias="Values", validation_alias=AliasPath("Data", "Values"))
    statuses: list[int] | None = Field(default=None, alias="Statuses", validation_alias=AliasPath("Data", "Statuses"))

    @property
    def ok(self) -> bool:
        """True unless the API reported a non-2xx ``http_code`` for this tag. A missing code counts as success."""
        return self.http_code is None or 200 <= self.http_code < 300


class TagRecord(BaseAtonixModel):
    """
    One tag's stored record adjacent to a reference time, from ``get_adjacent_record``.

    ``timestamp``, ``value`` and ``status`` are ``None`` when the API found no record, or
    reported an error for this tag (see ``http_code`` and ``error``).
    """

    tag_id: str = Field(alias="TagId")
    http_code: int | None = Field(default=None, alias="HttpCode")
    error: str | None = Field(default=None, alias="Error")
    timestamp: datetime | None = Field(default=None, validation_alias=AliasPath("Data", "Timestamp"))
    value: float | None = Field(default=None, validation_alias=AliasPath("Data", "Value"))
    status: int | None = Field(default=None, validation_alias=AliasPath("Data", "Status"))

    @property
    def ok(self) -> bool:
        """True unless the API reported a non-2xx ``http_code`` for this tag. A missing code counts as success."""
        return self.http_code is None or 200 <= self.http_code < 300
