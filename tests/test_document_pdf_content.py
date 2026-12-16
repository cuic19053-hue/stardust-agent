"""PDF scans, native text and field values must survive the same upload path."""
import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject, TextStringObject,
)

from server.proposal import documents


def _dictionary(**fields):
    return DictionaryObject({NameObject("/" + key): value for key, value in fields.items()})


def _pdf(*pages):
    writer = PdfWriter()
    for text, image, fields in pages:
        page = writer.add_blank_page(width=320, height=200)
        font = _dictionary(Type=NameObject("/Font"), Subtype=NameObject("/Type1"), BaseFont=NameObject("/Helvetica"))
        resources = _dictionary(Font=_dictionary(F1=writer._add_object(font)))
        items = [(10, 180, text)] if isinstance(text, str) else text
        body = "".join(f"BT /F1 12 Tf {x} {y} Td ({value}) Tj ET\n" for x, y, value in items)
        if image:
            stream = DecodedStreamObject()
            stream.update(_dictionary(Type=NameObject("/XObject"), Subtype=NameObject("/Image"),
                                      Width=NumberObject(1), Height=NumberObject(1),
                                      ColorSpace=NameObject("/DeviceGray"), BitsPerComponent=NumberObject(8)))
            stream.set_data(b"\x80")
            resources[NameObject("/XObject")] = _dictionary(Scan=writer._add_object(stream))
            body = "q 300 0 0 150 10 10 cm /Scan Do Q\n" + body
        page[NameObject("/Resources")] = resources
        contents = DecodedStreamObject()
        contents.set_data(body.encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(contents)
        annotations = ArrayObject()
        for index, (value, flags, field_flags) in enumerate(fields):
            parent = _dictionary(FT=NameObject("/Tx"), V=TextStringObject(value),
                                 T=TextStringObject(f"amount{index}"), Ff=NumberObject(field_flags))
            widget = _dictionary(Subtype=NameObject("/Widget"), F=NumberObject(flags),
                                 Rect=ArrayObject(map(NumberObject, [10, 30, 170, 60])),
                                 Parent=writer._add_object(parent))
            annotations.append(writer._add_object(widget))
        page[NameObject("/Annots")] = annotations
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.parametrize("native", ["1", "Budget"])
def test_image_is_read_even_with_a_native_header_or_page_number(monkeypatch, native):
    calls = []

    def ocr(image):
        calls.append(image)
        return f"{native}\nTravel 7654\nTravel 7654", 1

    monkeypatch.setattr(documents, "_ocr_image", ocr)
    result = documents.extract_file("mixed.pdf", _pdf((native, True, []), ("Other", False, [])))
    assert len(calls) == 1 and calls[0].startswith(b"\x89PNG")
    assert result.source_pages == [("第 1 页", native + "\nTravel 7654\nTravel 7654"), ("第 2 页", "Other")]
    assert result.low_confidence_count == 1 and "低置信度" in result.warning
    assert result.text.count("Travel 7654") == 2


@pytest.mark.parametrize("scan", ["Item\nCost\nTravel\n4321", "Item Cost\nTravel 4321"])
def test_mixed_pdf_indexes_a_native_table_row_only_once(monkeypatch, scan):
    items = [(10, 180, "Item"), (165, 180, "Cost"), (10, 150, "Travel"), (165, 150, "4321")]
    monkeypatch.setattr(documents, "_ocr_image", lambda _: (scan, 0))
    result = documents.extract_file("mixed.pdf", _pdf((items, True, [])))
    assert result.source_pages == [("第 1 页", "Item | Cost\nTravel | 4321")]
    assert result.text.count("4321") == 1 and "空白页" not in result.warning
    assert sum(text.count("4321") for _, text in documents.located_chunks(result.text)) == 1


def test_ocr_dedup_requires_a_complete_row_and_respects_occurrence_counts():
    from server.proposal.pdf_content import _supplement

    native = "Item | Cost\nTravel | 4321"
    scan = "Item\nCost\nTravel\n4321\nTravel\n4321\nHotel\n4321\n4321"
    assert _supplement(native, scan) == "Travel\n4321\nHotel\n4321\n4321"
    assert _supplement(native, "Travel\n7654\nHotel\n4321") == "Travel\n7654\nHotel\n4321"
    repeated = "Travel | 4321\nTravel | 4321"
    assert _supplement(repeated, "Travel 4321\nTravel\n4321\nTravel | 4321") == "Travel | 4321"
    assert _supplement("Lab kit | 2 | 4321", "Lab kit\n2\n4321\nKit\n2\n4321") == "Kit\n2\n4321"


def test_fields_belong_to_their_page_and_hidden_values_are_excluded(monkeypatch):
    monkeypatch.setattr(documents, "_ocr_image", lambda _: pytest.fail("no raster scan"))
    fields = [("8765", 4, 0), ("hidden", 2, 0), ("password", 4, 8192), ("no-view", 32, 0)]
    result = documents.extract_file("form.pdf", _pdf(("Amount", False, fields), ("Other", False, [])))
    assert result.text.count("8765") == 1 and "8765" in result.source_pages[0][1]
    assert result.source_pages[1] == ("第 2 页", "Other")
    assert all(value not in result.text + result.warning for value, *_ in fields[1:])
    assert "表单" in result.warning


def test_no_text_or_only_page_number_does_not_pass_as_success(monkeypatch):
    monkeypatch.setattr(documents, "_ocr_image", lambda _: ("", 0))
    result = documents.extract_file("empty.pdf", _pdf(("1", True, []), ("", False, []), ("", False, [])))
    assert not result.text and result.source_pages == [] and result.status == "needs_review"
    for page in (1, 2, 3):
        assert f"第 {page} 页" in result.warning


def test_ocr_error_does_not_drop_native_text_or_expose_exception(monkeypatch):
    def fail(_):
        raise RuntimeError("/private/diagnostic-path")

    monkeypatch.setattr(documents, "_ocr_image", fail)
    result = documents.extract_file("mixed.pdf", _pdf(("Budget", True, []), ("Other", False, [])))
    assert result.source_pages == [("第 1 页", "Budget"), ("第 2 页", "Other")]
    assert result.status == "needs_review" and "第 1 页未能识别" in result.warning
    assert "private" not in result.warning


def test_empty_image_has_no_indexable_label(monkeypatch):
    monkeypatch.setattr(documents, "_ocr_image", lambda _: ("  \n", 0))
    result = documents.extract_file("empty.png", b"image")
    assert result.status == "needs_review" and result.warning
    assert result.text == "" and not result.source_pages
    assert not documents.located_chunks(result.text)
    assert not documents.located_chunks("[图片 OCR]")  # Previously saved, empty result.


def test_native_numeric_content_without_a_scan_is_not_dropped():
    result = documents.extract_file("number.pdf", _pdf(("1", False, [])))
    assert result.source_pages == [("第 1 页", "1")]
