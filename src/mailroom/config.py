"""Konfiguration via miljövariabler (.env stöds)."""
from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # --- Microsoft Graph / Entra ID ---
    ms_client_id: str
    ms_tenant_id: str = "consumers"  # "consumers" för privat MS-konto, annars tenant-GUID
    ms_token_cache: str = "/data/token_cache.json"
    graph_poll_minutes: int = 5

    # --- LLM ---
    anthropic_api_key: str
    classify_model: str = "claude-haiku-4-5-20251001"
    analyze_model: str = "claude-sonnet-4-6"  # djupanalys av protokoll m.m.

    # --- Databas ---
    database_url: str = "postgresql+psycopg://mailroom:mailroom@db:5432/mailroom"

    # --- Beteende ---
    shadow_mode: bool = True  # True = klassificera och logga, rör ALDRIG mailen
    max_body_chars: int = 6000
    max_attachment_mb: int = 15

    # --- Kalenderförslag ---
    # True = konkreta mötes-/besökstider i mail blir preliminära [Förslag]-
    # händelser i Outlook-kalendern (radera = avböj). Oberoende av shadow_mode:
    # mailen rörs inte, kalendern är en egen yta. Kräver Calendars.ReadWrite
    # (ny device code-inloggning efter uppgraderingen).
    calendar_suggest: bool = False
    # Fakturautskicken: skicka Projektkolls köade kundfakturor som ekonomi@.
    # Avstängt förval — kräver Mail.Send(.Shared)-scopen (ny device code-
    # inloggning) och slås på medvetet med INVOICE_SEND=true.
    invoice_send: bool = False
    invoice_send_mailbox: str = "ekonomi@krasab.se"

    # --- Notiser ---
    ntfy_url: str | None = None            # t.ex. https://ntfy.sh/ditt-hemliga-topic
    ha_webhook_url: str | None = None      # Home Assistant webhook, t.ex. http://ha:8123/api/webhook/mailroom

    # --- Fler bevakade brevlådor ---
    # Kommaseparerade adresser utöver den inloggade inkorgen, t.ex. ekonomi@krasab.se.
    # Kräver Full access-delegering till brevlådan och en inloggning med utökat
    # scope: python -m mailroom.graph.auth --shared
    watch_mailboxes: str = ""

    # --- Projektkoll: intags-API för leverantörsfakturor ---
    # Utan URL är vidarebefordran avstängd. Se README, avsnittet "Projektkoll".
    projektkoll_inbox_url: str | None = None   # https://projektkoll.example.se/api/inbox/invoice
    cf_access_client_id: str | None = None     # Cloudflare Access service token
    cf_access_client_secret: str | None = None
    projektkoll_inbox_key: str | None = None   # X-Inbox-Key, om INBOX_API_KEY är satt i Projektkoll
    # Protokollintaget härleds ur inbox-URL:en (/invoice → /protokoll); sätt bara
    # denna om protokollen ska till en annan adress.
    projektkoll_protokoll_url: str | None = None

    # --- Din profil (används i prompten) ---
    user_role: str = (
        "Ventilationsprojektör/besiktningsman med eget bolag. "
        "Intresserad av: ventilation, OVK, provtryckning/täthetsprovning, "
        "injustering, ÄTA, tidplaner, ekonomi, beslut som påverkar vent-entreprenaden."
    )


settings = Settings()  # type: ignore[call-arg]
