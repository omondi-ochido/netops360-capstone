"""Reusable Supabase clients. One client is created per thread and reused."""
import threading

from app.config import ConfigError

_thread_local = threading.local()


def _create_supabase_client(config):
    try:
        from supabase import create_client

        return create_client(config.supabase_url, config.supabase_service_role_key)
    except Exception:
        # Do not chain: the original message could echo configuration values.
        raise ConfigError(
            "Supabase client initialisation failed. Check SUPABASE_URL and "
            "SUPABASE_SERVICE_ROLE_KEY."
        ) from None


def get_client(config):
    clients = getattr(_thread_local, "clients", None)
    if clients is None:
        clients = {}
        _thread_local.clients = clients
    key = (config.supabase_url, config.supabase_service_role_key)
    client = clients.get(key)
    if client is None:
        client = _create_supabase_client(config)
        clients[key] = client
    return client


def create_repository(config):
    from app.repositories.supabase_repository import SupabaseRepository

    return SupabaseRepository(get_client(config), client_factory=lambda: get_client(config))
