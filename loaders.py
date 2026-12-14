"""
Document loaders.

Thin, self-contained replacements for the langchain-community loaders this
service used to depend on (langchain-community has been sunset). Each loader
exposes ``load() -> list[Document]`` and produces the same content/metadata
shape as its langchain-community predecessor.
"""

from __future__ import annotations

import csv
import logging
import os
import re
import subprocess
import threading
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from langchain_core.documents import Document

log = logging.getLogger("openwebui-loaders")


# ---------------------------------------------------------------------------
# Errors reported to the client with a specific HTTP status
# ---------------------------------------------------------------------------
class UnsupportedFileError(Exception):
    """The file type cannot be converted to text (HTTP 415)."""


class EncryptedFileError(Exception):
    """The file is password-protected (HTTP 422)."""


# ---------------------------------------------------------------------------
# File inspection
# ---------------------------------------------------------------------------
def looks_like_text(file_path: str, sample_size: int = 65536) -> bool:
    """Heuristic: True if the file is text (any common encoding), False if binary."""
    with open(file_path, "rb") as f:
        data = f.read(sample_size)
    if not data:
        return True
    if data.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")):  # UTF-8/16 BOM
        return True
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        if e.start >= len(data) - 3:  # multi-byte char cut off at the sample boundary
            return True
    # Legacy 8-bit encodings (cp1252, latin-1, ...): text has almost no control bytes
    control = sum(1 for b in data if b < 32 and b not in (9, 10, 12, 13, 27))
    return control / len(data) < 0.01


_OFFICE_EXT = {"doc", "docx", "docm", "dot", "dotx", "xls", "xlsx", "xlsm", "xlsb",
               "ppt", "pptx", "pptm", "pps", "ppsx", "potx", "xltx"}
_ODF_EXT = {"odt", "ods", "odp", "odg", "ott"}


def check_not_encrypted(file_path: str, file_ext: str) -> None:
    """Raise EncryptedFileError for password-protected Office / OpenDocument files.
    (PDFs are checked in PDFLoader, which can still open owner-password-only PDFs.)"""
    if file_ext in _OFFICE_EXT:
        import msoffcrypto
        import olefile

        # Encrypted OOXML (.docx/.xlsx/.pptx) is wrapped in an OLE container,
        # so only OLE files can be encrypted.
        if not olefile.isOleFile(file_path):
            return
        try:
            with open(file_path, "rb") as f:
                encrypted = msoffcrypto.OfficeFile(f).is_encrypted()
        except Exception:
            return  # not an Office file msoffcrypto understands; let the loader decide
        if encrypted:
            raise EncryptedFileError("File is password-protected")

    elif file_ext in _ODF_EXT and zipfile.is_zipfile(file_path):
        with zipfile.ZipFile(file_path) as zf:
            try:
                manifest = zf.read("META-INF/manifest.xml")
            except KeyError:
                return
        if b"encryption-data" in manifest:
            raise EncryptedFileError("File is password-protected")


# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------
def _read_text(file_path: str) -> str:
    """Read a text file as UTF-8, falling back to chardet-detected encodings."""
    with open(file_path, "rb") as f:
        raw = f.read()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass

    from charset_normalizer import from_bytes

    matches = from_bytes(raw)
    best = matches.best()
    if best is None:
        return raw.decode("cp1252", errors="replace")
    # Short single-byte texts often score equally for several code pages
    # (e.g. cp1250 vs cp1252, which differ on à/ŕ). Prefer Windows-1252, the
    # common Western European encoding, when it scores at least as well.
    for m in matches:
        if m.encoding == "cp1252" and m.chaos <= best.chaos and m.coherence >= best.coherence:
            return str(m)
    return str(best)


def _open_text(file_path: str):
    """Return an in-memory text stream for a file, with encoding autodetection."""
    import io

    return io.StringIO(_read_text(file_path), newline="")


