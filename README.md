# openwebui-loaders

An OpenWebUI-compatible **External Content Extraction Engine** that runs all of
LangChain's document loaders as a standalone microservice.

Supported formats: PDF, DOCX, XLSX, XLSM, XLTX, XLS, PPTX, PPTM, PPSX, POTX, PPT, CSV, XML, HTML, Markdown, EPUB, ODT, RST, MSG, EML, MindManager (MMAP, MMAT, XMMAP — MindManager 6 through 26), and plain-text / source-code files.

PPTX and XLSX files (and their variants, not the old PPT / XLS) are returned as Markdown: one `## Slide N: title` or `## Sheet: name` section each, with tables, chart data and speaker notes. The header row of long tables is repeated every 40 rows, so that each chunk keeps its column names.

PDF text is read with PDFium (`pypdfium2`); `pypdf` is the fallback and supplies metadata and images.

DOCX and HTML files are converted to Markdown with Pandoc (`pandoc_markdown.lua` keeps the tables compact). In merged table cells the value is repeated in every row. CSV files may use `,`, `;`, tab or `|` as separator.

---

## Build & push
```bash
docker buildx build --platform linux/amd64 -t hatchet8513/openwebui-loaders:2.1.0 --push .
```

---

## Deploy to OpenShift
```bash
oc project <your-namespace>
oc apply -f openshift/
oc rollout status deployment/openwebui-loaders
```

---

## Configure OpenWebUI

**Admin → Settings → Documents**

| Field | Value |
|---|---|
| Content Extraction Engine | `External` |
| Extraction Engine URL | `http://openwebui-loaders.<namespace>.svc.cluster.local` |
| Extraction Engine API Key | *(`secret`, or your own `API_KEY`)* |

---

## Environment variables

| Variable | Default | `openshift/deployment.yaml` | Description |
|---|---|---|---|
| `API_KEY` | `secret` | not set | Bearer token for auth; set it to an empty value to disable auth |
| `THREAD_WORKERS` | `4` | `2` | Files converted at the same time per container; more files wait. PDF text and Pandoc still run one file at a time |
| `EXTRACT_TIMEOUT` | `300` | `300` | Seconds one file may take, waiting time included, before the request fails with 504 |
| `PANDOC_MEMORY_MB` | `192` | `192` | Memory limit for Pandoc (DOCX, HTML); a 300-page Word file needs about 130 MB |
| `PANDOC_TIMEOUT` | `60` | `60` | Seconds Pandoc may take; over either limit a DOCX is returned as plain text, HTML goes to `unstructured` |
| `PDF_LOADER_MODE` | `single` | `single` | `page` = one doc per page, `single` = whole file as one doc |
| `PDF_EXTRACT_IMAGES` | `false` | `false` | Image OCR; needs `rapidocr-onnxruntime`, which is not in the image |

The container always runs one Uvicorn process on port 5001. To convert more files in parallel, add pods (`replicas`) instead of processes.

### Resources

`openshift/deployment.yaml` runs 2 pods, each with a limit of 1 GiB memory and 0.5 CPU. In a load test with these settings the container peaked at 390 MB; with 512 MiB and 4 threads it reached the limit. More CPU makes conversion faster, more threads do not.

---

## API

### `GET /health`
Liveness probe. Returns `{"status": "ok"}`.

### `PUT /process`
OpenWebUI sends a raw binary body with the filename in the `X-Filename` header.
The service also accepts `multipart/form-data` (field name `file`) for local testing.
Returns a JSON array:
```json
[
  { "page_content": "...", "metadata": { "source": "file.pdf" } }
]
```

Errors return `{"detail": "..."}`, which OpenWebUI shows to the user:

| Status | Meaning |
|---|---|
| `401` | Wrong or missing API key |
| `415` | Unsupported file type (binary file that is not a known document format) |
| `422` | File is password-protected (PDF, Office, OpenDocument) |
| `500` | Extraction failed (corrupt file or converter error) |
| `504` | Extraction exceeded `EXTRACT_TIMEOUT` |

---

## Local testing
```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt   # Pandoc itself must be installed too: https://pandoc.org
uvicorn app:app --reload --port 5001

# multipart (local test)
curl -X PUT http://localhost:5001/process \
     -F "file=@sample.pdf" | python -m json.tool

# raw binary (mirrors how OpenWebUI calls it)
curl -X PUT http://localhost:5001/process \
     -H "X-Filename: sample.pdf" \
     -H "Content-Type: application/pdf" \
     --data-binary @sample.pdf | python -m json.tool
```

---

## Benchmark

Compares loader versions with each other (quality, latency, memory, tokens).
`DATA_DIR` holds `odl/` (clone of opendataloader-bench), `docling/` (clone of docling, for `tests/data`) and
`snb/` (SNB PDFs, and data.snb.ch cubes as `.xlsx` and `.csv` under the same name).

```bash
pip install psutil apted rapidfuzz tiktoken   # plus pdftotext (Xpdf) on the PATH
python benchmark/build_office.py DATA_DIR
python benchmark/run.py /path/to/openwebui-loaders DATA_DIR new   # run twice: the best time counts
python benchmark/run.py /path/to/old-version DATA_DIR old
python benchmark/score.py DATA_DIR old new
```

---

## Keeping loaders in sync with OpenWebUI

OpenWebUI's internal loader logic lives in:
```
backend/open_webui/retrieval/loaders/main.py
```

Inside that file, find the class `Loader` and its `_get_loader` method. This method maps file extensions and MIME types to specific LangChain loader classes. Whenever OpenWebUI adds support for a new file format, it will appear there first.

To keep this microservice in sync:

1. Open `backend/open_webui/retrieval/loaders/main.py` in the OpenWebUI repository.
2. Find the `_get_loader` method inside the `Loader` class.
3. Compare it with the `_get_loader` function in `app.py` of this repo.
4. Copy any new `if` branches (new file extensions or MIME types) into `app.py`.
5. Add any newly required LangChain loader imports at the top of `app.py`.
6. Add any new dependencies to `requirements.txt` and rebuild the image.

The mapping pattern is always the same — check the extension or MIME type, return the appropriate loader instance — so porting new entries is straightforward.