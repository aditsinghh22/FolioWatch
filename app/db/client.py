"""Supabase client initialization (the ONLY module in app/ allowed to import supabase)."""

from __future__ import annotations

from functools import lru_cache

from app.config import get_settings
from supabase import Client, create_client


@lru_cache
def get_supabase_client() -> Client:
    """Return a cached Supabase client initialized with the service-role key."""
    settings = get_settings()
    if not settings.SUPABASE_URL or not settings.SUPABASE_SERVICE_ROLE_KEY:
        raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be configured")
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
