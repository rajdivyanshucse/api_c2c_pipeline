"""Playwright LinkedIn C2C content search scraper with updated selectors and debug diagnostics."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any
from urllib.parse import quote_plus, unquote

import pandas as pd
from playwright.sync_api import Page, sync_playwright

from client_config import (
    DEFAULT_BENCH_SPAM_INDICATORS,
    DOMAIN_MISMATCH_KEYWORDS,
)
from db_init import RECRUITERS_COLS, ensure_csv

BASE_DIR = Path(__file__).resolve().parent
SESSION_FILE = BASE_DIR / "session.json"
RECRUITERS_CSV = BASE_DIR / "recruiters.csv"
SCRATCH_DIR = BASE_DIR / "scratch"
DEBUG_HTML_FILE = SCRATCH_DIR / "debug_linkedin.html"

US_GEO_URN = "103644278"
EMAIL_REGEX = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

# Ordered selector tiers covering legacy and modern LinkedIn content search DOMs
CARD_SELECTOR_TIERS: tuple[str, ...] = (
    "div.feed-shared-update-v2",
    "div[data-view-name='feed-full-update']",
    "div[data-urn^='urn:li:activity:']",
    "div[data-urn^='urn:li:ugcPost:']",
    "div[data-chameleon-result-urn]",
    "li.reusable-search__result-container",
    "li.artdeco-card",
    "div.search-results-container li",
    "main div[role='listitem']",
    "article",
)

SEE_MORE_SELECTORS: str = (
    "button.feed-shared-inline-show-more-text__see-more-less-toggle, "
    "button:has-text('...more'), "
    "button:has-text('see more'), "
    "button:has-text('See more'), "
    "button[aria-label*='see more' i]"
)

CONTROL_MENU_SELECTORS: str = (
    "button[aria-label*='control menu for post' i], "
    "button[aria-label*='open control menu' i], "
    "button[aria-label*='more actions' i]"
)

COPY_LINK_SELECTORS: str = (
    "div[role='menuitem']:has-text('Copy link'), "
    "li:has-text('Copy link'), "
    "button:has-text('Copy link'), "
    "span:has-text('Copy link')"
)

NON_USA_TERMS: tuple[str, ...] = (
    "india", "bengaluru", "bangalore", "hyderabad", "pune", "noida",
    "gurugram", "gurgaon", "chennai", "mumbai", "delhi", "kolkata",
    "ahmedabad", "jaipur", "chandigarh", "mohali", "kochi", "trivandrum",
    "canada", "toronto", "vancouver", "montreal", "ontario", "calgary",
    "uk", "united kingdom", "london", "manchester", "germany", "berlin",
    "munich", "france", "paris", "australia", "sydney", "melbourne",
    "singapore", "dubai", "uae", "philippines", "manila", "mexico",
)
NON_USA_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(term) for term in NON_USA_TERMS) + r")\b",
    flags=re.IGNORECASE,
)

US_POSITIVE_PATTERN = re.compile(
    r"\b(?:usa|u\.s\.a\.|u\.s\.|united states|remote\s*(?:\(us\)|us|usa)?|"
    r"est|cst|pst|mst|c2c|corp[\s-]to[\s-]corp|"
    r"dallas|austin|houston|new york|nyc|chicago|atlanta|seattle|"
    r"boston|denver|charlotte|phoenix|san jose|san francisco|los angeles|"
    r"miami|tampa|irving|plano|frisco|jersey city|iselin|edison|"
    r"newark|reston|herndon|mclean|raleigh|columbus|detroit|minneapolis)\b"
    r"|,\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC)\b",
    flags=re.IGNORECASE,
)

BAD_EMAIL_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")
BAD_EMAIL_SUBSTRINGS = ("sentry", "wixpress", "noreply@", "no-reply@")


def build_search_url(role: str) -> str:
    query = f'"{role}" C2C -hotlist -fulltime -"available consultants" -Bench'
    encoded = quote_plus(query)
    return (
        "https://www.linkedin.com/search/results/content/"
        f"?keywords={encoded}&datePosted=%22past-24h%22"
        f"&geoUrn=%5B%22{US_GEO_URN}%22%5D&sortBy=%22date_posted%22"
    )


def is_usa_job(text: str, require_positive_us_signal: bool = False) -> bool:
    if not text:
        return False
    if NON_USA_PATTERN.search(text):
        return False
    if require_positive_us_signal:
        return bool(US_POSITIVE_PATTERN.search(text))
    return True


# Backward-compatible alias
is_us_post = is_usa_job


def is_not_bench_spam(text: str, extra_exclusions: list[str] | None = None) -> bool:
    low = text.lower()
    if any(spam in low for spam in DEFAULT_BENCH_SPAM_INDICATORS):
        return False
    if extra_exclusions:
        for exc in extra_exclusions:
            e = exc.strip().lower()
            if not e:
                continue
            # Ignore generic single-word search operators like 'bench' only if embedded in unrelated words
            if len(e) <= 6 and " " not in e:
                if re.search(rf"\b{re.escape(e)}\b", low):
                    return False
            elif e in low:
                return False
    return True


def matches_domain_filter(
    text: str,
    target_role: str,
    allowed_domain_keys: list[str] | None = None,
) -> bool:
    """Reject posts whose opening/title lines explicitly target a conflicting domain."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    header_lines: list[str] = lines[:3]
    for ln in lines[3:10]:
        if re.match(r"^(?:role|title|position|hiring|looking\s+for|job\s+title)\s*[:\-]", ln, re.IGNORECASE):
            header_lines.append(ln)
    header_text = " ".join(header_lines).lower()

    # Extract meaningful target tokens (e.g. "java", "react", "full", "stack")
    stop_tokens = {"developer", "engineer", "senior", "sr", "jr", "lead", "the", "and", "for"}
    role_tokens = [
        tok for tok in re.findall(r"[a-z0-9+#.]+", target_role.lower())
        if len(tok) >= 2 and tok not in stop_tokens
    ]
    if role_tokens and any(tok in header_text for tok in role_tokens):
        return True

    allowed = {k.lower() for k in (allowed_domain_keys or [])}
    for domain_key, keywords in DOMAIN_MISMATCH_KEYWORDS.items():
        if domain_key in allowed:
            continue
        if any(kw in header_text for kw in keywords):
            return False
    return True