# ---------------------------------------------------------------------------
# Plain text / Markdown / source code
# ---------------------------------------------------------------------------
class TextLoader:
    def __init__(self, file_path: str):
        self.file_path = file_path

    def load(self) -> list[Document]:
        return [Document(page_content=_read_text(self.file_path), metadata={"source": self.file_path})]


# ---------------------------------------------------------------------------
# CSV — one document per row, "column: value" lines
# ---------------------------------------------------------------------------
class CSVLoader:
    def __init__(self, file_path: str):
        self.file_path = file_path

    @staticmethod
    def _fmt(v: Any) -> Any:
        if isinstance(v, str):
            return v.strip()
        if isinstance(v, list):
            return ",".join(s.strip() for s in v)
        return v

    def load(self) -> list[Document]:
        docs = []
        with _open_text(self.file_path) as f:
            # Excel writes ";" in German/Swiss locales: take the separator the header uses most
            header = re.sub(r'"[^"]*"', "", f.readline())
            f.seek(0)
            delimiter = max(",;\t|", key=header.count)
            for i, row in enumerate(csv.DictReader(f, delimiter=delimiter)):
                content = "\n".join(
                    f"{k.strip() if k is not None else k}: {self._fmt(v)}"
                    for k, v in row.items()
                )
                docs.append(Document(page_content=content, metadata={"source": self.file_path, "row": i}))
        return docs


# ---------------------------------------------------------------------------
# Pandoc (DOCX, HTML) — Markdown with headings, lists and tables
# ---------------------------------------------------------------------------
_PANDOC_FILTER = str(Path(__file__).with_name("pandoc_markdown.lua"))
# A hostile or broken file can make Pandoc run endlessly and take gigabytes of memory
PANDOC_MEMORY_MB = int(os.getenv("PANDOC_MEMORY_MB", "192"))
PANDOC_TIMEOUT = float(os.getenv("PANDOC_TIMEOUT", "60"))
_pandoc_slot = threading.Lock()  # one at a time, so that the memory limit holds for the whole container


def _pandoc(fmt: str, data: bytes) -> str:
    """Convert a document to Markdown; the sandbox keeps documents from reading files or URLs."""
    import pypandoc

    command = [
        pypandoc.get_pandoc_path(), "+RTS", f"-M{PANDOC_MEMORY_MB}m", "-RTS",
        f"--from={fmt}", "--to=gfm-raw_html", "--sandbox", "--wrap=none", f"--lua-filter={_PANDOC_FILTER}",
    ]
    with _pandoc_slot:
        result = subprocess.run(  # kills Pandoc when the time is up
            command, input=data, capture_output=True, timeout=PANDOC_TIMEOUT,
        )
    if result.returncode:
        raise RuntimeError(f"Pandoc: {result.stderr.decode('utf-8', 'replace').strip()[:300]}")
    text = result.stdout.decode("utf-8")
    lines = []
    for line in text.replace("\r\n", "\n").replace("\u00ad", "").replace("&nbsp;", " ").split("\n"):
        if line.lstrip().startswith("|"):  # Pandoc pads table cells to equal width
            line = re.sub(r"-{4,}", "---", re.sub(r"(?<=\S) {2,}", " ", line))
        lines.append(line)
    if "[TABLE]" in (line.strip() for line in lines):
        raise ValueError("Pandoc could not write a table as Markdown")  # use the fallback, do not lose it
    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------
class HTMLLoader:
    def __init__(self, file_path: str):
        self.file_path = file_path

    def load(self) -> list[Document]:
        from bs4 import BeautifulSoup

        with open(self.file_path, "rb") as f:
            soup = BeautifulSoup(f.read(), "lxml")  # bs4 detects the charset
        title = str(soup.title.string) if soup.title and soup.title.string else ""
        return [
            Document(
                page_content=_pandoc("html", str(soup).encode("utf-8")),
                metadata={"source": self.file_path, "title": title},
            )
        ]


# ---------------------------------------------------------------------------
# PDF — text from PDFium; metadata, passwords and images from pypdf
# ---------------------------------------------------------------------------
_pdfium_lock = threading.Lock()  # PDFium is not thread-safe


