"""pytest tests/test_text_loaders.py (needs Pandoc)"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import docx
import pytest
from docx.oxml import parse_xml

import app
import loaders
from loaders import CSVLoader, DocxLoader, HTMLLoader, PDFLoader

FILES = Path(__file__).parent / "test_files"
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def test_docx_keeps_structure_and_everything_pandoc_skips(tmp_path):
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "Vertraulich"
    d.sections[0].footer.paragraphs[0].text = "Version 3"
    d.add_heading("Reisekosten", 0)
    d.add_heading("Ansätze", 1)
    d.add_paragraph("file_name, 5 * 3 < 20")
    d.add_paragraph("Externe", style="List Bullet")
    t = d.add_table(3, 3)
    for r, row in enumerate([["Land", "Hotel", "Essen"], ["Schweiz", "200", "a|b"], ["", "210", "70"]]):
        for c, v in enumerate(row):
            t.cell(r, c).text = v
    t.cell(1, 0).merge(t.cell(2, 0))
    t.cell(2, 2).add_paragraph("pro Tag")
    d.element.body.insert(0, parse_xml(
        f"<w:p {W}><w:r><w:pict><w:txbxContent><w:p><w:r><w:t>Im Textfeld</w:t></w:r></w:p>"
        "</w:txbxContent></w:pict></w:r></w:p>"
    ))
    d.save(tmp_path / "a.docx")

    text = DocxLoader(str(tmp_path / "a.docx")).load()[0].page_content
    assert text.startswith("Vertraulich\n") and text.endswith("Version 3")
    assert "# Reisekosten\n" in text and "# Ansätze\n" in text
    assert "file_name, 5 * 3 < 20" in text
    assert "- Externe" in text
    assert "| Land | Hotel | Essen |\n|---|---|---|\n" in text
    assert "| Schweiz | 200 | a\\|b |" in text
    assert "| Schweiz | 210 | 70 pro Tag |" in text  # merged cell repeated, paragraphs on one line
    assert text.count("Im Textfeld") == 1


def test_docx_loses_no_text(tmp_path):
    d = docx.Document()
    d.add_paragraph("Erster Titel", style="Title")
    d.add_paragraph("Zweiter Titel", style="Title")
    d.add_paragraph("Untertitel", style="Subtitle")
    run = "<w:r><w:t>{}</w:t></w:r>".format
    for xml in (
        f'<w:p {W}>{run("Kunde: ")}<w:fldSimple w:instr="MERGEFIELD Name">{run("Muster AG")}</w:fldSimple>{run(", Zug")}</w:p>',
        f'<w:p {W}>{run("Absatz mit Anker")}<w:r><w:pict><w:txbxContent><w:p>{run("Im Textfeld")}</w:p></w:txbxContent></w:pict></w:r></w:p>',
        f'<w:customXml {W}><w:customXmlPr/><w:p>{run("In XML verpackt")}</w:p></w:customXml>',
    ):
        d.element.body.insert(len(d.element.body) - 1, parse_xml(xml))
    d.save(tmp_path / "a.docx")
    text = DocxLoader(str(tmp_path / "a.docx")).load()[0].page_content
    assert text == (
        "# Erster Titel\n\n# Zweiter Titel\n\nUntertitel\n\nKunde: Muster AG, Zug\n\n"
        "Absatz mit Anker\n\nIm Textfeld\n\nIn XML verpackt"
    )


def test_docx_cells_keep_lists_and_nested_tables(tmp_path):
    d = docx.Document()
    t = d.add_table(3, 3)
    for c, v in zip(t.rows[0].cells, ["Reihe", "2025", ""]):
        c.text = v
    t.cell(0, 1).merge(t.cell(0, 2))
    t.cell(1, 1).add_paragraph("Erstens", style="List Bullet")
    t.cell(1, 1).add_paragraph("Zweitens", style="List Bullet")
    nested = t.cell(2, 1).add_table(2, 2)
    for c, v in zip([c for r in nested.rows for c in r.cells], ["A", "B", "1", "2"]):
        c.text = v
    d.save(tmp_path / "a.docx")
    text = DocxLoader(str(tmp_path / "a.docx")).load()[0].page_content
    assert "| Reihe | 2025 | 2025 |" in text
    assert "- Erstens - Zweitens" in text
    assert "A, B; 1, 2" in text


def test_html_is_markdown_and_cannot_read_local_files(tmp_path):
    (tmp_path / "secret.txt").write_text("GEHEIM")
    secret = (tmp_path / "secret.txt").as_posix()
    (tmp_path / "a.html").write_bytes(
        f"""<html><head><meta charset="windows-1252"><title>T</title><script>var x</script></head><body>
        <h1>Zürich</h1><p>Eins</p><p>Zwei</p><iframe src="{secret}"></iframe><iframe src="file:///{secret}"></iframe>
        <table><tr><th>Land</th><th>CHF</th></tr><tr><td>Japan</td><td>70</td></tr></table>
        </body></html>""".encode("cp1252")
    )
    doc = HTMLLoader(str(tmp_path / "a.html")).load()[0]
    assert "# Zürich\n\nEins\n\nZwei" in doc.page_content
    assert "| Japan | 70 |" in doc.page_content
    assert "GEHEIM" not in doc.page_content and "var x" not in doc.page_content
    assert doc.metadata["title"] == "T"


@pytest.mark.parametrize("limit, value", [("PANDOC_TIMEOUT", 0.001), ("PANDOC_MEMORY_MB", 8)])
def test_docx_over_a_pandoc_limit_becomes_plain_text(tmp_path, monkeypatch, limit, value):
    d = docx.Document()
    d.add_heading("Titel", 1)
    for _ in range(500):
        d.add_paragraph("Inhalt " * 50)
    d.save(tmp_path / "a.docx")
    monkeypatch.setattr(loaders, limit, value)
    text = app._extract(str(tmp_path / "a.docx"), "a.docx", "")[0].page_content
    assert "Inhalt" in text and "# Titel" not in text


def test_csv_detects_separator_and_drops_bom(tmp_path):
    for sep in ",;\t|":
        (tmp_path / "a.csv").write_text(f'"Name, Ort"{sep}CHF\r\nZürich{sep}"1{sep}5"\r\n', encoding="utf-8-sig", newline="")
        docs = CSVLoader(str(tmp_path / "a.csv")).load()
        assert [d.page_content for d in docs] == [f"Name, Ort: Zürich\nCHF: 1{sep}5"]


def test_pdf_text_with_mislabelled_spaces():
    text = PDFLoader(str(FILES / "test.pdf")).load()[0].page_content
    assert "\u00ad" not in text
    assert "Die Inflation ist in den letzten Monaten" in text
    assert "SNB-Leitzins unverändert bei 0%" in text


def test_pdf_hyphens():
    clean = PDFLoader._clean_text
    assert clean("Infla\x02tion") == "Inflation"
    assert clean("SNB\x02Leitzins") == "SNB-Leitzins"
    assert clean("Hypothekar\x02und Immobilien") == "Hypothekar- und Immobilien"
    assert clean("un\u00adverändert") == "unverändert"


def test_pdf_falls_back_to_pypdf_and_runs_in_parallel(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    path = str(FILES / "test.pdf")
    read = lambda _: PDFLoader(path, mode="page").load()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(read, range(4)))
    assert all([d.page_content for d in r] == [d.page_content for d in results[0]] for r in results)
    assert results[0][3].metadata["page"] == 3

    def broken(self):
        raise RuntimeError

    monkeypatch.setattr(PDFLoader, "_page_texts", broken)
    assert "Nationalbank" in PDFLoader(path).load()[0].page_content
