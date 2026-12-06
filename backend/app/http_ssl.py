"""Explicit TLS verification context honoring SSL_CERT_FILE/SSL_CERT_DIR when trust_env=False."""

from __future__ import annotations

import os
import ssl
from functools import lru_cache

import certifi


@lru_cache(maxsize=1)
def _default_certifi_context() -> ssl.SSLContext:
    return ssl.create_default_context(cafile=certifi.where())


def ssl_verify_context() -> ssl.SSLContext:
    """Return an SSLContext honoring SSL_CERT_FILE or SSL_CERT_DIR, falling back to certifi."""
    cert_file = os.getenv("SSL_CERT_FILE", "").strip()
    if cert_file:
        return ssl.create_default_context(cafile=cert_file)
    cert_dir = os.getenv("SSL_CERT_DIR", "").strip()
    if cert_dir:
        return ssl.create_default_context(capath=cert_dir)
    return _default_certifi_context()
