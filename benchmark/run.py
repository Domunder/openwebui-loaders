"""Converts all benchmark files with one loader version and records output, time and peak memory.

python run.py LOADERS_DIR DATA_DIR NAME    LOADERS_DIR = folder with app.py and loaders.py
"""
import json
import os
import statistics
import sys
import threading
import time
from pathlib import Path

import psutil

engine, data = sys.argv[1], Path(sys.argv[2]).resolve()
name = sys.argv[3]
files = {
    "pdf_odl": sorted((data / "odl/pdfs").glob("*.pdf")),
    "pdf_snb": sorted((data / "snb").glob("*.pdf")),
    "xlsx_snb": sorted((data / "snb").glob("*.xlsx")),
    "docx_snb": sorted((data / "office_snb").glob("*.docx")),
    "pptx_snb": sorted((data / "office_snb").glob("*.pptx")),
    **{f"{e}_docling": sorted((data / f"docling/tests/data/{e}/sources").glob(f"*.{e}")) for e in ("docx", "pptx", "xlsx")},
}

start = time.perf_counter()
sys.path.insert(0, engine)
os.chdir(engine)
import app  # noqa: E402

app.log.disabled = True
convert = lambda p: "\n\n".join(d.page_content for d in app._extract(str(p), p.name, "application/octet-stream"))
startup = time.perf_counter() - start

peak, stop = 0, False


def watch():
    """Memory of this process and its children (Pandoc)."""
    global peak
    me = psutil.Process()
    while not stop:
        used = 0
        try:
            for p in [me, *me.children(recursive=True)]:
                used += p.memory_info().rss
        except psutil.Error:
            pass
        peak = max(peak, used)
        time.sleep(0.02)


threading.Thread(target=watch, daemon=True).start()
results = {"startup": startup, "files": {}}
saved = data / "out" / name / "run.json"
before = json.loads(saved.read_text())["files"] if saved.exists() else {}  # repeated runs keep the best time
for group, paths in files.items():
    out = data / "out" / name / group
    out.mkdir(parents=True, exist_ok=True)
    for p in paths[:1] if group.startswith("pdf") else paths:  # warm-up: lazy imports are no latency
        try:
            convert(p)
        except Exception:
            pass
    peak = 0
    for p in paths:
        times, text, error = [], "", None
        while len(times) < 3 and sum(times) < 5:
            t = time.perf_counter()
            try:
                text = convert(p)
            except Exception as e:
                error = f"{type(e).__name__}: {e}"[:200]
            times.append(time.perf_counter() - t)
        (out / f"{p.name}.md").write_text(text, encoding="utf-8")
        seconds = min(statistics.median(times), before.get(f"{group}/{p.name}", {}).get("seconds", 1e9))
        results["files"][f"{group}/{p.name}"] = {"seconds": seconds, "bytes": p.stat().st_size, "error": error}
    results[f"peak_mb_{group}"] = round(peak / 2**20)
    print(name, group, len(paths), "files,", sum(1 for k, v in results["files"].items() if k.startswith(group + "/") and v["error"]), "errors", flush=True)
stop = True
saved.write_text(json.dumps(results, indent=1))
