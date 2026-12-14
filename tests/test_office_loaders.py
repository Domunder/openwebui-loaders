"""pytest tests/test_office_loaders.py"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from openpyxl import Workbook
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches

from loaders import PptxLoader, XlsxLoader


def test_pptx_keeps_slides_tables_charts_and_notes(tmp_path):
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "Umsatz steigt"
    table = slide.shapes.add_table(2, 2, 0, 0, Inches(4), Inches(1)).table
    for r, row in enumerate([["Region", "CHF"], ["Nord", "4|2"]]):
        for c, v in enumerate(row):
            table.cell(r, c).text = v
    data = CategoryChartData()
    data.categories = ["2025", "2026"]
    data.add_series("Umsatz", [1.5, 2])
    slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, Inches(4), Inches(3), data)
    slide.notes_slide.notes_text_frame.text = "Betonen: Norden"
    prs.slides.add_slide(prs.slide_layouts[6])
    prs.save(tmp_path / "a.pptx")

    text = PptxLoader(str(tmp_path / "a.pptx")).load()[0].page_content
    assert "## Slide 1: Umsatz steigt" in text and "## Slide 2" in text
    assert "| Nord | 4\\|2 |" in text
    assert "| 2025 | 1.5 |" in text and "| 2026 | 2 |" in text
    assert "Notes: Betonen: Norden" in text


def test_xlsx_formats_values_and_repeats_header(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Daten"
    ws["A1"] = "Bericht"
    ws.append([])
    ws.append(["Datum", None, "Anteil", "Doppelt"])
    for i in range(50):
        ws.append([datetime(2026, 1, 5), None, 0.125, f"=C{i + 4}*2"])
        ws.cell(i + 4, 3).number_format = "0.0%"
    wb.create_sheet("Leer")
    wb.save(tmp_path / "a.xlsx")

    text = XlsxLoader(str(tmp_path / "a.xlsx")).load()[0].page_content
    assert text.startswith("## Sheet: Daten\n\nBericht\n")
    assert "| 2026-01-05 | 12.5% | =C4*2 |" in text  # formula without a stored result, empty column dropped
    assert text.count("| Datum | Anteil | Doppelt |") == 2
    assert "Leer" not in text
