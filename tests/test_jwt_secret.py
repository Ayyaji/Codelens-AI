"""JWT_SECRET has no insecure default."""

import pytest

from rag_core.config import JWTSecretError, jwt_secret


def test_missing_jwt_secret_is_rejected(monkeypatch):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(JWTSecretError):
        jwt_secret()


def test_blank_jwt_secret_is_rejected(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "   ")
    with pytest.raises(JWTSecretError):
        jwt_secret()


def test_placeholder_jwt_secret_is_rejected(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "change-me-to-a-long-random-string")
    with pytest.raises(JWTSecretError):
        jwt_secret()


def test_private_jwt_secret_is_accepted(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "test-secret-key-for-the-codelens-suite")
    assert jwt_secret() == "test-secret-key-for-the-codelens-suite"