class PDFLoader:
    PAGES_DELIMITER = "\n\f"

    def __init__(self, file_path: str, extract_images: bool = False, mode: str = "single"):
        self.file_path = file_path
        self.extract_images = extract_images
        self.mode = mode
        self._ocr = None

    @staticmethod
    def _clean_metadata(meta: dict) -> dict:
        out: dict[str, Any] = {}
        for k, v in meta.items():
            if not isinstance(v, (str, int)):
                v = str(v)
            k = k.lstrip("/").lower()
            if k in ("creationdate", "moddate"):
                try:
                    v = datetime.strptime(v.replace("'", ""), "D:%Y%m%d%H%M%S%z").isoformat("T")
                except ValueError:
                    pass
            out[k] = v.strip() if isinstance(v, str) else v
        return out

    @staticmethod
    def _clean_text(text: str) -> str:
        """PDFium writes U+0002 for a hyphen at a line end: join the word ("Infla|tion"),
        but keep the hyphen in "SNB-Leitzins", "Covid-19" and "Hypothekar- und"."""
        text = text.replace("\r\n", "\n").replace("\u00ad", "")  # soft hyphens are invisible
        text = re.sub(r"\x02(?=(?:und|oder|bzw|sowie|and|or)\b)", "- ", text)
        return re.sub(r"\x02(?=[a-zäöüß])", "", text).replace("\x02", "-")

    def _page_texts(self) -> list[str]:
        import pypdfium2

        with _pdfium_lock:
            pdf = pypdfium2.PdfDocument(self.file_path)
            try:
                texts = []
                for page in pdf:
                    textpage = page.get_textpage()
                    texts.append(self._clean_text(textpage.get_text_bounded()))
                    textpage.close()
                    page.close()
                return texts
            finally:
                pdf.close()

    def _image_text(self, page) -> str:
        if not self.extract_images:
            return ""
        if self._ocr is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
            except ImportError:
                log.warning("PDF_EXTRACT_IMAGES=true but rapidocr-onnxruntime is not installed")
                self.extract_images = False
                return ""
            self._ocr = RapidOCR()

        texts = []
        for img in page.images:
            try:
                result, _ = self._ocr(img.data)
            except Exception:
                continue
            if result:
                texts.append("\n".join(r[1] for r in result))
        return "\n\n" + "\n".join(texts) + "\n\n" if texts else ""

    def load(self) -> list[Document]:
        import pypdf

        reader = pypdf.PdfReader(self.file_path)
        if reader.is_encrypted:
            # Many PDFs only have an owner password (restricting printing/copying)
            # and open with an empty user password.
            try:
                ok = reader.decrypt("") != pypdf.PasswordType.NOT_DECRYPTED
            except Exception:
                ok = False
            if not ok:
                raise EncryptedFileError("PDF is password-protected")
        meta = self._clean_metadata(
            {"producer": "PyPDF", "creator": "PyPDF", "creationdate": ""}
            | dict(reader.metadata or {})
        ) | {"source": self.file_path, "total_pages": len(reader.pages)}

        try:
            page_texts = self._page_texts()
        except Exception as e:
            log.warning("PDFium failed (%s: %s); using pypdf", type(e).__name__, e)
            page_texts = []
        if len(page_texts) != len(reader.pages):
            page_texts = []

        docs, texts = [], []
        for i, page in enumerate(reader.pages):
            text = ((page_texts[i] if page_texts else page.extract_text()) + self._image_text(page)).strip()
            if self.mode == "page":
                docs.append(
                    Document(
                        page_content=text,
                        metadata=meta | {"page": i, "page_label": reader.page_labels[i]},
                    )
                )
            else:
                texts.append(text)

        if self.mode != "page":
            docs.append(Document(page_content=self.PAGES_DELIMITER.join(texts), metadata=meta))
        return docs


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------
class DocxLoader:
    def __init__(self, file_path: str):
        self.file_path = file_path

    @staticmethod
    def _name(el) -> str:
        return el.tag.rsplit("}", 1)[-1] if isinstance(el.tag, str) else ""

    def _text(self, el) -> str:
        return " ".join("".join(
            (t.text or "") if self._name(t) == "t" else " " for t in el.iter() if self._name(t) in ("t", "tab", "br", "p")
        ).split())

    def _expose_text(self, root) -> None:
        """Rewrite what Pandoc would silently drop into normal paragraphs and runs."""
        for el in [e for e in root.iter() if self._name(e) == "AlternateContent"]:
            for fallback in [e for e in el if self._name(e) == "Fallback"]:  # a copy for old Word versions
                if any(self._name(e) == "Choice" for e in el):
                    el.remove(fallback)
        # Pandoc replaces a paragraph by the text box anchored in it: put the box's text behind the paragraph
        for box in [e for e in root.iter() if self._name(e) == "txbxContent"]:
            paragraph = next((p for p in box.iterancestors() if self._name(p) == "p"), None)
            if paragraph is not None:
                for child in reversed(list(box)):
                    paragraph.addnext(child)
        for el in [e for e in root.iter() if self._name(e) in ("drawing", "pict", "object")]:
            if any(self._name(e) == "txbxContent" for e in el.iter()):
                el.getparent().remove(el)
        # Fields (mail merge, document properties) and custom XML only wrap the visible content
        for el in [e for e in root.iter() if self._name(e) in ("fldSimple", "customXml")]:
            for child in list(el):
                if not self._name(child).endswith("Pr"):
                    el.addprevious(child)
            el.getparent().remove(el)

    def load(self) -> list[Document]:
        import io

        from lxml import etree

        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        edges, buf = {"header": [], "footer": []}, io.BytesIO()
        with zipfile.ZipFile(self.file_path) as zf, zipfile.ZipFile(buf, "w") as out:
            for item in zf.infolist():
                data = zf.read(item)
                if re.fullmatch(r"word/document\d*\.xml", item.filename):
                    root = etree.fromstring(data, parser)
                    self._expose_text(root)
                    paragraphs = [self._text(p) for p in root.iter() if self._name(p) == "p"]
                    data = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
                elif item.filename == "word/styles.xml":
                    # Pandoc moves these styles into metadata and keeps only one paragraph of each
                    data = re.sub(rb'(<w:name w:val=")Title"', rb'\1heading 1"', data)
                    data = re.sub(rb'(<w:name w:val=")(Subtitle|Author|Date|Abstract)"', rb'\1Text \2"', data)
                elif m := re.fullmatch(r"word/(header|footer)\d*\.xml", item.filename):  # skipped by Pandoc
                    text = self._text(etree.fromstring(data, parser))
                    if text and text not in edges[m[1]]:
                        edges[m[1]].append(text)
                elif item.filename.startswith("word/media/"):
                    continue
                out.writestr(item.filename, data)
        body = _pandoc("docx", buf.getvalue())

        # Last check: add paragraphs of which most words are missing
        words = lambda t: re.findall(r"\w+", t.lower())
        known = set(words(body)) | set(words(re.sub(r"[*~\\]|\[\^\d+\]", "", body)))
        lost = [p for p in paragraphs if sum(w not in known for w in words(p)) * 2 > len(words(p))]
        if lost:
            log.warning("%d paragraph(s) missing in Pandoc's output were added at the end", len(lost))
        content = "\n\n".join([*edges["header"], body, *dict.fromkeys(lost), *edges["footer"]]).strip()
        return [Document(page_content=content, metadata={"source": self.file_path})]


