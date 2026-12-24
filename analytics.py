"""Pipeline analytics calculator and dark-themed HTML dashboard exporter."""

from __future__ import annotations

from datetime import datetime, timezone
import html
from pathlib import Path
from typing import Any

import pandas as pd

from db_init import HISTORY_COLS, RECRUITERS_COLS, ensure_csv

BASE_DIR = Path(__file__).resolve().parent
RECRUITERS_CSV = BASE_DIR / "recruiters.csv"
HISTORY_CSV = BASE_DIR / "email_sent_history.csv"
DEFAULT_REPORT_PATH = BASE_DIR / "analytics_report.html"


def compute_stats(
    recruiters_path: Path = RECRUITERS_CSV,
    history_path: Path = HISTORY_CSV,
) -> dict[str, Any]:
    ensure_csv(recruiters_path, RECRUITERS_COLS)
    ensure_csv(history_path, HISTORY_COLS)

    rec_df = pd.read_csv(recruiters_path)
    hist_df = pd.read_csv(history_path)

    total_leads = len(rec_df)
    rec_status_counts: dict[str, int] = {}
    role_counts: dict[str, int] = {}
    if not rec_df.empty:
        rec_status_counts = (
            rec_df["email_sent_status"].fillna("unknown").astype(str).str.lower().value_counts().to_dict()
        )
        role_counts = rec_df["role"].fillna("Unspecified").astype(str).value_counts().to_dict()

    total_history = len(hist_df)
    live_sent = 0
    dry_run_count = 0
    failed_count = 0
    replied_count = 0
    followups_sent = 0
    candidate_stats: list[dict[str, Any]] = []
    daily_counts: dict[str, int] = {}
    recent_rows: list[dict[str, str]] = []

    if not hist_df.empty:
        statuses = hist_df["email_sent_status"].fillna("").astype(str).str.lower()
        replied_series = pd.to_numeric(hist_df["replied"], errors="coerce").fillna(0).astype(int)
        followup_series = pd.to_numeric(hist_df["followup_count"], errors="coerce").fillna(0).astype(int)

        live_sent = int((statuses == "sent").sum())
        dry_run_count = int((statuses == "dry_run").sum())
        failed_count = int((statuses == "failed").sum())
        replied_count = int(((statuses == "sent") & (replied_series == 1)).sum())
        followups_sent = int(followup_series.sum())

        tmp = hist_df.copy()
        tmp["_status"] = statuses
        tmp["_replied"] = replied_series
        tmp["_followups"] = followup_series
        tmp["_day"] = tmp["timestamp"].fillna("").astype(str).str[:10]

        for cand, grp in tmp.groupby(tmp["candidate"].fillna("Unknown").astype(str)):
            c_sent = int((grp["_status"] == "sent").sum())
            c_dry = int((grp["_status"] == "dry_run").sum())
            c_rep = int(((grp["_status"] == "sent") & (grp["_replied"] == 1)).sum())
            c_fu = int(grp["_followups"].sum())
            c_rate = round((c_rep / c_sent) * 100.0, 1) if c_sent > 0 else 0.0
            candidate_stats.append(
                {
                    "candidate": cand,
                    "sent": c_sent,
                    "dry_run": c_dry,
                    "replied": c_rep,
                    "followups": c_fu,
                    "reply_rate": c_rate,
                }
            )

        for day, cnt in tmp[tmp["_day"].str.len() == 10].groupby("_day").size().sort_index().items():
            daily_counts[str(day)] = int(cnt)

        tail = hist_df.tail(25).iloc[::-1]
        for _, row in tail.iterrows():
            recent_rows.append(
                {
                    "timestamp": str(row.get("timestamp", "")),
                    "candidate": str(row.get("candidate", "")),
                    "recruiter_email": str(row.get("recruiter_email", "")),
                    "role": str(row.get("role", "")),
                    "status": str(row.get("email_sent_status", "")),
                    "replied": str(row.get("replied", 0)),
                    "followups": str(row.get("followup_count", 0)),
                }
            )

    reply_rate = round((replied_count / live_sent) * 100.0, 1) if live_sent > 0 else 0.0
    followup_rate = round((followups_sent / live_sent) * 100.0, 1) if live_sent > 0 else 0.0

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "total_leads": total_leads,
        "pending_leads": int(rec_status_counts.get("pending", 0)),
        "rec_status_counts": rec_status_counts,
        "role_counts": role_counts,
        "total_history": total_history,
        "live_sent": live_sent,
        "dry_run_count": dry_run_count,
        "failed_count": failed_count,
        "replied_count": replied_count,
        "reply_rate": reply_rate,
        "followups_sent": followups_sent,
        "followup_rate": followup_rate,
        "candidate_stats": candidate_stats,
        "daily_counts": daily_counts,
        "recent_rows": recent_rows,
    }


