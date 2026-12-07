# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from typing import Any

from atonix.base import (
    AsyncBaseResource,
    BaseResource,
    Op,
    Pager,
    _parse_api_response,
    _to_utc_ms_str,
    call,
    collect,
    single,
)
from atonix.exceptions import NoResultsError
from atonix.object_models.models import (
    Action,
    AlertState,
    ExternalModelConfiguration,
    Model,
    ModelConfiguration,
)

logger = logging.getLogger(__name__)


# --- Shared request logic (used by both Models and AsyncModels) ---


def _models(
    asset_id: str,
    include_descendants: bool,
    skip: int,
    take: int,
    changed_after: datetime | None = None,
    changed_before: datetime | None = None,
) -> Pager[Model]:
    params = {
        "assetId": asset_id,
        "includeDescendants": str(include_descendants).lower(),
    }
    if changed_after:
        params["changedAfter"] = _to_utc_ms_str(changed_after)
    if changed_before:
        params["changedBefore"] = _to_utc_ms_str(changed_before)
    return Pager("/v1/models", Model, params=params, skip=skip, take=take)


def _model_state(model_id: str) -> Op[AlertState]:
    return single(f"/v1/models/{model_id}/state", AlertState)


def _model_actions(
    model_id: str,
    changed_after: datetime | None,
    changed_before: datetime | None,
    skip: int = 0,
    take: int = 500,
) -> Pager[Action]:
    params: dict[str, Any] = {}
    if changed_after:
        params["changedAfter"] = _to_utc_ms_str(changed_after)
    if changed_before:
        params["changedBefore"] = _to_utc_ms_str(changed_before)
    return Pager(f"/v1/models/{model_id}/actions", Action, params=params, skip=skip, take=take)


def _model_config(model_id: str) -> Op[ModelConfiguration | ExternalModelConfiguration]:
    data = yield from call("GET", f"/v1/models/{model_id}/config")
    # The response's Type decides which configuration model to parse into.
    is_external = isinstance(data, dict) and data.get("Type") == "ExternalModelConfiguration"
    config_type: type[ModelConfiguration | ExternalModelConfiguration] = (
        ExternalModelConfiguration if is_external else ModelConfiguration
    )
    results = _parse_api_response(config_type, data).results
    if not results:
        raise NoResultsError(f"No configuration found for model {model_id}")
    return results[0]


def _model_states_by_asset(
    asset_id: str, include_descendants: bool, include_inactive: bool, skip: int, take: int
) -> Pager[AlertState]:
    params = {
        "assetId": asset_id,
        "includeDescendants": str(include_descendants).lower(),
        "includeInactive": str(include_inactive).lower(),
    }
    return Pager("/v1/models/state", AlertState, params=params, skip=skip, take=take)


def _model_actions_by_asset(
    asset_id: str,
    changed_after: datetime,
    changed_before: datetime,
    favorite: bool,
    include_descendants: bool,
    skip: int,
    take: int,
    include_inactive: bool = False,
) -> Pager[Action]:
    params = {
        "assetId": asset_id,
        "changedAfter": _to_utc_ms_str(changed_after),
        "changedBefore": _to_utc_ms_str(changed_before),
    }
    if favorite:
        params["favorite"] = "true"
    if include_descendants:
        params["includeDescendants"] = "true"
    if include_inactive:
        params["includeInactive"] = "true"
    return Pager("/v1/models/actions", Action, params=params, skip=skip, take=take)


def _model(
    model: str | Model,
    include_config: bool,
    include_state: bool,
    include_actions: bool,
    actions_changed_after: datetime | None,
    actions_changed_before: datetime | None,
    strict: bool,
) -> Op[Model]:
    if isinstance(model, Model):
        model_id = model.model_id
        result_model = model.model_copy()
    else:
        model_id = model
        result_model = Model(model_id=model_id)

    # Each part is optional: a failure is logged and leaves that field unset,
    # unless strict=True, in which case the error propagates.
    if include_config:
        try:
            result_model.config = yield from _model_config(model_id)
        except Exception as e:
            if strict:
                raise
            logger.warning("Failed to fetch config for model %s: %s", model_id, e)

    if include_state:
        try:
            result_model.alert_state = yield from _model_state(model_id)
        except Exception as e:
            if strict:
                raise
            logger.warning("Failed to fetch state for model %s: %s", model_id, e)

    if include_actions:
        try:
            result_model.actions = yield from collect(
                _model_actions(model_id, actions_changed_after, actions_changed_before)
            )
        except Exception as e:
            if strict:
                raise
            logger.warning("Failed to fetch actions for model %s: %s", model_id, e)

    return result_model


# --- Public resources ---


