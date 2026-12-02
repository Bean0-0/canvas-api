"""Plain text from course files (PDF, Word, PowerPoint, Excel, text and code), for agents that can't
download the bytes themselves."""

import html
import io
import re
import zipfile

from .canvas import html_to_text

TEXT_EXTENSIONS = {
    "txt", "md", "csv", "tsv", "json", "xml", "yaml", "yml", "tex", "bib", "log", "rtf", "srt", "vtt",
    "py", "ipynb", "java", "c", "h", "cpp", "hpp", "cc", "cs", "js", "ts", "jsx", "tsx", "go", "rs", "rb",
    "php", "swift", "kt", "m", "r", "sql", "sh", "bat", "ps1", "asm", "s", "v", "sv", "vhd", "vhdl",
    "html", "htm", "css", "ini", "cfg", "toml", "mat", "lisp", "scm", "hs", "ml", "pl", "lua", "f90",
}


def extension(name: str | None) -> str:
    return name.rsplit(".", 1)[-1].lower() if name and "." in name else ""


def extract_text(name: str | None, content_type: str | None, data: bytes) -> str | None:
    """Readable text, or None when the format isn't supported (images, video, archives...)."""
    ext = extension(name)
    content_type = (content_type or "").lower()
    if ext == "pdf" or content_type == "application/pdf":
        return _pdf(data)
    if ext in ("docx", "docm"):
        return _office(data, r"word/document\.xml", "w")
    if ext in ("pptx", "pptm"):
        return _office(data, r"ppt/slides/slide(\d+)\.xml", "a", heading="Slide")
    if ext in ("xlsx", "xlsm"):
        return _xlsx(data)
    if ext in ("html", "htm") or content_type == "text/html":
        return html_to_text(data.decode("utf-8", errors="replace"))
    if ext in TEXT_EXTENSIONS or content_type.startswith("text/") or content_type.endswith(("json", "xml")):
        return data.decode("utf-8", errors="replace")
    return None


def _pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = []
    for number, page in enumerate(reader.pages, 1):
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # a damaged page shouldn't lose the rest
            text = f"[page could not be read: {exc}]"
        pages.append(f"--- Page {number} ---\n{text.strip()}")
    text = "\n\n".join(pages)
    if not re.search(r"\w", re.sub(r"--- Page \d+ ---", "", text)):
        return text + "\n\n[No text layer: this PDF is probably scanned images.]"
    return text


def _office(data: bytes, part: str, ns: str, heading: str | None = None) -> str:
    """Text runs (<w:t>, <a:t>) from Word or PowerPoint XML, one line per paragraph."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        parts = []
        for info in zf.infolist():
            m = re.fullmatch(part, info.filename)
            if m:
                parts.append((int(m.group(1)) if m.groups() else 0, info.filename))
        out = []
        for number, filename in sorted(parts):
            xml = zf.read(filename).decode("utf-8", errors="replace")
            xml = re.sub(rf"</{ns}:p>", "\n", xml)
            xml = re.sub(rf"<{ns}:(tab|br)\b[^>]*/>", " ", xml)
            runs = re.findall(rf"<{ns}:t(?:\s[^>]*)?>([^<]*)</{ns}:t>|(\n)", xml)
            text = "".join(t or nl for t, nl in runs)
            text = html.unescape(re.sub(r"\n\s*\n+", "\n", text)).strip()
            out.append(f"--- {heading} {number} ---\n{text}" if heading else text)
        return "\n\n".join(out)


def _xlsx(data: bytes) -> str:
    """Each sheet as tab-separated rows (values only, formulas show their cached result)."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            xml = zf.read("xl/sharedStrings.xml").decode("utf-8", errors="replace")
            for si in re.findall(r"<si>(.*?)</si>", xml, re.S):
                shared.append(html.unescape("".join(re.findall(r"<t(?:\s[^>]*)?>([^<]*)</t>", si))))
        titles = re.findall(r'<sheet [^>]*name="([^"]*)"', zf.read("xl/workbook.xml").decode(errors="replace")) \
            if "xl/workbook.xml" in names else []
        sheets = sorted((int(m.group(1)), n) for n in names
                        if (m := re.fullmatch(r"xl/worksheets/sheet(\d+)\.xml", n)))
        out = []
        for number, filename in sheets:
            xml = zf.read(filename).decode("utf-8", errors="replace")
            rows = []
            for row in re.findall(r"<row\b[^>]*>(.*?)</row>", xml, re.S):
                cells = []
                for attrs, inner in re.findall(r"<c\b([^>]*)>(.*?)</c>", row, re.S):
                    value = re.search(r"<v>([^<]*)</v>", inner)
                    inline = re.findall(r"<t(?:\s[^>]*)?>([^<]*)</t>", inner)
                    if 't="s"' in attrs and value:
                        index = int(value.group(1))
                        cells.append(shared[index] if index < len(shared) else "")
                    elif inline:
                        cells.append(html.unescape("".join(inline)))
                    else:
                        cells.append(html.unescape(value.group(1)) if value else "")
                rows.append("\t".join(cells).rstrip("\t"))
            title = titles[number - 1] if number - 1 < len(titles) else f"Sheet {number}"
            out.append(f"--- {html.unescape(title)} ---\n" + "\n".join(rows).strip())
        return "\n\n".join(out)
