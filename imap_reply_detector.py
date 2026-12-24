"""Read-only Gmail IMAP reply detector that syncs replied=1 into email_sent_history.csv."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.header import decode_header
from email.utils import parseaddr
import imaplib
import os
from pathlib import Path
import re
from typing import Any

from dotenv import load_dotenv
import pandas as pd

from db_init import HISTORY_COLS, ensure_csv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
HISTORY_CSV = BASE_DIR / "email_sent_history.csv"
IMAP_HOST = "imap.gmail.com"
IMAP_PORT = 993
BATCH_SIZE = 100
MSG_ID_RE = re.compile(r"<[^>]+>")


def _decode_header_value(raw: str | None) -> str:
    if not raw:
        return ""
    parts = decode_header(raw)
    decoded: list[str] = []
    for content, charset in parts:
        if isinstance(content, bytes):
            decoded.append(content.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(str(content))
    return "".join(decoded)


def _extract_message_ids(header_val: str | None) -> set[str]:
    if not header_val:
        return set()
    return {m.strip().lower() for m in MSG_ID_RE.findall(header_val)}


def _compute_since_date(history_df: pd.DataFrame, default_days: int = 30) -> datetime:
    if history_df.empty:
        return datetime.now(timezone.utc) - timedelta(days=default_days)

    mask = (
        history_df["email_sent_status"].fillna("").str.lower() == "sent"
    ) & (
        pd.to_numeric(history_df["replied"], errors="coerce").fillna(0).astype(int) == 0
    )
    unreplied = history_df[mask]
    if unreplied.empty:
        return datetime.now(timezone.utc) - timedelta(days=default_days)

    parsed_dates = pd.to_datetime(unreplied["timestamp"], errors="coerce", utc=True).dropna()
    if parsed_dates.empty:
        return datetime.now(timezone.utc) - timedelta(days=default_days)

    oldest = parsed_dates.min().to_pydatetime()
    # Subtract 1 day buffer for timezone differences in IMAP SINCE
    return oldest - timedelta(days=1)


def _match_replies_in_df(
    history_df: pd.DataFrame,
    reply_senders: set[str],
    reply_thread_ids: set[str],
) -> int:
    matched_count = 0
    for idx, row in history_df.iterrows():
        status = str(row.get("email_sent_status", "")).strip().lower()
        if status != "sent":
            continue
        replied_val = pd.to_numeric(row.get("replied", 0), errors="coerce")
        if pd.notna(replied_val) and int(replied_val) == 1:
            continue

        recruiter_email = str(row.get("recruiter_email", "")).strip().lower()
        msg_id = str(row.get("message_id", "")).strip().lower()

        is_sender_match = bool(recruiter_email and recruiter_email in reply_senders)
        is_thread_match = bool(msg_id and msg_id in reply_thread_ids)

        if is_sender_match or is_thread_match:
            history_df.at[idx, "replied"] = 1
            matched_count += 1
            print(f"[REPLY DETECTED] {recruiter_email} (thread_match={is_thread_match})")
    return matched_count


def check_replies(
    default_days: int = 30,
    dry_run: bool | None = None,
    batch_size: int = BATCH_SIZE,
) -> dict[str, Any]:
    """Scan Gmail INBOX in read-only mode and mark replied=1 in email_sent_history.csv."""
    ensure_csv(HISTORY_CSV, HISTORY_COLS)
    if dry_run is None:
        dry_run = os.getenv("DRY_RUN", "true").strip().lower() == "true"

    history_df = pd.read_csv(HISTORY_CSV)
    if history_df.empty:
        print("[IMAP] email_sent_history.csv is empty. Nothing to check.")
        return {"scanned": 0, "matched": 0, "since": None, "status": "empty"}

    since_dt = _compute_since_date(history_df, default_days=default_days)
    since_str = since_dt.strftime("%d-%b-%Y")

    gmail_email = os.getenv("GMAIL_EMAIL", "").strip()
    gmail_app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()

    if not gmail_email or not gmail_app_password:
        print(
            "[IMAP] GMAIL_EMAIL or GMAIL_APP_PASSWORD missing in .env; "
            f"skipping live INBOX scan (would search SINCE {since_str}, readonly=True)."
        )
        return {"scanned": 0, "matched": 0, "since": since_str, "status": "skipped_no_credentials"}

    reply_senders: set[str] = set()
    reply_thread_ids: set[str] = set()
    scanned = 0

    imap = None
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        imap.login(gmail_email, gmail_app_password)
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError(f"Failed to open INBOX read-only: {status}")

        status, data = imap.search(None, "SINCE", since_str)
        if status != "OK":
            raise RuntimeError(f"IMAP SEARCH failed: {status}")

        msg_nums = data[0].split() if data and data[0] else []
        scanned = len(msg_nums)
        print(f"[IMAP] Scanning {scanned} message(s) in INBOX (readonly) SINCE {since_str}...")

        for start in range(0, len(msg_nums), batch_size):
            batch = msg_nums[start : start + batch_size]
            id_range = b",".join(batch)
            fetch_status, fetched = imap.fetch(
                id_range,
                "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE IN-REPLY-TO REFERENCES)])",
            )
            if fetch_status != "OK" or not fetched:
                continue

            for item in fetched:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                raw_header = item[1]
                if not isinstance(raw_header, (bytes, bytearray)):
                    continue
                parsed = message_from_bytes(bytes(raw_header))
                from_hdr = _decode_header_value(parsed.get("From"))
                _, addr = parseaddr(from_hdr)
                clean_addr = addr.strip().lower()
                if clean_addr and clean_addr != gmail_email.lower():
                    reply_senders.add(clean_addr)

                reply_thread_ids.update(_extract_message_ids(parsed.get("In-Reply-To")))
                reply_thread_ids.update(_extract_message_ids(parsed.get("References")))
    except Exception as exc:
        print(f"[IMAP] Error scanning INBOX: {exc}")
        return {"scanned": scanned, "matched": 0, "since": since_str, "status": "error", "error": str(exc)}
    finally:
        if imap is not None:
            try:
                imap.close()
            except Exception:
                pass
            try:
                imap.logout()
            except Exception:
                pass

    matched = _match_replies_in_df(history_df, reply_senders, reply_thread_ids)
    if matched > 0 and not dry_run:
        history_df.to_csv(HISTORY_CSV, index=False)
        print(f"[IMAP] Updated replied=1 for {matched} record(s) in {HISTORY_CSV.name}.")
    elif matched > 0 and dry_run:
        print(f"[IMAP][DRY_RUN] Would mark replied=1 for {matched} record(s) (no CSV changes).")
    else:
        print("[IMAP] No new replies detected.")

    return {"scanned": scanned, "matched": matched, "since": since_str, "status": "ok"}


if __name__ == "__main__":
    check_replies()
