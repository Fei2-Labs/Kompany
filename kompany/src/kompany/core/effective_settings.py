"""Settings as the engine will see them, including the dashboard token from the vault.

The start check, the stdio proxy and the remote service run before or without
an engine. They choose the dashboard token exactly as the engine does: the
environment, then the encrypted vault, then config.yaml.
"""

from __future__ import annotations

from typing import Any


def pick_dashboard_token(env_token: str, vault_token: str | None, file_token: str) -> tuple[str, str]:
    """The dashboard token in use and its source: environment, then vault, then config.yaml.

    A forgotten old entry in config.yaml must never replace the token in use,
    so the file counts only when the other two are empty.
    """
    for source, value in (("environment", env_token), ("vault", vault_token), ("config.yaml", file_token)):
        if value:
            return str(value), source
    return "", "none"


def warn_if_file_token_ignored(source: str, token: str, file_token: str) -> bool:
    """Say, without any part of a value, that a different config.yaml token is ignored."""
    if not file_token or source in ("config.yaml", "none") or file_token == token:
        return False
    import logging

    logging.getLogger(__name__).warning(
        "web_dashboard_token in config.yaml is ignored: the dashboard token from the %s is in use. "
        "Remove the web_dashboard_token entry from config.yaml.", source,
    )
    return True


def _vault_token(settings: Any) -> str | None:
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
            return None
    if not vault_key:
        return None
    try:
        from kompany.state.credentials import CredentialVaultStore
        from kompany.state.database import Database

        return CredentialVaultStore(Database(settings.data_dir), vault_key).get("web_dashboard_token")
    except Exception:  # noqa: BLE001 — an unreadable vault gives no token
        return None


def load_effective_settings(config_path: str | None = None) -> Any:
    """Settings with the dashboard token chosen as the engine chooses it."""
    from kompany.config.settings import KompanySettings

    settings = KompanySettings.load(config_path)
    # Hold the data folder for the life of this process before reading the
    # vault: a restore elsewhere is refused meanwhile, or waited for here.
    from kompany.core.data_folder import data_folder

    data_folder(settings.data_dir).hold()
    env_token = getattr(settings, "web_dashboard_token", "") or ""
    file_token = getattr(settings, "_file_dashboard_token", "") or ""
    vault_token = None if env_token else _vault_token(settings)
    token, source = pick_dashboard_token(env_token, vault_token, file_token)
    warn_if_file_token_ignored(source, token, file_token)
    settings.web_dashboard_token = token
    return settings


__all__ = ["load_effective_settings", "pick_dashboard_token", "warn_if_file_token_ignored"]