class PlainDocxLoader:
    """Text only, without headings and tables: the light fallback for files Pandoc cannot convert."""

    def __init__(self, file_path: str):
        self.file_path = file_path

    def load(self) -> list[Document]:
        import docx2txt

        return [Document(page_content=docx2txt.process(self.file_path), metadata={"source": self.file_path})]


# ---------------------------------------------------------------------------
# Outlook .msg
# ---------------------------------------------------------------------------
class OutlookMessageLoader:
    def __init__(self, file_path: str):
        self.file_path = file_path

    def load(self) -> list[Document]:
        import extract_msg

        msg = extract_msg.Message(self.file_path)
        try:
            return [
                Document(
                    page_content=msg.body or "",
                    metadata={
                        "source": self.file_path,
                        "subject": msg.subject,
                        "sender": msg.sender,
                        "date": str(msg.date) if msg.date else None,
                    },
                )
            ]
        finally:
            msg.close()


# ---------------------------------------------------------------------------
# unstructured-based formats (single mode: all elements joined by blank lines)
# ---------------------------------------------------------------------------
class UnstructuredLoader:
    def __init__(self, file_path: str, partition: Callable[..., list]):
        self.file_path = file_path
        self.partition = partition

    def load(self) -> list[Document]:
        elements = self.partition(filename=self.file_path)
        text = "\n\n".join(str(el) for el in elements)
        return [Document(page_content=text, metadata={"source": self.file_path})]


