"""
md2pdf.core — shared Markdown -> PDF conversion logic.

This module contains the exact conversion pipelines used by the desktop app
(md2pdf_app.py) and the MCP server (mcp_server/server.py), so both surfaces
behave identically. No Tkinter or MCP imports here — pure stdlib + regex.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from pypdf import PdfReader

from .web_assets import ensure_web_assets



# ---------------------------------------------------------------------------
# Process and artifact validation
# ---------------------------------------------------------------------------
DEFAULT_PROCESS_TIMEOUT = 120


def _run_process(args, **kwargs):
    """Run an external tool with a bounded timeout and normalized failures."""
    kwargs.setdefault("timeout", DEFAULT_PROCESS_TIMEOUT)
    if sys.platform == "win32":
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | subprocess.CREATE_NO_WINDOW
        startupinfo = kwargs.get("startupinfo")
        if startupinfo is None:
            startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startupinfo
    try:
        return subprocess.run(args, **kwargs)
    except FileNotFoundError as exc:
        command = args[0] if args else "<empty command>"
        raise RuntimeError(f"Required executable not found: {command}") from exc
    except subprocess.TimeoutExpired as exc:
        command = args[0] if args else "<empty command>"
        raise RuntimeError(
            f"Command timed out after {kwargs['timeout']} seconds: {command}"
        ) from exc
    except OSError as exc:
        command = args[0] if args else "<empty command>"
        raise RuntimeError(f"Could not start {command}: {exc}") from exc


def validate_pdf_output(path: str) -> None:
    """Raise RuntimeError unless path looks like a complete, non-empty PDF.

    This is a lightweight integrity check, not a replacement for a full PDF
    parser. It catches missing, empty, truncated, and obviously wrong outputs.
    """
    if not os.path.isfile(path):
        raise RuntimeError(f"Renderer did not create an output file: {path}")
    if os.path.getsize(path) < 16:
        raise RuntimeError(f"Renderer created an empty or undersized output: {path}")
    try:
        with open(path, "rb") as stream:
            header = stream.read(8)
            stream.seek(max(0, os.path.getsize(path) - 4096))
            tail = stream.read()
            stream.seek(0)
            has_page_object = False
            overlap = b""
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                scan = overlap + chunk
                if re.search(rb"/Type\s*/Page(?:\s|/|>)", scan):
                    has_page_object = True
                    break
                overlap = scan[-32:]
    except OSError as exc:
        raise RuntimeError(f"Could not read generated PDF: {exc}") from exc
    if not header.startswith(b"%PDF-"):
        raise RuntimeError(f"Output does not have a PDF signature: {path}")
    if b"%%EOF" not in tail:
        raise RuntimeError(f"PDF appears truncated (missing %%EOF): {path}")
    if not has_page_object:
        raise RuntimeError(f"PDF contains no detectable page objects: {path}")


def inspect_pdf_output(path: str, *, extract_text: bool = False) -> dict:
    """Parse a generated PDF and return semantic artifact facts.

    The existing lightweight validator remains the fast structural guard.
    This release-quality inspector adds real PDF parsing and optional text
    extraction for integration and regression tests.
    """
    validate_pdf_output(path)
    try:
        reader = PdfReader(path, strict=False)
        page_count = len(reader.pages)
    except Exception as exc:
        raise RuntimeError(f"PDF could not be parsed: {path}: {exc}") from exc
    if page_count < 1:
        raise RuntimeError(f"PDF contains no pages: {path}")
    info = {
        "path": os.path.abspath(path),
        "pages": page_count,
        "encrypted": bool(reader.is_encrypted),
        "text_chars": None,
    }
    if extract_text:
        chunks = []
        for page in reader.pages:
            try:
                chunks.append(page.extract_text() or "")
            except Exception:
                continue
        info["text_chars"] = sum(len(chunk) for chunk in chunks)
    return info


@contextmanager
def _atomic_output_path(save_path: str):
    """Yield a temporary PDF path and publish it atomically after validation.

    Rendering into a sibling temporary directory prevents a failed renderer
    from truncating or replacing an existing valid PDF at save_path.
    """
    final_path = os.path.abspath(save_path)
    parent = os.path.dirname(final_path) or os.getcwd()
    os.makedirs(parent, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".md2pdf-", dir=parent) as tmp:
        temporary_path = os.path.join(tmp, os.path.basename(final_path))
        yield temporary_path
        validate_pdf_output(temporary_path)
        os.replace(temporary_path, final_path)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
LATEX_TEMPLATE = os.path.join(PACKAGE_DIR, "templates", "styled.latex")
LUA_FILTER = os.path.join(PACKAGE_DIR, "templates", "callout-boxes.lua")

# ---------------------------------------------------------------------------
# Context-aware Markdown protection
# ---------------------------------------------------------------------------
def _protect_fenced_blocks(text: str):
    """Protect Markdown fenced blocks from document-wide text normalization.

    Tracks the opening fence character and length, including valid unclosed
    fences that continue to end-of-file. Mermaid blocks should be transformed
    before this helper is called.
    """
    lines = text.splitlines(keepends=True)
    protected = []
    output = []
    current = []
    opening_char = None
    opening_length = 0

    for line in lines:
        match = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$", line)
        if opening_char is None:
            if match:
                marker = match.group(1)
                opening_char = marker[0]
                opening_length = len(marker)
                current = [line]
            else:
                output.append(line)
            continue

        current.append(line)
        if match:
            marker = match.group(1)
            info = match.group(2)
            if (
                marker[0] == opening_char
                and len(marker) >= opening_length
                and not info.strip()
            ):
                index = len(protected)
                protected.append("".join(current))
                output.append(f"\x00MD2PDF_BLOCK_{index}\x00")
                current = []
                opening_char = None
                opening_length = 0

    if current:
        index = len(protected)
        protected.append("".join(current))
        output.append(f"\x00MD2PDF_BLOCK_{index}\x00")
    return "".join(output), protected


def _restore_fenced_blocks(text: str, blocks):
    for index, block in enumerate(blocks):
        text = text.replace(f"\x00MD2PDF_BLOCK_{index}\x00", block)
    return text

# ---------------------------------------------------------------------------
# Content-based LaTeX-need detection
# ---------------------------------------------------------------------------
_DISPLAY_MATH = re.compile(r"\$\$.+?\$\$", re.S)
_INLINE_MATH = re.compile(r"(?<!\$)\$(?!\$)(?!\s)([^$\n]+?)(?<!\s)\$(?!\$)")
_PAREN_MATH = re.compile(r"\\\(.+?\\\)", re.S)
_BRACKET_MATH = re.compile(r"\\\[.+?\\\]", re.S)
_CURRENCY_ONLY = re.compile(r"[\d,.\s]+")
_CALLOUT_PATTERN = re.compile(r":::\s*\{\.(callout|answer)\}")
_MERMAID_PATTERN = re.compile(r"```mermaid\s*\n", re.IGNORECASE)
_GFM_ALERT_PATTERN = re.compile(
    r"^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]", re.MULTILINE | re.IGNORECASE
)


def _has_inline_math(md_content: str) -> bool:
    # Reject inline $...$ spans that are just bare currency amounts, e.g.
    # "price is $5 and $10 total", so plain prose doesn't force LaTeX mode.
    for m in _INLINE_MATH.finditer(md_content):
        if not _CURRENCY_ONLY.fullmatch(m.group(1)):
            return True
    return False


def detect_latex_needed(md_content: str):
    """Return (needed: bool, reason: str | None) — whether this Markdown uses
    math or callout divs that only the LaTeX backend renders properly."""
    if _CALLOUT_PATTERN.search(md_content):
        return True, "callout/answer box"
    if _DISPLAY_MATH.search(md_content) or _has_inline_math(md_content):
        return True, "math notation"
    if _PAREN_MATH.search(md_content) or _BRACKET_MATH.search(md_content):
        return True, "math notation"
    return False, None


def detect_sidebar_needed(md_content: str):
    """Return (needed: bool, reason: str | None) — whether this Markdown uses
    Mermaid diagrams, GFM alert boxes, or math that benefits from Chromium/KaTeX rendering."""
    if _MERMAID_PATTERN.search(md_content):
        return True, "Mermaid flowchart/diagram"
    if _GFM_ALERT_PATTERN.search(md_content):
        return True, "GFM alert box (> [!TIP])"
    needed_latex, reason_latex = detect_latex_needed(md_content)
    if needed_latex:
        return True, reason_latex
    return False, None


# ---------------------------------------------------------------------------
# Dependency checks
# ---------------------------------------------------------------------------
_CACHED_PANDOC: str | None = None


def find_pandoc() -> str | None:
    """Locate functional pandoc executable, checking known paths first."""
    global _CACHED_PANDOC
    if _CACHED_PANDOC and os.path.isfile(_CACHED_PANDOC):
        return _CACHED_PANDOC

    candidates = [
        r"C:\Program Files\Pandoc\pandoc.exe",
        r"C:\Program Files (x86)\Pandoc\pandoc.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Pandoc\pandoc.exe"),
        os.path.expandvars(r"%APPDATA%\Pandoc\pandoc.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            try:
                res = _run_process([c, "--version"], capture_output=True, text=True, timeout=5)
                if res.returncode == 0:
                    p_dir = os.path.dirname(c)
                    if p_dir and p_dir not in os.environ.get("PATH", "").split(os.pathsep)[:2]:
                        os.environ["PATH"] = p_dir + os.pathsep + os.environ.get("PATH", "")
                    _CACHED_PANDOC = c
                    return c
            except Exception:
                pass
    p = shutil.which("pandoc")
    if p:
        try:
            res = _run_process([p, "--version"], capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                _CACHED_PANDOC = p
                return p
        except Exception:
            pass
    return None


def find_chromium() -> str | None:
    """Locate installed Google Chrome or Microsoft Edge executable."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    for name in ("chrome", "google-chrome", "msedge", "chromium"):
        p = shutil.which(name)
        if p:
            return p
    return None


