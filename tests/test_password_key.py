# SPDX-License-Identifier: LGPL-3.0-or-later
# Copyright (c) 2023-2026 Kolton Stimpert
import os
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from atonix.client import AtonixClient, _load_private_key
from tests.integration.conftest import _create_live_client


def test_load_private_key_with_password():
    """Test _load_private_key with a password."""
    mock_key_data = b"fake-key-data"
    mock_password = "test-password"

    with (
        patch("builtins.open", mock_open(read_data=mock_key_data)),
        patch("atonix.client.serialization.load_pem_private_key") as mock_load,
    ):
        mock_rsa_key = MagicMock(spec=rsa.RSAPrivateKey)
        mock_load.return_value = mock_rsa_key

        key = _load_private_key("fake/path", password=mock_password)

        mock_load.assert_called_once_with(mock_key_data, password=mock_password.encode())
        assert key == mock_rsa_key


def test_load_private_key_without_password():
    """Test _load_private_key without a password."""
    mock_key_data = b"fake-key-data"

    with (
        patch("builtins.open", mock_open(read_data=mock_key_data)),
        patch("atonix.client.serialization.load_pem_private_key") as mock_load,
    ):
        mock_rsa_key = MagicMock(spec=rsa.RSAPrivateKey)
        mock_load.return_value = mock_rsa_key

        key = _load_private_key("fake/path", password=None)

        mock_load.assert_called_once_with(mock_key_data, password=None)
        assert key == mock_rsa_key


def test_client_init_with_password_arg():
    """Test AtonixClient initialization with explicit password argument."""
    with patch("atonix.client._load_private_key") as mock_load_key:
        mock_rsa_key = MagicMock(spec=rsa.RSAPrivateKey)
        mock_load_key.return_value = mock_rsa_key

        with patch.dict(os.environ, {"ATONIX_PRIVATE_KEY_PATH": "fake/path"}):
            client = AtonixClient(api_key="test-key", private_key_password="arg-password")

            mock_load_key.assert_called_once_with("fake/path", "arg-password")
            assert client._auth.private_key == mock_rsa_key


def test_client_init_with_password_env():
    """Test AtonixClient initialization with password from environment variable."""
    with patch("atonix.client._load_private_key") as mock_load_key:
        mock_rsa_key = MagicMock(spec=rsa.RSAPrivateKey)
        mock_load_key.return_value = mock_rsa_key

        env_vars = {"ATONIX_PRIVATE_KEY_PATH": "fake/path", "ATONIX_PRIVATE_KEY_PASSWORD": "env-password"}
        with patch.dict(os.environ, env_vars):
            client = AtonixClient(api_key="test-key")

            mock_load_key.assert_called_once_with("fake/path", "env-password")
            assert client._auth.private_key == mock_rsa_key


def test_client_init_password_precedence():
    """Test that explicit password argument takes precedence over environment variable."""
    with patch("atonix.client._load_private_key") as mock_load_key:
        mock_rsa_key = MagicMock(spec=rsa.RSAPrivateKey)
        mock_load_key.return_value = mock_rsa_key

        env_vars = {"ATONIX_PRIVATE_KEY_PATH": "fake/path", "ATONIX_PRIVATE_KEY_PASSWORD": "env-password"}
        with patch.dict(os.environ, env_vars):
            AtonixClient(api_key="test-key", private_key_password="arg-password")

            mock_load_key.assert_called_once_with("fake/path", "arg-password")


def _encrypted_pem(password: bytes) -> bytes:
    """Generate a synthetic password-encrypted RSA private key in PEM format."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(password),
    )


def test_integration_live_client_uses_encrypted_key_path_and_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Verify the integration live_client helper decrypts ATONIX_PRIVATE_KEY_PATH using ATONIX_PRIVATE_KEY_PASSWORD."""
    key_file = tmp_path / "encrypted_key.pem"
    key_file.write_bytes(_encrypted_pem(b"test-key-passphrase"))

    monkeypatch.setenv("ATONIX_API_KEY", "00000000-0000-0000-0000-000000000000")
    monkeypatch.delenv("ATONIX_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("ATONIX_PRIVATE_KEY_PATH", str(key_file))
    monkeypatch.setenv("ATONIX_PRIVATE_KEY_PASSWORD", "test-key-passphrase")

    client = _create_live_client()
    try:
        assert isinstance(client, AtonixClient)
        assert isinstance(client._auth.private_key, rsa.RSAPrivateKey)
    finally:
        client.close()


def test_integration_live_client_uses_encrypted_inline_key(monkeypatch: pytest.MonkeyPatch):
    """Verify the integration live_client helper decrypts inline ATONIX_PRIVATE_KEY with ATONIX_PRIVATE_KEY_PASSWORD."""
    pem_text = _encrypted_pem(b"inline-passphrase").decode("utf-8")

    monkeypatch.setenv("ATONIX_API_KEY", "00000000-0000-0000-0000-000000000000")
    monkeypatch.setenv("ATONIX_PRIVATE_KEY", pem_text)
    monkeypatch.delenv("ATONIX_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setenv("ATONIX_PRIVATE_KEY_PASSWORD", "inline-passphrase")

    client = _create_live_client()
    try:
        assert isinstance(client, AtonixClient)
        assert isinstance(client._auth.private_key, rsa.RSAPrivateKey)
    finally:
        client.close()


def test_integration_live_client_skips_when_unconfigured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Verify the integration live_client helper skips cleanly when credentials or key file are missing."""
    monkeypatch.delenv("ATONIX_API_KEY", raising=False)
    monkeypatch.delenv("ATONIX_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("ATONIX_PRIVATE_KEY_PATH", raising=False)

    with pytest.raises(pytest.skip.Exception, match="ATONIX_API_KEY"):
        _create_live_client()

    monkeypatch.setenv("ATONIX_API_KEY", "00000000-0000-0000-0000-000000000000")
    with pytest.raises(pytest.skip.Exception, match="ATONIX_PRIVATE_KEY"):
        _create_live_client()

    monkeypatch.setenv("ATONIX_PRIVATE_KEY_PATH", str(tmp_path / "does_not_exist.pem"))
    with pytest.raises(pytest.skip.Exception, match="Private key file not found"):
        _create_live_client()