def unstructured_loader(file_path: str, kind: str) -> UnstructuredLoader:
    """Create an unstructured-based loader; partition modules are imported lazily."""
    import importlib

    module = importlib.import_module(f"unstructured.partition.{kind}")
    return UnstructuredLoader(file_path, getattr(module, f"partition_{kind}"))


# ---------------------------------------------------------------------------
# PPTX / XLSX — Markdown that keeps slides, tables, charts and notes apart
# ---------------------------------------------------------------------------
def _md_table(rows: list[list[str]], repeat_header: int = 0) -> list[str]:
    """Markdown table lines. With repeat_header the header row is written again every
    N rows, so that each chunk of a long table still says what its columns are."""
    if not rows:
        return []
    line = lambda r: "| " + " | ".join(" ".join(str(c).split()).replace("|", "\\|") for c in r) + " |"
    rule = "|" + " --- |" * len(rows[0])
    out = [line(rows[0]), rule]
    for i, row in enumerate(rows[1:]):
        if repeat_header and i and i % repeat_header == 0:
            out += ["", line(rows[0]), rule]
        out.append(line(row))
    return out


class WithFallback:
    """Use ``primary``; if it cannot read the file, use the loader ``fallback`` creates."""

    def __init__(self, primary, fallback: Callable[[], Any]):
        self.primary, self.fallback = primary, fallback

    def load(self) -> list[Document]:
        try:
            return self.primary.load()
        except Exception as e:
            log.warning("%s failed (%s: %s); using the generic loader", type(self.primary).__name__, type(e).__name__, e)
            return self.fallback().load()