def check_tools():
    """Return tool availability dict."""
    return {
        "pandoc": find_pandoc() is not None,
        "wkhtmltopdf": shutil.which("wkhtmltopdf") is not None,
        "pdflatex": shutil.which("pdflatex") is not None,
        "chromium": find_chromium() is not None,
    }


# Auto-heal PATH for pandoc on module import if a functional binary is located
find_pandoc()


def probe_latex_template():
    """Actually compile a trivial doc through templates/styled.latex to
    confirm every LaTeX package it needs resolves. Returns (ok, detail)."""
    if not os.path.isfile(LATEX_TEMPLATE):
        return False, f"Missing template: {LATEX_TEMPLATE}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            md_file = os.path.join(tmp, "probe.md")
            pdf_file = os.path.join(tmp, "probe.pdf")
            with open(md_file, "w", encoding="utf-8") as f:
                f.write("# Probe\n\nHello $x^2$.\n")
            cmd = [
                "pandoc", md_file,
                "--template", LATEX_TEMPLATE,
                "--pdf-engine", "pdflatex",
                "-V", "margin=0.5in",
                "-o", pdf_file,
            ]
            result = _run_process(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode != 0:
                return False, result.stderr.strip()[-800:]
            return True, None
    except Exception as e:
        return False, str(e)


def ascii_grid_to_markdown(block: str) -> str:
    """Converts an ASCII grid table (with +---+ borders) into a native Markdown pipe table."""
    lines = [l.strip() for l in block.strip().splitlines() if l.strip()]
    if not lines or not lines[0].startswith('+') or not lines[-1].startswith('+'):
        return block
    rows = []
    is_grid = True
    for line in lines:
        if re.match(r'^\+[-+=|]+\+$', line):
            continue
        elif line.startswith('|') and line.endswith('|'):
            cells = [c.strip() for c in line[1:-1].split('|')]
            rows.append(cells)
        else:
            is_grid = False
            break
    if not is_grid or len(rows) < 1:
        return block

    # Check if first row is a banner/title row (1 single cell)
    if len(rows) > 1 and len(rows[0]) == 1 and len(rows[1]) > 1:
        title = rows[0][0]
        header = rows[1]
        data_rows = rows[2:]
        prefix = f"**{title}**\n\n" if title else ""
    else:
        prefix = ""
        header = rows[0]
        data_rows = rows[1:]

    col_count = len(header)
    md = [prefix + "| " + " | ".join(header) + " |"]
    md.append("|" + "|".join([":---" for _ in range(col_count)]) + "|")
    for r in data_rows:
        while len(r) < col_count:
            r.append("")
        md.append("| " + " | ".join(r[:col_count]) + " |")
    return "\n".join(md)


def clean_markdown_for_pdf(md_content: str, mode: str = "auto") -> str:
    """Normalize Markdown while preserving ordinary fenced code literally.

    Mermaid fences and explicitly marked ASCII tables are transformed; other
    fenced blocks are protected from document-wide Unicode replacements.
    """
    if not md_content:
        return ""

    text = md_content
    fence = chr(96)

    # Mermaid is a semantic diagram block, so transform it before ordinary
    # fenced-code protection. Symbols inside Mermaid are normalized locally.
    def _replace_mermaid(match):
        diagram_code = match.group(1).strip()
        diagram_code = (
            diagram_code.replace("∨", " OR ")
            .replace("∧", " AND ")
            .replace("¬", "~")
            .replace("θ", "theta")
            .replace("ε", "eps")
            .replace("∞", "inf")
        )
        return (
            "::: {.callout}\n"
            "**Diagram (Flowchart):**\n"
            + fence * 3 + "\n"
            + diagram_code
            + "\n" + fence * 3 + "\n:::"
        )

    mermaid_pattern = fence * 3 + r"mermaid\s*\n(.*?)\n" + fence * 3
    text = re.sub(mermaid_pattern, _replace_mermaid, text, flags=re.DOTALL)

    # Convert explicitly labelled text/ascii grid tables before protecting
    # code, since these fences are intentionally converted into Markdown tables.
    # code fences remain code and are restored unchanged below.
    def _replace_ascii_tables(match):
        code_body = match.group(1).strip()
        lines = [l.strip() for l in code_body.splitlines() if l.strip()]
        if (
            lines
            and lines[0].startswith("+")
            and lines[-1].startswith("+")
            and all(l.startswith(("+", "|")) for l in lines)
        ):
            converted = ascii_grid_to_markdown(code_body)
            if converted != code_body:
                return converted
        return match.group(0)

    labelled_pattern = (
        fence * 3 + r"(?:text|ascii)\s*\n"
        r"(\+[-+=|]+\+\n.*?\n\+[-+=|]+\+)\s*\n"
        + fence * 3
    )
    text = re.sub(labelled_pattern, _replace_ascii_tables, text, flags=re.DOTALL)

    # Protect all remaining fenced blocks before document-wide normalization.
    text, protected_blocks = _protect_fenced_blocks(text)
    text = text.replace("\ufffd", "-")

    # Convert naked ASCII grid tables, which are unambiguously table-shaped.
    def _replace_naked_ascii_tables(match):
        table_text = match.group(1).strip()
        converted = ascii_grid_to_markdown(table_text)
        return "\n\n" + converted + "\n\n"

    text = re.sub(
        r"(?:^|\n)(\+[-+=|]+\+\n(?:[+|].*?\n)+\+[-+=|]+\+)(?=\n|$)",
        _replace_naked_ascii_tables,
        text,
    )

    replacements = {
        "📂": "[Folder]", "📁": "[Folder]", "🎯": "[Target]", "🎬": "[Video]",
        "✅": "[OK]", "✔": "[OK]", "❌": "[X]", "⏳": "[Pending]", "🎉": "",
        "⚠️": "[Warning]", "•": "-", "—": "--", "–": "-",
        "“": '"', "”": '"', "‘": "'", "’": "'", "°": " deg",
        "▲": "^", "▼": "v", "►": ">", "◄": "<",
        "│": "|", "─": "-", "┌": "+", "┐": "+", "└": "+", "┘": "+",
        "├": "+", "┤": "+", "┬": "+", "┴": "+", "┼": "+",
        "□": "[ ]", "⌊": "[", "⌋": "]", "↓": "v", "↑": "^",
    }
    for key, value in replacements.items():
        text = text.replace(key, value)

    text = re.sub(r"[\U00010000-\U0010ffff]", "", text)
    text = text.replace("∨", r" $\lor$ ")
    text = text.replace("∧", r" $\land$ ")
    text = text.replace("¬", r" $\neg$ ")
    text = text.replace("∞", r" $\infty$ ")
    text = text.replace("ε", r" $\varepsilon$ ")
    text = text.replace("θ", r" $\theta$ ")
    text = text.replace("·", r" $\cdot$ ")

    text = re.sub(r"\\\\\(", "$", text)
    text = re.sub(r"\\\\\)", "$", text)
    text = re.sub(r"\\\\\[", "$$", text)
    text = re.sub(r"\\\\\]", "$$", text)

    return _restore_fenced_blocks(text, protected_blocks)


DEFAULT_CSS = """
<style>
@page {
    size: a4 portrait;
    margin: 0;
}
body {
    font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", "Nimbus Roman No9 L", Times, serif;
    font-size: 10pt;
    line-height: 1.5;
    color: #111827;
    width: 100% !important;
    max-width: 100% !important;
    margin: 0 !important;
    padding: 0 !important;
    text-rendering: optimizeLegibility;
    -webkit-font-smoothing: antialiased;
}
h1 { font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", Times, serif; font-size: 16pt; text-align: center; margin-bottom: 6px; color: #0f172a; font-weight: 700; }
h2 { font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", Times, serif; font-size: 13pt; font-variant: small-caps; letter-spacing: 0.04em; border-bottom: 1.5px solid #0f172a; padding-bottom: 3px; margin-top: 18px; color: #0f172a; font-weight: 700; }
h3 { font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", Times, serif; font-size: 11.5pt; font-style: italic; margin-top: 14px; color: #1e293b; font-weight: 700; }
h4 { font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", Times, serif; font-size: 10.5pt; margin-top: 10px; color: #334155; font-weight: 600; }
p { margin: 5px 0; color: #111827; text-align: justify; text-justify: inter-word; }
ul, ol { margin: 4px 0 8px 0; padding-left: 20px; }
li { margin-bottom: 3px; text-align: justify; }
hr { border: none; border-top: 0.75px solid #cbd5e1; margin: 12px 0; }
strong { color: #0f172a; font-weight: 700; }
code { background: #f8fafc; border: 0.5px solid #cbd5e1; padding: 1px 4px; border-radius: 2px; font-family: "Latin Modern Mono", "CMU Typewriter Text", "Courier New", Courier, monospace; font-size: 8.5pt; color: #0f172a; }
pre { background: #f8fafc; border: 0.75px solid #cbd5e1; padding: 8px 12px; border-radius: 2px; font-family: "Latin Modern Mono", "CMU Typewriter Text", "Courier New", Courier, monospace; font-size: 8pt; white-space: pre-wrap; word-wrap: break-word; word-break: break-word; color: #0f172a; }
table { border-collapse: collapse; width: 100%; margin: 8px 0; font-size: 8.5pt; table-layout: auto; word-wrap: break-word; border-top: 1.5px solid #0f172a; border-bottom: 1.5px solid #0f172a; }
th, td { padding: 5px 8px; text-align: left; vertical-align: top; }
th { border-top: 1.5px solid #0f172a; border-bottom: 1px solid #0f172a; font-weight: 700; color: #0f172a; background: none; }
td { border-top: 0.5px solid #e2e8f0; border-bottom: 0.5px solid #e2e8f0; }
tr:last-child td { border-bottom: 1.5px solid #0f172a; }
img { max-width: 100%; height: auto; }
a { color: #0369a1; text-decoration: underline; }
.math.display { text-align: center; margin: 8px 0; overflow-x: auto; color: #0f172a; }
</style>
"""


def _normalize_margin(margin) -> str:
    """Normalizes margin parameter to a valid string with units (e.g. '0.5in', '12mm')."""
    s = str(margin).strip()
    if s.replace('.', '', 1).isdigit():
        return f"{s}mm"
    return s


# ---------------------------------------------------------------------------
# Conversion pipelines
# ---------------------------------------------------------------------------
def convert_simple(md_content: str, save_path: str, margin: str = "0.5in") -> None:
    """Markdown -> PDF via pandoc (MD -> HTML) -> wkhtmltopdf (HTML -> PDF).
    Uses full-width responsive print CSS, formal black & white palette, and --webtex.
    Raises RuntimeError with the tool's stderr on failure.
    """
    cleaned = clean_markdown_for_pdf(md_content, mode="simple")
    margin_str = _normalize_margin(margin)
    with _atomic_output_path(save_path) as temporary_output:
        with tempfile.TemporaryDirectory() as tmp:
            md_file = os.path.join(tmp, "doc.md")
            html_file = os.path.join(tmp, "doc.html")

            with open(md_file, "w", encoding="utf-8") as f:
                f.write(cleaned)

            result = _run_process(
                ["pandoc", md_file, "-o", html_file, "--standalone", "--webtex"],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                raise RuntimeError(f"pandoc failed:\n{result.stderr}")

            with open(html_file, "r", encoding="utf-8") as f:
                html = f.read()
            html = html.replace("</head>", DEFAULT_CSS + "</head>")
            with open(html_file, "w", encoding="utf-8") as f:
                f.write(html)

            result = _run_process(
                [
                    "wkhtmltopdf", "--encoding", "utf-8",
                    "--enable-local-file-access",
                    "--margin-top", margin_str, "--margin-bottom", margin_str,
                    "--margin-left", margin_str, "--margin-right", margin_str,
                    html_file, temporary_output,
                ],
                capture_output=True, text=True,
            )
            if result.returncode != 0:
                raise RuntimeError(f"wkhtmltopdf failed:\n{result.stderr.strip()}")


def convert_latex(md_content: str, save_path: str, margin: str = "0.5in") -> None:
    """Markdown -> PDF via pandoc's LaTeX writer + pdflatex, using the
    custom styled.latex template (formal black & white typography, monochrome
    tcolorbox callouts, booktabs tables, native math).
    Automatically sanitizes unsupported Unicode glyphs prior to compilation.
    Raises RuntimeError with the tool's stderr on failure.
    """
    if not os.path.isfile(LATEX_TEMPLATE):
        raise RuntimeError(f"Missing template: {LATEX_TEMPLATE}")

    cleaned = clean_markdown_for_pdf(md_content, mode="latex")
    margin_str = _normalize_margin(margin)

    with _atomic_output_path(save_path) as temporary_output:
        with tempfile.TemporaryDirectory() as tmp:
            md_file = os.path.join(tmp, "doc.md")
            with open(md_file, "w", encoding="utf-8") as f:
                f.write(cleaned)

            filter_args = ["--lua-filter", LUA_FILTER] if os.path.isfile(LUA_FILTER) else []
            cmd = (
                ["pandoc", md_file]
                + filter_args
                + [
                    "--template", LATEX_TEMPLATE,
                    "--pdf-engine", "pdflatex",
                    "-V", f"margin={margin_str}",
                    "-o", temporary_output,
                ]
            )
            result = _run_process(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(f"pandoc/pdflatex failed:\n{result.stderr.strip()}")


# ---------------------------------------------------------------------------
# Sidebar Mode Templates & Helpers (Chromium + KaTeX + Mermaid.js)
# ---------------------------------------------------------------------------
def transform_gfm_alerts(md_text: str) -> str:
    """Transforms GFM alert blocks (> [!TIP] ...) into structured HTML callouts."""
    alert_types = {
        "NOTE": {"color": "#3b82f6", "icon": "ℹ️"},
        "TIP": {"color": "#22c55e", "icon": "💡"},
        "IMPORTANT": {"color": "#a855f7", "icon": "📌"},
        "WARNING": {"color": "#eab308", "icon": "⚠️"},
        "CAUTION": {"color": "#ef4444", "icon": "🛑"},
    }

    pattern = re.compile(
        r'^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*\n((?:^>.*$\n?)+)',
        re.MULTILINE | re.IGNORECASE
    )

    def _replace_alert(m):
        atype = m.group(1).upper()
        raw_body = m.group(2)
        body_lines = []
        for line in raw_body.splitlines():
            if line.startswith('> '):
                body_lines.append(line[2:])
            elif line.startswith('>'):
                body_lines.append(line[1:])
            else:
                body_lines.append(line)
        body_content = "\n".join(body_lines)
        cfg = alert_types.get(atype, alert_types["NOTE"])
        
        return (
            f'\n\n<div class="markdown-alert markdown-alert-{atype.lower()}">\n'
            f'<div class="markdown-alert-title">{cfg["icon"]} <strong>{atype}</strong></div>\n'
            f'<div class="markdown-alert-content">\n\n{body_content}\n\n</div>\n'
            f'</div>\n\n'
        )

    return pattern.sub(_replace_alert, md_text)


def prepare_mermaid_for_html(md_text: str) -> str:
    """Converts ```mermaid fences into <pre class="mermaid"> for Mermaid.js rendering."""
    def _replace_mermaid(m):
        code = m.group(1).strip()
        return f'\n\n<pre class="mermaid">\n{code}\n</pre>\n\n'

    return re.sub(r'```mermaid\s*\n(.*?)\n```', _replace_mermaid, md_text, flags=re.DOTALL)


def clean_markdown_for_sidebar(md_content: str) -> str:
    """Prepare Markdown for Chromium while preserving ordinary code blocks."""
    if not md_content:
        return ""
    text = md_content
    text = transform_gfm_alerts(text)
    text = prepare_mermaid_for_html(text)
    text, protected_blocks = _protect_fenced_blocks(text)
    text = text.replace("\ufffd", "-")

    text = re.sub(r"\\\\\(", "$", text)
    text = re.sub(r"\\\\\)", "$", text)
    text = re.sub(r"\\\\\[", "$$", text)
    text = re.sub(r"\\\\\]", "$$", text)
    return _restore_fenced_blocks(text, protected_blocks)


SIDEBAR_DARK_CSS = """
<style>
@page {
    size: a4 portrait;
    margin: 14mm 14mm 14mm 14mm;
}
:root {
    --bg-primary: #18181b;
    --bg-secondary: #27272a;
    --text-primary: #f4f4f5;
    --text-secondary: #a1a1aa;
    --border-color: #3f3f46;
    --accent: #38bdf8;
}
body {
    background-color: var(--bg-primary) !important;
    color: var(--text-primary) !important;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    font-size: 10pt;
    line-height: 1.6;
    padding: 0;
    margin: 0;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
}
h1, h2, h3, h4, h5, h6 {
    color: #ffffff !important;
    font-weight: 700;
    margin-top: 1.4em;
    margin-bottom: 0.5em;
    page-break-after: avoid;
    break-after: avoid;
}
h1 { font-size: 18pt; border-bottom: 2px solid var(--border-color); padding-bottom: 6px; }
h2 { font-size: 14pt; border-bottom: 1px solid var(--border-color); padding-bottom: 4px; }
h3 { font-size: 12pt; color: #38bdf8 !important; }
h4 { font-size: 11pt; }
p, li {
    color: #e4e4e7 !important;
}
a {
    color: #38bdf8 !important;
    text-decoration: underline;
}
code {
    background: #27272a !important;
    color: #f43f5e !important;
    padding: 2px 5px;
    border-radius: 4px;
    font-family: Consolas, "JetBrains Mono", monospace;
    font-size: 9pt;
}
pre {
    background: #27272a !important;
    border: 1px solid var(--border-color);
    padding: 10px 14px;
    border-radius: 6px;
    overflow-x: auto;
    font-family: Consolas, "JetBrains Mono", monospace;
    font-size: 8.5pt;
    color: #f4f4f5 !important;
    page-break-inside: auto;
    break-inside: auto;
}
pre code {
    background: transparent !important;
    color: inherit !important;
    padding: 0;
}
table {
    border-collapse: collapse;
    width: 100%;
    margin: 12px 0;
    font-size: 8.5pt;
    page-break-inside: auto;
    break-inside: auto;
}
th, td {
    border: 1px solid var(--border-color);
    padding: 6px 10px;
    text-align: left;
}
th {
    background-color: #27272a !important;
    color: #ffffff !important;
    font-weight: 600;
}
tr:nth-child(even) {
    background-color: rgba(255, 255, 255, 0.02) !important;
}
hr {
    border: none;
    border-top: 1px solid var(--border-color);
    margin: 18px 0;
}
blockquote {
    border-left: 4px solid var(--border-color);
    margin: 10px 0;
    padding: 6px 14px;
    color: var(--text-secondary);
    background: rgba(255, 255, 255, 0.02);
}
/* GFM Alerts */
.markdown-alert {
    border-left: 4px solid #3b82f6;
    border-radius: 4px;
    padding: 10px 14px;
    margin: 14px 0;
    background: rgba(255, 255, 255, 0.03);
    page-break-inside: auto;
    break-inside: auto;
}
.markdown-alert-title {
    font-weight: 700;
    margin-bottom: 6px;
    font-size: 9.5pt;
    display: flex;
    align-items: center;
    gap: 6px;
}
.markdown-alert-content {
    font-size: 9.5pt;
    color: #e4e4e7;
}
.markdown-alert-note { border-color: #3b82f6; background: rgba(59, 130, 246, 0.1); }
.markdown-alert-note .markdown-alert-title { color: #60a5fa; }
.markdown-alert-tip { border-color: #22c55e; background: rgba(34, 197, 94, 0.1); }
.markdown-alert-tip .markdown-alert-title { color: #4ade80; }
.markdown-alert-important { border-color: #a855f7; background: rgba(168, 85, 247, 0.1); }
.markdown-alert-important .markdown-alert-title { color: #c084fc; }
.markdown-alert-warning { border-color: #eab308; background: rgba(234, 179, 8, 0.1); }
.markdown-alert-warning .markdown-alert-title { color: #facc15; }
.markdown-alert-caution { border-color: #ef4444; background: rgba(239, 68, 68, 0.1); }
.markdown-alert-caution .markdown-alert-title { color: #f87171; }

/* KaTeX Math */
.katex-display {
    margin: 10px 0;
    overflow-x: auto;
    page-break-inside: auto;
    break-inside: auto;
}
.katex {
    color: #f4f4f5 !important;
}

/* Mermaid Graphs */
.mermaid {
    display: flex;
    justify-content: center;
    background: #18181b !important;
    margin: 12px auto;
    padding: 8px;
    max-width: 100%;
    page-break-inside: auto;
    break-inside: auto;
}
.mermaid svg {
    max-width: 100% !important;
    max-height: 650px !important;
    height: auto !important;
}
</style>
"""

SIDEBAR_LIGHT_CSS = """
<style>
@page {
    size: a4 portrait;
    margin: 14mm 14mm 14mm 14mm;
}
:root {
    --bg-primary: #ffffff;
    --bg-secondary: #f8fafc;
    --text-primary: #111827;
    --text-secondary: #4b5563;
    --border-color: #cbd5e1;
    --accent: #0369a1;
}
html, body {
    background-color: #ffffff !important;
    color: #111827 !important;
    font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", "Nimbus Roman No9 L", Times, serif;
    font-size: 10pt;
    line-height: 1.5;
    padding: 0;
    margin: 0;
    text-rendering: optimizeLegibility;
    -webkit-font-smoothing: antialiased;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
}
h1, h2, h3, h4, h5, h6 {
    font-family: "Latin Modern Roman", "CMU Serif", "Computer Modern Roman", "TeX Gyre Termes", "Times New Roman", Times, serif;
    color: #0f172a !important;
    font-weight: 700;
    margin-top: 1.4em;
    margin-bottom: 0.5em;
    page-break-after: avoid;
    break-after: avoid;
}
h1 { font-size: 18pt; border-bottom: 1.5px solid #0f172a; padding-bottom: 6px; text-align: center; }
h2 { font-size: 13.5pt; font-variant: small-caps; letter-spacing: 0.04em; border-bottom: 1px solid #cbd5e1; padding-bottom: 4px; color: #0f172a !important; }
h3 { font-size: 11.5pt; font-style: italic; color: #1e293b !important; }
h4 { font-size: 10.5pt; color: #334155 !important; }
p, li {
    color: #111827 !important;
    text-align: justify;
    text-justify: inter-word;
}
a {
    color: #0369a1 !important;
    text-decoration: underline;
}
code {
    background: #f8fafc !important;
    color: #0f172a !important;
    padding: 2px 5px;
    border-radius: 3px;
    font-family: "Latin Modern Mono", "CMU Typewriter Text", "Courier New", Courier, monospace;
    font-size: 8.5pt;
    border: 0.5px solid #cbd5e1;
}
pre {
    background: #f8fafc !important;
    border: 0.75px solid #cbd5e1;
    padding: 10px 14px;
    border-radius: 4px;
    overflow-x: auto;
    font-family: "Latin Modern Mono", "CMU Typewriter Text", "Courier New", Courier, monospace;
    font-size: 8pt;
    color: #0f172a !important;
    line-height: 1.35;
    page-break-inside: auto;
    break-inside: auto;
}
pre code {
    background: transparent !important;
    color: inherit !important;
    border: none !important;
    padding: 0;
}
table {
    border-collapse: collapse;
    width: 100%;
    margin: 12px 0;
    font-size: 8.5pt;
    border-top: 1.5px solid #0f172a;
    border-bottom: 1.5px solid #0f172a;
    page-break-inside: auto;
    break-inside: auto;
}
th, td {
    padding: 6px 10px;
    text-align: left;
    vertical-align: top;
}
th {
    border-top: 1.5px solid #0f172a;
    border-bottom: 1px solid #0f172a;
    background-color: none !important;
    color: #0f172a !important;
    font-weight: 700;
    font-variant: small-caps;
    letter-spacing: 0.03em;
}
td {
    border-top: 0.5px solid #e2e8f0;
    border-bottom: 0.5px solid #e2e8f0;
}
tr:last-child td {
    border-bottom: 1.5px solid #0f172a;
}
hr {
    border: none;
    border-top: 1px solid #e5e7eb;
    margin: 18px 0;
}
blockquote {
    border-left: 4px solid #cbd5e1;
    margin: 10px 0;
    padding: 6px 14px;
    color: #4b5563;
    background: #f9fafb;
}
/* GFM Alerts (Light Mode) */
.markdown-alert {
    border-left: 4px solid #3b82f6;
    border-radius: 6px;
    padding: 10px 14px;
    margin: 14px 0;
    page-break-inside: auto;
    break-inside: auto;
}
.markdown-alert-title {
    font-weight: 700;
    margin-bottom: 6px;
    font-size: 9.5pt;
    display: flex;
    align-items: center;
    gap: 6px;
}
.markdown-alert-content {
    font-size: 9.5pt;
    color: #1f2937;
}
.markdown-alert-note { border-color: #2563eb; background: #eff6ff; }
.markdown-alert-note .markdown-alert-title { color: #1d4ed8; }
.markdown-alert-tip { border-color: #16a34a; background: #f0fdf4; }
.markdown-alert-tip .markdown-alert-title { color: #15803d; }
.markdown-alert-important { border-color: #9333ea; background: #faf5ff; }
.markdown-alert-important .markdown-alert-title { color: #7e22ce; }
.markdown-alert-warning { border-color: #ca8a04; background: #fefce8; }
.markdown-alert-warning .markdown-alert-title { color: #a16207; }
.markdown-alert-caution { border-color: #dc2626; background: #fef2f2; }
.markdown-alert-caution .markdown-alert-title { color: #b91c1c; }

/* KaTeX Math */
.katex-display {
    margin: 10px 0;
    overflow-x: auto;
    page-break-inside: auto;
    break-inside: auto;
}
.katex {
    color: #111827 !important;
}

/* Mermaid Graphs */
.mermaid {
    display: flex;
    justify-content: center;
    background: #ffffff !important;
    margin: 12px auto;
    padding: 8px;
    max-width: 100%;
    page-break-inside: auto;
    break-inside: auto;
}
.mermaid svg {
    max-width: 100% !important;
    max-height: 650px !important;
    height: auto !important;
}
</style>
"""

HTML_SIDEBAR_WRAPPER = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Document</title>
  {asset_head}
  {css}
</head>
<body>
  {body}
  <script>
    mermaid.initialize({{
      startOnLoad: false,
      theme: '{mermaid_theme}',
      themeVariables: {{
        darkMode: {is_dark},
        background: '{bg_color}',
        mainBkg: '{box_bkg}',
        textColor: '{text_color}',
        lineColor: '{line_color}',
        primaryColor: '{box_bkg}',
        primaryTextColor: '{text_color}',
        primaryBorderColor: '{border_color}',
        secondaryColor: '{border_color}',
        tertiaryColor: '{bg_color}'
      }}
    }});
    
    document.addEventListener("DOMContentLoaded", async function() {{
      renderMathInElement(document.body, {{
        delimiters: [
          {{left: "$$", right: "$$", display: true}},
          {{left: "$", right: "$", display: false}},
          {{left: "\\\\(", right: "\\\\)", display: false}},
          {{left: "\\\\[", right: "\\\\]", display: true}}
        ],
        throwOnError: false
      }});
      
      try {{
        await mermaid.run({{ querySelector: '.mermaid' }});
      }} catch (err) {{
        console.error("Mermaid render error:", err);
      }}
      window.__RENDER_COMPLETE = true;
    }});
  </script>
</body>
</html>
"""


def _asset_uri(path: Path) -> str:
    """Return a local file URI suitable for Chromium."""
    return path.resolve().as_uri()


def build_sidebar_asset_head(asset_dir: Path | None = None) -> str:
    """Build local KaTeX/Mermaid resource tags without CDN requests."""
    root = ensure_web_assets(asset_dir=asset_dir)
    katex_css = _asset_uri(root / "katex.min.css")
    katex_js = _asset_uri(root / "katex.min.js")
    auto_render = _asset_uri(root / "contrib" / "auto-render.min.js")
    mermaid_js = _asset_uri(root / "mermaid.min.js")
    return (
        f'<link rel="stylesheet" href="{katex_css}">\n'
        f'<script defer src="{katex_js}"></script>\n'
        f'<script defer src="{auto_render}"></script>\n'
        f'<script defer src="{mermaid_js}"></script>'
    )


def convert_sidebar(md_content: str, save_path: str, margin: str = "14mm", theme: str = "light") -> None:
    """Converts Markdown to PDF using Headless Chromium + KaTeX + Mermaid.js.
    Provides identical visual fidelity to the modern IDE Markdown preview sidebar.
    Supports theme='light' (default clean paper print) or theme='dark' (IDE sidebar).
    """
    chrome = find_chromium()
    if not chrome:
        raise RuntimeError("Google Chrome or Microsoft Edge executable not found on system.")

    cleaned = clean_markdown_for_sidebar(md_content)

    is_dark = theme.lower() == "dark"
    if is_dark:
        css_content = SIDEBAR_DARK_CSS
        mermaid_theme = "dark"
        bg_color = "#18181b"
        box_bkg = "#27272a"
        text_color = "#f4f4f5"
        line_color = "#718096"
        border_color = "#52525b"
    else:
        css_content = SIDEBAR_LIGHT_CSS
        mermaid_theme = "default"
        bg_color = "#ffffff"
        box_bkg = "#ffffff"
        text_color = "#111827"
        line_color = "#4b5563"
        border_color = "#374151"

    with _atomic_output_path(save_path) as temporary_output:
        with tempfile.TemporaryDirectory() as tmp:
            md_file = os.path.join(tmp, "doc.md")
            body_html_file = os.path.join(tmp, "body.html")
            final_html_file = os.path.join(tmp, "final.html")

            with open(md_file, "w", encoding="utf-8") as f:
                f.write(cleaned)

            # Render markdown to HTML fragment via pandoc
            res = _run_process([
                "pandoc", md_file,
                "-f", "markdown+raw_html+pipe_tables",
                "-t", "html5",
                "-o", body_html_file,
            ], capture_output=True, text=True)

            if res.returncode != 0:
                raise RuntimeError(f"pandoc failed:\n{res.stderr}")

            with open(body_html_file, "r", encoding="utf-8") as f:
                body_content = f.read()

            asset_head = build_sidebar_asset_head()

            full_html = HTML_SIDEBAR_WRAPPER.format(
                asset_head=asset_head,
                css=css_content,
                body=body_content,
                mermaid_theme=mermaid_theme,
                is_dark="true" if is_dark else "false",
                bg_color=bg_color,
                box_bkg=box_bkg,
                text_color=text_color,
                line_color=line_color,
                border_color=border_color,
            )

            with open(final_html_file, "w", encoding="utf-8") as f:
                f.write(full_html)

            cmd = [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--allow-file-access-from-files",
                "--virtual-time-budget=10000",
                "--run-all-compositor-stages-before-draw",
                "--no-pdf-header-footer",
                f"--print-to-pdf={temporary_output}",
                final_html_file,
            ]

            p_res = _run_process(cmd, capture_output=True, text=True, timeout=60)
            if p_res.returncode != 0:
                raise RuntimeError(f"Chromium PDF generation failed:\n{p_res.stderr.strip()}")

def convert_auto(md_content: str, save_path: str, margin: str = "0.5in", theme: str = "light"):
    """Select a renderer and fall back only when a backend is available.

    Returns the renderer that actually produced a validated PDF. Failed
    attempts are retained in the final error instead of being silently lost.
    """
    tools = check_tools()
    needed_sidebar, reason_sidebar = detect_sidebar_needed(md_content)
    needed_latex, reason_latex = detect_latex_needed(md_content)
    attempts = []

    candidates = []
    sidebar_is_required = reason_sidebar in {
        "Mermaid flowchart/diagram",
        "GFM alert box (> [!TIP])",
    }
    if needed_sidebar:
        candidates.append(("sidebar", bool(tools.get("pandoc") and tools.get("chromium"))))
    if needed_latex:
        candidates.append(("latex", bool(tools.get("pandoc") and tools.get("pdflatex"))))
    if not sidebar_is_required:
        candidates.append(("simple", bool(tools.get("pandoc") and tools.get("wkhtmltopdf"))))

    # Keep the candidate order stable while avoiding duplicate backends.
    seen = set()
    for backend, available in candidates:
        if backend in seen:
            continue
        seen.add(backend)
        if not available:
            attempts.append(f"{backend}: skipped (required tools unavailable)")
            continue
        try:
            if backend == "sidebar":
                convert_sidebar(md_content, save_path, margin=margin, theme=theme)
            elif backend == "latex":
                convert_latex(md_content, save_path, margin=margin)
            else:
                convert_simple(md_content, save_path, margin=margin)
            validate_pdf_output(save_path)
            return backend
        except Exception as exc:
            attempts.append(f"{backend}: {type(exc).__name__}: {exc}")
            if sidebar_is_required and backend == "sidebar":
                attempts.append("auto: specialized Sidebar features cannot be safely downgraded")
                break

    context = []
    if reason_sidebar:
        context.append(f"sidebar feature detected: {reason_sidebar}")
    if reason_latex:
        context.append(f"LaTeX feature detected: {reason_latex}")
    details = "\n".join(attempts) if attempts else "No renderer was eligible."
    prefix = "; ".join(context)
    if prefix:
        prefix += "\n"
    raise RuntimeError(f"No renderer produced a valid PDF. {prefix}Attempts:\n{details}")