def matches_strict_filter(
    text: str,
    target_role: str,
    extra_exclusions: list[str] | None = None,
    allowed_domain_keys: list[str] | None = None,
) -> bool:
    return (
        is_usa_job(text)
        and is_not_bench_spam(text, extra_exclusions=extra_exclusions)
        and matches_domain_filter(text, target_role=target_role, allowed_domain_keys=allowed_domain_keys)
    )


def _clean_email(raw: str) -> str | None:
    mail = unquote(raw).strip().strip(".,;:()<>[]{}\"'").lower()
    if not mail or "@" not in mail:
        return None
    if not EMAIL_REGEX.fullmatch(mail):
        match = EMAIL_REGEX.search(mail)
        if not match:
            return None
        mail = match.group(0).lower()
    if mail.endswith(BAD_EMAIL_SUFFIXES):
        return None
    if any(bad in mail for bad in BAD_EMAIL_SUBSTRINGS):
        return None
    return mail


def extract_emails(text: str, mailto_hrefs: list[str] | None = None) -> list[str]:
    cleaned: list[str] = []
    # Check mailto: links first
    for href in mailto_hrefs or []:
        if not href:
            continue
        body = href.split("mailto:", 1)[-1].split("?", 1)[0]
        for part in re.split(r"[,;\s]+", body):
            mail = _clean_email(part)
            if mail and mail not in cleaned:
                cleaned.append(mail)
    # Then scan whitespace-separated text
    spaced_text = " ".join((text or "").split())
    for raw in EMAIL_REGEX.findall(spaced_text):
        mail = _clean_email(raw)
        if mail and mail not in cleaned:
            cleaned.append(mail)
    return cleaned


def _locate_cards(page: Page) -> tuple[Any, str, dict[str, int]]:
    counts: dict[str, int] = {}
    for selector in CARD_SELECTOR_TIERS:
        try:
            loc = page.locator(selector)
            cnt = loc.count()
        except Exception:
            cnt = 0
        counts[selector] = cnt
        if cnt > 0:
            return loc, selector, counts
    return page.locator(CARD_SELECTOR_TIERS[0]), "none", counts


def _expand_see_more(page: Page, max_clicks: int = 12) -> None:
    try:
        see_more = page.locator(SEE_MORE_SELECTORS)
        count = min(see_more.count(), max_clicks)
        for i in range(count):
            try:
                btn = see_more.nth(i)
                if btn.is_visible():
                    btn.click(timeout=800)
            except Exception:
                pass
    except Exception:
        pass


