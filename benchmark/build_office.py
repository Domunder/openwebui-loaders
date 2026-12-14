"""Builds DOCX and PPTX files from real SNB data and text, together with what they contain.

python build_office.py DATA_DIR   (DATA_DIR/snb holds SNB .xlsx exports and quarterly bulletin PDFs)
The SNB publishes neither format, so the files are made here; truth.json lists texts, headings and
facts (row label, column label, value) independent of any converter.
"""
import json
import random
import re
import subprocess
import sys
from pathlib import Path

import docx
from openpyxl import load_workbook
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches, Pt

data = Path(sys.argv[1])
out = data / "office_snb"
out.mkdir(exist_ok=True)
random.seed(7)


def cube(name):
    """(labels, rows) of an SNB export; rows start with the date."""
    ws = load_workbook(data / "snb" / f"{name}.xlsx")["Report"]
    rows = [list(r) for r in ws.iter_rows(values_only=True)]
    key = next(i for i, r in enumerate(rows) if any("EPB@SNB" in str(c) for c in r))
    return rows[key - 1], rows[key + 1:]


def paragraphs(pdf):
    text = subprocess.run(["pdftotext", "-enc", "UTF-8", str(data / "snb" / pdf), "-"], capture_output=True).stdout.decode("utf-8")
    text = re.sub(r"\u00ad\s*", "", text).replace("\u2009", " ")
    found = [" ".join(p.split()) for p in text.split("\n")]
    return [p for p in found if 200 < len(p) < 900 and p[0].isupper() and p.endswith(".") and "|" not in p]


def swiss(v):
    return "–" if v is None else f"{float(v):,.2f}".replace(",", "'")


def table(name, ncol, nrow):
    labels, rows = cube(name)
    full = [j for j in range(1, len(labels)) if labels[j] and all(j < len(r) and r[j] is not None for r in rows[-nrow:])]
    pick, seen = [], set()
    for j in full:
        if labels[j] not in seen and len(pick) < ncol:
            seen.add(labels[j])
            pick.append(j)
    return [str(labels[j]) for j in pick], [(str(r[0]), [r[j] for j in pick]) for r in rows[-nrow:]]


texts = paragraphs("quartbul_2025_3_komplett.de.pdf") + paragraphs("quartbul_2025_1_komplett.de.pdf")
random.shuffle(texts)
texts = iter(texts)
truth = {}
CUBES = [("plkopr", "Konsumentenpreise", 2, 14), ("devkum", "Devisenkurse", 5, 24), ("zimoma", "Geldmarktsätze", 4, 12),
         ("snbbipo", "Bilanzpositionen der SNB", 6, 20), ("gdpap", "Bruttoinlandprodukt", 5, 16), ("amarbma", "Arbeitsmarkt", 4, 60)]

