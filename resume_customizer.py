"""AI-powered DOCX/PDF resume customizer with Gemini primary and Groq/OpenRouter fallback."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Callable

from dotenv import load_dotenv
import requests

from lock_util import kill_hung_word_instances, word_com_lock

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
SCRATCH_DIR = BASE_DIR / "scratch"

# Optional dependencies (graceful fallback if unavailable)
try:
    from docx import Document  # type: ignore
    HAS_DOCX = True
except Exception:
    Document = None  # type: ignore
    HAS_DOCX = False

try:
    from pypdf import PdfReader  # type: ignore
    HAS_PYPDF = True
except Exception:
    PdfReader = None  # type: ignore
    HAS_PYPDF = False

try:
    from pdf2docx import Converter as Pdf2DocxConverter  # type: ignore
    HAS_PDF2DOCX = True
except Exception:
    Pdf2DocxConverter = None  # type: ignore
    HAS_PDF2DOCX = False

try:
    from docx2pdf import convert as docx2pdf_convert  # type: ignore
    HAS_DOCX2PDF = True
except Exception:
    docx2pdf_convert = None  # type: ignore
    HAS_DOCX2PDF = False

SUMMARY_HEADERS = {
    "summary",
    "professional summary",
    "career summary",
    "profile",
    "objective",
    "about",
}
EXPERIENCE_HEADERS = {
    "experience",
    "work experience",
    "professional experience",
    "projects",
    "project experience",
    "employment history",
}
SKILLS_HEADERS = {
    "skills",
    "technical skills",
    "core competencies",
    "technologies",
    "tech stack",
}
SECTION_HEADERS = SUMMARY_HEADERS | EXPERIENCE_HEADERS | SKILLS_HEADERS | {
    "education",
    "certifications",
    "achievements",
    "achievements & certifications",
    "publications",
    "awards",
    "references",
    "languages",
}

CustomizerFn = Callable[[Path, str, str, str, Path], Path]
CUSTOMIZER_REGISTRY: dict[str, CustomizerFn] = {}


def register_customizer(candidate_key: str, fn: CustomizerFn) -> None:
    """Register a client-specific customizer hook."""
    CUSTOMIZER_REGISTRY[candidate_key.strip().lower()] = fn


def _load_client_customizer_hook(candidate_key: str | None) -> CustomizerFn | None:
    if not candidate_key:
        return None
    key = candidate_key.strip().lower()
    if key in CUSTOMIZER_REGISTRY:
        return CUSTOMIZER_REGISTRY[key]

    short_key = key.split("_")[0]
    for module_name in (f"{key}_customizer", f"{short_key}_customizer"):
        module_file = BASE_DIR / f"{module_name}.py"
        if module_file.exists():
            try:
                mod = importlib.import_module(module_name)
                fn = getattr(mod, "customize_resume", None)
                if callable(fn):
                    CUSTOMIZER_REGISTRY[key] = fn
                    return fn
            except Exception as exc:
                print(f"[CUSTOMIZER] Failed loading hook {module_name}: {exc}")
    return None


def _normalize_heading(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9\s&]", " ", text or "")
    return " ".join(cleaned.lower().split())


def _is_section_heading(paragraph_text: str) -> str | None:
    norm = _normalize_heading(paragraph_text)
    if not norm or len(norm) > 45:
        return None
    if norm in SUMMARY_HEADERS:
        return "summary"
    if norm in EXPERIENCE_HEADERS:
        return "experience"
    if norm in SKILLS_HEADERS:
        return "skills"
    if norm in SECTION_HEADERS:
        return "other"
    return None


def extract_pdf_text(pdf_path: Path) -> str:
    """Extract plain text from a PDF using pypdf."""
    if not HAS_PYPDF or not pdf_path.exists():
        return ""
    try:
        reader = PdfReader(str(pdf_path))
        chunks = []
        for page in reader.pages:
            chunks.append(page.extract_text() or "")
        return "\n".join(chunks).strip()
    except Exception as exc:
        print(f"[CUSTOMIZER] PDF text extraction failed: {exc}")
        return ""


def convert_pdf_to_docx(pdf_path: Path, out_docx: Path) -> bool:
    """Convert PDF to DOCX via pdf2docx if available."""
    if not HAS_PDF2DOCX:
        print("[CUSTOMIZER] pdf2docx not installed; skipping PDF->DOCX conversion.")
        return False
    try:
        out_docx.parent.mkdir(parents=True, exist_ok=True)
        converter = Pdf2DocxConverter(str(pdf_path))
        converter.convert(str(out_docx))
        converter.close()
        return out_docx.exists() and out_docx.stat().st_size > 0
    except Exception as exc:
        print(f"[CUSTOMIZER] pdf2docx conversion failed: {exc}")
        return False


def extract_docx_structure(docx_path: Path) -> dict[str, Any]:
    """Parse DOCX paragraphs and tables into summary, experience, and skills sections."""
    if not HAS_DOCX:
        raise RuntimeError("python-docx is not installed.")

    doc = Document(str(docx_path))
    sections: dict[str, list[dict[str, Any]]] = {
        "summary": [],
        "experience": [],
        "skills": [],
    }
    current: str | None = None

    for idx, para in enumerate(doc.paragraphs):
        raw = para.text.strip()
        if not raw:
            continue
        heading_type = _is_section_heading(raw)
        if heading_type is not None:
            current = heading_type if heading_type in sections else None
            continue
        if current in sections:
            sections[current].append({"kind": "paragraph", "index": idx, "text": raw})

    for t_idx, table in enumerate(doc.tables):
        for r_idx, row in enumerate(table.rows):
            for c_idx, cell in enumerate(row.cells):
                text = cell.text.strip()
                if not text:
                    continue
                if any(k in _normalize_heading(text) for k in ("skills", "technologies", "tech stack")):
                    sections["skills"].append(
                        {"kind": "table_cell", "table": t_idx, "row": r_idx, "col": c_idx, "text": text}
                    )

    return sections


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        brace_match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if brace_match:
            cleaned = brace_match.group(0)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _call_gemini(prompt: str, timeout: int = 30) -> str | None:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    model = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip() or "gemini-2.0-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.3},
    }
    resp = requests.post(url, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    if not candidates:
        return None
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts).strip() or None


def _call_openai_compat(url: str, api_key: str, model: str, prompt: str, timeout: int = 30) -> str | None:
    if not api_key:
        return None
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        return None
    return (choices[0].get("message") or {}).get("content", "").strip() or None


def _call_groq(prompt: str, timeout: int = 30) -> str | None:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"
    return _call_openai_compat(
        "https://api.groq.com/openai/v1/chat/completions", api_key, model, prompt, timeout=timeout
    )


def _call_openrouter(prompt: str, timeout: int = 30) -> str | None:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    model = (
        os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free").strip()
        or "meta-llama/llama-3.3-70b-instruct:free"
    )
    return _call_openai_compat(
        "https://openrouter.ai/api/v1/chat/completions", api_key, model, prompt, timeout=timeout
    )


def call_llm_with_fallback(prompt: str, order: tuple[str, ...] = ("gemini", "groq", "openrouter")) -> tuple[str | None, str]:
    """Call LLMs in fallback order; returns (response_text, provider_name)."""
    providers: dict[str, Callable[[str], str | None]] = {
        "gemini": _call_gemini,
        "groq": _call_groq,
        "openrouter": _call_openrouter,
    }
    for name in order:
        fn = providers.get(name)
        if not fn:
            continue
        try:
            text = fn(prompt)
            if text:
                return text, name
        except Exception as exc:
            print(f"[CUSTOMIZER] LLM provider '{name}' failed: {exc}")
    return None, "none"


def _has_any_llm_key() -> bool:
    return any(
        os.getenv(k, "").strip()
        for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY")
    )


def _rewrite_paragraph_preserving_runs(paragraph: Any, new_text: str) -> None:
    """Replace paragraph text run-by-run while preserving original run styling."""
    runs = paragraph.runs
    if not runs:
        paragraph.add_run(new_text)
        return
    # Put full rewritten text into the first run (keeps its font/size/color/bold/italic)
    # and clear remaining runs so no duplicate stale text lingers.
    runs[0].text = new_text
    for extra in runs[1:]:
        extra.text = ""


def _clean_consecutive_blank_paragraphs(doc: Any) -> None:
    prev_blank = False
    for para in list(doc.paragraphs):
        is_blank = not para.text.strip()
        if is_blank and prev_blank:
            parent = para._element.getparent()
            if parent is not None:
                parent.remove(para._element)
            continue
        prev_blank = is_blank


def apply_rewrites_to_docx(
    source_docx: Path,
    output_docx: Path,
    structure: dict[str, Any],
    rewritten: dict[str, Any],
) -> Path:
    doc = Document(str(source_docx))

    new_summary = rewritten.get("rewritten_summary")
    if isinstance(new_summary, str) and new_summary.strip() and structure["summary"]:
        first_idx = structure["summary"][0]["index"]
        _rewrite_paragraph_preserving_runs(doc.paragraphs[first_idx], new_summary.strip())

    new_paras = rewritten.get("rewritten_paragraphs")
    if isinstance(new_paras, list):
        for item, text in zip(structure["experience"], new_paras):
            if item["kind"] == "paragraph" and isinstance(text, str) and text.strip():
                _rewrite_paragraph_preserving_runs(doc.paragraphs[item["index"]], text.strip())

    new_skills = rewritten.get("rewritten_skills")
    if isinstance(new_skills, list):
        for item, text in zip(structure["skills"], new_skills):
            if not isinstance(text, str) or not text.strip():
                continue
            if item["kind"] == "paragraph":
                _rewrite_paragraph_preserving_runs(doc.paragraphs[item["index"]], text.strip())
            elif item["kind"] == "table_cell":
                cell = doc.tables[item["table"]].rows[item["row"]].cells[item["col"]]
                if cell.paragraphs:
                    _rewrite_paragraph_preserving_runs(cell.paragraphs[0], text.strip())

    _clean_consecutive_blank_paragraphs(doc)
    output_docx.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_docx))
    return output_docx


def convert_docx_to_pdf_locked(docx_path: Path, pdf_path: Path) -> bool:
    """Convert DOCX to PDF via Word COM protected by file+thread mutex lock."""
    if not HAS_DOCX2PDF:
        print("[CUSTOMIZER] docx2pdf not installed; falling back to master resume.")
        return False

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with word_com_lock(timeout=120.0):
            docx2pdf_convert(str(docx_path), str(pdf_path))
        return pdf_path.exists() and pdf_path.stat().st_size > 0
    except Exception as exc:
        print(f"[CUSTOMIZER] Word COM PDF conversion failed: {exc}")
        kill_hung_word_instances()
        return False


def generate_value_proposition(
    job_description: str,
    candidate_skills: list[str] | str,
    role: str,
) -> str:
    """Generate a concise 1-2 sentence follow-up value proposition (OpenRouter primary)."""
    skills_text = ", ".join(candidate_skills) if isinstance(candidate_skills, list) else str(candidate_skills)
    prompt = (
        "Write a concise, professional 1-2 sentence follow-up value proposition linking "
        f"the candidate's core skills ({skills_text}) to this {role} C2C job description. "
        "No greeting, no sign-off, no quotation marks.\n\n"
        f"Job description:\n{job_description[:1200]}"
    )
    text, _ = call_llm_with_fallback(prompt, order=("openrouter", "gemini", "groq"))
    if text:
        return " ".join(text.split())[:450]

    # Deterministic fallback when no LLM API key is configured
    skill_preview = skills_text[:120] if skills_text else role
    return (
        f"With hands-on experience spanning {skill_preview}, I am confident the profile aligns "
        f"closely with your {role} (C2C) requirements and can contribute quickly from day one."
    )


def customize_resume(
    resume_path: Path | None,
    job_description: str,
    role: str,
    candidate_name: str,
    candidate_key: str | None = None,
    output_dir: Path = SCRATCH_DIR,
) -> Path | None:
    """Tailor a candidate's DOCX/PDF resume to a JD; gracefully falls back to master resume."""
    if resume_path is None or not Path(resume_path).exists():
        print("[CUSTOMIZER] Master resume path missing; skipping customization.")
        return None

    master = Path(resume_path)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Check for client-specific customizer hook (blueprint Section 8.2)
    hook = _load_client_customizer_hook(candidate_key)
    if hook is not None:
        try:
            custom_out = hook(master, job_description, role, candidate_name, output_dir)
            if custom_out and Path(custom_out).exists():
                return Path(custom_out)
        except Exception as exc:
            print(f"[CUSTOMIZER] Client hook failed, falling back to default customizer: {exc}")

    if not job_description.strip():
        return master

    if not _has_any_llm_key():
        print("[CUSTOMIZER] No LLM API key set (GEMINI/GROQ/OPENROUTER); using master resume.")
        return master

    if not HAS_DOCX:
        print("[CUSTOMIZER] python-docx unavailable; using master resume.")
        return master

    stamp = int(time.time())
    safe_name = re.sub(r"[^A-Za-z0-9_]+", "_", candidate_name).strip("_") or "Candidate"
    working_docx = output_dir / f"{safe_name}_work_{stamp}.docx"
    tailored_docx = output_dir / f"{safe_name}_tailored_{stamp}.docx"
    tailored_pdf = output_dir / f"{safe_name}_tailored_{stamp}.pdf"

    try:
        if master.suffix.lower() == ".pdf":
            if not convert_pdf_to_docx(master, working_docx):
                # Still extract text for logging/diagnostic verification, fall back cleanly
                _ = extract_pdf_text(master)
                return master
        elif master.suffix.lower() == ".docx":
            shutil.copy2(master, working_docx)
        else:
            return master

        structure = extract_docx_structure(working_docx)
        summary_lines = [item["text"] for item in structure["summary"]]
        exp_lines = [item["text"] for item in structure["experience"]]
        skill_lines = [item["text"] for item in structure["skills"]]

        if not (summary_lines or exp_lines or skill_lines):
            print("[CUSTOMIZER] Could not detect editable resume sections; using master resume.")
            return master

        prompt = (
            "You are an expert technical resume editor. Align the candidate's resume sections "
            f"to this {role} (C2C) job description while preserving truthful historical context. "
            "Weave key JD technologies naturally 2-3 times across project bullets where relevant. "
            "Return STRICT JSON only with keys: "
            "\"rewritten_summary\" (string), "
            "\"rewritten_paragraphs\" (array of strings matching experience length), "
            "\"rewritten_skills\" (array of strings matching skills length).\n\n"
            f"Job Description:\n{job_description[:2500]}\n\n"
            f"Input JSON:\n{json.dumps({'summary': summary_lines, 'experience': exp_lines, 'skills': skill_lines})}"
        )

        raw_response, provider = call_llm_with_fallback(prompt, order=("gemini", "groq", "openrouter"))
        if not raw_response:
            print("[CUSTOMIZER] All LLM providers failed; using master resume.")
            return master

        parsed = _extract_json_object(raw_response)
        if not parsed:
            print(f"[CUSTOMIZER] Invalid JSON from {provider}; using master resume.")
            return master

        apply_rewrites_to_docx(working_docx, tailored_docx, structure, parsed)
        print(f"[CUSTOMIZER] Tailored DOCX generated via {provider}: {tailored_docx.name}")

        if convert_docx_to_pdf_locked(tailored_docx, tailored_pdf):
            print(f"[CUSTOMIZER] Tailored PDF compiled: {tailored_pdf.name}")
            return tailored_pdf

        print("[CUSTOMIZER] PDF compilation unavailable/failed; falling back to master resume.")
        return master
    except Exception as exc:
        print(f"[CUSTOMIZER] Unexpected error, falling back to master resume: {exc}")
        return master
    finally:
        # Clean up temporary intermediate copy only; keep generated output if returned
        if working_docx.exists():
            try:
                working_docx.unlink()
            except OSError:
                pass
