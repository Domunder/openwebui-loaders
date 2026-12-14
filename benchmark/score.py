"""Scores the output of run.py.

python score.py DATA_DIR old new

NID (text and reading order), TEDS (tables) and MHS (headings) come from opendataloader-bench.
"facts" = share of table values whose row label, column label and value can be read from the Markdown.
"chunk" = the same inside one chunk of the size Open WebUI uses, i.e. what the model sees after retrieval.
"""
import csv
import json
import random
import re
import statistics
import subprocess
import sys
import unicodedata
import warnings
from collections import Counter
from pathlib import Path

import tiktoken
from openpyxl import load_workbook

data, engines = Path(sys.argv[1]), sys.argv[2:]
sys.path.insert(0, str(data / "odl/src"))
from evaluator_heading_level import evaluate_heading_level  # noqa: E402
from evaluator_reading_order import evaluate_reading_order  # noqa: E402
from evaluator_table import evaluate_table  # noqa: E402

CHUNK, OVERLAP = 2000, 200
tokens = tiktoken.get_encoding("o200k_base")
mean = lambda v: statistics.fmean(v) if v else None


def plain(text):
    """Images, comments and Markdown escapes say nothing about quality; no engine gains or loses by them."""
    text = re.sub(r"<!--.*?-->|!\[[^\]]*\]\([^)]*\)", "", text, flags=re.S)
    return re.sub(r"\\([^\w\s|])", r"\1", text)


def norm(text):
    text = text.translate({0x2019: "'", 0x2018: "'", 0x201C: '"', 0x201D: '"'})
    return " ".join(re.sub(r"[*_#`\\]", "", text).split())


def number(text):
    text = text.replace("'", "").replace("’", "").replace(" ", "").strip()
    try:
        return float(text)
    except ValueError:
        return None


def same(a, b):
    x, y = number(a), number(b)
    if x is None or y is None:
        return norm(a) == norm(b)
    return abs(x - y) <= max(1e-4, abs(y) * 1e-4)


def grid_lines(text, gap=0):
    """(cells, rows above in the same table) for every Markdown table line.
    gap=1: a blank line before a repeated header does not end the table."""
    above, missing = [], 0
    for line in text.split("\n"):
        if not line.lstrip().startswith("|"):
            missing += 1
            if missing > gap or line.strip():
                above = []
            continue
        missing = 0
        cells = [norm(c) for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]
        if all(re.fullmatch(r":?-+:?", c) for c in cells):
            continue
        yield cells, above
        above = [*above, cells]


def fact_recall(text, facts):
    """A fact counts if one line holds the row label and the value, below (a header with) the column label."""
    index = {}
    for cells, above in grid_lines(text, gap=1):
        for c in set(cells):
            index.setdefault(c, []).append((cells, above))
    hits = 0
    for row, col, value in facts:
        row, col = norm(row), norm(col)
        ok = False
        for cells, above in index.get(row, []):
            for j, cell in enumerate(cells):
                if same(cell, value) and (any(j < len(h) and col in h[j] for h in above) or col in cells):
                    ok = True
        hits += ok
    return hits / len(facts)


def snb_facts(path, n=400):
    """Facts from the SNB's own CSV of the same data; columns are found by the series key in the sheet."""
    with open(path.with_suffix(".csv"), encoding="utf-8-sig") as f:
        rows = list(csv.reader(f, delimiter=";"))
    start = next(i for i, r in enumerate(rows) if r and r[0] == "Date") + 1
    facts = [(r[0], f"EPB@SNB.{path.stem}{{{','.join(r[1:-1])}}}", r[-1]) for r in rows[start:] if r and r[-1]]
    return random.Random(1).sample(facts, n)


def chunks(text):
    ids = tokens.encode(text, disallowed_special=())
    return [tokens.decode(ids[i:i + CHUNK]) for i in range(0, max(len(ids) - OVERLAP, 1), CHUNK - OVERLAP)]


