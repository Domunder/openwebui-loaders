import asyncio
import ctypes
import gc
import logging
import os
import re
import time
import olefile
from datetime import datetime
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

# ---------------------------------------------------------------------------
# Memory allocator tuning — must be set before glibc is fully initialized.
# These tell glibc to return freed memory to the OS aggressively instead of
# keeping it in the heap pool.
# ---------------------------------------------------------------------------
os.environ.setdefault("MALLOC_TRIM_THRESHOLD_", "131072")   # 128 KB — trim heap aggressively
os.environ.setdefault("MALLOC_MMAP_THRESHOLD_", "131072")   # 128 KB — large allocs via mmap → freed immediately on del
os.environ.setdefault("MALLOC_MMAP_MAX_", "65536")          # allow many mmap regions
os.environ.setdefault("PYTHONMALLOC", "malloc")             # use glibc directly, skip Python's own allocator
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import ftfy
from fastapi import FastAPI, File, Header, HTTPException, UploadFile, Request
from fastapi.responses import JSONResponse
from loaders import (
    CSVLoader,
    DocxLoader,
    HTMLLoader,
    MindManagerLoader,
    OutlookMessageLoader,
    PDFLoader,
    PlainDocxLoader,
    PptxLoader,
    WithFallback,
    XlsxLoader,
    EncryptedFileError,
    TextLoader,
    UnsupportedFileError,
    check_not_encrypted,
    looks_like_text,
    unstructured_loader,
)
from langchain_core.documents import Document

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
API_KEY = os.getenv("API_KEY", "secret")
PDF_EXTRACT_IMAGES = os.getenv("PDF_EXTRACT_IMAGES", "false").lower() == "true"
PDF_LOADER_MODE = os.getenv("PDF_LOADER_MODE", "single")
THREAD_WORKERS = int(os.getenv("THREAD_WORKERS", "4"))
# Max seconds one extraction may take before the request fails with 504
EXTRACT_TIMEOUT = float(os.getenv("EXTRACT_TIMEOUT", "300"))

# executor will be initialized at startup
_executor: ThreadPoolExecutor | None = None