for n, (name, title, ncol, nrow) in enumerate(CUBES):
    labels, rows = table(name, ncol, nrow)
    # ---------------------------------------------------------------- DOCX
    t = {"headings": [], "texts": [], "facts": []}
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = f"Interner Bericht Nr. {n + 41}"
    t["texts"].append(f"Interner Bericht Nr. {n + 41}")

    def head(text, level):
        d.add_heading(text, level)
        t["headings"].append(text)

    def para(text, style=None):
        d.add_paragraph(text, style=style)
        t["texts"].append(text)

    head(f"Bericht {title}", 0)
    head("Ausgangslage", 1)
    para(next(texts))
    para(next(texts))
    head("Wichtigste Punkte", 2)
    for text in next(texts).split(". ")[:3]:
        para(text.strip(" ."), "List Bullet" if n % 2 else "List Number")
    head("Daten", 1)
    w = d.add_table(0, len(labels) + 1, style="Table Grid")
    if n % 3 == 1:  # two header rows, the first one merged
        cells = w.add_row().cells
        cells[1].merge(cells[-1]).text = f"{title} im Überblick"
    for c, v in zip(w.add_row().cells, ["Periode", *labels]):
        c.text = v
    for i, (date, values) in enumerate(rows):
        for c, v in zip(w.add_row().cells, [date, *map(swiss, values)]):
            c.text = v
        t["facts"] += [[date, l, swiss(v)] for l, v in zip(labels, values)]
    para("Quelle: Schweizerische Nationalbank, eigene Darstellung.")
    head("Höchst- und Tiefstwerte", 2)  # merged first column
    w = d.add_table(1, 3, style="Table Grid")
    for c, v in zip(w.rows[0].cells, ["Reihe", "Kennzahl", "Wert"]):
        c.text = v
    for j, l in enumerate(labels):
        column = [v[j] for _, v in rows]
        a, b = w.add_row().cells, w.add_row().cells
        for c, v in zip((*a[1:], *b[1:]), ["Höchstwert", swiss(max(column)), "Tiefstwert", swiss(min(column))]):
            c.text = v
        a[0].text = l
        a[0].merge(b[0])
        t["facts"] += [[l, "Höchstwert", swiss(max(column))], [l, "Tiefstwert", swiss(min(column))]]
    head("Einschätzung", 1)
    para(next(texts))
    d.save(out / f"{name}.docx")
    truth[f"{name}.docx"] = t

    # ---------------------------------------------------------------- PPTX
    t = {"headings": [], "texts": [], "facts": []}
    prs = Presentation()

    def slide(layout, text):
        s = prs.slides.add_slide(prs.slide_layouts[layout])
        s.shapes.title.text = text
        t["headings"].append(text)
        return s

    s = slide(0, f"Präsentation {title}")
    s.placeholders[1].text = "Schweizerische Nationalbank, Datenstand Dezember"
    t["texts"].append("Schweizerische Nationalbank, Datenstand Dezember")
    s = slide(1, "Kernaussagen")
    points = [p.strip(" .") for p in next(texts).split(". ")[:4]]
    s.placeholders[1].text = "\n".join(points)
    note = next(texts)
    s.notes_slide.notes_text_frame.text = note
    t["texts"] += [*points, note]
    s = slide(3, "Chancen und Risiken")
    for k in (1, 2):
        points = [p.strip(" .") for p in next(texts).split(". ")[:3]]
        s.placeholders[k].text = "\n".join(points)
        t["texts"] += points
    s = slide(5, f"{title}: Tabelle")
    last = rows[-10:]
    g = s.shapes.add_table(len(last) + 1, len(labels) + 1, 0, Inches(1.5), Inches(9), Inches(4)).table
    for r, row in enumerate([["Periode", *labels], *([date, *map(swiss, v)] for date, v in last)]):
        for c, v in enumerate(row):
            g.cell(r, c).text = v
    t["facts"] += [[date, l, swiss(v)] for date, values in last for l, v in zip(labels, values)]
    s = slide(5, f"{title}: Grafik")
    chart = CategoryChartData()
    older = rows[:len(rows) - 10][-6:] or rows[:4]
    chart.categories = [f"Q {date}" for date, _ in older]
    for j, l in enumerate(labels[:3]):
        chart.add_series(f"Verlauf {l}", [float(v[j]) for _, v in older])
        t["facts"] += [[f"Q {date}", f"Verlauf {l}", repr(float(v[j]))] for date, v in older]
    s.shapes.add_chart(XL_CHART_TYPE.LINE, 0, Inches(1.5), Inches(8), Inches(5), chart)
    box = s.shapes.add_textbox(0, Inches(6.7), Inches(6), Inches(0.5))
    box.text_frame.text = f"Quelle: SNB, Reihe {name}"
    t["texts"].append(f"Quelle: SNB, Reihe {name}")
    prs.save(out / f"{name}.pptx")
    truth[f"{name}.pptx"] = t

(out / "truth.json").write_text(json.dumps(truth, ensure_ascii=False, indent=1), encoding="utf-8")
print({k: {a: len(b) for a, b in v.items()} for k, v in truth.items()})