class PptxLoader:
    _TEMPLATE = b"presentationml.template.main+xml"
    _SHOW = b"presentationml.slideshow.main+xml"
    _MACRO = b"application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml"
    _DECK = b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"

    def __init__(self, file_path: str):
        self.file_path = file_path

    def _open(self):
        """python-pptx accepts .pptx only; templates, shows and macro decks differ in one content type."""
        import io

        from pptx import Presentation

        with zipfile.ZipFile(self.file_path) as zf:
            types = zf.read("[Content_Types].xml")
            if not any(t in types for t in (self._TEMPLATE, self._SHOW, self._MACRO)):
                return Presentation(self.file_path)
            types = types.replace(self._MACRO, self._DECK)
            for t in (self._TEMPLATE, self._SHOW):
                types = types.replace(t, b"presentationml.presentation.main+xml")
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as out:
                for item in zf.infolist():
                    out.writestr(item, types if item.filename == "[Content_Types].xml" else zf.read(item))
        return Presentation(buf)

    @staticmethod
    def _chart(chart) -> list[str]:
        title = chart.chart_title.text_frame.text if chart.has_title and chart.chart_title.has_text_frame else ""
        try:
            plot = chart.plots[0]
            labels = [str(c) for c in plot.categories]
            series = [(s.name, list(s.values)) for p in chart.plots for s in p.series]
            rows = [["", *(n or "" for n, _ in series)]]
            for i in range(max([len(labels)] + [len(v) for _, v in series])):
                cell = lambda v: "" if i >= len(v) or v[i] is None else f"{v[i]:g}"
                rows.append([labels[i] if i < len(labels) else "", *(cell(v) for _, v in series)])
            body = _md_table(rows)
        except Exception:
            body = ["(chart data not readable)"]
        return ["", f"Chart: {title}".rstrip(": "), "", *body, ""]

    def _shapes(self, shapes, title) -> list[str]:
        out: list[str] = []
        # In drawing order, which is also the reading order PowerPoint gives to screen readers.
        # Sorting by position would tear cards and columns apart.
        for shape in shapes:
            if title is not None and shape.shape_id == title.shape_id:
                continue
            if shape.shape_type == 6:  # group
                out += self._shapes(shape.shapes, title)
            elif getattr(shape, "has_chart", False):
                out += self._chart(shape.chart)
            elif getattr(shape, "has_table", False):
                out += ["", *_md_table([[c.text for c in r.cells] for r in shape.table.rows]), ""]
            elif shape._element.tag.endswith("}pic"):
                alt = " ".join((shape._element._nvXxPr.cNvPr.get("descr") or "").split())
                if alt and not re.fullmatch(r"\S+\.(png|jpe?g|gif|svg|emf|wmf|bmp|tiff?)", alt, re.I):
                    out.append(f"[Image: {alt}]")
            elif getattr(shape, "has_text_frame", False):
                if shape.is_placeholder and "SLIDE_NUMBER" in str(shape.placeholder_format.type):
                    continue
                paras = [(p.level, " ".join(p.text.split())) for p in shape.text_frame.paragraphs]
                paras = [(lvl, t) for lvl, t in paras if t]
                if len(paras) > 1:
                    out += [f"{'  ' * lvl}- {t}" for lvl, t in paras]
                else:
                    out += [t for _, t in paras]
        return out

    def load(self) -> list[Document]:
        prs = self._open()
        parts = []
        for n, slide in enumerate(prs.slides, 1):
            title = slide.shapes.title or next(
                (s for s in slide.placeholders if str(s.placeholder_format.type).split(" ")[0] in ("TITLE", "CENTER_TITLE")), None
            )
            name = " ".join(title.text_frame.text.split()) if title is not None else ""
            lines = [f"## Slide {n}: {name}".rstrip(": "), "", *self._shapes(slide.shapes, title)]
            notes = slide.notes_slide.notes_text_frame if slide.has_notes_slide else None
            if notes is not None and notes.text.strip():
                lines += ["", f"Notes: {notes.text.strip()}"]
            parts.append("\n".join(lines).strip())
        return [Document(page_content="\n\n".join(parts), metadata={"source": self.file_path, "total_slides": len(parts)})]