def _copy_link_via_three_dots(page: Page, card: Any) -> str:
    try:
        card.scroll_into_view_if_needed(timeout=1500)
        menu_btn = card.locator(CONTROL_MENU_SELECTORS).first
        if menu_btn.count() == 0 or not menu_btn.is_visible():
            return ""
        menu_btn.click(timeout=1200)
        page.wait_for_timeout(250)

        try:
            page.evaluate("async () => { await navigator.clipboard.writeText(''); }")
        except Exception:
            pass

        copy_item = page.locator(COPY_LINK_SELECTORS).first
        if copy_item.count() == 0:
            page.keyboard.press("Escape")
            return ""
        copy_item.click(timeout=1200)
        page.wait_for_timeout(250)

        copied = page.evaluate("async () => await navigator.clipboard.readText()")
        page.keyboard.press("Escape")
        if isinstance(copied, str) and "linkedin.com" in copied.lower():
            return copied.strip().split("?", 1)[0]
    except Exception:
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass
    return ""


def _extract_post_url(page: Page, card: Any, use_clipboard_fallback: bool = True) -> str:
    try:
        for attr in ("data-urn", "data-chameleon-result-urn"):
            urn = (card.get_attribute(attr) or "").strip()
            if urn:
                return f"https://www.linkedin.com/feed/update/{urn}/"
        for href_sel in ("a[href*='/feed/update/']", "a[href*='/posts/']"):
            link = card.locator(href_sel).first
            if link.count() > 0:
                href = (link.get_attribute("href") or "").strip()
                if href:
                    clean = href.split("?", 1)[0]
                    if clean.startswith("/"):
                        clean = f"https://www.linkedin.com{clean}"
                    return clean
    except Exception:
        pass

    if use_clipboard_fallback:
        return _copy_link_via_three_dots(page, card)
    return ""


def _extract_author(card: Any) -> str:
    try:
        author_link = card.locator("a[href*='/in/']").first
        if author_link.count() > 0:
            href = author_link.get_attribute("href") or ""
            slug = href.split("/in/")[-1].split("/")[0].split("?")[0]
            if slug:
                return unquote(slug).replace("-", " ").title()
    except Exception:
        pass
    return "Unknown"


def _log_zero_card_diagnostics(
    page: Page,
    selector_counts: dict[str, int],
    debug_dump_path: Path | None = DEBUG_HTML_FILE,
) -> None:
    print("\n[DEBUG] Zero candidate post containers detected!")
    try:
        print(f"[DEBUG] page.url   : {page.url}")
    except Exception as exc:
        print(f"[DEBUG] page.url   : <error: {exc}>")
    try:
        print(f"[DEBUG] page.title : {page.title()}")
    except Exception as exc:
        print(f"[DEBUG] page.title : <error: {exc}>")

    url_low = (page.url or "").lower()
    if any(tok in url_low for tok in ("/login", "/checkpoint", "/authwall", "/uas/login")):
        print(
            "[DEBUG] LinkedIn redirected to a login/authwall/checkpoint page. "
            "Run Option 2 (linkedin_login.py) to refresh session.json."
        )

    print("[DEBUG] Selector counts:")
    for sel, cnt in selector_counts.items():
        print(f"   - {sel}: {cnt}")

    try:
        body_text = page.locator("body").inner_text(timeout=3000)
        snippet = " ".join(body_text.split())[:1000]
        print(f"[DEBUG] body snippet: {snippet}")
    except Exception as exc:
        print(f"[DEBUG] body snippet: <error: {exc}>")

    if debug_dump_path is not None:
        try:
            debug_dump_path.parent.mkdir(parents=True, exist_ok=True)
            debug_dump_path.write_text(page.content(), encoding="utf-8")
            print(f"[DEBUG] Saved HTML snapshot to {debug_dump_path}")
        except Exception as exc:
            print(f"[DEBUG] Failed saving debug HTML: {exc}")


def _extract_mailto_hrefs(card: Any) -> list[str]:
    hrefs: list[str] = []
    try:
        links = card.locator("a[href^='mailto:']")
        for i in range(links.count()):
            href = links.nth(i).get_attribute("href")
            if href:
                hrefs.append(href)
    except Exception:
        pass
    return hrefs