class Models(BaseResource):
    """Interface for the Atonix Models (Monitoring) API."""

    def get_models(
        self,
        asset_id: str,
        include_descendants: bool = False,
        skip: int = 0,
        take: int = 500,
        changed_after: datetime | None = None,
        changed_before: datetime | None = None,
    ) -> Iterator[Model]:
        """
        List models for a specific asset.

        Args:
            asset_id: The unique identifier (GUID) of the asset.
            include_descendants: Whether to include models from child assets.
            skip: Number of models to skip for initial offset.
            take: Number of models to retrieve per API page (max 500).
            changed_after: Only models changed on or after this date.
            changed_before: Only models changed on or before this date.

        Yields:
            Model objects one by one.
        """
        return self._iterate(_models(asset_id, include_descendants, skip, take, changed_after, changed_before))

    def get_model_state(self, model_id: str) -> AlertState:
        """
        Get the current alert and value state for a model.

        Args:
            model_id: The unique identifier (GUID) of the model.

        Returns:
            An AlertState object.

        Raises:
            NoResultsError: If the API returns no state for the model.
            AtonixError: If the request fails.
        """
        return self._run(_model_state(model_id))

    def get_model_actions(
        self,
        model_id: str,
        changed_after: datetime | None = None,
        changed_before: datetime | None = None,
        skip: int = 0,
        take: int = 500,
    ) -> Iterator[Action]:
        """
        Get action items/events for a specific model.

        Args:
            model_id: The unique identifier (GUID) of the model.
            changed_after: Filter actions modified after this date.
            changed_before: Filter actions modified before this date.
            skip: Number of actions to skip.
            take: Number of actions to retrieve per page.

        Yields:
            Action objects one by one.
        """
        return self._iterate(_model_actions(model_id, changed_after, changed_before, skip, take))

    def get_model_config(self, model_id: str) -> ModelConfiguration | ExternalModelConfiguration:
        """
        Get the configuration for a model.

        Automatically detects if the model is a standard Atonix model or an
        External (API-based) model and returns the appropriate configuration object.

        Args:
            model_id: The unique identifier (GUID) of the model.

        Returns:
            ModelConfiguration or ExternalModelConfiguration.

        Raises:
            NoResultsError: If the API returns no configuration for the model.
            AtonixError: If the request fails.
        """
        return self._run(_model_config(model_id))

    def get_model_states_by_asset(
        self,
        asset_id: str,
        include_descendants: bool = False,
        include_inactive: bool = False,
        skip: int = 0,
        take: int = 500,
    ) -> Iterator[AlertState]:
        """
        List states for all models under an asset.

        Args:
            asset_id: The unique identifier (GUID) of the asset.
            include_descendants: Whether to include models from child assets.
            include_inactive: Whether to include models that are not currently running/active.
            skip: Offset for pagination.
            take: Results per page.

        Yields:
            AlertState objects one by one.
        """
        return self._iterate(_model_states_by_asset(asset_id, include_descendants, include_inactive, skip, take))

    def get_model_actions_by_asset(
        self,
        asset_id: str,
        changed_after: datetime,
        changed_before: datetime,
        favorite: bool = False,
        include_descendants: bool = False,
        skip: int = 0,
        take: int = 500,
        include_inactive: bool = False,
    ) -> Iterator[Action]:
        """
        Get all action items for an asset's models within a date range.

        Args:
            asset_id: The unique identifier (GUID) of the asset.
            changed_after: Start date for the window.
            changed_before: End date for the window.
            favorite: Filter for only 'favorite' or starred actions.
            include_descendants: Whether to include models from child assets.
            skip: Offset for pagination.
            take: Results per page.
            include_inactive: Whether to include actions from models that are not active.

        Yields:
            Action objects one by one.
        """
        return self._iterate(
            _model_actions_by_asset(
                asset_id, changed_after, changed_before, favorite, include_descendants, skip, take, include_inactive
            )
        )

    def get_model(
        self,
        model: str | Model,
        include_config: bool = False,
        include_state: bool = False,
        include_actions: bool = False,
        actions_changed_after: datetime | None = None,
        actions_changed_before: datetime | None = None,
        strict: bool = False,
    ) -> Model:
        """
        Get a Model object, optionally including configuration, state, and actions.

        Args:
            model: Either a Model ID (str) or a Model object (which must have an ID).
            include_config: Whether to fetch and include the model configuration.
            include_state: Whether to fetch and include the current alert state.
            include_actions: Whether to fetch and include recent actions.
            actions_changed_after: Filter actions modified after this date (only used if include_actions=True).
            actions_changed_before: Filter actions modified before this date (only used if include_actions=True).
            strict: If True, an error while fetching config, state, or actions is raised. If False
                (the default), the error is logged at WARNING and that field is left as ``None``.

        Returns:
            A Model object with the requested information populated.

        Raises:
            AtonixError: If ``strict=True`` and one of the requested sub-fetches fails.
        """
        return self._run(
            _model(
                model,
                include_config,
                include_state,
                include_actions,
                actions_changed_after,
                actions_changed_before,
                strict,
            )
        )