def snb_labels(path):
    """Series key -> all label cells above it (an SNB sheet has one to four label rows)."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        rows = [list(r) for r in load_workbook(path)["Report"].iter_rows(values_only=True)]
    key = next(i for i, r in enumerate(rows) if any("EPB@SNB" in str(c) for c in r))
    top = key
    while any(c is not None for c in rows[top - 1]):
        top -= 1
    return {str(k): [norm(str(rows[i][j])) for i in range(top, key) if rows[i][j]] for j, k in enumerate(rows[key]) if k}


def chunk_recall(text, facts, labels):
    """One chunk must hold the row with the value and, above it in the same column, the series key or all labels."""
    by_row = {}
    for chunk in chunks(text):
        for cells, above in grid_lines(chunk):
            by_row.setdefault(cells[0] if cells else "", []).append((cells, above))
    hits = 0
    for row, col, value in facts:
        ok = False
        for cells, above in by_row.get(norm(row), []):
            for j, cell in enumerate(cells):
                if not ok and same(cell, value):
                    column = [h[j] for h in above if j < len(h)]
                    ok = any(norm(col) in h for h in column) or all(any(l in h for h in column) for l in labels[col])
        hits += ok
    return hits / len(facts)


def sentences(pdf):
    """Sentences read by a fourth, independent tool (Xpdf pdftotext)."""
    text = subprocess.run(["pdftotext", "-enc", "UTF-8", str(pdf), "-"], capture_output=True, timeout=30).stdout.decode("utf-8")
    found = []
    for p in text.split("\n"):
        found += [s for s in re.split(r"(?<=[a-zäöü]{3}\.) (?=[A-ZÄÖÜ])", p.strip()) if 60 < len(s) < 400 and s.endswith(".")]
    return found, text


def squash(text):
    """Line breaks and hyphenation are layout; a missing or wrong space inside a line is an error."""
    text = unicodedata.normalize("NFKC", text.replace("\u00ad", "\ue000")).replace("\ue000", "\u00ad")  # ligatures, odd spaces
    text = text.translate({0x2019: "'", 0x2018: "'", 0x201C: '"', 0x201D: '"', 0x201E: '"'})
    return " ".join(re.sub(r"(?<=\w) ?[-\u2010] *\n\s*|(?<=\w) ?\u00ad *\n\s*|\u00ad (?=\w)|(?<=\w)[-\u2010]", "", text).split())


report = {}
for engine in engines:
    run = json.loads((data / "out" / engine / "run.json").read_text())
    scores = {}

    def add(group, key, value):
        if value is not None:
            scores.setdefault(group, {}).setdefault(key, []).append(value)

    for name, info in run["files"].items():
        group, file = name.split("/")
        raw = (data / "out" / engine / group / f"{file}.md").read_text(encoding="utf-8")
        text = plain(raw)
        add(group, "ms", info["seconds"] * 1000)
        add(group, "tokens", len(tokens.encode(raw, disallowed_special=())))
        if info["error"]:
            add(group, "errors", 1)
        gt = None
        if group == "pdf_odl":
            gt = data / "odl/ground-truth/markdown" / f"{Path(file).stem}.md"
        elif group.endswith("_docling"):
            gt = data / f"docling/tests/data/{group[:4]}/groundtruth" / f"{file}.md"
        if gt and gt.exists():
            truth = plain(gt.read_text(encoding="utf-8"))
            parts = [f(truth, text)[0] for f in (evaluate_reading_order, evaluate_table, evaluate_heading_level)]
            for key, v in zip(("nid", "teds", "mhs"), parts):
                add(group, key, v)
            add(group, "overall", mean([v for v in parts if v is not None]))
        if group == "xlsx_snb":
            facts = snb_facts(data / "snb" / file)
            add(group, "facts", fact_recall(text, facts))
            add(group, "chunk", chunk_recall(text, facts, snb_labels(data / "snb" / file)))
        if group in ("docx_snb", "pptx_snb"):
            truth = json.loads((data / "office_snb/truth.json").read_text(encoding="utf-8"))[file]
            add(group, "facts", fact_recall(text, truth["facts"]))
            flat = norm(text)
            add(group, "texts", mean([norm(t) in flat for t in truth["texts"]]))
            heads = [norm(l) for l in text.split("\n") if l.startswith("#")]
            add(group, "headings", mean([any(h.endswith(norm(t)) for h in heads) for t in truth["headings"]]))
        if group == "pdf_snb":
            found, ref = sentences(data / "snb" / file)
            flat = squash(raw)
            add(group, "sentences", mean([squash(s) in flat for s in found]))
            a, b = Counter(re.findall(r"\w+", squash(ref).lower())), Counter(re.findall(r"\w+", flat.lower()))
            add(group, "words_f1", 2 * sum((a & b).values()) / (sum(a.values()) + sum(b.values())))
            add(group, "n_sentences", len(found))
    report[engine] = {"startup_s": run["startup"], "groups": {}}
    for group, values in scores.items():
        row = {k: (sum(v) if k in ("tokens", "errors", "n_sentences") else mean(v)) for k, v in values.items()}
        row["ms_median"] = statistics.median(values["ms"])
        row["ms_p95"] = sorted(values["ms"])[int(len(values["ms"]) * 0.95)] if len(values["ms"]) > 20 else max(values["ms"])
        row["peak_mb"] = run[f"peak_mb_{group}"]
        row["files"] = len(values["ms"])
        report[engine]["groups"][group] = row

(data / "out/report.json").write_text(json.dumps(report, indent=1))
for group in report[engines[0]]["groups"]:
    print(f"\n{group}")
    keys = list(dict.fromkeys(k for e in engines for k in report[e]["groups"][group]))
    for key in keys:
        print(f"  {key:12}", *(f"{report[e]['groups'][group].get(key, 0):>14.3f}" for e in engines))
print("\nstartup_s", *(f"{report[e]['startup_s']:.1f}" for e in engines))