class XlsxLoader:
    REPEAT_HEADER = 40

    def __init__(self, file_path: str):
        self.file_path = file_path

    @staticmethod
    def _fmt(value: Any, number_format: str) -> str:
        if value is None:
            return ""
        if isinstance(value, bool):
            return str(value).upper()
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d" if not (value.hour or value.minute or value.second) else "%Y-%m-%d %H:%M")
        if isinstance(value, (int, float)):
            if "%" in (number_format or ""):
                return f"{value * 100:.2f}".rstrip("0").rstrip(".") + "%"
            if isinstance(value, float):
                return f"{value:.4f}".rstrip("0").rstrip(".") if abs(value) >= 0.001 or value == 0 else f"{value:g}"
        return str(value)

    def _sheet(self, ws, formulas) -> list[list[str]]:
        rows = []
        other = iter(formulas.iter_rows()) if formulas is not None else None
        for cells in ws.iter_rows():
            twins = next(other, ()) if other is not None else ()
            row = [self._fmt(c.value, getattr(c, "number_format", "")) for c in cells]
            for i, t in enumerate(twins):  # never calculated (written by a script): show the formula
                if i < len(row) and not row[i] and t.value is not None:
                    row[i] = str(getattr(t.value, "text", t.value))
            while row and not row[-1].strip():
                row.pop()
            rows.append(row)
        width = max(map(len, rows), default=0)
        rows = [r + [""] * (width - len(r)) for r in rows]
        used = [j for j in range(width) if any(r[j].strip() for r in rows)]
        return [[r[j] for j in used] for r in rows]

    def load(self) -> list[Document]:
        from openpyxl import load_workbook

        values = load_workbook(self.file_path, data_only=True, read_only=True)
        formulas = None
        try:
            with zipfile.ZipFile(self.file_path) as zf:
                sheets = [n for n in zf.namelist() if n.startswith("xl/worksheets/") and n.endswith(".xml")]
                if any(b"</f><v></v>" in (x := zf.read(n)) or b"</f><v/>" in x or b"</f></c>" in x for n in sheets):
                    formulas = load_workbook(self.file_path, read_only=True)
            parts = []
            for ws in values.worksheets:
                twin = formulas[ws.title] if formulas is not None else None
                for s in (ws, twin):
                    if s is not None:
                        s.reset_dimensions()  # the stored size is often wrong
                # Blank rows separate blocks (title, key figures, tables)
                blocks, block = [], []
                for row in [*self._sheet(ws, twin), []]:
                    if any(c.strip() for c in row):
                        block.append(row)
                    elif block:
                        blocks.append(block)
                        block = []
                hidden = " (hidden)" if ws.sheet_state != "visible" else ""
                lines = [f"## Sheet: {ws.title}{hidden}"]
                for b in blocks:
                    keep = [j for j in range(len(b[0])) if any(r[j].strip() for r in b)]
                    b = [[r[j] for j in keep] for r in b]
                    if len(keep) == 1 or len(b) == 1:
                        lines += ["", *(" | ".join(c for c in r if c.strip()) for r in b)]
                    else:
                        lines += ["", *_md_table(b, self.REPEAT_HEADER)]
                if blocks:
                    parts.append("\n".join(lines))
        finally:
            values.close()
            if formulas is not None:
                formulas.close()
        return [Document(page_content="\n\n".join(parts), metadata={"source": self.file_path})]