def _bar_rows_html(counts: dict[str, int], accent: str = "#38bdf8") -> str:
    if not counts:
        return '<p class="empty">No data recorded yet.</p>'
    max_val = max(counts.values()) or 1
    items = []
    for label, val in counts.items():
        pct = max(2, int((val / max_val) * 100))
        items.append(
            f'<div class="bar-row">'
            f'<div class="bar-label">{html.escape(str(label))}</div>'
            f'<div class="bar-track"><div class="bar-fill" style="width:{pct}%;background:{accent};"></div></div>'
            f'<div class="bar-value">{val}</div>'
            f'</div>'
        )
    return "\n".join(items)


def _badge_html(status: str) -> str:
    st = status.lower()
    if st == "sent":
        cls = "badge-green"
    elif st == "dry_run":
        cls = "badge-amber"
    elif st in ("failed", "mismatched_role"):
        cls = "badge-red"
    else:
        cls = "badge-slate"
    return f'<span class="badge {cls}">{html.escape(status or "unknown")}</span>'


def render_html_report(stats: dict[str, Any]) -> str:
    cand_rows = ""
    if stats["candidate_stats"]:
        cand_rows = "\n".join(
            f"<tr>"
            f"<td>{html.escape(c['candidate'])}</td>"
            f"<td>{c['sent']}</td>"
            f"<td>{c['dry_run']}</td>"
            f"<td>{c['followups']}</td>"
            f"<td>{c['replied']}</td>"
            f"<td>{c['reply_rate']}%</td>"
            f"</tr>"
            for c in stats["candidate_stats"]
        )
    else:
        cand_rows = '<tr><td colspan="6" class="empty">No outreach history yet.</td></tr>'

    recent_html = ""
    if stats["recent_rows"]:
        recent_html = "\n".join(
            f"<tr>"
            f"<td>{html.escape(r['timestamp'])}</td>"
            f"<td>{html.escape(r['candidate'])}</td>"
            f"<td>{html.escape(r['recruiter_email'])}</td>"
            f"<td>{html.escape(r['role'])}</td>"
            f"<td>{_badge_html(r['status'])}</td>"
            f"<td>{html.escape(r['followups'])}</td>"
            f"<td>{'Yes' if str(r['replied']) == '1' else 'No'}</td>"
            f"</tr>"
            for r in stats["recent_rows"]
        )
    else:
        recent_html = '<tr><td colspan="7" class="empty">No outreach events logged yet.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>API C2C Pipeline Analytics</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0b1120;
    --panel: #111827;
    --border: #1f2937;
    --text: #e5e7eb;
    --muted: #9ca3af;
    --accent: #38bdf8;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #f87171;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 32px 20px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  .container {{ max-width: 1180px; margin: 0 auto; }}
  header {{ display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 12px; margin-bottom: 24px; }}
  h1 {{ margin: 0; font-size: 1.65rem; letter-spacing: -0.02em; }}
  .timestamp {{ color: var(--muted); font-size: 0.9rem; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 14px; margin-bottom: 24px; }}
  .card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }}
  .kpi-label {{ color: var(--muted); font-size: 0.82rem; text-transform: uppercase; letter-spacing: 0.04em; }}
  .kpi-value {{ font-size: 1.85rem; font-weight: 700; margin-top: 6px; }}
  .kpi-sub {{ color: var(--muted); font-size: 0.82rem; margin-top: 4px; }}
  .two-col {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; margin-bottom: 24px; }}
  h2 {{ margin: 0 0 14px 0; font-size: 1.05rem; color: #f3f4f6; }}
  .bar-row {{ display: grid; grid-template-columns: 140px 1fr 48px; align-items: center; gap: 10px; margin: 10px 0; font-size: 0.9rem; }}
  .bar-label {{ color: #d1d5db; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .bar-track {{ background: #1f2937; border-radius: 999px; height: 10px; overflow: hidden; }}
  .bar-fill {{ height: 100%; border-radius: 999px; }}
  .bar-value {{ text-align: right; color: var(--muted); font-variant-numeric: tabular-nums; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.88rem; }}
  th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.04em; }}
  .table-wrap {{ overflow-x: auto; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.76rem; font-weight: 600; }}
  .badge-green {{ background: rgba(52, 211, 153, 0.16); color: var(--green); }}
  .badge-amber {{ background: rgba(251, 191, 36, 0.16); color: var(--amber); }}
  .badge-red {{ background: rgba(248, 113, 113, 0.16); color: var(--red); }}
  .badge-slate {{ background: rgba(148, 163, 184, 0.16); color: #cbd5e1; }}
  .empty {{ color: var(--muted); font-style: italic; }}
  .section {{ margin-bottom: 24px; }}
</style>
</head>
<body>
  <div class="container">
    <header>
      <h1>API C2C Pipeline Analytics</h1>
      <span class="timestamp">Generated {html.escape(stats['generated_at'])}</span>
    </header>

    <div class="kpi-grid">
      <div class="card">
        <div class="kpi-label">Scraped Leads</div>
        <div class="kpi-value">{stats['total_leads']}</div>
        <div class="kpi-sub">{stats['pending_leads']} pending</div>
      </div>
      <div class="card">
        <div class="kpi-label">Live Emails Sent</div>
        <div class="kpi-value" style="color: var(--green);">{stats['live_sent']}</div>
        <div class="kpi-sub">{stats['failed_count']} failed</div>
      </div>
      <div class="card">
        <div class="kpi-label">DRY_RUN Previews</div>
        <div class="kpi-value" style="color: var(--amber);">{stats['dry_run_count']}</div>
        <div class="kpi-sub">{stats['total_history']} total events</div>
      </div>
      <div class="card">
        <div class="kpi-label">Replies Detected</div>
        <div class="kpi-value" style="color: var(--accent);">{stats['replied_count']}</div>
        <div class="kpi-sub">{stats['reply_rate']}% reply rate</div>
      </div>
      <div class="card">
        <div class="kpi-label">Follow-Ups Sent</div>
        <div class="kpi-value">{stats['followups_sent']}</div>
        <div class="kpi-sub">{stats['followup_rate']}% of live sends</div>
      </div>
    </div>

    <div class="two-col">
      <div class="card">
        <h2>Leads by Status</h2>
        {_bar_rows_html(stats['rec_status_counts'], "#38bdf8")}
      </div>
      <div class="card">
        <h2>Leads by Target Role</h2>
        {_bar_rows_html(stats['role_counts'], "#818cf8")}
      </div>
    </div>

    <div class="card section">
      <h2>Daily Outreach Volume</h2>
      {_bar_rows_html(stats['daily_counts'], "#34d399")}
    </div>

    <div class="card section table-wrap">
      <h2>Candidate Performance</h2>
      <table>
        <thead>
          <tr><th>Candidate</th><th>Live Sent</th><th>DRY_RUN</th><th>Follow-Ups</th><th>Replied</th><th>Reply Rate</th></tr>
        </thead>
        <tbody>{cand_rows}</tbody>
      </table>
    </div>

    <div class="card section table-wrap">
      <h2>Recent Outreach Activity (Latest 25)</h2>
      <table>
        <thead>
          <tr><th>Timestamp</th><th>Candidate</th><th>Recruiter Email</th><th>Role</th><th>Status</th><th>Follow-Ups</th><th>Replied</th></tr>
        </thead>
        <tbody>{recent_html}</tbody>
      </table>
    </div>
  </div>
</body>
</html>
"""


def generate_analytics_report(
    output_path: Path = DEFAULT_REPORT_PATH,
    recruiters_path: Path = RECRUITERS_CSV,
    history_path: Path = HISTORY_CSV,
    print_summary: bool = True,
) -> Path:
    stats = compute_stats(recruiters_path=recruiters_path, history_path=history_path)
    report_html = render_html_report(stats)
    output_path.write_text(report_html, encoding="utf-8")

    if print_summary:
        print(
            f"\n[ANALYTICS] Leads: {stats['total_leads']} (pending: {stats['pending_leads']}) | "
            f"Live sent: {stats['live_sent']} | DRY_RUN: {stats['dry_run_count']} | "
            f"Replied: {stats['replied_count']} ({stats['reply_rate']}%) | "
            f"Follow-ups: {stats['followups_sent']}"
        )
        print(f"[ANALYTICS] Report exported to: {output_path}")

    return output_path


if __name__ == "__main__":
    generate_analytics_report()
