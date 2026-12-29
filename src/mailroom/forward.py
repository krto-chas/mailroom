"""Vidarebefordran av faktura-PDF:er till Projektkolls intags-API.

POST /api/inbox/invoice tar emot PDF:er (multipart) + avsändarmetadata och
skapar fakturautkast med AI-tolkning i granskningskön. Dubblettskyddet
(SHA-256) ligger i Projektkoll, så samma fil kan skickas flera gånger utan
att dubbletter uppstår — omkörningar är ofarliga.

Autentisering: Cloudflare Access service token (CF-Access-Client-Id/-Secret)
plus valfri X-Inbox-Key. Konfigureras via PROJEKTKOLL_INBOX_URL m.fl. i .env;
utan URL är vidarebefordran avstängd.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from mailroom.config import settings

log = logging.getLogger("mailroom.forward")


def forwarding_enabled() -> bool:
    return bool(settings.projektkoll_inbox_url)


def _headers() -> dict[str, str]:
    headers: dict[str, str] = {}
    if settings.cf_access_client_id and settings.cf_access_client_secret:
        headers["CF-Access-Client-Id"] = settings.cf_access_client_id
        headers["CF-Access-Client-Secret"] = settings.cf_access_client_secret
    if settings.projektkoll_inbox_key:
        headers["X-Inbox-Key"] = settings.projektkoll_inbox_key
    return headers


def _protokoll_url() -> str:
    """Protokollintaget: explicit PROJEKTKOLL_PROTOKOLL_URL, annars härlett ur inbox-URL:en."""
    if settings.projektkoll_protokoll_url:
        return settings.projektkoll_protokoll_url
    if not settings.projektkoll_inbox_url:
        raise RuntimeError("PROJEKTKOLL_INBOX_URL är inte satt")
    return settings.projektkoll_inbox_url.replace("/inbox/invoice", "/inbox/protokoll")


def forward_protocols(
    pdfs: list[tuple[str, bytes]],
    *,
    sender: str = "",
    subject: str = "",
) -> dict[str, Any]:
    """Skicka byggmötesprotokoll till Projektkolls bevakningsintag.
    AI-analysen där tar fram ÄTA-kandidater, frister och åtgärdspunkter;
    dubblettskyddet (SHA-256) ligger i Projektkoll så omkörningar är ofarliga."""
    files = [("pdf", (name, content, "application/pdf")) for name, content in pdfs]
    data = {k: v for k, v in (("sender", sender), ("subject", subject)) if v}
    with httpx.Client(timeout=180) as c:  # analysen tar en stund per protokoll
        r = c.post(_protokoll_url(), headers=_headers(), files=files, data=data)
        r.raise_for_status()
        result: dict[str, Any] = r.json()
    log.info(
        "Projektkoll tog emot %d protokoll: %d nya, %d dubbletter, %d fel",
        len(pdfs), result.get("imported", 0), result.get("duplicates", 0), result.get("failed", 0),
    )
    return result


def forward_invoices(
    pdfs: list[tuple[str, bytes]],
    *,
    sender: str = "",
    subject: str = "",
    received_at: str = "",
) -> dict[str, Any]:
    """Skicka ett mails PDF-bilagor till intags-API:t. Kastar vid fel —
    anroparen avgör hur misslyckanden loggas/notifieras."""
    if not settings.projektkoll_inbox_url:
        raise RuntimeError("PROJEKTKOLL_INBOX_URL är inte satt")
    files = [("pdf", (name, content, "application/pdf")) for name, content in pdfs]
    data = {k: v for k, v in (
        ("sender", sender), ("subject", subject), ("receivedAt", received_at),
    ) if v}
    with httpx.Client(timeout=120) as c:  # AI-tolkningen tar en stund per fil
        r = c.post(settings.projektkoll_inbox_url, headers=_headers(), files=files, data=data)
        r.raise_for_status()
        result: dict[str, Any] = r.json()
    log.info(
        "Projektkoll tog emot %d fil(er): %d nya, %d dubbletter, %d fel",
        len(pdfs), result.get("imported", 0), result.get("duplicates", 0), result.get("failed", 0),
    )
    return result


def _mail_url() -> str:
    """Projektmailintaget: härlett ur inbox-URL:en (/invoice -> /mail)."""
    if not settings.projektkoll_inbox_url:
        raise RuntimeError("PROJEKTKOLL_INBOX_URL är inte satt")
    return settings.projektkoll_inbox_url.replace("/inbox/invoice", "/inbox/mail")


def forward_project_mail(payload: dict[str, Any]) -> dict[str, Any]:
    """Skicka ett projektrelaterat mails metadata + textutdrag till Projektkolls
    konversationslogg. Originalet rörs inte; dubblettskyddet (messageId) ligger i
    Projektkoll så omkörningar är ofarliga. Matchar inget projekt entydigt hamnar
    mailet i Projektkolls manuella kopplingskö."""
    with httpx.Client(timeout=30) as c:
        r = c.post(_mail_url(), headers={**_headers(), "Content-Type": "application/json"}, json=payload)
        r.raise_for_status()
        result: dict[str, Any] = r.json()
    log.info(
        "Projektkoll tog emot mail '%s': %s (projekt %s, %s)",
        payload.get("subject", ""), result.get("status"), result.get("projectId") or "omatchat",
        result.get("matchedBy") or "ingen matchning",
    )
    return result


def send_heartbeat() -> None:
    """Livstecken till Projektkoll efter en helt lyckad pollcykel (alla
    brevlådor). Projektkoll larmar i Att hantera när livstecknen uteblir —
    så att ett tyst stopp (tokenfel, nätverk, krasch) syns inom en timme i
    stället för att upptäckas dagar senare. Fel här loggas bara: hjärtslaget
    får aldrig fälla pipelinen."""
    if not settings.projektkoll_inbox_url:
        return
    url = settings.projektkoll_inbox_url.replace("/api/inbox/invoice", "/api/inbox/heartbeat")
    try:
        with httpx.Client(timeout=15) as c:
            c.post(url, headers=_headers()).raise_for_status()
    except Exception as e:
        log.warning("Heartbeat till Projektkoll misslyckades: %s", e)


def fetch_projects() -> list[dict] | None:
    """Hämta projektregistret från Projektkoll (projektmastern) så mailroom
    kan matcha mail mot nya projekt utan manuell inmatning. None = avstängt
    eller misslyckat (loggas bara — synken får aldrig fälla pipelinen)."""
    if not settings.projektkoll_inbox_url:
        return None
    url = settings.projektkoll_inbox_url.replace("/api/inbox/invoice", "/api/inbox/projects")
    try:
        with httpx.Client(timeout=30) as c:
            r = c.get(url, headers=_headers())
            r.raise_for_status()
            data = r.json()
            projects = data.get("projects")
            return projects if isinstance(projects, list) else None
    except Exception as e:  # noqa: BLE001 — synken är trevnad, pipelinen går vidare
        log.warning("Projektsynk från Projektkoll misslyckades: %s", e)
        return None


def _projektkoll_base() -> str | None:
    if not settings.projektkoll_inbox_url:
        return None
    return settings.projektkoll_inbox_url.replace("/api/inbox/invoice", "")


def fetch_outbox() -> list[dict]:
    """Utskickskön: kundfakturor Stoffe köat i Projektkoll. Tom lista vid
    fel — kön ligger kvar och plockas nästa cykel."""
    base = _projektkoll_base()
    if not base:
        return []
    try:
        with httpx.Client(timeout=30) as c:
            r = c.get(f"{base}/api/inbox/outbox", headers=_headers())
            r.raise_for_status()
            items = r.json().get("items")
            return items if isinstance(items, list) else []
    except Exception as e:  # noqa: BLE001 — kön är tålig, nästa cykel försöker igen
        log.warning("Utskickskön gick inte att hämta: %s", e)
        return []


def fetch_invoice_pdf(pdf_path: str) -> bytes:
    """PDF:en via fakturans vanliga route — skyddad av samma CF Access-vägg."""
    base = _projektkoll_base()
    if not base:
        raise RuntimeError("PROJEKTKOLL_INBOX_URL är inte satt")
    with httpx.Client(timeout=60) as c:
        r = c.get(f"{base}{pdf_path}", headers=_headers())
        r.raise_for_status()
        return r.content


def report_outbox(item_id: str, *, outcome: str, error: str = "") -> None:
    base = _projektkoll_base()
    if not base:
        return
    payload = {"id": item_id, "outcome": outcome}
    if error:
        payload["error"] = error[:300]
    with httpx.Client(timeout=30) as c:
        c.post(f"{base}/api/inbox/outbox", headers=_headers(), json=payload).raise_for_status()
