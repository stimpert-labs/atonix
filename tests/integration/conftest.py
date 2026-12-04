# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
"""Configuration for integration tests with real API credentials."""

import os

import pytest

from atonix.client import AtonixClient


def _create_live_client() -> AtonixClient:
    """Create a real AtonixClient from environment variables, or skip if unconfigured.

    Credentials and target environment are resolved by ``AtonixClient`` from the
    standard environment variables: ``ATONIX_API_KEY``, ``ATONIX_PRIVATE_KEY`` or
    ``ATONIX_PRIVATE_KEY_PATH``, optional ``ATONIX_PRIVATE_KEY_PASSWORD``, and
    optional ``ATONIX_ENVIRONMENT`` (defaults to ``US``).

    Returns:
        Configured ``AtonixClient`` instance.
    """
    if not os.environ.get("ATONIX_API_KEY"):
        pytest.skip("ATONIX_API_KEY environment variable not set")
    if not os.environ.get("ATONIX_PRIVATE_KEY"):
        key_path = os.environ.get("ATONIX_PRIVATE_KEY_PATH")
        if not key_path:
            pytest.skip("ATONIX_PRIVATE_KEY or ATONIX_PRIVATE_KEY_PATH environment variable not set")
        if not os.path.exists(key_path):
            pytest.skip(f"Private key file not found: {key_path}")
    return AtonixClient()


@pytest.fixture(scope="session")
def live_client() -> AtonixClient:
    """Session-scoped AtonixClient fixture for live integration tests."""
    return _create_live_client()


@pytest.fixture(scope="session")
def test_issue_id():
    """Issue that write tests may modify; write tests skip unless this is set."""
    issue_id = os.environ.get("ATONIX_TEST_ISSUE_ID")
    if not issue_id:
        pytest.skip("ATONIX_TEST_ISSUE_ID not set; skipping tests that write to the tenant")
    return issue_id
