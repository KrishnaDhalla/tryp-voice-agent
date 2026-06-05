"""Supabase client wrapper.

The client is constructed lazily on first call and cached as a module-level
singleton so we do not reconnect per request. If the required environment
variables are missing, `get_client()` returns None and logs a warning. This
lets the API boot and serve `/health` cleanly during local development before
real credentials are provisioned.
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from supabase import Client, create_client

logger = logging.getLogger(__name__)

_client: Optional[Client] = None
_init_attempted: bool = False


def get_client() -> Optional[Client]:
    """Return a cached Supabase client, or None if credentials are not set.

    Uses the service-role key. This module must only be imported by backend
    code; the service-role key must never reach the browser.
    """
    global _client, _init_attempted

    if _client is not None:
        return _client
    if _init_attempted:
        return None

    _init_attempted = True

    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")

    if not url or not key:
        logger.warning(
            "Supabase client not initialised: SUPABASE_URL and/or "
            "SUPABASE_SERVICE_ROLE_KEY are not set."
        )
        return None

    _client = create_client(url, key)
    return _client


def reset_client_for_tests() -> None:
    """Reset the cached client. Intended for tests only."""
    global _client, _init_attempted
    _client = None
    _init_attempted = False
