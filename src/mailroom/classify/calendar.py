"""Kalenderförslag ur mail: konkreta mötes-/besökstider blir preliminära
händelser i Outlook-kalendern, märkta [Förslag].

Förslagsprincipen gäller: AI föreslår, människan bekräftar — grinden ÄR
kalendern (behåll/flytta = ja, radera = nej). Riktiga Outlook-inbjudningar
hoppas över i pipelinen (dem hanterar Outlook själv), och vi gissar aldrig
tider: ett mail utan konkret datum+tid ger inget förslag alls — "nästa
vecka" är inte en tid.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

import anthropic

from mailroom.config import settings

log = logging.getLogger(__name__)

_client = anthropic.Anthropic(api_key=settings.anthropic_api_key)

# Billig försållning: utan tidsord i texten görs inget AI-anrop alls.
_TIME_HINT = re.compile(
    r"(kl\.?\s?\d{1,2}|\d{1,2}[:.]\d{2}|\d{1,2}/\d{1,2}|20\d{2}-\d{2}-\d{2}"
    r"|måndag|tisdag|onsdag|torsdag|fredag|lördag|söndag"
    r"|möte|platsbesök|besiktning|avstämning|syn\b|träffas|bokat|bokar|ses\b)",
    re.IGNORECASE,
)

SYSTEM = """Du läser ett mail åt en svensk ventilationskonsult och avgör om det
innehåller ETT konkret förslag på möte, platsbesök, besiktning eller annan
bokningsbar tidpunkt riktad till mottagaren.

Svara med ENDAST JSON:
{"found": true/false,
 "title": "<kort rubrik, t.ex. 'Platsbesök Luntmakargatan 84'>",
 "start": "<ISO 8601 lokal tid Europe/Stockholm, t.ex. 2027-01-12T09:00:00>",
 "end": "<ISO 8601 eller null om sluttid saknas>",
 "location": "<plats eller null>",
 "reason": "<en mening: vad i mailet som föreslår tiden>"}

Regler:
- found=true KRÄVER konkret datum OCH klockslag (eller entydigt heldagsdatum
  för t.ex. besiktning). "Nästa vecka", "i januari", "hör av dig" = found=false.
- Gissa ALDRIG datum eller tid. Osäker = found=false.
- Historiska tider (redan passerade möten som refereras) = found=false.
- Mailets mottagna datum anges så att relativa uttryck ("på torsdag") kan
  räknas ut EXAKT — går det inte entydigt: found=false.
- Max ETT förslag: det tydligaste."""


def parse_proposal(text: str, received_at: datetime) -> dict[str, Any] | None:
    """Tolka modellsvaret strikt. Exporterad för tester.

    Returnerar {title, start, end, location, reason} med datetime-objekt,
    eller None. Framtidskrav och 18-månaderstak skyddar mot hallucinerade
    datum; saknad sluttid blir 60 minuter.
    """
    m_start = text.find("{")
    m_end = text.rfind("}")
    if m_start == -1 or m_end <= m_start:
        return None
    try:
        raw = json.loads(text[m_start : m_end + 1])
    except json.JSONDecodeError:
        return None
    if not raw.get("found"):
        return None
    title = str(raw.get("title") or "").strip()[:150]
    if not title:
        return None
    try:
        start = datetime.fromisoformat(str(raw.get("start")))
    except (TypeError, ValueError):
        return None
    if start.tzinfo is not None:
        start = start.replace(tzinfo=None)
    end = None
    if raw.get("end"):
        try:
            end = datetime.fromisoformat(str(raw["end"]))
            if end.tzinfo is not None:
                end = end.replace(tzinfo=None)
        except (TypeError, ValueError):
            end = None
    if end is None or end <= start:
        end = start + timedelta(minutes=60)
    ref = received_at.replace(tzinfo=None) if received_at.tzinfo else received_at
    if start < ref - timedelta(hours=12) or start > ref + timedelta(days=548):
        return None
    location = str(raw.get("location") or "").strip()[:200] or None
    reason = str(raw.get("reason") or "").strip()[:300]
    return {"title": title, "start": start, "end": end, "location": location, "reason": reason}


def extract_event_proposal(
    *, sender: str, subject: str, body: str, received_at: datetime
) -> dict[str, Any] | None:
    """Hela kedjan: försållning → AI → strikt tolkning. None = inget förslag."""
    haystack = f"{subject}\n{body}"
    if not _TIME_HINT.search(haystack):
        return None
    user_msg = (
        f"Mailet mottogs: {received_at.strftime('%Y-%m-%d %H:%M')} "
        f"({['måndag','tisdag','onsdag','torsdag','fredag','lördag','söndag'][received_at.weekday()]})\n"
        f"Avsändare: {sender}\nÄmne: {subject}\n\n{body[: settings.max_body_chars]}"
    )
    resp = _client.messages.create(
        model=settings.classify_model,
        max_tokens=400,
        system=SYSTEM,
        messages=[{"role": "user", "content": user_msg}],
    )
    return parse_proposal(resp.content[0].text, received_at)
