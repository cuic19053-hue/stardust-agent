"""Same-process regressions for the native libraries used by the material worker."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier

import pytest
from PIL import Image

from server.proposal import documents, material_export
from utils import layout_audit, pdfium_render

pymupdf = pytest.importorskip("pymupdf", reason="install the worker extra for native Word preview tests")


def make_pdf(path, index):
    with pymupdf.open() as doc:
        page = doc.new_page(width=120, height=90)
        page.insert_text((10, 30), f"Applicant {index}")
        scan = doc.new_page(width=120, height=90)
        color = tuple(int(channel == index) for channel in range(3))
        scan.draw_rect(scan.rect, fill=color, color=color)
        doc.save(path)


def test_three_concurrent_pdf_previews_geometry_and_scan_extraction(tmp_path, monkeypatch):
    start = Barrier(3)
    for index in range(3):
        folder = tmp_path / str(index)
        folder.mkdir()
        make_pdf(folder / "proposal.pdf", index)

    # Only the OCR classifier is replaced. Identify the actual PDFium raster
    # fed into OCR by its centre pixel, independently of the job's filename.
    def identify_color(png):
        with Image.open(BytesIO(png)) as image:
            pixel = image.convert("RGB").getpixel((50, 50))
        return f"Scan {pixel.index(255)}", 0

    monkeypatch.setattr(documents, "_ocr_image", identify_color)

    def worker(index):
        folder = tmp_path / str(index)
        pdf = folder / "proposal.pdf"
        for iteration in range(6):
            start.wait(timeout=20)
            # Exercise preview/preview and preview/upload contention.
            if iteration and index == iteration % 3:
                extraction = documents.extract_file("scan.pdf", pdf.read_bytes())
                assert extraction.source_pages == [("第 1 页", f"Applicant {index}"), ("第 2 页", f"Scan {index}")]
            checks = []
            assert material_export._render_pdf_previews(pdf, folder, checks) == ["page-001.png", "page-002.png"]
            assert not checks
            with Image.open(folder / "page-002.png") as preview:
                assert preview.size == (150, 113)
                assert preview.convert("RGB").getpixel((50, 50)) == tuple(255 * (c == index) for c in range(3))
            report = layout_audit.Report(path=str(pdf))
            layout_audit.check_rendered(report, pdf)
            assert report.stats["pages"] == 2 and not report.skipped

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(worker, range(3)))


def test_native_handles_closed_on_output_and_audit_failure(tmp_path, monkeypatch):
    import pypdfium2

    pdf = tmp_path / "input.pdf"
    make_pdf(pdf, 0)
    handles = []

    def track_lifetime(cls):
        original_init = cls.__init__
        original_close = cls.close

        def initialize(instance, *args, **kwargs):
            assert pdfium_render._PDFIUM_LOCK.locked()
            original_init(instance, *args, **kwargs)
            handles.append(instance)  # Keep live references so GC cannot mask a missing close.

        def close(instance, *args, **kwargs):
            assert pdfium_render._PDFIUM_LOCK.locked()
            return original_close(instance, *args, **kwargs)

        monkeypatch.setattr(cls, "__init__", initialize)
        monkeypatch.setattr(cls, "close", close)

    types = {pypdfium2.PdfDocument, pypdfium2.PdfPage, pypdfium2.PdfTextPage, pypdfium2.PdfBitmap}
    for cls in types:
        track_lifetime(cls)
    with pytest.raises(FileNotFoundError):
        material_export._render_pdf_previews(pdf, tmp_path / "missing", [])
    assert {type(obj) for obj in handles} == types
    assert all(not obj.raw for obj in handles)

    geometry_docs = []

    def fail_geometry(report, document):
        assert layout_audit._MUPDF_LOCK.locked()
        geometry_docs.append(document)
        raise RuntimeError("audit interrupted")

    monkeypatch.setattr(layout_audit, "_check_geometry", fail_geometry)
    with pytest.raises(RuntimeError, match="audit interrupted"):
        layout_audit.check_rendered(layout_audit.Report(path=str(pdf)), pdf)
    assert geometry_docs[0].is_closed
