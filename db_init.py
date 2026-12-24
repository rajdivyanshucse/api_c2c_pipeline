from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent

RECRUITERS_COLS = [
    "recruiter_name",
    "recruiter_email",
    "role",
    "post_url",
    "job_description",
    "email_sent_status",
    "timestamp",
]

HISTORY_COLS = [
    "recruiter_name",
    "recruiter_email",
    "role",
    "post_url",
    "candidate",
    "email_sent_status",
    "timestamp",
    "subject",
    "message_id",
    "followup_count",
    "last_followup_at",
    "replied",
]

def ensure_csv(path: Path, columns: list[str]) -> None:
    if not path.exists():
        pd.DataFrame(columns=columns).to_csv(path, index=False)
        return
    df = pd.read_csv(path)
    for col in columns:
        if col not in df.columns:
            df[col] = ""
    df = df[columns]
    df.to_csv(path, index=False)

def init_databases() -> None:
    ensure_csv(BASE_DIR / "recruiters.csv", RECRUITERS_COLS)
    ensure_csv(BASE_DIR / "email_sent_history.csv", HISTORY_COLS)

if __name__ == "__main__":
    init_databases()
    print("CSV databases initialized.")