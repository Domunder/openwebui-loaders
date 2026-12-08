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
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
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
               "ppt", "pptx", "pptm", "pps", "ppsx"}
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
        return raw.decode("utf-8")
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
            for i, row in enumerate(csv.DictReader(f)):
                content = "\n".join(
                    f"{k.strip() if k is not None else k}: {self._fmt(v)}"
                    for k, v in row.items()
                )
                docs.append(Document(page_content=content, metadata={"source": self.file_path, "row": i}))
        return docs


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
                page_content=soup.get_text(""),
                metadata={"source": self.file_path, "title": title},
            )
        ]


# ---------------------------------------------------------------------------
# PDF (pypdf)
# ---------------------------------------------------------------------------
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

        docs, texts = [], []
        for i, page in enumerate(reader.pages):
            text = (page.extract_text() + self._image_text(page)).strip()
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
