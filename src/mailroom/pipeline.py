"""Pipelinen: hämta delta → klassificera → lagra → (ev.) agera → notifiera.

Shadow mode (default): allt loggas i databasen men inget mail rörs.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as html_lib
import io
import logging
import re

from sqlalchemy import select

from mailroom import forward
from mailroom.classify.calendar import extract_event_proposal
from mailroom.classify.classifier import analyze_document, classify_email
from mailroom.config import settings
from mailroom.db.models import (
    Attachment,
    Category,
    Email,
    Finding,
    KVState,
    Project,
)
from mailroom.db.session import get_session
from mailroom.forward import (
    forward_invoices,
    forward_project_mail,
    forward_protocols,
    forwarding_enabled,
)
from mailroom.graph import client as graph
from mailroom.notify import notify

log = logging.getLogger("mailroom.pipeline")

DELTA_KEY = "graph_inbox_delta"

ANALYZABLE = {".pdf"}  # v0.1: PDF räcker; docx m.fl. i nästa steg


def _pdf_text(content: bytes) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(io.BytesIO(content))
        return "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as e:  # trasig/lösenordsskyddad PDF ska inte fälla pipelinen
        log.warning("PDF-extraktion misslyckades: %s", e)
        return ""


def run_once() -> None:
    """Kör en pollcykel för huvudinkorgen och varje extra bevakad brevlåda
    (WATCH_MAILBOXES). Brevlådorna är oberoende — fel i en stoppar inte nästa."""
    _sync_projects()
    mailboxes: list[str | None] = [None] + [
        m.strip() for m in settings.watch_mailboxes.split(",") if m.strip()
    ]
    alla_lyckades = True
    for mailbox in mailboxes:
        try:
            _run_mailbox(mailbox)
        except Exception as e:
            alla_lyckades = False
            log.error("Pollcykeln för %s misslyckades: %s", mailbox or "huvudinkorgen", e)
    _process_outbox()
    # Livstecken bara när ALLA brevlådor gått igenom — en halvdöd pipeline
    # (t.ex. tokenfel på ekonomilådan) ska utebli och utlösa larmet.
    if alla_lyckades:
        forward.send_heartbeat()


def _process_outbox() -> None:
    """Fakturautskicken: hämta Projektkolls kö, maila varje faktura som
    ekonomi@ med PDF:en bifogad och kvittera utfallet tillbaka. Stoffe har
    redan tryckt på Skicka i Projektkoll — det här är bara transporten.
    Fel kvitteras per faktura (failed) så de syns på fakturasidan; ett fel
    stoppar inte resten av kön, och ingenting här fäller pollcykeln."""
    if not settings.invoice_send:
        return
    for item in forward.fetch_outbox():
        item_id = str(item.get("id") or "")
        try:
            pdf = forward.fetch_invoice_pdf(str(item["pdfPath"]))
            graph.send_mail_as(
                settings.invoice_send_mailbox,
                to=str(item["to"]),
                subject=str(item["subject"]),
                body=str(item["body"]),
                attachment_name=str(item.get("filename") or "Faktura.pdf"),
                attachment_bytes=pdf,
            )
            forward.report_outbox(item_id, outcome="sent")
            log.info("Faktura skickad till %s (%s)", item.get("to"), item.get("subject"))
        except Exception as e:  # noqa: BLE001 — per-fakturafel kvitteras och stoppar inte kön
            log.error("Fakturautskicket misslyckades (%s): %s", item.get("subject"), e)
            try:
                forward.report_outbox(item_id, outcome="failed", error=str(e))
            except Exception as report_error:  # noqa: BLE001
                log.error("Kvitteringen misslyckades också: %s", report_error)


def _sync_projects() -> None:
    """Spegla Projektkolls projektregister (projektmastern) in i mailrooms:
    pk-<nummer>-slugs skapas/uppdateras/avaktiveras efter Projektkolls aktiva
    projekt, med nummer, namn och kundnamn som matchningsalias. Manuellt
    upplagda projekt (slug utan pk-prefix) rörs aldrig."""
    data = forward.fetch_projects()
    if data is None:
        return
    incoming: dict[str, tuple[str, list[str]]] = {}
    for p in data:
        number = str(p.get("number") or "").strip()
        name = str(p.get("name") or "").strip()
        if not number or not name:
            continue
        customer = str(p.get("customer") or "").strip()
        aliases = [a for a in dict.fromkeys([number, name, customer]) if a]
        incoming[f"pk-{number}"] = (f"{number} {name}", aliases)
    with get_session() as db:
        rows = db.scalars(select(Project).where(Project.slug.like("pk-%"))).all()
        by_slug = {r.slug: r for r in rows}
        for slug, (name, aliases) in incoming.items():
            row = by_slug.get(slug)
            if row:
                row.name, row.aliases, row.active = name, aliases, True
            else:
                db.add(Project(slug=slug, name=name, aliases=aliases))
        for slug, row in by_slug.items():
            if slug not in incoming and row.active:
                row.active = False
        db.commit()


def _run_mailbox(mailbox: str | None) -> None:
    # Huvudinkorgen behåller sin ursprungliga delta-nyckel; extra brevlådor får egna.
    delta_key = DELTA_KEY if mailbox is None else f"{DELTA_KEY}:{mailbox}"
    with get_session() as db:
        state = db.get(KVState, delta_key)
        messages, new_delta = graph.fetch_delta(state.value if state else None, mailbox)

        projects = [
            {
                "slug": p.slug,
                "name": p.name,
                "aliases": p.aliases,
                "sender_domains": p.sender_domains,
            }
            for p in db.scalars(select(Project).where(Project.active)).all()
        ]
        corrections = [
            {
                "sender": e.sender,
                "subject": e.subject,
                "project_slug": e.project.slug if e.project else None,
                "category": e.category.value if e.category else None,
                "note": e.correction_note,
            }
            for e in db.scalars(
                select(Email).where(Email.corrected).order_by(Email.id.desc()).limit(10)
            ).all()
        ]

        for msg in messages:
            if "@removed" in msg or "id" not in msg:
                continue
            if db.scalar(select(Email).where(Email.graph_id == msg["id"])):
                continue  # redan behandlat

            _process_message(db, msg, projects, corrections, mailbox)

        if state:
            state.value = new_delta
        else:
            db.add(KVState(key=delta_key, value=new_delta))
        db.commit()


def _plain_excerpt(msg: dict, limit: int = 3500) -> str:
    """Textutdrag för konversationsloggen: hela bodyPreview plus avtaggad
    HTML-kropp när den finns — Graphs bodyPreview är bara ~255 tecken."""
    body = (msg.get("body") or {}).get("content", "") or ""
    if (msg.get("body") or {}).get("contentType", "").lower() == "html":
        body = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.DOTALL | re.IGNORECASE)
        body = re.sub(r"<[^>]+>", " ", body)
        body = html_lib.unescape(body)
    body = re.sub(r"[ \t\r]+", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return (body or msg.get("bodyPreview", ""))[:limit]


def _process_message(db, msg: dict, projects: list[dict], corrections: list[dict], mailbox: str | None = None) -> None:
    sender = (msg.get("from") or {}).get("emailAddress", {}).get("address", "okänd")
    subject = msg.get("subject") or ""
    body = (msg.get("body") or {}).get("content", "") or msg.get("bodyPreview", "")

    attachments = graph.fetch_attachments(msg["id"], mailbox=mailbox) if msg.get("hasAttachments") else []
    att_names = [a["name"] for a in attachments]

    try:
        result = classify_email(
            sender=sender,
            subject=subject,
            body=body,
            attachment_names=att_names,
            projects=projects,
            corrections=corrections,
        )
    except Exception as e:
        log.error("Klassificering misslyckades för '%s': %s", subject, e)
        result = {}

    slug = result.get("project_slug")
    project = (
        db.scalar(select(Project).where(Project.slug == slug)) if slug else None
    )
    try:
        category = Category(result.get("category")) if result.get("category") else None
    except ValueError:
        category = None

    email = Email(
        graph_id=msg["id"],
        internet_message_id=msg.get("internetMessageId"),
        conversation_id=msg.get("conversationId"),
        received_at=dt.datetime.fromisoformat(msg["receivedDateTime"].replace("Z", "+00:00")),
        sender=sender,
        subject=subject,
        body_preview=msg.get("bodyPreview", ""),
        category=category,
        priority=result.get("priority"),
        summary=result.get("summary", ""),
        project=project,
        classified_at=dt.datetime.now(dt.UTC),
        llm_raw=result or None,
        action_taken="shadow" if settings.shadow_mode else "none",
    )
    db.add(email)
    db.flush()

    # Flaggor ur brödtexten
    for f in result.get("flags", []):
        db.add(
            Finding(
                email_id=email.id,
                project_id=project.id if project else None,
                source="brödtext",
                text=str(f.get("text", "")),
                why=str(f.get("why", "")),
                severity=int(f.get("severity", 2)),
            )
        )

    # Bilagor: lagra metadata, djupanalysera protokoll/PDF
    for a in attachments:
        content = a.get("content")
        att = Attachment(
            email_id=email.id,
            name=a["name"],
            content_type=a.get("content_type"),
            size=a.get("size", 0),
            sha256=hashlib.sha256(content).hexdigest() if content else None,
        )
        db.add(att)
        suffix = "." + a["name"].rsplit(".", 1)[-1].lower() if "." in a["name"] else ""
        should_analyze = (
            content
            and suffix in ANALYZABLE
            and category in (Category.motesprotokoll, Category.projektinfo, Category.forfragan)
        )
        if should_analyze:
            text = _pdf_text(content)
            att.extracted_chars = len(text)
            if text.strip():
                try:
                    for f in analyze_document(filename=a["name"], text=text):
                        db.add(
                            Finding(
                                email_id=email.id,
                                project_id=project.id if project else None,
                                source=a["name"],
                                locator=str(f.get("locator", "")),
                                text=str(f.get("text", "")),
                                why=str(f.get("why", "")),
                                severity=int(f.get("severity", 2)),
                            )
                        )
                    att.analyzed = True
                except Exception as e:
                    log.error("Dokumentanalys misslyckades (%s): %s", a["name"], e)

    # Leverantörsfakturor: skicka PDF-bilagorna till Projektkolls intags-API.
    # Aktiveras av PROJEKTKOLL_INBOX_URL (oberoende av shadow mode — mailen rörs inte,
    # Projektkoll skapar bara utkast i granskningskön och dubbletter stoppas där).
    if category == Category.leverantorsfaktura and forwarding_enabled():
        pdfs = [
            (a["name"], a["content"])
            for a in attachments
            if a.get("content") and a["name"].lower().endswith(".pdf")
        ]
        if pdfs:
            try:
                outcome = forward_invoices(
                    pdfs,
                    sender=sender,
                    subject=subject,
                    received_at=msg.get("receivedDateTime", ""),
                )
                db.add(
                    Finding(
                        email_id=email.id,
                        project_id=project.id if project else None,
                        source="projektkoll",
                        text=(
                            f"Skickad till Projektkoll: {outcome.get('imported', 0)} ny(a), "
                            f"{outcome.get('duplicates', 0)} dubblett(er), {outcome.get('failed', 0)} fel."
                        ),
                        why="Leverantörsfaktura vidarebefordrad till granskningskön.",
                        severity=3 if not outcome.get("failed") else 1,
                    )
                )
            except Exception as e:
                log.error("Vidarebefordran till Projektkoll misslyckades (%s): %s", subject, e)
                db.add(
                    Finding(
                        email_id=email.id,
                        project_id=project.id if project else None,
                        source="projektkoll",
                        text=f"Kunde INTE skickas till Projektkoll: {e}",
                        why="Importera fakturan manuellt, eller kör om extraktionsskriptet — dubbletter stoppas.",
                        severity=1,
                    )
                )

    # Byggmötesprotokoll: till Projektkolls bevakningsintag — AI-analysen där
    # fångar ÄTA-kandidater, frister (t.ex. slutfaktureringsfönster) och
    # åtgärdspunkter, som hamnar i Att göra tills de hanteras.
    if category == Category.motesprotokoll and forwarding_enabled():
        pdfs = [
            (a["name"], a["content"])
            for a in attachments
            if a.get("content") and a["name"].lower().endswith(".pdf")
        ]
        if pdfs:
            try:
                outcome = forward_protocols(pdfs, sender=sender, subject=subject)
                points = sum(int(r.get("items", 0)) for r in outcome.get("results", []))
                db.add(
                    Finding(
                        email_id=email.id,
                        project_id=project.id if project else None,
                        source="projektkoll",
                        text=(
                            f"Protokoll till Bevakningar: {outcome.get('imported', 0)} ny(a) "
                            f"({points} punkter), {outcome.get('duplicates', 0)} dubblett(er), "
                            f"{outcome.get('failed', 0)} fel."
                        ),
                        why="Byggmötesprotokoll analyserat — granska punkterna under Bevakningar i Projektkoll.",
                        severity=2 if not outcome.get("failed") else 1,
                    )
                )
            except Exception as e:
                log.error("Protokoll till Projektkoll misslyckades (%s): %s", subject, e)
                db.add(
                    Finding(
                        email_id=email.id,
                        project_id=project.id if project else None,
                        source="projektkoll",
                        text=f"Protokollet kunde INTE skickas till Projektkoll: {e}",
                        why="Läs in protokollet för hand under Bevakningar — dubbletter stoppas.",
                        severity=1,
                    )
                )

    # Projektrelaterade mail: metadata + textutdrag till Projektkolls
    # konversationslogg (oberoende av shadow mode — mailen rörs inte, och
    # dubblettskyddet på messageId ligger i Projektkoll). Matchar Projektkoll
    # inget projekt entydigt hamnar mailet i den manuella kopplingskön där.
    if category in (Category.projektinfo, Category.motesprotokoll, Category.forfragan) and forwarding_enabled():
        try:
            forward_project_mail({
                "messageId": msg.get("internetMessageId") or msg["id"],
                "fromAddress": sender,
                "fromName": (msg.get("from") or {}).get("emailAddress", {}).get("name", ""),
                "subject": subject,
                "receivedAt": msg.get("receivedDateTime", ""),
                "bodyPreview": _plain_excerpt(msg),
                "webLink": msg.get("webLink", ""),
                "mailroomProject": slug or "",
                "category": category.value,
                "direction": "IN",
            })
        except Exception as e:
            # Konversationsloggen är trevnad, inte kritik — fel får aldrig
            # stoppa klassificeringen. Omkörningar är ofarliga (dubblettskydd).
            log.error("Projektmail till Projektkoll misslyckades (%s): %s", subject, e)

    # Kalenderförslag: konkreta mötes-/besökstider blir preliminära [Förslag]-
    # händelser i den egna kalendern (radera = avböj). Egen flagga, oberoende av
    # shadow mode (mailen rörs inte). Riktiga Outlook-inbjudningar hoppas över —
    # dem hanterar Outlook själv. Fel får aldrig stoppa klassificeringen.
    if (
        settings.calendar_suggest
        and mailbox is None
        and not msg.get("meetingMessageType")
    ):
        try:
            received = dt.datetime.fromisoformat(msg["receivedDateTime"])
            proposal = extract_event_proposal(
                sender=sender,
                subject=subject,
                body=_plain_excerpt(msg, limit=settings.max_body_chars),
                received_at=received,
            )
            if proposal:
                link = msg.get("webLink") or ""
                body_html = (
                    f"<p><b>Förslag från mailroom</b> — {html_lib.escape(proposal['reason'])}</p>"
                    f"<p>Ur mail från {html_lib.escape(sender)}: "
                    f"<a href=\"{html_lib.escape(link)}\">{html_lib.escape(subject)}</a></p>"
                    f"<p>Behåll eller justera för att bekräfta — radera för att avböja.</p>"
                )
                graph.create_tentative_event(
                    subject=f"[Förslag] {proposal['title']}",
                    start_local_iso=proposal["start"].isoformat(),
                    end_local_iso=proposal["end"].isoformat(),
                    body_html=body_html,
                    location=proposal["location"],
                )
                db.add(
                    Finding(
                        email_id=email.id,
                        project_id=project.id if project else None,
                        source="kalender",
                        text=f"Kalenderförslag: {proposal['title']} {proposal['start']:%Y-%m-%d %H:%M}",
                        why="Preliminär händelse ligger i kalendern — radera den för att avböja.",
                        severity=3,
                    )
                )
        except Exception as e:
            log.error("Kalenderförslaget misslyckades (%s): %s", subject, e)

    # Åtgärd mot Outlook — endast utanför shadow mode, och endast huvudinkorgen
    # (extra brevlådor bevakas läsande; kategorisering där kräver ReadWrite.Shared).
    if not settings.shadow_mode and category and mailbox is None:
        try:
            cats = [f"MR/{category.value}"]
            if project:
                cats.append(f"MR/{project.slug}")
            graph.set_categories(msg["id"], cats)
            email.action_taken = "categorized"
        except Exception as e:
            log.error("Kunde inte sätta kategorier: %s", e)

    # Notis vid viktiga fynd
    important = [f for f in email.findings if f.severity == 1]
    if important or (email.priority == 1):
        title = f"[{project.slug if project else '?'}] {subject[:80]}"
        lines = [email.summary] + [f"⚑ {f.text}" for f in important[:5]]
        notify(title=title, message="\n".join(x for x in lines if x))
