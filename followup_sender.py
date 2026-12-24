"""Threaded follow-up outreach sender using In-Reply-To / References headers."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import time
from typing import Any

from dotenv import load_dotenv
import pandas as pd

from client_config import (
    GLOBAL_DAILY_SEND_CAP,
    get_cc_bcc_for_candidate,
    get_client,
    resolve_candidate_key_by_name,
    resolve_resume_path,
)
from db_init import HISTORY_COLS, RECRUITERS_COLS, ensure_csv
from gmail_sender import (
    SUPPORTED_TRANSPORTS,
    count_sent_today,
    get_email_transport,
    make_timestamped_attachment_name,
    send_email,
)
from resume_customizer import generate_value_proposition

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
HISTORY_CSV = BASE_DIR / "email_sent_history.csv"
RECRUITERS_CSV = BASE_DIR / "recruiters.csv"


def _lookup_job_description(rec_df: pd.DataFrame, recruiter_email: str, role: str) -> str:
    if rec_df.empty:
        return ""
    mail_low = recruiter_email.strip().lower()
    role_low = role.strip().lower()
    exact = rec_df[
        (rec_df["recruiter_email"].fillna("").astype(str).str.strip().str.lower() == mail_low)
        & (rec_df["role"].fillna("").astype(str).str.strip().str.lower() == role_low)
    ]
    if not exact.empty:
        return str(exact.iloc[0].get("job_description", ""))
    by_mail = rec_df[
        rec_df["recruiter_email"].fillna("").astype(str).str.strip().str.lower() == mail_low
    ]
    if not by_mail.empty:
        return str(by_mail.iloc[0].get("job_description", ""))
    return ""


def _build_followup_body(
    recruiter_name: str,
    candidate_name: str,
    role: str,
    value_prop: str,
) -> str:
    greeting = recruiter_name if recruiter_name and recruiter_name != "Unknown" else "Hiring Team"
    return (
        f"Hi {greeting},\n\n"
        f"Following up on my previous note regarding {candidate_name} for your {role} (C2C) requirement.\n\n"
        f"{value_prop}\n\n"
        f"I have re-attached the resume for convenience. Please let me know if you need any additional details "
        f"or would like to schedule a quick call.\n\n"
        f"Best regards,\n"
        f"{candidate_name}"
    )


def send_followups(
    days_wait: int = 7,
    max_followups: int = 10,
    delay_seconds: float = 3.0,
    exact_days: bool = False,
    daily_cap: int | None = None,
    dry_run_override: bool | None = None,
    transport_override: str | None = None,
) -> dict[str, Any]:
    """Send threaded follow-ups for unreplied sent emails aged >= days_wait (or exact day)."""
    ensure_csv(HISTORY_CSV, HISTORY_COLS)
    ensure_csv(RECRUITERS_CSV, RECRUITERS_COLS)

    if dry_run_override is None:
        dry_run = os.getenv("DRY_RUN", "true").strip().lower() == "true"
    else:
        dry_run = dry_run_override

    transport = (transport_override or get_email_transport()).strip().lower()
    if transport not in SUPPORTED_TRANSPORTS:
        raise ValueError(
            f"Unsupported EMAIL_TRANSPORT='{transport}'. Expected one of: {', '.join(SUPPORTED_TRANSPORTS)}"
        )

    sender_email = os.getenv("GMAIL_EMAIL", "").strip()
    app_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    cap = daily_cap if daily_cap is not None else GLOBAL_DAILY_SEND_CAP

    history_df = pd.read_csv(HISTORY_CSV)
    rec_df = pd.read_csv(RECRUITERS_CSV)
    for col in ("last_followup_at", "message_id", "subject", "recruiter_name", "recruiter_email", "role", "candidate", "email_sent_status", "timestamp"):
        if col in history_df.columns:
            history_df[col] = history_df[col].astype("object")
    if "followup_count" in history_df.columns:
        history_df["followup_count"] = pd.to_numeric(history_df["followup_count"], errors="coerce").fillna(0).astype(int)
    if "replied" in history_df.columns:
        history_df["replied"] = pd.to_numeric(history_df["replied"], errors="coerce").fillna(0).astype(int)

    if history_df.empty:
        print("[FOLLOWUP] email_sent_history.csv is empty.")
        return {"eligible": 0, "sent": 0, "dry_run": 0, "failed": 0}

    sent_today = count_sent_today(history_df)
    now_utc = datetime.now(timezone.utc)
    now_str = now_utc.strftime("%Y-%m-%d %H:%M:%S")

    eligible_indices: list[int] = []
    for idx, row in history_df.iterrows():
        status = str(row.get("email_sent_status", "")).strip().lower()
        if status != "sent":
            continue
        fu_count = int(pd.to_numeric(row.get("followup_count", 0), errors="coerce") or 0)
        replied = int(pd.to_numeric(row.get("replied", 0), errors="coerce") or 0)
        msg_id = str(row.get("message_id", "")).strip()
        if fu_count != 0 or replied != 0 or not msg_id:
            continue

        ts = pd.to_datetime(row.get("timestamp", ""), errors="coerce", utc=True)
        if pd.isna(ts):
            continue
        age_days = (now_utc - ts.to_pydatetime()).days
        if exact_days:
            if age_days == days_wait:
                eligible_indices.append(idx)
        else:
            if age_days >= days_wait:
                eligible_indices.append(idx)

    if not eligible_indices:
        print(f"[FOLLOWUP] No eligible unreplied emails aged {'>=' if not exact_days else '=='} {days_wait} day(s).")
        return {"eligible": 0, "sent": 0, "dry_run": 0, "failed": 0}

    sent_count = 0
    dry_count = 0
    failed_count = 0

    for idx in eligible_indices[:max_followups]:
        if not dry_run and (sent_today + sent_count) >= cap:
            print(f"[FOLLOWUP] Daily send cap reached ({sent_today + sent_count}/{cap}). Stopping.")
            break

        row = history_df.loc[idx]
        recruiter_name = str(row.get("recruiter_name", "Unknown")).strip()
        to_email = str(row.get("recruiter_email", "")).strip().lower()
        role = str(row.get("role", "Java Developer")).strip()
        candidate_name = str(row.get("candidate", "Candidate")).strip()
        orig_subject = str(row.get("subject", f"Submission: {role} (C2C) - {candidate_name}")).strip()
        orig_msg_id = str(row.get("message_id", "")).strip()

        subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
        cand_key = resolve_candidate_key_by_name(candidate_name)
        skills: list[str] = []
        if cand_key:
            try:
                skills = list(get_client(cand_key).get("skills", []))
            except KeyError:
                pass

        jd = _lookup_job_description(rec_df, to_email, role)
        value_prop = generate_value_proposition(jd, skills or role, role)
        body = _build_followup_body(recruiter_name, candidate_name, role, value_prop)

        resume_path = resolve_resume_path(cand_key)
        attach_name = (
            make_timestamped_attachment_name(resume_path, candidate_name)
            if resume_path is not None
            else None
        )
        cc_emails, bcc_emails = get_cc_bcc_for_candidate(cand_key)

        if dry_run:
            print(
                f"[FOLLOWUP][DRY_RUN][{transport}] To: {to_email} | Subject: {subject} | "
                f"In-Reply-To: {orig_msg_id} | Attach: {attach_name}"
            )
            dry_count += 1
        else:
            if not sender_email or not app_password:
                raise ValueError("GMAIL_EMAIL or GMAIL_APP_PASSWORD missing in .env for LIVE follow-ups.")
            try:
                new_id = send_email(
                    sender_email=sender_email,
                    app_password=app_password,
                    to_email=to_email,
                    subject=subject,
                    body=body,
                    attachment_path=resume_path,
                    attachment_filename=attach_name,
                    cc_emails=cc_emails,
                    bcc_emails=bcc_emails,
                    in_reply_to=orig_msg_id,
                    references=orig_msg_id,
                    transport=transport,
                )
                history_df.at[idx, "followup_count"] = 1
                history_df.at[idx, "last_followup_at"] = now_str
                print(f"[FOLLOWUP][SENT][{transport}] {to_email} | Thread: {orig_msg_id} | New ID: {new_id}")
                sent_count += 1
                if delay_seconds > 0:
                    time.sleep(delay_seconds)
            except Exception as exc:
                print(f"[FOLLOWUP][FAILED][{transport}] {to_email} | Error: {exc}")
                failed_count += 1

    if not dry_run and sent_count > 0:
        history_df.to_csv(HISTORY_CSV, index=False)

    print(
        f"[FOLLOWUP] Finished ({'DRY_RUN' if dry_run else 'LIVE'}, transport={transport}). "
        f"Eligible: {len(eligible_indices)} | sent={sent_count}, dry_run={dry_count}, failed={failed_count}"
    )
    return {
        "eligible": len(eligible_indices),
        "sent": sent_count,
        "dry_run": dry_count,
        "failed": failed_count,
    }


if __name__ == "__main__":
    send_followups()
