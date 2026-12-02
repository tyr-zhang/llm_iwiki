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


#: Spellings people actually type, mapped to the canonical name. Accepting these
#: is friendlier than rejecting them, and the mapping is explicit, so nothing is
#: guessed: an unlisted spelling is still refused.
_ALIASES: dict[str, str] = {
    "BASE_URL": "OPENAI_BASE_URL",
    "BASEURL": "OPENAI_BASE_URL",
    "OPENAI_BASEURL": "OPENAI_BASE_URL",
    "OPENAI_BASE": "OPENAI_BASE_URL",
    "BASE-URL": "OPENAI_BASE_URL",
    "API_KEY": "OPENAI_API_KEY",
    "APIKEY": "OPENAI_API_KEY",
    "OPENAI_APIKEY": "OPENAI_API_KEY",
}


def canonical_name(name: str) -> str:
    """Map a typed name to its canonical credential name, or refuse it."""
    key = name.strip().upper()
    key = _ALIASES.get(key, key)
    if key not in KNOWN_SECRETS:
        raise CredentialError(
            f"unknown credential {name!r}. Known names: {', '.join(KNOWN_SECRETS)}"
        )
    return key


def _check_name(name: str) -> None:
    """Refuse unknown names. Callers that accept typed input use canonical_name."""
    if name not in KNOWN_SECRETS:
        raise CredentialError(
            f"unknown credential {name!r}. Known names: {', '.join(KNOWN_SECRETS)}"
        )


def validate_value(name: str, value: str) -> str:
    """Check a value's shape before it is stored, and return the cleaned value.

    A wrong base URL otherwise surfaces only as a network error on the first
    ingest, long after the mistake was made. Checking here fails at the moment
    of entry, where the fix is obvious.

    API keys are only checked for being a single token: compatible gateways use
    many key formats, so a prefix test would reject valid keys.
    """
    from urllib.parse import urlsplit

    cleaned = value.strip()
    if not cleaned:
        raise CredentialError("refusing to store an empty value")
    if any(char.isspace() for char in cleaned):
        raise CredentialError(
            f"{name} must not contain spaces or line breaks; check the value you pasted"
        )

    if name == "OPENAI_BASE_URL":
        parts = urlsplit(cleaned)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise CredentialError(
                f"{name} must be a full URL starting with https://, for example "
                "https://api.openai.com/v1"
            )
        # A trailing slash is harmless to a human and a double slash on the wire
        # for some clients, so store the canonical form.
        cleaned = cleaned.rstrip("/")

    return cleaned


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


def set_secret(name: str, value: str) -> str:
    """Store a secret in the keychain after checking its shape. Returns the stored value.

    Accepts the canonical name or a listed alias, and refuses anything else.
    """
    name = canonical_name(name)
    cleaned = validate_value(name, value)
    try:
        _keyring().set_password(SERVICE_NAME, name, cleaned)
    except Exception as exc:
        raise CredentialError(f"could not write to the system keychain: {exc}") from exc
    return cleaned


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