class AsyncModels(AsyncBaseResource):
    """Async interface for the Atonix Models (Monitoring) API."""

    def get_models(
        self,
        asset_id: str,
        include_descendants: bool = False,
        skip: int = 0,
        take: int = 500,
        changed_after: datetime | None = None,
        changed_before: datetime | None = None,
    ) -> AsyncIterator[Model]:
        """
        List models for a specific asset.

        Args:
            asset_id: The unique identifier (GUID) of the asset.
            include_descendants: Whether to include models from child assets.
            skip: Number of models to skip for initial offset.
            take: Number of models to retrieve per API page (max 500).
            changed_after: Only models changed on or after this date.
            changed_before: Only models changed on or before this date.

        Returns:
            An async iterator of Model objects.
        """
        return self._iterate(_models(asset_id, include_descendants, skip, take, changed_after, changed_before))

    async def get_model_state(self, model_id: str) -> AlertState:
        """
        Get the current alert and value state for a model.

        Args:
            model_id: The unique identifier (GUID) of the model.

        Returns:
            An AlertState object.

        Raises:
            NoResultsError: If the API returns no state for the model.
            AtonixError: If the request fails.
        """
        return await self._run(_model_state(model_id))

    def get_model_actions(
        self,
        model_id: str,
        changed_after: datetime | None = None,
        changed_before: datetime | None = None,
        skip: int = 0,
        take: int = 500,
    ) -> AsyncIterator[Action]:
        """
        Get action items/events for a specific model.

        Args:
            model_id: The unique identifier (GUID) of the model.
            changed_after: Filter actions modified after this date.
            changed_before: Filter actions modified before this date.
            skip: Number of actions to skip.
            take: Number of actions to retrieve per page.

        Returns:
            An async iterator of Action objects.
        """
        return self._iterate(_model_actions(model_id, changed_after, changed_before, skip, take))

    async def get_model_config(self, model_id: str) -> ModelConfiguration | ExternalModelConfiguration:
        """
        Get the configuration for a model.

        Automatically detects if the model is a standard Atonix model or an
        External (API-based) model and returns the appropriate configuration object.

        Args:
            model_id: The unique identifier (GUID) of the model.

        Returns:
            ModelConfiguration or ExternalModelConfiguration.

        Raises:
            NoResultsError: If the API returns no configuration for the model.
            AtonixError: If the request fails.
        """
        return await self._run(_model_config(model_id))

    def get_model_states_by_asset(
        self,
        asset_id: str,
        include_descendants: bool = False,
        include_inactive: bool = False,
        skip: int = 0,
        take: int = 500,
    ) -> AsyncIterator[AlertState]:
        """
        List states for all models under an asset.

        Args:
            asset_id: The unique identifier (GUID) of the asset.
            include_descendants: Whether to include models from child assets.
            include_inactive: Whether to include models that are not currently running/active.
            skip: Offset for pagination.
            take: Results per page.

        Returns:
            An async iterator of AlertState objects.
        """
        return self._iterate(_model_states_by_asset(asset_id, include_descendants, include_inactive, skip, take))

    def get_model_actions_by_asset(
        self,
        asset_id: str,
        changed_after: datetime,
        changed_before: datetime,
        favorite: bool = False,
        include_descendants: bool = False,
        skip: int = 0,
        take: int = 500,
        include_inactive: bool = False,
    ) -> AsyncIterator[Action]:
        """
        Get all action items for an asset's models within a date range.

        Args:
            asset_id: The unique identifier (GUID) of the asset.
            changed_after: Start date for the window.
            changed_before: End date for the window.
            favorite: Filter for only 'favorite' or starred actions.
            include_descendants: Whether to include models from child assets.
            skip: Offset for pagination.
            take: Results per page.
            include_inactive: Whether to include actions from models that are not active.

        Returns:
            An async iterator of Action objects.
        """
        return self._iterate(
            _model_actions_by_asset(
                asset_id, changed_after, changed_before, favorite, include_descendants, skip, take, include_inactive
            )
        )

    async def get_model(
        self,
        model: str | Model,
        include_config: bool = False,
        include_state: bool = False,
        include_actions: bool = False,
        actions_changed_after: datetime | None = None,
        actions_changed_before: datetime | None = None,
        strict: bool = False,
    ) -> Model:
        """
        Get a Model object, optionally including configuration, state, and actions.

        Args:
            model: Either a Model ID (str) or a Model object (which must have an ID).
            include_config: Whether to fetch and include the model configuration.
            include_state: Whether to fetch and include the current alert state.
            include_actions: Whether to fetch and include recent actions.
            actions_changed_after: Filter actions modified after this date (only used if include_actions=True).
            actions_changed_before: Filter actions modified before this date (only used if include_actions=True).
            strict: If True, an error while fetching config, state, or actions is raised. If False
                (the default), the error is logged at WARNING and that field is left as ``None``.

        Returns:
            A Model object with the requested information populated.

        Raises:
            AtonixError: If ``strict=True`` and one of the requested sub-fetches fails.
        """
        return await self._run(
            _model(
                model,
                include_config,
                include_state,
                include_actions,
                actions_changed_after,
                actions_changed_before,
                strict,
            )
        )
