"""LaTeX resume builder, MiKTeX compiler, 1-page verifier, and strict fact-checker."""

from src.resume.latex_builder import (
    LatexBuildResult,
    compile_latex_to_pdf,
    fact_check_tailored_content,
    get_pdf_page_count,
    render_tailored_tex,
)

__all__ = [
    "LatexBuildResult",
    "compile_latex_to_pdf",
    "fact_check_tailored_content",
    "get_pdf_page_count",
    "render_tailored_tex",
]
