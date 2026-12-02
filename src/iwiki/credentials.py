"""Credential storage in the operating system's keychain.

Secrets live in the system keychain (macOS Keychain, Windows Credential
Manager, or the Secret Service on Linux), never in ``iwiki.toml``, a git
repository, a log, or a trace.

Resolution order for a secret, highest first:

1. the system keychain, written by ``iwiki auth set``;
2. the matching environment variable, kept as a fallback for CI and containers.

When no keychain backend is available, lookups return ``None`` instead of
raising, so a missing backend degrades to the environment variable rather than
crashing the command.
"""

from __future__ import annotations

import os

__all__ = [
    "KNOWN_SECRETS",
    "SERVICE_NAME",
    "delete_secret",
    "get_secret",
    "keychain_status",
    "set_secret",
]

SERVICE_NAME = "iwiki"

#: Names that may be stored. Anything else is refused, so a typo cannot silently
#: create an entry no code will ever read.
KNOWN_SECRETS: tuple[str, ...] = ("OPENAI_API_KEY", "OPENAI_BASE_URL")


class CredentialError(RuntimeError):
    """The keychain rejected an operation, or the name is not a known secret."""


def _check_name(name: str) -> None:
    if name not in KNOWN_SECRETS:
        raise CredentialError(
            f"unknown credential {name!r}. Known names: {', '.join(KNOWN_SECRETS)}"
        )


def _keyring():
    import keyring

    return keyring


def get_secret(name: str) -> str | None:
    """Return the secret from the keychain, else from the environment, else None."""
    _check_name(name)
    try:
        value = _keyring().get_password(SERVICE_NAME, name)
    except Exception:
        value = None
    if value:
        return value
    return os.environ.get(name) or None


def set_secret(name: str, value: str) -> None:
    """Store a secret in the keychain. Empty values are refused."""
    _check_name(name)
    if not value or not value.strip():
        raise CredentialError("refusing to store an empty value")
    try:
        _keyring().set_password(SERVICE_NAME, name, value.strip())
    except Exception as exc:
        raise CredentialError(f"could not write to the system keychain: {exc}") from exc


def delete_secret(name: str) -> bool:
    """Remove a secret from the keychain. Returns False if it was not stored."""
    _check_name(name)
    try:
        _keyring().delete_password(SERVICE_NAME, name)
    except Exception:
        return False
    return True


def keychain_status() -> dict[str, str]:
    """Where each known secret comes from, without revealing any value."""
    status: dict[str, str] = {}
    for name in KNOWN_SECRETS:
        try:
            stored = _keyring().get_password(SERVICE_NAME, name)
        except Exception:
            stored = None
        if stored:
            status[name] = "keychain"
        elif os.environ.get(name):
            status[name] = "environment"
        else:
            status[name] = "missing"
    return status
