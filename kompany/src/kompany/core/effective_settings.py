"""Settings as the engine will see them, including the dashboard token from the vault.

The start check for outside host names runs before any engine exists. It must
count a dashboard token kept in the encrypted vault the same way as one in the
environment or config.yaml, as the engine does once it has started.
"""

from __future__ import annotations

from typing import Any


def load_effective_settings(config_path: str | None = None) -> Any:
    from kompany.config.settings import KompanySettings

    settings = KompanySettings.load(config_path)
    if getattr(settings, "web_dashboard_token", ""):
        return settings
    vault_key = getattr(settings, "vault_key", "")
    if not vault_key:
        try:
            from kompany.state.vault_keys import resolve_vault_key

            vault_key, _source = resolve_vault_key(
                "",
                keychain_service=getattr(settings, "vault_keychain_service", "kompany"),
                keychain_account=getattr(settings, "vault_keychain_account", "vault-master-key"),
                data_dir=settings.data_dir,
            )
        except Exception:  # noqa: BLE001 — no key means no vault token
            vault_key = ""
    if not vault_key:
        return settings
    try:
        from kompany.state.credentials import CredentialVaultStore
        from kompany.state.database import Database

        token = CredentialVaultStore(Database(settings.data_dir), vault_key).get("web_dashboard_token")
    except Exception:  # noqa: BLE001 — an unreadable vault gives no token
        token = None
    if token:
        settings.web_dashboard_token = token
    return settings


__all__ = ["load_effective_settings"]