def extract_posts_from_page(
    page: Page,
    role: str = "Java Developer",
    exclusion_keywords: list[str] | None = None,
    allowed_domain_keys: list[str] | None = None,
    use_clipboard_fallback: bool = True,
    debug_dump_path: Path | None = DEBUG_HTML_FILE,
) -> list[dict[str, str]]:
    """Extract, filter, and normalize recruiter post rows from an already-loaded Playwright page."""
    _expand_see_more(page)
    cards, matched_selector, selector_counts = _locate_cards(page)
    total_cards = cards.count() if matched_selector != "none" else 0
    print(f"Found {total_cards} candidate post containers (selector: {matched_selector}).")

    if total_cards == 0:
        _log_zero_card_diagnostics(page, selector_counts, debug_dump_path=debug_dump_path)
        return []

    rows: list[dict[str, str]] = []
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    filtered_out = 0
    no_email = 0

    for i in range(total_cards):
        card = cards.nth(i)
        try:
            text = card.inner_text(timeout=2000).strip()
        except Exception:
            continue

        if not text:
            continue
        if not matches_strict_filter(
            text,
            target_role=role,
            extra_exclusions=exclusion_keywords,
            allowed_domain_keys=allowed_domain_keys,
        ):
            filtered_out += 1
            continue

        mailto_hrefs = _extract_mailto_hrefs(card)
        emails = extract_emails(text, mailto_hrefs=mailto_hrefs)
        if not emails:
            no_email += 1
            continue

        author = _extract_author(card)
        post_url = _extract_post_url(page, card, use_clipboard_fallback=use_clipboard_fallback)
        snippet = " ".join(text.split())[:1200]

        for mail in emails:
            rows.append(
                {
                    "recruiter_name": author,
                    "recruiter_email": mail,
                    "role": role,
                    "post_url": post_url,
                    "job_description": snippet,
                    "email_sent_status": "pending",
                    "timestamp": now_str,
                }
            )

    print(
        f"Extraction summary: {len(rows)} matched row(s), "
        f"{filtered_out} filtered out (non-US/bench/domain), {no_email} without email."
    )
    return rows


def save_deduplicated_recruiters(rows: list[dict[str, Any]], csv_path: Path = RECRUITERS_CSV) -> pd.DataFrame:
    ensure_csv(csv_path, RECRUITERS_COLS)
    existing_df = pd.read_csv(csv_path)
    new_df = pd.DataFrame(rows, columns=RECRUITERS_COLS)
    combined = pd.concat([existing_df, new_df], ignore_index=True)

    if not combined.empty:
        combined["_mail_key"] = combined["recruiter_email"].fillna("").astype(str).str.strip().str.lower()
        combined["_role_key"] = combined["role"].fillna("").astype(str).str.strip().str.lower()
        combined = combined.drop_duplicates(subset=["_mail_key", "_role_key"], keep="first")
        combined = combined.drop(columns=["_mail_key", "_role_key"])
        combined = combined[RECRUITERS_COLS]

    combined.to_csv(csv_path, index=False)
    print(f"Saved {len(new_df)} raw matches; total unique in {csv_path.name}: {len(combined)}")
    return combined


def scrape_linkedin_posts(
    role: str = "Java Developer",
    scroll_rounds: int = 6,
    headless: bool = False,
    exclusion_keywords: list[str] | None = None,
    allowed_domain_keys: list[str] | None = None,
    save_csv: bool = True,
    use_clipboard_fallback: bool = True,
) -> pd.DataFrame:
    ensure_csv(RECRUITERS_CSV, RECRUITERS_COLS)

    if not SESSION_FILE.exists():
        raise FileNotFoundError("session.json not found. Run Option 2 first.")

    search_url = build_search_url(role)
    rows: list[dict[str, str]] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        context_kwargs: dict[str, Any] = {"storage_state": str(SESSION_FILE)}
        try:
            context = browser.new_context(
                permissions=["clipboard-read", "clipboard-write"],
                **context_kwargs,
            )
        except Exception:
            context = browser.new_context(**context_kwargs)

        page = context.new_page()
        page.goto(search_url, wait_until="domcontentloaded", timeout=60000)

        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:
            pass
        page.wait_for_timeout(3000)

        for _ in range(scroll_rounds):
            _expand_see_more(page)
            page.mouse.wheel(0, 1800)
            page.wait_for_timeout(2000)

        rows = extract_posts_from_page(
            page,
            role=role,
            exclusion_keywords=exclusion_keywords,
            allowed_domain_keys=allowed_domain_keys,
            use_clipboard_fallback=use_clipboard_fallback,
        )

        # Only refresh session.json if still authenticated (avoid saving logged-out state)
        cur_url = (page.url or "").lower()
        if not any(tok in cur_url for tok in ("/login", "/checkpoint", "/authwall", "/uas/login")):
            context.storage_state(path=str(SESSION_FILE))
        browser.close()

    if save_csv:
        return save_deduplicated_recruiters(rows, csv_path=RECRUITERS_CSV)
    return pd.DataFrame(rows, columns=RECRUITERS_COLS)


if __name__ == "__main__":
    scrape_linkedin_posts(role="Java Developer", scroll_rounds=6, headless=False)
