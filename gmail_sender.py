"""Gmail SMTP outreach sender with JD hooking, dedup, caps, CC/BCC, and threading."""

from __future__ import annotations

from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
import json
import os
import re
import smtplib
import ssl
import subprocess
import time
from typing import Any
import uuid

from dotenv import load_dotenv
import pandas as pd

from client_config import (
    GLOBAL_DAILY_SEND_CAP,
    get_cc_bcc_for_candidate,
    resolve_candidate_key_by_name,
    resolve_resume_path,
)
from db_init import HISTORY_COLS, RECRUITERS_COLS, ensure_csv
from resume_customizer import customize_resume

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
RECRUITERS_CSV = BASE_DIR / "recruiters.csv"
HISTORY_CSV = BASE_DIR / "email_sent_history.csv"
RESUME_DIR = BASE_DIR / "resume"
MAILER_SCRIPT = BASE_DIR / "mailer" / "send_mail.js"
SUPPORTED_TRANSPORTS = ("smtp", "nodemailer")

# 60+ technology keywords for dynamic JD hooking (ordered specific -> general)
JD_KEYWORDS: tuple[str, ...] = (
    "Spring Boot", "Spring Security", "Spring Cloud", "Spring MVC",
    "Microservices", "Kubernetes", "Terraform", "GraphQL", "Apache Kafka",
    "PostgreSQL", "DynamoDB", "MongoDB", "Elasticsearch", "Snowflake",
    "Databricks", "PySpark", "TypeScript", "JavaScript", "Next.js",
    "Node.js", "Express.js", "React.js", "Angular", "FastAPI", "Django",
    "Hibernate", "Docker", "Jenkins", "GitHub Actions", "GitLab CI",
    "CI/CD", "REST APIs", "RESTful", "GraphQL", "OpenAPI", "OAuth",
    "JWT", "Oracle", "MySQL", "Redis", "RabbitMQ", "Kafka", "Spark",
    "Airflow", "Pandas", "NumPy", "Scikit-learn", "TensorFlow", "PyTorch",
    "LangChain", "OpenAI", "Azure DevOps", "Google Cloud", "GCP", "AWS",
    "Lambda", "EC2", "S3", "EKS", "RDS", "ECS", "SQS", "SNS", "Azure",
    "Java", "Python", "React", "Spring", "SQL", "NoSQL", "Git", "Linux",
    "Maven", "Gradle", "JUnit", "Mockito", "Agile", "Scrum", "DevOps",
    "C++", "C#", ".NET", "Golang", "Rust", "Kotlin", "Scala", "ETL",
)


def find_resume_file(candidate_key: str | None = None) -> Path | None:
    return resolve_resume_path(candidate_key)


def extract_jd_keywords(job_description: str, top_n: int = 3) -> list[str]:
    if not job_description:
        return []
    text = job_description
    found: list[str] = []
    seen_lower: set[str] = set()
    for kw in JD_KEYWORDS:
        kw_low = kw.lower()
        if kw_low in seen_lower:
            continue
        # Use safe boundaries for symbols like C++, C#, .NET, Node.js
        pattern = r"(?<![A-Za-z0-9])" + re.escape(kw) + r"(?![A-Za-z0-9])"
        if re.search(pattern, text, flags=re.IGNORECASE):
            found.append(kw)
            seen_lower.add(kw_low)
            if len(found) >= top_n:
                break
    return found


def build_jd_hook(job_description: str, role: str) -> str:
    keywords = extract_jd_keywords(job_description, top_n=3)
    if len(keywords) >= 3:
        return (
            f"My hands-on experience with {keywords[0]}, {keywords[1]}, and {keywords[2]} "
            f"maps directly to what you are looking for in this {role} engagement."
        )
    if len(keywords) == 2:
        return (
            f"My hands-on experience with {keywords[0]} and {keywords[1]} "
            f"maps directly to your {role} requirements."
        )
    if len(keywords) == 1:
        return (
            f"My hands-on experience with {keywords[0]} "
            f"aligns well with your {role} requirements."
        )
    return f"The profile aligns closely with your {role} (C2C) requirements."


