"""Engångsskript: extrahera faktura-PDF:er ur en brevlåda och skicka till Projektkoll.

Byggt för ikapp-bokföringen: tömmer ekonomi@-brevlådan på 2026 års PDF-bilagor
och postar dem till Projektkolls intags-API (POST /api/inbox/invoice), som
AI-tolkar varje faktura och lägger den som utkast i granskningskön. Dubbletter
stoppas där via SHA-256, så skriptet kan avbrytas och köras om utan städning.
Mailen rörs aldrig — skriptet läser bara.

Exempel (körs i mailroom-containern eller med samma .env):

    # Delad postlåda på samma tenant (kräver engångsinloggning med utökat scope:
    #   python -m mailroom.graph.auth --shared )
    python -m mailroom.tools.extract_invoices --mailbox ekonomi@krasab.se --year 2026 --post

    # Egen inloggad brevlåda (om ekonomi@ är ett eget konto: logga in som det
    # kontot mot en egen cache först:
    #   MS_TOKEN_CACHE=/data/token_cache_ekonomi.json python -m mailroom.graph.auth
    # och kör sedan med samma MS_TOKEN_CACHE, utan --mailbox)
    python -m mailroom.tools.extract_invoices --year 2026 --post

    # Bara titta (ingenting skickas eller sparas)
    python -m mailroom.tools.extract_invoices --mailbox ekonomi@krasab.se --year 2026 --dry-run

    # Spara PDF:erna till katalog i stället (för manuell batch-import)
    python -m mailroom.tools.extract_invoices --mailbox ekonomi@krasab.se --year 2026 --out /data/fakturor-2026

I docker compose:  docker compose run --rm worker python -m mailroom.tools.extract_invoices ...
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from mailroom.forward import forward_invoices, forwarding_enabled
from mailroom.graph import client as graph


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^\w.\- åäöÅÄÖ]", "_", name).strip() or "bilaga.pdf"
    return cleaned[-120:]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mailbox", help="Delad brevlåda, t.ex. ekonomi@krasab.se (utelämna för egen inkorg)")
    p.add_argument("--year", type=int, help="Kalenderår att hämta, t.ex. 2026")
    p.add_argument("--since", help="Från och med, ISO-datum (alternativ till --year)")
    p.add_argument("--until", help="Till (exklusivt), ISO-datum")
    p.add_argument("--folder", default="inbox", help="Mapp i brevlådan (standard: inbox)")
    p.add_argument("--post", action="store_true", help="Skicka PDF:erna till Projektkolls intags-API")
    p.add_argument("--out", help="Spara PDF:erna i denna katalog")
    p.add_argument("--dry-run", action="store_true", help="Lista bara vad som skulle hämtas")
    args = p.parse_args()

    if args.year:
        since, until = f"{args.year}-01-01T00:00:00Z", f"{args.year + 1}-01-01T00:00:00Z"
    elif args.since and args.until:
        since, until = f"{args.since}T00:00:00Z", f"{args.until}T00:00:00Z"
    else:
        p.error("ange --year ÅÅÅÅ eller --since/--until")
    if not (args.post or args.out or args.dry_run):
        p.error("ange --post, --out KATALOG eller --dry-run")
    if args.post and not forwarding_enabled():
        p.error("--post kräver PROJEKTKOLL_INBOX_URL (och service token-uppgifterna) i miljön")

    out_dir = Path(args.out) if args.out else None
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)

    mails = pdfs_total = imported = duplicates = failed = saved = 0
    errors: list[str] = []

    for msg in graph.iter_messages_with_attachments(args.mailbox, since, until, folder=args.folder):
        sender = (msg.get("from") or {}).get("emailAddress", {}).get("address", "okänd")
        subject = msg.get("subject") or ""
        received = msg.get("receivedDateTime", "")
        attachments = graph.fetch_attachments(msg["id"], mailbox=args.mailbox)
        pdfs = [
            (a["name"], a["content"])
            for a in attachments
            if a.get("content") and a["name"].lower().endswith(".pdf")
        ]
        skipped = [a["name"] for a in attachments if a.get("skipped")]
        if skipped:
            print(f"  ⚠ hoppar över (för stor): {', '.join(skipped)}", file=sys.stderr)
        if not pdfs:
            continue
        mails += 1
        pdfs_total += len(pdfs)
        print(f"{received[:10]}  {sender}  \"{subject[:60]}\"  → {len(pdfs)} PDF")

        if args.dry_run:
            continue
        if out_dir:
            for name, content in pdfs:
                target = out_dir / f"{received[:10]}_{_safe_name(name)}"
                n = 1
                while target.exists():
                    target = out_dir / f"{received[:10]}_{n}_{_safe_name(name)}"
                    n += 1
                target.write_bytes(content)
                saved += 1
        if args.post:
            try:
                outcome = forward_invoices(pdfs, sender=sender, subject=subject, received_at=received)
                imported += outcome.get("imported", 0)
                duplicates += outcome.get("duplicates", 0)
                failed += outcome.get("failed", 0)
                for r in outcome.get("results", []):
                    if r.get("outcome") == "error":
                        errors.append(f"{r.get('filename')}: {r.get('error')}")
            except Exception as e:
                failed += len(pdfs)
                errors.append(f"{subject[:60]}: {e}")
                print(f"  ✗ kunde inte skickas: {e}", file=sys.stderr)

    print(f"\nKlart. {mails} mail med {pdfs_total} PDF:er.")
    if out_dir:
        print(f"Sparade {saved} filer i {out_dir}.")
    if args.post:
        print(f"Projektkoll: {imported} nya utkast, {duplicates} dubbletter, {failed} fel.")
    if errors:
        print("\nFel att titta på:", file=sys.stderr)
        for line in errors[:20]:
            print(f"  - {line}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
