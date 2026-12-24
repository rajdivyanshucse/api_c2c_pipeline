"""Interactive CLI orchestrator for the API C2C Pipeline."""

from __future__ import annotations

import os
from dotenv import load_dotenv

from analytics import generate_analytics_report
from client_config import (
    GLOBAL_DAILY_SEND_CAP,
    get_client,
    get_role_config,
    list_client_keys,
    resolve_resume_path,
    validate_client_config,
)
from db_init import init_databases
from followup_sender import send_followups
from gmail_sender import run_outreach
from imap_reply_detector import check_replies
from linkedin_login import has_valid_session_file, setup_linkedin_session
from linkedin_scraper import scrape_linkedin_posts

load_dotenv()


def _is_env_dry_run() -> bool:
    return os.getenv("DRY_RUN", "true").strip().lower() == "true"


def _prompt_int(label: str, default: int) -> int:
    raw = input(f"{label} [{default}]: ").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 0 else default
    except ValueError:
        print(f"Invalid number '{raw}', using default {default}.")
        return default


def _choose_candidate() -> tuple[str | None, str]:
    keys = list_client_keys()
    if not keys:
        name = input("Candidate name [Candidate]: ").strip() or "Candidate"
        return None, name

    print("\nRegistered Candidates:")
    for idx, key in enumerate(keys, start=1):
        profile = get_client(key)
        role_cfg = get_role_config(key)
        print(f"  {idx}. {profile['name']} ({key}) - Primary: {role_cfg['primary_role']}")
    print("  0. Custom candidate name")

    raw = input("Select candidate [1]: ").strip() or "1"
    if raw == "0":
        name = input("Candidate name [Test Candidate]: ").strip() or "Test Candidate"
        return None, name
    try:
        selected = keys[int(raw) - 1]
        return selected, get_client(selected)["name"]
    except Exception:
        selected = keys[0]
        return selected, get_client(selected)["name"]


def _confirm_send_mode(requested_live: bool) -> bool:
    """Return True for DRY_RUN, False for LIVE. Requires explicit 'SEND' for LIVE."""
    if not requested_live:
        return True
    confirm = input("LIVE mode will send REAL emails. Type 'SEND' to confirm: ").strip()
    if confirm == "SEND":
        return False
    print("Confirmation did not match 'SEND'. Falling back to DRY_RUN safe mode.")
    return True


def _run_batch_mode() -> None:
    print("\n=== Option 8: Automated Batch Mode (All Candidates) ===")
    env_dry = _is_env_dry_run()
    mode_prompt = input(
        f"Sending mode - [D]ry run or [L]ive (env default: {'DRY_RUN' if env_dry else 'LIVE'}) [D]: "
    ).strip().lower()
    want_live = mode_prompt == "l"
    dry_run = _confirm_send_mode(want_live)
    daily_cap = _prompt_int("Global daily send cap", GLOBAL_DAILY_SEND_CAP)
    per_candidate_limit = _prompt_int("Max emails per candidate", 5)
    scroll_rounds = _prompt_int("LinkedIn scroll rounds per role", 4)
    headless_raw = input("Run scraper headlessly? [Y/n]: ").strip().lower()
    headless = headless_raw != "n"

    skip_scrape = input("Skip LinkedIn scraping (use existing recruiters.csv)? [y/N]: ").strip().lower() == "y"
    if not skip_scrape and not has_valid_session_file():
        print("session.json missing. Run Option 2 first before scraping.")
        return

    keys = list_client_keys()
    print(f"\nStarting batch run for {len(keys)} candidate(s) | Mode: {'DRY_RUN' if dry_run else 'LIVE'} | Daily cap: {daily_cap}")

    for key in keys:
        valid, issues = validate_client_config(key)
        profile = get_client(key)
        role_cfg = get_role_config(key)
        print(f"\n--- Candidate: {profile['name']} ({key}) ---")
        if not valid:
            print(f"Skipping {key} due to config issues: {', '.join(issues)}")
            continue

        resume_path = resolve_resume_path(key)
        print(f"Resume asset: {resume_path}")

        search_roles = role_cfg.get("search_roles", [role_cfg.get("primary_role", "Java Developer")])
        exclusions = role_cfg.get("exclusion_keywords")
        allowed_domains = role_cfg.get("allowed_domain_keys")

        if not skip_scrape:
            for role in search_roles:
                print(f"Scraping role: {role}")
                try:
                    scrape_linkedin_posts(
                        role=role,
                        scroll_rounds=scroll_rounds,
                        headless=headless,
                        exclusion_keywords=exclusions,
                        allowed_domain_keys=allowed_domains,
                    )
                except Exception as exc:
                    print(f"Scrape failed for role '{role}': {exc}")

        run_outreach(
            candidate_name=profile["name"],
            candidate_key=key,
            max_emails=per_candidate_limit,
            daily_cap=daily_cap,
            dry_run_override=dry_run,
            role_filter=search_roles,
        )

    generate_analytics_report(print_summary=True)


