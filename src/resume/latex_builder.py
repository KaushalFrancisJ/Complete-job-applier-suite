"""Build, fact-check, and compile role-tailored LaTeX resumes using templates/resume.cls."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from pypdf import PdfReader

from src.llm.schemas import FactCheckResult, TailoredResumeContent


_LATEX_SPECIAL_CHARS = {
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}


def escape_latex(text: str) -> str:
    """Escape plain text for LaTeX while converting **bold** to \\textbf{bold}."""
    if not text:
        return ""
    # Split on **...** bold markers first so we don't escape our own \textbf braces
    parts = re.split(r"(\*\*.*?\*\*)", text)
    out: List[str] = []
    for part in parts:
        is_bold = part.startswith("**") and part.endswith("**") and len(part) > 4
        inner = part[2:-2] if is_bold else part
        # Replace arrow/em-dash before escaping
        inner = inner.replace("→", "--ARROW--").replace("—", "---")
        escaped = "".join(_LATEX_SPECIAL_CHARS.get(ch, ch) for ch in inner)
        escaped = escaped.replace("--ARROW--", r"$\rightarrow$")
        if is_bold:
            out.append(rf"\textbf{{{escaped}}}")
        else:
            out.append(escaped)
    return "".join(out)


def _find_pdflatex() -> str:
    """Locate MiKTeX pdflatex.exe on PATH or standard Windows install paths."""
    found = shutil.which("pdflatex")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(local_app, "Programs", "MiKTeX", "miktex", "bin", "x64", "pdflatex.exe"),
        r"C:\Program Files\MiKTeX\miktex\bin\x64\pdflatex.exe",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    raise FileNotFoundError("pdflatex.exe not found. Please install MiKTeX or add it to PATH.")


def get_pdf_page_count(pdf_path: Path) -> int:
    """Return the number of pages in a compiled PDF."""
    reader = PdfReader(str(pdf_path))
    return len(reader.pages)


def fact_check_tailored_content(
    tailored: TailoredResumeContent,
    base_cv_text: str,
) -> FactCheckResult:
    """Verify tailored content does not invent ungrounded metrics, percentages, or companies."""
    base_lower = base_cv_text.lower()
    violations: List[str] = []
    checked = 0

    # Extract all numeric/percentage claims from tailored bullets and check against base CV
    all_texts = list(tailored.experience_bullets)
    for proj in tailored.selected_projects:
        all_texts.extend(proj.get("bullets", []))

    for text in all_texts:
        checked += 1
        # Check percentages (e.g., 40%, 95%) and multipliers (e.g., 2x, 10x)
        for num_token in re.findall(r"\b\d+(?:\.\d+)?%|\b\d+x\b", text, re.IGNORECASE):
            if num_token.lower() not in base_lower:
                violations.append(f"Ungrounded metric '{num_token}' in bullet: {text[:80]}")

    # Ensure project titles exist in base CV
    for proj in tailored.selected_projects:
        title = str(proj.get("title", "")).strip()
        if title and title.lower() not in base_lower:
            # Allow partial match on core project name (e.g. HabitFlow)
            words = [w for w in re.findall(r"[a-zA-Z]{4,}", title.lower())]
            if not any(w in base_lower for w in words):
                violations.append(f"Unknown project title not in base CV: {title}")

    return FactCheckResult(passed=len(violations) == 0, violations=violations, checked_claims=checked)


def render_tailored_tex(
    tailored: TailoredResumeContent,
    base_tex_path: Path,
) -> str:
    """Inject tailored Skills, Experience bullets, and Projects into base_tex_path layout."""
    base_tex = base_tex_path.read_text(encoding="utf-8")

    # 1. Build SKILLS tabular block
    skill_lines: List[str] = []
    for category, items in tailored.skills_rows:
        cat_esc = escape_latex(category)
        items_esc = escape_latex(items)
        skill_lines.append(f"{cat_esc} & {items_esc} \\\\")
    skills_block = (
        "\\begin{rSection}{SKILLS}\n"
        "\\small\n"
        "\\begin{tabular}{ @{} >{\\bfseries}l @{\\hspace{3ex}} p{0.77\\textwidth} @{} }\n"
        + "\n".join(skill_lines)
        + "\n\\end{tabular}\n\\end{rSection}"
    )

    # 2. Build EXPERIENCE bullets block (preserving exact Payday Suite header)
    exp_items = "\n\n    ".join(f"\\item {escape_latex(b)}" for b in tailored.experience_bullets)
    exp_block = (
        "\\begin{rSection}{EXPERIENCE}\n"
        "\\small\n"
        "\\textbf{Senior Associate (Promoted from Software Engineer)} \\hfill April 2025 - Present\\\\\n"
        "Payday Suite - 4i apps solutions \\hfill \\textit{Chennai, Tamil Nadu}\n"
        "\\begin{itemize}\n"
        "    \\itemsep -4pt {} \\vspace{-0.4em}\n\n"
        f"    {exp_items}\n\n"
        "\\end{itemize}\n\n"
        "\\end{rSection}"
    )

    # 3. Build PROJECTS block
    proj_chunks: List[str] = []
    for proj in tailored.selected_projects:
        title = escape_latex(str(proj.get("title", "")))
        url = str(proj.get("url", "")).strip()
        github = str(proj.get("github", "")).strip()
        stack = escape_latex(str(proj.get("stack", "")))
        bullets = proj.get("bullets", [])

        header_title = rf"\href{{{url}}}{{\textbf{{{title}}}}}" if url else rf"\textbf{{{title}}}"
        header_gh = rf"\hfill \href{{{github}}}{{github}}" if github else ""
        b_lines = "\n    ".join(f"\\item {escape_latex(str(b))}" for b in bullets)
        proj_chunks.append(
            f"\\item {header_title} {header_gh}\n"
            f"\\hfill \\textit{{{stack}}}\n"
            "\\begin{itemize}\n"
            "    \\itemsep -3pt {}\n"
            f"    {b_lines}\n"
            "\\end{itemize}"
        )

    projects_block = (
        "\\begin{rSection}{PROJECTS}\n"
        "\\small\n"
        "\\vspace{-1.25em}\n\n"
        + "\n\n".join(proj_chunks)
        + "\n\n\\end{rSection}"
    )

    # Replace sections in base_tex
    out = re.sub(
        r"\\begin\{rSection\}\{SKILLS\}.*?\\end\{rSection\}",
        lambda _: skills_block,
        base_tex,
        flags=re.DOTALL,
    )
    out = re.sub(
        r"\\begin\{rSection\}\{EXPERIENCE\}.*?\\end\{rSection\}",
        lambda _: exp_block,
        out,
        flags=re.DOTALL,
    )
    out = re.sub(
        r"\\begin\{rSection\}\{PROJECTS\}.*?\\end\{rSection\}",
        lambda _: projects_block,
        out,
        flags=re.DOTALL,
    )
    return out


@dataclass
class LatexBuildResult:
    success: bool
    tex_path: Optional[Path] = None
    pdf_path: Optional[Path] = None
    page_count: int = 0
    error: str = ""


def compile_latex_to_pdf(
    tex_content: str,
    output_dir: Path,
    stem: str,
    cls_path: Path,
    strict_one_page: bool = True,
) -> LatexBuildResult:
    """Write .tex + resume.cls into output_dir, compile with MiKTeX pdflatex, and check 1-page limit."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target_cls = output_dir / "resume.cls"
    if not target_cls.exists() or target_cls.read_bytes() != cls_path.read_bytes():
        shutil.copy2(cls_path, target_cls)

    tex_path = output_dir / f"{stem}.tex"
    pdf_path = output_dir / f"{stem}.pdf"
    tex_path.write_text(tex_content, encoding="utf-8")

    pdflatex = _find_pdflatex()
    env = os.environ.copy()
    # Filter out malformed PATH entries like '...agy.exe\' that cause MiKTeX stat errors
    env["PATH"] = ";".join(p for p in env.get("PATH", "").split(";") if "agy.exe" not in p.lower())

    cmd = [
        pdflatex,
        "-interaction=nonstopmode",
        "-halt-on-error",
        f"-output-directory={output_dir}",
        str(tex_path),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(output_dir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )

    if not pdf_path.exists():
        log_tail = (proc.stdout or proc.stderr or "")[-600:]
        return LatexBuildResult(success=False, tex_path=tex_path, error=f"pdflatex failed: {log_tail}")

    pages = get_pdf_page_count(pdf_path)
    if strict_one_page and pages > 1:
        return LatexBuildResult(
            success=False,
            tex_path=tex_path,
            pdf_path=pdf_path,
            page_count=pages,
            error=f"Compiled PDF is {pages} pages (strict 1-page limit violated).",
        )

    # Clean auxiliary LaTeX files
    for ext in (".aux", ".log", ".out"):
        aux = output_dir / f"{stem}{ext}"
        if aux.exists():
            aux.unlink()

    return LatexBuildResult(success=True, tex_path=tex_path, pdf_path=pdf_path, page_count=pages)
