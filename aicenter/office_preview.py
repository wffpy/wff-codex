"""Turn workspace office files into HTML the chat page can show."""

from __future__ import annotations

import html
import io
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from xml.etree import ElementTree

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_MAX_ROWS = 200
_MAX_COLUMNS = 40


def render_office_html(path: Path) -> str | None:
    suffix = path.suffix.lower()
    data = path.read_bytes()
    if suffix == ".docx":
        return _docx_html(data)
    if suffix == ".xlsx":
        return _xlsx_html(data)
    if suffix == ".pptx":
        return _pptx_html(data)
    if suffix in {".doc", ".xls", ".ppt"}:
        return _soffice_html(path)
    return None


def _docx_html(data: bytes) -> str | None:
    xml = _zip_xml(data, "word/document.xml")
    if xml is None:
        return None
    body = xml.find(f"{_W}body")
    if body is None:
        return None
    parts: list[str] = []
    for child in body:
        if child.tag == f"{_W}p":
            parts.append(f"<p>{_word_paragraph(child)}</p>")
        elif child.tag == f"{_W}tbl":
            parts.append(_word_table(child))
    return "".join(parts) or "<p></p>"


def _word_paragraph(paragraph: ElementTree.Element) -> str:
    pieces: list[str] = []
    for node in paragraph.iter(f"{_W}t"):
        pieces.append(html.escape(node.text or ""))
    return "".join(pieces)


def _word_table(table: ElementTree.Element) -> str:
    rows = []
    for row in table.findall(f"{_W}tr"):
        cells = []
        for cell in row.findall(f"{_W}tc"):
            text = " ".join(_word_paragraph(paragraph) for paragraph in cell.findall(f"{_W}p"))
            cells.append(f"<td>{text}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"


def _xlsx_html(data: bytes) -> str | None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None
    strings = _shared_strings(archive)
    sheets = [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")]
    if not sheets:
        return None
    parts: list[str] = []
    truncated = False
    for name in sorted(sheets):
        root = ElementTree.fromstring(archive.read(name))
        rows, cut = _sheet_rows(root, strings)
        truncated = truncated or cut
        title = html.escape(Path(name).stem)
        parts.append(f"<h2>{title}</h2><table>{''.join(rows)}</table>")
    if truncated:
        parts.append(f"<p>只显示前 {_MAX_ROWS} 行、{_MAX_COLUMNS} 列。</p>")
    return "".join(parts)


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        return []
    root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
    values = []
    for item in root:
        values.append("".join(node.text or "" for node in item.iter() if node.tag.endswith("}t") or node.tag == "t"))
    return values


def _sheet_rows(root: ElementTree.Element, strings: list[str]) -> tuple[list[str], bool]:
    rows: list[str] = []
    truncated = False
    for row in root.iter():
        if not row.tag.endswith("}row"):
            continue
        if len(rows) >= _MAX_ROWS:
            truncated = True
            break
        cells = []
        for cell in row:
            if not cell.tag.endswith("}c"):
                continue
            if len(cells) >= _MAX_COLUMNS:
                truncated = True
                break
            cells.append(f"<td>{html.escape(_cell_text(cell, strings))}</td>")
        if cells:
            rows.append("<tr>" + "".join(cells) + "</tr>")
    return rows, truncated


def _cell_text(cell: ElementTree.Element, strings: list[str]) -> str:
    kind = cell.attrib.get("t")
    if kind == "inlineStr":
        return "".join(node.text or "" for node in cell.iter() if node.tag.endswith("}t") or node.tag == "t")
    value = next((node.text or "" for node in cell if node.tag.endswith("}v")), "")
    if kind == "s" and value.isdigit():
        index = int(value)
        return strings[index] if index < len(strings) else value
    if kind == "b":
        return "TRUE" if value == "1" else "FALSE"
    return value


def _pptx_html(data: bytes) -> str | None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return None
    slides = sorted(name for name in archive.namelist() if name.startswith("ppt/slides/slide") and name.endswith(".xml"))
    if not slides:
        return None
    parts = []
    for index, name in enumerate(slides, start=1):
        root = ElementTree.fromstring(archive.read(name))
        lines = [html.escape(node.text) for node in root.iter(f"{_A}t") if node.text]
        parts.append(f"<h2>第 {index} 页</h2><p>{'<br>'.join(lines)}</p>")
    return "".join(parts)


def _zip_xml(data: bytes, name: str) -> ElementTree.Element | None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
        if name not in archive.namelist():
            return None
        return ElementTree.fromstring(archive.read(name))
    except (zipfile.BadZipFile, ElementTree.ParseError):
        return None


def _soffice_html(path: Path) -> str | None:
    binary = shutil.which("soffice") or shutil.which("libreoffice")
    if not binary:
        return None
    with tempfile.TemporaryDirectory() as directory:
        completed = subprocess.run(
            [binary, "--headless", "--convert-to", "html", "--outdir", directory, str(path)],
            check=False, capture_output=True, timeout=40,
        )
        if completed.returncode != 0:
            return None
        pages = list(Path(directory).glob("*.html"))
        if not pages:
            return None
        return pages[0].read_text(encoding="utf-8", errors="replace")