def show_menu() -> None:
    dry_run = _is_env_dry_run()
    print("\n=== API C2C Pipeline CLI ===")
    print(f"Mode: {'DRY_RUN (no live emails)' if dry_run else 'LIVE (requires SEND confirmation)'}")
    print("1. Initialize / Verify CSV DBs")
    print("2. Setup / Test LinkedIn Login (save session.json)")
    print("3. Scrape LinkedIn Posts (US / C2C / past-24h)")
    print("4. Send Outreach Emails (dedup + customizer + DRY_RUN/SEND check)")
    print("5. Send Threaded Follow-Ups (In-Reply-To / References)")
    print("6. Detect Replies via Gmail IMAP (read-only INBOX)")
    print("7. Generate Analytics Report (analytics_report.html)")
    print("8. Run Full Pipeline for ALL Candidates (Automated Batch Mode)")
    print("0. Exit")


def main() -> None:
    init_databases()
    while True:
        show_menu()
        choice = input("Select option: ").strip()
        if choice == "1":
            init_databases()
            print("Databases ready.")
        elif choice == "2":
            setup_linkedin_session()
            print(f"Session ready: {has_valid_session_file()}")
        elif choice == "3":
            cand_key, _ = _choose_candidate()
            role_cfg = get_role_config(cand_key) if cand_key else {}
            default_role = role_cfg.get("primary_role", "Java Developer")
            role = input(f"Role [{default_role}]: ").strip() or default_role
            rounds = _prompt_int("Scroll rounds", 6)
            headless = input("Headless? [y/N]: ").strip().lower() == "y"
            scrape_linkedin_posts(
                role=role,
                scroll_rounds=rounds,
                headless=headless,
                exclusion_keywords=role_cfg.get("exclusion_keywords"),
                allowed_domain_keys=role_cfg.get("allowed_domain_keys"),
            )
        elif choice == "4":
            cand_key, cand_name = _choose_candidate()
            limit = _prompt_int("Max emails", 3)
            daily_cap = _prompt_int("Daily send cap", GLOBAL_DAILY_SEND_CAP)
            want_live = not _is_env_dry_run()
            if want_live:
                dry_run = _confirm_send_mode(True)
            else:
                mode_raw = input("Send mode - [D]ry run or [L]ive [D]: ").strip().lower()
                dry_run = _confirm_send_mode(mode_raw == "l")
            run_outreach(
                candidate_name=cand_name,
                candidate_key=cand_key,
                max_emails=limit,
                daily_cap=daily_cap,
                dry_run_override=dry_run,
            )
        elif choice == "5":
            days_wait = _prompt_int("Minimum days since initial email", 7)
            limit = _prompt_int("Max follow-ups", 10)
            want_live = not _is_env_dry_run()
            dry_run = _confirm_send_mode(want_live)
            send_followups(days_wait=days_wait, max_followups=limit, dry_run_override=dry_run)
        elif choice == "6":
            default_days = _prompt_int("Fallback lookback days", 30)
            check_replies(default_days=default_days, dry_run=_is_env_dry_run())
        elif choice == "7":
            generate_analytics_report(print_summary=True)
        elif choice == "8":
            _run_batch_mode()
        elif choice == "0":
            break
        else:
            print("Invalid choice.")


if __name__ == "__main__":
    main()