def make_timestamped_attachment_name(attachment_path: Path, candidate_name: str = "") -> str:
    """Create a sanitized ASCII timestamped filename to avoid Gmail preview caching / 'noname'."""
    raw_base = f"{candidate_name}_Resume" if candidate_name else attachment_path.stem
    ascii_base = raw_base.encode("ascii", errors="ignore").decode("ascii")
    safe_base = re.sub(r"[^A-Za-z0-9]+", "_", ascii_base).strip("_") or "Resume"
    suffix = attachment_path.suffix.lower() or ".pdf"
    if not re.fullmatch(r"\.[a-z0-9]+", suffix):
        suffix = ".pdf"
    return f"{safe_base}_{int(time.time())}{suffix}"


def build_email_body(
    recruiter_name: str,
    role: str,
    candidate_name: str,
    job_description: str = "",
) -> str:
    greeting = recruiter_name if recruiter_name and recruiter_name != "Unknown" else "Hiring Team"
    hook = build_jd_hook(job_description, role)
    return (
        f"Hi {greeting},\n\n"
        f"I came across your recent post regarding {role} (C2C) opportunities and wanted to share "
        f"{candidate_name}'s profile for consideration.\n\n"
        f"{hook}\n\n"
        f"Please find the resume attached. Happy to connect if there is a fit.\n\n"
        f"Best regards,\n"
        f"{candidate_name}"
    )


def _normalize_msg_id(msg_id: str) -> str:
    clean = msg_id.strip()
    if not clean:
        return ""
    if not clean.startswith("<"):
        clean = f"<{clean}"
    if not clean.endswith(">"):
        clean = f"{clean}>"
    return clean


def send_smtp_email(
    sender_email: str,
    app_password: str,
    to_email: str,
    subject: str,
    body: str,
    attachment_path: Path | None = None,
    attachment_filename: str | None = None,
    cc_emails: list[str] | None = None,
    bcc_emails: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
) -> str:
    msg = EmailMessage()
    msg["From"] = sender_email
    msg["To"] = to_email
    cc_clean = [c.strip() for c in (cc_emails or []) if c and c.strip()]
    bcc_clean = [b.strip() for b in (bcc_emails or []) if b and b.strip()]
    if cc_clean:
        msg["Cc"] = ", ".join(cc_clean)
    msg["Subject"] = subject

    message_id = f"<{uuid.uuid4()}@api-c2c-pipeline.local>"
    msg["Message-ID"] = message_id

    if in_reply_to:
        norm_reply = _normalize_msg_id(in_reply_to)
        msg["In-Reply-To"] = norm_reply
        norm_refs = _normalize_msg_id(references) if references else norm_reply
        msg["References"] = norm_refs

    msg.set_content(body)

    if attachment_path and Path(attachment_path).exists():
        path_obj = Path(attachment_path)
        data = path_obj.read_bytes()
        suffix = path_obj.suffix.lower()
        if suffix == ".pdf":
            maintype, subtype = "application", "pdf"
        elif suffix == ".docx":
            maintype = "application"
            subtype = "vnd.openxmlformats-officedocument.wordprocessingml.document"
        else:
            maintype, subtype = "application", "octet-stream"
        filename = attachment_filename or make_timestamped_attachment_name(path_obj)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    all_recipients = [to_email] + cc_clean + bcc_clean

    try:
        with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as server:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
            server.login(sender_email, app_password)
            server.send_message(msg, from_addr=sender_email, to_addrs=all_recipients)
    except Exception:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as server:
            server.login(sender_email, app_password)
            server.send_message(msg, from_addr=sender_email, to_addrs=all_recipients)

    return message_id


def get_email_transport() -> str:
    transport = os.getenv("EMAIL_TRANSPORT", "smtp").strip().lower() or "smtp"
    if transport not in SUPPORTED_TRANSPORTS:
        raise ValueError(
            f"Unsupported EMAIL_TRANSPORT='{transport}'. Expected one of: {', '.join(SUPPORTED_TRANSPORTS)}"
        )
    return transport