# ---------------------------------------------------------------------------
# MindManager (.mmap)
# ---------------------------------------------------------------------------
class MindManagerLoader:
    """
    Loads MindManager maps as written by MindManager 6 through the current
    release (MindManager 26 for Windows/Mac, Web, Teams): .mmap maps and .mmat
    templates are ZIP archives whose Document.xml holds the map in the ``ap:``
    schema (http://schemas.mindjet.com/MindManager/Application/2003); .xmmap
    is the same XML stored uncompressed.

    The map is rendered as an indented Markdown outline: the central topic,
    subtopics, floating topics, callouts, hyperlinks, notes, text labels and
    task info, followed by a list of relationships between topics.
    Topics stored in containers this loader does not know (e.g. added by a
    future MindManager version) are still listed under "Other topics".
    Pre-v6 binary .mmap files (MindManager 2002/X5) are not supported.
    """

    # Topic containers, in the order they are rendered
    _CONTAINERS = (("SubTopics", ""), ("Callouts", "Callout: "), ("FloatingTopics", "Floating: "))

    def __init__(self, file_path: str):
        self.file_path = file_path
        self._names: dict[str, str] = {}
        self._seen: set[int] = set()

    @staticmethod
    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""

    def _children(self, el, name: str):
        return [c for c in el if self._local(c.tag) == name]

    @staticmethod
    def _squash(texts) -> str:
        return " ".join(" ".join(t.strip() for t in texts if t and t.strip()).split())

    def _topic_text(self, topic) -> str:
        for t in self._children(topic, "Text"):
            plain = t.get("PlainText")
            return (plain if plain is not None else self._squash(t.itertext())).strip()
        return ""

    def _topic_lines(self, topic, depth: int, lines: list[str], prefix: str = ""):
        self._seen.add(id(topic))
        text = self._topic_text(topic)
        if topic.get("OId"):
            self._names[topic.get("OId")] = text

        url, notes, labels, task = "", "", [], []
        for child in topic:
            name = self._local(child.tag)
            if name == "Hyperlink":
                url = child.get("Url") or ""
            elif name == "NotesGroup":
                notes = self._squash(child.itertext())
                if not notes:  # some versions keep only a plain-text preview
                    notes = self._squash(
                        e.get("PreviewPlainText") for e in child.iter() if e.get("PreviewPlainText")
                    )
            elif name == "TextLabels":
                labels = [l.get("TextLabelName") for l in child if l.get("TextLabelName")]
            elif name == "Task":
                for attr, label in (("TaskPercentage", "complete %"), ("TaskPriority", "priority"),
                                    ("StartDate", "start"), ("DueDate", "due"), ("Resources", "resources")):
                    value = child.get(attr)
                    if value:
                        if attr == "TaskPriority":
                            value = value.rsplit("Prio", 1)[-1]  # "urn:mindjet:Prio1" -> "1"
                        task.append(f"{label}: {value}")

        indent = "  " * depth
        line = f"{indent}- {prefix}{text}".rstrip()
        if url:
            line += f" ({url})"
        if labels:
            line += f" [{', '.join(labels)}]"
        lines.append(line)
        if task:
            lines.append(f"{indent}  Task: {'; '.join(task)}")
        if notes:
            lines.append(f"{indent}  Note: {notes}")

        for container, child_prefix in self._CONTAINERS:
            for group in self._children(topic, container):
                for t in self._children(group, "Topic"):
                    self._topic_lines(t, depth + 1, lines, child_prefix)

    def _relationship_lines(self, root) -> list[str]:
        lines = []
        for rel in root.iter():
            if self._local(rel.tag) != "Relationship":
                continue
            ends = []
            for group in self._children(rel, "ConnectionGroup"):
                ref = next((e.get("OIdRef") for e in group.iter() if e.get("OIdRef")), None)
                ends.append(self._names.get(ref, "?") if ref else "?")
            label = " / ".join(
                self._topic_text(t)
                for g in self._children(rel, "FloatingTopics")
                for t in self._children(g, "Topic")
                if self._topic_text(t)
            )
            for g in self._children(rel, "FloatingTopics"):
                self._seen.update(id(t) for t in g.iter())
            if len(ends) >= 2:
                lines.append(f"- {ends[0]} -> {ends[1]}" + (f": {label}" if label else ""))
        return lines

    def _read_xml(self) -> bytes:
        if zipfile.is_zipfile(self.file_path):
            with zipfile.ZipFile(self.file_path) as zf:
                name = next((n for n in zf.namelist() if n.lower() == "document.xml"), None)
                if name is None:
                    raise ValueError("Document.xml not found in MindManager archive")
                return zf.read(name)

        with open(self.file_path, "rb") as f:
            data = f.read()
        if data.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
            return data  # .xmmap: uncompressed MindManager XML
        raise ValueError(
            "Unsupported MindManager file: only the ZIP/XML-based format "
            "(MindManager 6 and later) is supported"
        )

    def load(self) -> list[Document]:
        root = ET.fromstring(self._read_xml())

        if self._local(root.tag) != "Map":
            raise ValueError("Not a MindManager map: root element is not <ap:Map>")

        self._names, self._seen = {}, set()
        lines: list[str] = []
        # Central topic (its subtopics, callouts and floating topics recurse)
        for one in self._children(root, "OneTopic"):
            for t in self._children(one, "Topic"):
                self._topic_lines(t, 0, lines)
        # Map-level floating topics, if a version stores them there
        for group in self._children(root, "FloatingTopics"):
            for t in self._children(group, "Topic"):
                self._topic_lines(t, 0, lines, "Floating: ")

        rels = self._relationship_lines(root)

        # Safety net: topics in containers not handled above
        other: list[str] = []
        for el in root.iter():
            if self._local(el.tag) == "Topic" and id(el) not in self._seen:
                self._topic_lines(el, 0, other)
        if other:
            lines += ["", "Other topics:"] + other

        if rels:
            lines += ["", "Relationships:"] + rels

        return [Document(page_content="\n".join(lines), metadata={"source": self.file_path})]