# ---------------------------------------------------------------------------
# Known source-code / plain-text extensions
# ---------------------------------------------------------------------------
KNOWN_SOURCE_EXT = {
    "go", "py", "java", "sh", "bat", "ps1", "cmd", "js", "ts", "css",
    "cpp", "hpp", "h", "c", "cs", "sql", "log", "ini", "pl", "pm", "r",
    "dart", "dockerfile", "env", "php", "hs", "hsc", "lua", "nginxconf",
    "conf", "m", "mm", "plsql", "perl", "rb", "rs", "db2", "scala",
    "bash", "swift", "vue", "svelte", "ex", "exs", "erl", "tsx", "jsx",
    "lhs", "json",
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("openwebui-loaders")

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(title="OpenWebUI Document Loaders", version="3.0.0")


@app.on_event("startup")
def startup_executor():
    global _executor
    _executor = ThreadPoolExecutor(max_workers=THREAD_WORKERS)
    log.info(f"{datetime.now()} ThreadPoolExecutor started with {THREAD_WORKERS} workers")


def _replace_executor():
    """Retire the current pool (without waiting for hung threads) and start a new one."""
    global _executor
    old = _executor
    _executor = ThreadPoolExecutor(max_workers=THREAD_WORKERS)
    if old:
        old.shutdown(wait=False)


@app.on_event("shutdown")
def shutdown_executor():
    global _executor
    if _executor:
        _executor.shutdown(wait=False)
        log.info(f"{datetime.now()} ThreadPoolExecutor shut down")


@app.middleware("http")
async def log_requests(request: Request, call_next):
    log.info(f"{datetime.now()} {request.method} {request.url}")
    response = await call_next(request)
    return response


@app.get("/health")
async def health():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Memory release helper
# ---------------------------------------------------------------------------
def _force_memory_release():
    """
    Force Python GC + tell glibc to return freed heap pages to the OS.
    malloc_trim(0) is a no-op on non-Linux but safe to call anywhere.
    """
    gc.collect()
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Helper: pick the right loader
# ---------------------------------------------------------------------------
def _get_loader(filename: str, file_content_type: str, file_path: str):
    file_ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if file_ext == "pdf":
        return PDFLoader(
            file_path,
            extract_images=PDF_EXTRACT_IMAGES,
            mode=PDF_LOADER_MODE,
        )

    if file_ext == "csv":
        return CSVLoader(file_path)

    if file_ext == "rst":
        return unstructured_loader(file_path, "rst")

    if file_ext == "xml":
        return unstructured_loader(file_path, "xml")

    if file_ext in ("htm", "html"):
        return WithFallback(HTMLLoader(file_path), lambda: unstructured_loader(file_path, "html"))

    if file_ext == "md":
        return TextLoader(file_path)

    if file_content_type == "application/epub+zip":
        return unstructured_loader(file_path, "epub")

    if (
        file_content_type
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        or file_ext == "docx"
    ):
        return WithFallback(DocxLoader(file_path), lambda: PlainDocxLoader(file_path))

    # By extension first: browsers also send "application/vnd.ms-excel" for .xlsx and .csv files
    if file_ext in ("xlsx", "xlsm", "xltx"):
        return WithFallback(XlsxLoader(file_path), lambda: unstructured_loader(file_path, "xlsx"))

    if file_ext in ("pptx", "pptm", "potx", "ppsx"):
        return WithFallback(PptxLoader(file_path), lambda: unstructured_loader(file_path, "pptx"))

    if file_content_type in (
        "application/vnd.ms-excel",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ) or file_ext in ("xls", "xlsx"):
        return unstructured_loader(file_path, "xlsx")

    if file_content_type in (
        "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ) or file_ext in ("ppt", "pptx"):
        return unstructured_loader(file_path, "ppt" if file_ext == "ppt" else "pptx")

    if file_ext == "msg":
        if olefile.isOleFile(file_path):
            return OutlookMessageLoader(file_path)
        else:
            # Fallback: treat as plain RFC822/MIME email
            return unstructured_loader(file_path, "email")

    if file_ext in ("mmap", "mmat", "xmmap"):
        return MindManagerLoader(file_path)

    if file_ext == "eml" or file_content_type == "message/rfc822":
        return unstructured_loader(file_path, "email")

    if file_ext == "odt":
        return unstructured_loader(file_path, "odt")

    # Fallback: plain text / source code. Refuse binary files instead of
    # returning garbage that would end up in the knowledge base.
    if not looks_like_text(file_path):
        raise UnsupportedFileError(
            f"Unsupported file type '.{file_ext}'" if file_ext else "Unsupported binary file"
        )
    return TextLoader(file_path)


# ---------------------------------------------------------------------------
# Sync extraction (runs in executor)
# ---------------------------------------------------------------------------
def _display_name(filename: str) -> str:
    """OpenWebUI stores uploads as '<uuid>_<original name>'; return the original name."""
    return _UPLOAD_PREFIX.sub("", filename, count=1) or filename


_UPLOAD_PREFIX = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}_")


def _extract(file_path: str, filename: str, file_content_type: str) -> list[Document]:
    file_ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    check_not_encrypted(file_path, file_ext)

    loader = _get_loader(filename, file_content_type, file_path)
    docs = loader.load()

    source = _display_name(filename)
    fixed = []
    for doc in docs:
        doc.metadata["source"] = source  # loaders set the temp path; report the real name
        fixed.append(
            Document(
                page_content=ftfy.fix_text(doc.page_content),
                metadata=doc.metadata,
            )
        )

    # Explicitly release loader and raw docs before returning
    del docs
    del loader

    return fixed


# ---------------------------------------------------------------------------
# /process endpoint
# ---------------------------------------------------------------------------
@app.put("/process")
async def process(
    request: Request,
    authorization: str = Header(default=""),
):
    if API_KEY:
        token = authorization.replace("Bearer ", "").strip() if authorization else ""
        if token != API_KEY:
            log.warning(f'{datetime.now()} Unauthorized access attempt')
            raise HTTPException(status_code=401, detail="Unauthorized")

    content_type = request.headers.get("Content-Type", "")

    # Handle multipart (test script) vs raw binary (Open WebUI)
    if "multipart/form-data" in content_type:
        form = await request.form()
        file_field = form.get("file")
        if file_field is None:
            raise HTTPException(status_code=400, detail="No file field in form")
        filename = file_field.filename or "upload"
        file_content_type = file_field.content_type or "application/octet-stream"
        body = await file_field.read()
    else:
        from urllib.parse import unquote
        filename = unquote(request.headers.get("X-Filename", "upload"))
        file_content_type = content_type or "application/octet-stream"
        body = await request.body()

    size = len(body)

    suffix = Path(filename).suffix or ".bin"
    tmp_path: str | None = None

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
            tmp.write(body)

        # Release the body bytes now that they're written to disk
        del body

        log.info(f"{datetime.now()} Processing '%s' (%s, %.1f KB)", filename, file_content_type, size / 1024)

        if _executor is None:
            raise HTTPException(status_code=500, detail="Executor not initialized")

        try:
            loop = asyncio.get_running_loop()
            t0 = time.perf_counter()

            docs = await asyncio.wait_for(
                loop.run_in_executor(_executor, _extract, tmp_path, filename, file_content_type),
                timeout=EXTRACT_TIMEOUT,
            )

            elapsed = time.perf_counter() - t0
            log.info(
                "%s SUCCEED: Processed '%s' (%.1f KB) in %.2fs — %d doc(s)",
                datetime.now(), filename, size / 1024, elapsed, len(docs),
            )

        except UnsupportedFileError as e:
            log.warning("%s REJECTED: '%s': %s", datetime.now(), filename, e)
            raise HTTPException(status_code=415, detail=f"{e}: '{filename}'")

        except EncryptedFileError as e:
            log.warning("%s REJECTED: '%s': %s", datetime.now(), filename, e)
            raise HTTPException(status_code=422, detail=f"{e}: '{filename}'")

        except asyncio.TimeoutError:
            # The stuck thread cannot be killed. Swap in a fresh pool so it does
            # not keep occupying a worker slot; the old pool's threads finish
            # (or stay hung) in the background without blocking new requests.
            log.error(
                "%s TIMEOUT: Extraction of '%s' exceeded %.0fs; replacing worker pool",
                datetime.now(), filename, EXTRACT_TIMEOUT,
            )
            _replace_executor()
            raise HTTPException(
                status_code=504,
                detail=f"Extraction timed out after {EXTRACT_TIMEOUT:.0f}s for '{filename}'",
            )

        except Exception:
            log.exception("%s FAILED: Extraction failed for '%s'", datetime.now(), filename)
            raise HTTPException(status_code=500, detail=f"Extraction failed for '{filename}'")

        # Serialize to plain dicts before releasing doc objects
        result = [
            {"page_content": d.page_content, "metadata": d.metadata}
            for d in docs
        ]

        del docs
        _force_memory_release()

        return JSONResponse(content=result)

    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        _force_memory_release()
