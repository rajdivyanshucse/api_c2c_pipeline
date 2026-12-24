"""Client candidate profiles, target roles, C2C keyword/exclusion lists, and defaults."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
CLIENTS_DIR = BASE_DIR / "clients"
RESUME_DIR = BASE_DIR / "resume"
SCRATCH_DIR = BASE_DIR / "scratch"

# Default global daily send cap across outreach/batch runs (override via .env)
GLOBAL_DAILY_SEND_CAP = int(os.getenv("DAILY_SEND_CAP", "25"))

# Default exclusions applied to LinkedIn C2C searches and post body filters
DEFAULT_C2C_EXCLUSIONS: list[str] = [
    "hotlist",
    "fulltime",
    "full-time only",
    "w2 only",
    "no c2c",
    "available consultants",
    "bench",
    "on my bench",
    "bench sales",
    "candidate available",
    "marketing my consultant",
    "marketing our consultants",
    "c2c candidate available",
    "looking for c2c roles for my consultant",
]

DEFAULT_BENCH_SPAM_INDICATORS: tuple[str, ...] = (
    "on my bench",
    "candidate available",
    "marketing my consultant",
    "marketing our consultants",
    "hotlist",
    "available consultants",
    "bench sales",
    "on our bench",
    "immediate available consultant",
    "consultant available",
    "profile available",
    "sharing hotlist",
)

# Domain conflict keywords: reject posts whose title/opening lines target
# these domains unless the candidate's target role keywords also appear there.
DOMAIN_MISMATCH_KEYWORDS: dict[str, tuple[str, ...]] = {
    "qa": ("qa engineer", "qa analyst", "qa automation", "selenium", "sdet", "manual tester", "quality assurance"),
    "devops": ("devops", "sre", "site reliability", "platform engineer", "terraform engineer", "kubernetes admin"),
    "salesforce": ("salesforce", "sfdc", "apex developer", "lightning web"),
    "sap": ("sap ", "sap/abap", "abap", "s/4hana", "sap fiori", "sap mm", "sap sd"),
    "workday": ("workday", "workday hcm", "workday studio"),
    "servicenow": ("servicenow", "snow developer"),
    "mainframe": ("mainframe", "cobol", "jcl", "db2 admin"),
    "oracle_erp": ("oracle ebs", "oracle fusion", "peoplesoft"),
    "mobile": ("ios developer", "swift developer", "android developer", "kotlin developer", "flutter developer"),
    "data_bi": ("power bi", "tableau developer", "data analyst", "etl developer", "informatica"),
    "network": ("network engineer", "cisco", "ccna", "firewall engineer"),
}

# Map candidate keys -> role search configuration
CANDIDATE_ROLES: dict[str, dict[str, Any]] = {
    "divyanshu_raj": {
        "primary_role": "Java Developer",
        "search_roles": [
            "Java Developer",
            "Full Stack Developer",
            "React Developer",
        ],
        "exclusion_keywords": list(DEFAULT_C2C_EXCLUSIONS),
        "allowed_domain_keys": [],
    },
    # Example template for onboarding additional clients:
    # "jane_doe": {
    #     "primary_role": "React Developer",
    #     "search_roles": ["React Developer", "Frontend Engineer", "UI Developer"],
    #     "exclusion_keywords": list(DEFAULT_C2C_EXCLUSIONS),
    #     "allowed_domain_keys": [],
    # },
}


def _env_email_list(env_name: str) -> list[str]:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


# Map candidate keys -> candidate profile & asset configuration
CLIENTS: dict[str, dict[str, Any]] = {
    "divyanshu_raj": {
        "name": "Divyanshu Raj",
        "email": os.getenv("CANDIDATE_EMAIL", "rajdivyanshu.cse@gmail.com").strip(),
        "phone": os.getenv("CANDIDATE_PHONE", "").strip(),
        "linkedin": "https://www.linkedin.com/in/rajdivyanshu18",
        "location": "United States (Remote)",
        "relocation": "Open",
        "work_auth": "Update in client_config.py",
        "availability": "Immediate",
        "experience": "Full Stack (Java, React, Node.js, Python)",
        "skills": [
            "Java",
            "JavaScript",
            "Python",
            "React.js",
            "Node.js",
            "Express.js",
            "REST APIs",
            "MongoDB",
            "SQL",
            "FastAPI",
            "Docker",
            "JWT",
            "Git",
        ],
        "resume_candidates": [
            "clients/Divyanshu_Raj_Resume.docx",
            "clients/divyanshu_raj_resume.docx",
            "clients/divyanshu_raj_resume.pdf",
            "resume/Divyanshu Raj - Resume.pdf",
        ],
        "cc_emails": _env_email_list("DEFAULT_CC_EMAILS"),
        "bcc_emails": _env_email_list("DEFAULT_BCC_EMAILS"),
        "daily_cap": GLOBAL_DAILY_SEND_CAP,
    },
}


def list_client_keys() -> list[str]:
    return list(CLIENTS.keys())


def get_client(candidate_key: str) -> dict[str, Any]:
    key = candidate_key.strip().lower()
    if key not in CLIENTS:
        raise KeyError(
            f"Unknown candidate key '{candidate_key}'. Available: {', '.join(CLIENTS.keys())}"
        )
    return CLIENTS[key]


def get_role_config(candidate_key: str) -> dict[str, Any]:
    key = candidate_key.strip().lower()
    if key in CANDIDATE_ROLES:
        return CANDIDATE_ROLES[key]
    return {
        "primary_role": "Java Developer",
        "search_roles": ["Java Developer"],
        "exclusion_keywords": list(DEFAULT_C2C_EXCLUSIONS),
        "allowed_domain_keys": [],
    }


def resolve_candidate_key_by_name(candidate_name: str) -> str | None:
    target = candidate_name.strip().lower()
    for key, profile in CLIENTS.items():
        if key == target or profile.get("name", "").strip().lower() == target:
            return key
    return None


def resolve_resume_path(candidate_key: str | None = None) -> Path | None:
    """Resolve the first existing resume template for a candidate, falling back to resume/."""
    if candidate_key and candidate_key.strip().lower() in CLIENTS:
        profile = CLIENTS[candidate_key.strip().lower()]
        for rel in profile.get("resume_candidates", []):
            candidate_path = Path(rel)
            if not candidate_path.is_absolute():
                candidate_path = BASE_DIR / candidate_path
            if candidate_path.exists():
                return candidate_path

    if RESUME_DIR.exists():
        for pattern in ("*.docx", "*.pdf"):
            files = sorted(RESUME_DIR.glob(pattern))
            if files:
                return files[0]

    if CLIENTS_DIR.exists():
        for pattern in ("*.docx", "*.pdf"):
            files = sorted(CLIENTS_DIR.glob(pattern))
            if files:
                return files[0]

    return None


def get_cc_bcc_for_candidate(candidate_key: str | None = None) -> tuple[list[str], list[str]]:
    cc = list(_env_email_list("DEFAULT_CC_EMAILS"))
    bcc = list(_env_email_list("DEFAULT_BCC_EMAILS"))
    admin_bcc = os.getenv("ADMIN_BCC_EMAIL", "").strip()
    if admin_bcc and admin_bcc not in bcc:
        bcc.append(admin_bcc)
    lead_cc = os.getenv("TEAM_LEAD_CC_EMAIL", "").strip()
    if lead_cc and lead_cc not in cc:
        cc.append(lead_cc)

    if candidate_key and candidate_key.strip().lower() in CLIENTS:
        profile = CLIENTS[candidate_key.strip().lower()]
        for mail in profile.get("cc_emails", []):
            if mail and mail not in cc:
                cc.append(mail)
        for mail in profile.get("bcc_emails", []):
            if mail and mail not in bcc:
                bcc.append(mail)

    return cc, bcc


def validate_client_config(candidate_key: str) -> tuple[bool, list[str]]:
    """Validate candidate config and resume asset availability."""
    issues: list[str] = []
    if candidate_key not in CLIENTS:
        return False, [f"Candidate '{candidate_key}' not found in CLIENTS."]
    profile = CLIENTS[candidate_key]
    if not profile.get("name"):
        issues.append("Missing candidate name.")
    resume_path = resolve_resume_path(candidate_key)
    if resume_path is None:
        issues.append("No resume file found in resume_candidates, resume/, or clients/.")
    role_cfg = get_role_config(candidate_key)
    if not role_cfg.get("search_roles"):
        issues.append("No search_roles configured.")
    return len(issues) == 0, issues
