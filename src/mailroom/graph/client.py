"""Tunn Microsoft Graph-klient: delta-läsning av inkorgen, bilagor, åtgärder.

Delta queries = vi frågar "vad är nytt sedan sist?" och Graph håller reda på
tillståndet via en deltaLink som vi persisterar i databasen. Dumsäkert och
robust mot omstarter — inga webhooks behövs i v0.1.
"""
from __future__ import annotations

import base64
from collections.abc import Iterator
from typing import Any

import httpx

from mailroom.config import settings
from mailroom.graph.auth import acquire_token

GRAPH = "https://graph.microsoft.com/v1.0"

SELECT = (
    "id,subject,from,receivedDateTime,bodyPreview,body,hasAttachments,"
    "conversationId,internetMessageId,categories,parentFolderId,webLink,meetingMessageType"
)


def _client(shared: bool = False) -> httpx.Client:
    return httpx.Client(
        headers={"Authorization": f"Bearer {acquire_token(shared=shared)}"},
        timeout=60,
    )


def _base(mailbox: str | None) -> str:
    """Rot för anropen: egen brevlåda (/me) eller en delad (/users/{adress})."""
    return f"{GRAPH}/users/{mailbox}" if mailbox else f"{GRAPH}/me"


def fetch_delta(delta_link: str | None, mailbox: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Hämta nya/ändrade mail i en inkorg (egen eller delegerad). Returnerar (messages, ny deltaLink)."""
    url = delta_link or (
        f"{_base(mailbox)}/mailFolders/inbox/messages/delta?$select={SELECT}&$top=50"
    )
    messages: list[dict[str, Any]] = []
    with _client(shared=bool(mailbox)) as c:
        while True:
            r = c.get(url)
            if r.status_code == 410:  # deltaLink utgången → börja om från scratch
                return fetch_delta(None, mailbox)
            r.raise_for_status()
            data = r.json()
            messages.extend(data.get("value", []))
            if "@odata.nextLink" in data:
                url = data["@odata.nextLink"]
                continue
            return messages, data["@odata.deltaLink"]


def fetch_attachments(message_id: str, mailbox: str | None = None) -> list[dict[str, Any]]:
    """Lista bilagor med metadata + innehåll (base64) för fileAttachment."""
    max_bytes = settings.max_attachment_mb * 1024 * 1024
    out: list[dict[str, Any]] = []
    with _client(shared=bool(mailbox)) as c:
        r = c.get(f"{_base(mailbox)}/messages/{message_id}/attachments")
        r.raise_for_status()
        for a in r.json().get("value", []):
            if a.get("@odata.type") != "#microsoft.graph.fileAttachment":
                continue
            if a.get("size", 0) > max_bytes:
                out.append({"name": a["name"], "size": a["size"], "skipped": "too_large"})
                continue
            out.append(
                {
                    "name": a["name"],
                    "content_type": a.get("contentType"),
                    "size": a.get("size", 0),
                    "content": base64.b64decode(a["contentBytes"]),
                }
            )
    return out


def iter_messages_with_attachments(
    mailbox: str | None,
    since_iso: str,
    until_iso: str,
    folder: str = "inbox",
) -> Iterator[dict[str, Any]]:
    """Gå igenom alla mail med bilagor i ett datumintervall (för extraktionsskriptet).

    Yield:ar ett meddelande i taget, äldst först, så att skriptet kan avbrytas
    och köras om — dubbletterna stoppas ändå av Projektkoll.
    """
    select = "id,subject,from,receivedDateTime,hasAttachments"
    flt = (
        f"receivedDateTime ge {since_iso} and receivedDateTime lt {until_iso}"
        " and hasAttachments eq true"
    )
    url = (
        f"{_base(mailbox)}/mailFolders/{folder}/messages"
        f"?$select={select}&$filter={flt}&$orderby=receivedDateTime asc&$top=50"
    )
    with _client(shared=bool(mailbox)) as c:
        while url:
            r = c.get(url)
            r.raise_for_status()
            data = r.json()
            yield from data.get("value", [])
            url = data.get("@odata.nextLink")


# --- Åtgärder tillbaka mot Outlook (körs ALDRIG i shadow mode) ---

def set_categories(message_id: str, categories: list[str]) -> None:
    with _client() as c:
        r = c.patch(f"{GRAPH}/me/messages/{message_id}", json={"categories": categories})
        r.raise_for_status()


def ensure_folder(display_name: str, parent: str = "inbox") -> str:
    """Hämta eller skapa undermapp till inkorgen. Returnerar folder-id."""
    with _client() as c:
        r = c.get(
            f"{GRAPH}/me/mailFolders/{parent}/childFolders",
            params={"$filter": f"displayName eq '{display_name}'"},
        )
        r.raise_for_status()
        hits = r.json().get("value", [])
        if hits:
            return str(hits[0]["id"])
        r = c.post(
            f"{GRAPH}/me/mailFolders/{parent}/childFolders",
            json={"displayName": display_name},
        )
        r.raise_for_status()
        return str(r.json()["id"])


def move_message(message_id: str, folder_id: str) -> None:
    with _client() as c:
        r = c.post(
            f"{GRAPH}/me/messages/{message_id}/move",
            json={"destinationId": folder_id},
        )
        r.raise_for_status()


def create_tentative_event(
    *,
    subject: str,
    start_local_iso: str,
    end_local_iso: str,
    body_html: str,
    location: str | None = None,
    timezone: str = "W. Europe Standard Time",
) -> str:
    """Skapa en preliminär kalenderhändelse i den egna kalendern (/me).

    showAs=tentative + [Förslag]-prefix i ämnet är hela gränssnittet:
    användaren bekräftar genom att behålla/justera och avböjer genom att
    radera. Inga deltagare bjuds in — händelsen är privat tills användaren
    själv gör något av den. Returnerar händelsens id.
    """
    payload: dict[str, Any] = {
        "subject": subject,
        "body": {"contentType": "HTML", "content": body_html},
        "start": {"dateTime": start_local_iso, "timeZone": timezone},
        "end": {"dateTime": end_local_iso, "timeZone": timezone},
        "showAs": "tentative",
        "categories": ["MR/förslag"],
    }
    if location:
        payload["location"] = {"displayName": location}
    with _client() as c:
        r = c.post(f"{GRAPH}/me/events", json=payload)
        r.raise_for_status()
        return r.json()["id"]


def send_mail_as(
    mailbox: str,
    *,
    to: str,
    subject: str,
    body: str,
    attachment_name: str,
    attachment_bytes: bytes,
) -> None:
    """Skicka ett mail SOM en delad brevlåda (fakturautskicken går som
    ekonomi@) med en PDF bifogad. saveToSentItems gör att utskicket syns i
    brevlådans Skickat — spårbarheten bor i Outlook precis som vanlig post.
    Kräver Mail.Send + Mail.Send.Shared (device code-inloggningarna om)."""
    import base64

    payload = {
        "message": {
            "subject": subject[:250],
            "body": {"contentType": "text", "content": body},
            "toRecipients": [{"emailAddress": {"address": to}}],
            "attachments": [{
                "@odata.type": "#microsoft.graph.fileAttachment",
                "name": attachment_name,
                "contentType": "application/pdf",
                "contentBytes": base64.b64encode(attachment_bytes).decode(),
            }],
        },
        "saveToSentItems": True,
    }
    with _client(shared=True) as c:
        r = c.post(f"{GRAPH}/users/{mailbox}/sendMail", json=payload)
        r.raise_for_status()
