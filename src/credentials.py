"""API key handling. Keys come from environment variables only, never from config.yaml."""

import logging
import os
import re
from pathlib import Path
from typing import Iterable, List, Optional

# Every variable that may hold a key. The workflow passes the same names.
KEY_ENV_VARS = (
    'ANTHROPIC_API_KEY',
    'OPENAI_API_KEY',
    'GEMINI_API_KEY',
    'OPENROUTER_API_KEY',
    'GROQ_API_KEY',
    'DEEPSEEK_API_KEY',
    'LLM_API_KEY',
)

MIN_SECRET_LENGTH = 8  # Shorter values would redact ordinary text

_KEY_NAME = re.compile(r'api[-_]?key|secret|password|token$|authorization', re.IGNORECASE)
_KEY_VALUE = re.compile(r'\b(sk-|gsk_|AIza|AQ\.|ghp_|github_pat_|hf_)[A-Za-z0-9_-]{16,}')


class MissingKeyError(Exception):
    """The selected provider needs a key that is not set."""


def get_api_key(env_var: str) -> Optional[str]:
    """Return the key without surrounding whitespace, or None if it is not set."""
    key = os.environ.get(env_var, '').strip()
    if not key:
        return None
    if not key.isascii() or not key.isprintable() or ' ' in key:
        # HTTP libraries print the header value when they reject it
        raise ValueError(f"{env_var} contains characters that are not valid in an API key")
    return key


def _secrets() -> List[str]:
    values = (os.environ.get(name, '').strip() for name in KEY_ENV_VARS)
    return [value for value in values if len(value) >= MIN_SECRET_LENGTH]


def redact(text: str) -> str:
    """Replace every configured key in text."""
    for secret in _secrets():
        text = text.replace(secret, '***')
    return text


class RedactingFormatter(logging.Formatter):
    """Formatter that removes keys from messages and tracebacks."""

    def format(self, record):
        return redact(super().format(record))


def reject_keys_in_config(config, path: str = '') -> None:
    """Raise if config.yaml, which is public, appears to contain a key."""
    if isinstance(config, dict):
        for name, value in config.items():
            location = f'{path}.{name}' if path else str(name)
            if value and _KEY_NAME.search(str(name)):
                _raise_key_in_config(location)
            reject_keys_in_config(value, location)
    elif isinstance(config, list):
        for index, value in enumerate(config):
            reject_keys_in_config(value, f'{path}[{index}]')
    elif isinstance(config, str) and _KEY_VALUE.search(config):
        _raise_key_in_config(path)


def _raise_key_in_config(location: str):
    raise ValueError(
        f"The config file must not contain API keys, but '{location}' looks like one. "
        "Remove it and use a GitHub Actions secret or .env instead. "
        "If it was pushed, revoke the key now."
    )


def remove_files_with_secrets(directories: Iterable[str]) -> None:
    """
    Delete generated files that contain a key, then raise.

    These directories are published to GitHub Pages, artifacts and the Actions cache.
    """
    secrets = [secret.encode() for secret in _secrets()]
    leaked = []
    for directory in directories:
        for path in Path(directory).rglob('*'):
            if path.is_file():
                content = path.read_bytes()
                if any(secret in content for secret in secrets):
                    path.unlink()
                    leaked.append(str(path))
    if leaked:
        raise RuntimeError(f"Deleted generated files that contained an API key: {', '.join(leaked)}")