def _parse_json_from_output(output: str) -> dict[str, Any]:
    text = (output or "").strip()
    if not text:
        raise RuntimeError("Nodemailer bridge returned empty stdout.")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                continue
    raise RuntimeError(f"Could not parse JSON response from nodemailer bridge: {text[:300]}")


def send_nodemailer_email(
    to_email: str,
    subject: str,
    body: str,
    attachment_path: Path | None = None,
    attachment_filename: str | None = None,
    cc_emails: list[str] | None = None,
    bcc_emails: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    message_id: str | None = None,
    dry_run: bool = False,
) -> str:
    """Send an email via Node.js mailer/send_mail.js bridge and return Message-ID."""
    if not MAILER_SCRIPT.exists():
        raise FileNotFoundError(f"Nodemailer bridge script not found: {MAILER_SCRIPT}")

    cc_clean = [c.strip() for c in (cc_emails or []) if c and c.strip()]
    bcc_clean = [b.strip() for b in (bcc_emails or []) if b and b.strip()]
    norm_msg_id = _normalize_msg_id(message_id) if message_id else f"<{uuid.uuid4()}@api-c2c-pipeline.local>"

    payload: dict[str, Any] = {
        "to": to_email,
        "cc": cc_clean,
        "bcc": bcc_clean,
        "subject": subject,
        "text": body,
        "messageId": norm_msg_id,
        "dryRun": bool(dry_run),
    }

    if attachment_path and Path(attachment_path).exists():
        path_obj = Path(attachment_path).resolve()
        payload["attachmentPath"] = str(path_obj)
        payload["attachmentName"] = attachment_filename or make_timestamped_attachment_name(path_obj)

    if in_reply_to:
        norm_reply = _normalize_msg_id(in_reply_to)
        payload["inReplyTo"] = norm_reply
        payload["references"] = _normalize_msg_id(references) if references else norm_reply
    elif references:
        payload["references"] = _normalize_msg_id(references)

    proc = subprocess.run(
        ["node", str(MAILER_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        cwd=str(BASE_DIR),
    )

    if proc.returncode != 0:
        err_detail = (proc.stderr or proc.stdout or "").strip()
        try:
            err_json = json.loads(err_detail)
            if isinstance(err_json, dict) and err_json.get("error"):
                err_detail = str(err_json["error"])
        except json.JSONDecodeError:
            pass
        raise RuntimeError(f"Nodemailer send failed (exit {proc.returncode}): {err_detail[:400]}")

    result = _parse_json_from_output(proc.stdout)
    if not result.get("ok"):
        raise RuntimeError(f"Nodemailer send returned error: {result.get('error', 'unknown')}")

    returned_id = _normalize_msg_id(str(result.get("messageId") or norm_msg_id))
    return returned_id


def send_email(
    sender_email: str,
    app_password: str,
    to_email: str,
    subject: str,
    body: str,
    attachment_path: Path | None = None,
    attachment_filename: str | None = None,
    cc_emails: list[str] | None = None,
    bcc_emails: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    transport: str | None = None,
) -> str:
    chosen_transport = (transport or get_email_transport()).strip().lower()
    if chosen_transport == "nodemailer":
        return send_nodemailer_email(
            to_email=to_email,
            subject=subject,
            body=body,
            attachment_path=attachment_path,
            attachment_filename=attachment_filename,
            cc_emails=cc_emails,
            bcc_emails=bcc_emails,
            in_reply_to=in_reply_to,
            references=references,
            dry_run=False,
        )
    if chosen_transport == "smtp":
        return send_smtp_email(
            sender_email=sender_email,
            app_password=app_password,
            to_email=to_email,
            subject=subject,
            body=body,
            attachment_path=attachment_path,
            attachment_filename=attachment_filename,
            cc_emails=cc_emails,
            bcc_emails=bcc_emails,
            in_reply_to=in_reply_to,
            references=references,
        )
    raise ValueError(
        f"Unsupported EMAIL_TRANSPORT='{chosen_transport}'. Expected one of: {', '.join(SUPPORTED_TRANSPORTS)}"
    )


def count_sent_today(history_df: pd.DataFrame) -> int:
    if history_df.empty:
        return 0
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    statuses = history_df["email_sent_status"].fillna("").astype(str).str.lower()
    timestamps = history_df["timestamp"].fillna("").astype(str)
    return int(((statuses == "sent") & timestamps.str.startswith(today_prefix)).sum())


def run_outreach(
    candidate_name: str = "Candidate",
    max_emails: int = 5,
    delay_seconds: float = 3.0,
    candidate_key: str | None = None,
    daily_cap: int | None = None,
    use_customizer: bool = True,
    dry_run_override: bool | None = None,
    cc_emails: list[str] | None = None,
    bcc_emails: list[str] | None = None,
    role_filter: list[str] | None = None,
    transport_override: str | None = None,
) -> dict[str, Any]:
    ensure_csv(RECRUITERS_CSV, RECRUITERS_COLS)
    ensure_csv(HISTORY_CSV, HISTORY_COLS)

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

    if candidate_key is None:
        candidate_key = resolve_candidate_key_by_name(candidate_name)

    default_cc, default_bcc = get_cc_bcc_for_candidate(candidate_key)
    final_cc = list(cc_emails) if cc_emails is not None else default_cc
    final_bcc = list(bcc_emails) if bcc_emails is not None else default_bcc

    cap = daily_cap if daily_cap is not None else GLOBAL_DAILY_SEND_CAP

    recruiters_df = pd.read_csv(RECRUITERS_CSV)
    history_df = pd.read_csv(HISTORY_CSV)
    if "email_sent_status" in recruiters_df.columns:
        recruiters_df["email_sent_status"] = recruiters_df["email_sent_status"].astype("object")

    if recruiters_df.empty:
        print("No records in recruiters.csv. Run Option 3 first.")
        return {"processed": 0, "sent": 0, "dry_run": 0, "skipped": 0, "failed": 0}

    sent_today = count_sent_today(history_df)
    if not dry_run and sent_today >= cap:
        print(f"Daily send cap reached ({sent_today}/{cap}). Stopping outreach.")
        return {"processed": 0, "sent": 0, "dry_run": 0, "skipped": 0, "failed": 0}

    # Candidate-aware deduplication: live mode blocks only already-sent;
    # dry_run mode also skips prior dry_run previews to prevent duplicate previews.
    blocked_statuses = {"sent"} if not dry_run else {"sent", "dry_run"}
    sent_pairs: set[tuple[str, str]] = set()
    for _, hrow in history_df.iterrows():
        h_status = str(hrow.get("email_sent_status", "")).strip().lower()
        h_mail = str(hrow.get("recruiter_email", "")).strip().lower()
        h_cand = str(hrow.get("candidate", "")).strip().lower()
        if h_mail and h_status in blocked_statuses:
            sent_pairs.add((h_mail, h_cand))

    pending = recruiters_df[
        recruiters_df["email_sent_status"].fillna("pending").astype(str).str.lower() == "pending"
    ].copy()

    if role_filter:
        allowed_roles = {r.strip().lower() for r in role_filter if r.strip()}
        pending = pending[pending["role"].fillna("").astype(str).str.strip().str.lower().isin(allowed_roles)]

    if pending.empty:
        print("No pending recruiters to contact.")
        return {"processed": 0, "sent": 0, "dry_run": 0, "skipped": 0, "failed": 0}

    master_resume = find_resume_file(candidate_key)
    cand_key_lower = candidate_key or resolve_candidate_key_by_name(candidate_name)
    cand_name_lower = candidate_name.strip().lower()

    processed = 0
    sent_count = 0
    dry_count = 0
    skipped_count = 0
    failed_count = 0
    new_history_rows: list[dict[str, Any]] = []

    for idx, row in pending.iterrows():
        if processed >= max_emails:
            break
        if not dry_run and (sent_today + sent_count) >= cap:
            print(f"Daily send cap reached ({sent_today + sent_count}/{cap}). Stopping.")
            break

        to_email = str(row.get("recruiter_email", "")).strip().lower()
        recruiter_name = str(row.get("recruiter_name", "Unknown")).strip()
        role = str(row.get("role", "Java Developer")).strip()
        post_url = str(row.get("post_url", "")).strip()
        job_description = str(row.get("job_description", "")).strip()

        if not to_email or (to_email, cand_name_lower) in sent_pairs:
            recruiters_df.at[idx, "email_sent_status"] = "skipped_duplicate"
            skipped_count += 1
            continue

        chosen_resume = master_resume
        if use_customizer and master_resume is not None and job_description:
            chosen_resume = customize_resume(
                resume_path=master_resume,
                job_description=job_description,
                role=role,
                candidate_name=candidate_name,
                candidate_key=cand_key_lower,
            )

        attach_name = (
            make_timestamped_attachment_name(chosen_resume, candidate_name)
            if chosen_resume is not None
            else None
        )
        subject = f"Submission: {role} (C2C) - {candidate_name}"
        body = build_email_body(recruiter_name, role, candidate_name, job_description)
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        if dry_run:
            msg_id = f"<dryrun-{uuid.uuid4()}@api-c2c-pipeline.local>"
            cc_disp = ", ".join(final_cc) if final_cc else "none"
            bcc_disp = ", ".join(final_bcc) if final_bcc else "none"
            print(
                f"[DRY_RUN][{transport}] To: {to_email} | CC: {cc_disp} | BCC: {bcc_disp} | "
                f"Subject: {subject} | Attach: {attach_name} (src: {chosen_resume}) | ID: {msg_id}"
            )
            status = "dry_run"
            dry_count += 1
            sent_pairs.add((to_email, cand_name_lower))
        else:
            if not sender_email or not app_password:
                raise ValueError("GMAIL_EMAIL or GMAIL_APP_PASSWORD missing in .env for LIVE mode.")
            try:
                msg_id = send_email(
                    sender_email=sender_email,
                    app_password=app_password,
                    to_email=to_email,
                    subject=subject,
                    body=body,
                    attachment_path=chosen_resume,
                    attachment_filename=attach_name,
                    cc_emails=final_cc,
                    bcc_emails=final_bcc,
                    transport=transport,
                )
                print(f"[SENT][{transport}] {to_email} | Attach: {attach_name} | ID: {msg_id}")
                status = "sent"
                sent_count += 1
                sent_pairs.add((to_email, cand_name_lower))
                if delay_seconds > 0:
                    time.sleep(delay_seconds)
            except Exception as exc:
                print(f"[FAILED] {to_email} | Error: {exc}")
                status = "failed"
                msg_id = ""
                failed_count += 1

        recruiters_df.at[idx, "email_sent_status"] = status
        new_history_rows.append(
            {
                "recruiter_name": recruiter_name,
                "recruiter_email": to_email,
                "role": role,
                "post_url": post_url,
                "candidate": candidate_name,
                "email_sent_status": status,
                "timestamp": now_str,
                "subject": subject,
                "message_id": msg_id,
                "followup_count": 0,
                "last_followup_at": "",
                "replied": 0,
            }
        )
        processed += 1

    recruiters_df.to_csv(RECRUITERS_CSV, index=False)
    if new_history_rows:
        updated_history = pd.concat(
            [history_df, pd.DataFrame(new_history_rows, columns=HISTORY_COLS)],
            ignore_index=True,
        )
        updated_history.to_csv(HISTORY_CSV, index=False)

    print(
        f"Outreach run finished ({'DRY_RUN' if dry_run else 'LIVE'}, transport={transport}). "
        f"Processed: {processed} (sent={sent_count}, dry_run={dry_count}, skipped={skipped_count}, failed={failed_count})"
    )
    return {
        "processed": processed,
        "sent": sent_count,
        "dry_run": dry_count,
        "skipped": skipped_count,
        "failed": failed_count,
    }


if __name__ == "__main__":
    run_outreach(candidate_name="Divyanshu Raj", max_emails=3)
