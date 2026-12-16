"""Document structure must survive extraction, confirmation and retrieval."""
import io

from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from server.proposal.documents import extract_file, located_chunks
from server.proposal.document_review import review_document
from server.proposal.retrieval import ProjectRetriever
from server.proposal.storage import Store


def extract(doc):
    stream = io.BytesIO()
    doc.save(stream)
    return extract_file("材料.docx", stream.getvalue())


def table(parent, rows):
    t = parent.add_table(rows=len(rows), cols=len(rows[0]))
    for row, values in zip(t.rows, rows):
        for c, v in zip(row.cells, values):
            c.text = v
    return t


def indexed(tmp_path, result, name="材料.docx"):
    store = Store(tmp_path)
    pid = store.create_project()["id"]
    retriever = ProjectRetriever(store, object())
    doc = store.add_document(pid, name, str(tmp_path / name), "source", "application/octet-stream")
    store.update_document_extraction(doc["id"], result.text, result.status, result.warning)
    assert not store.chunks_for_project(pid)
    doc = store.get_document(doc["id"])
    review_document(store, retriever, doc, result.text, True, doc["review_revision"])
    return retriever, pid


def test_only_nested_table_in_merged_cell_is_searchable_once(tmp_path):
    doc = Document()
    outer = doc.add_table(rows=2, cols=2)
    parent = outer.cell(0, 0).merge(outer.cell(1, 1))
    inner = table(parent, [["姓名", "签到时间"], ["张三", "09:00"], ["李四", "09:30"]])
    inner.cell(1, 1).add_paragraph("已核对")
    result = extract(doc)
    expected = "姓名 | 签到时间\n张三 | 09:00\n已核对\n李四 | 09:30"
    assert result.source_pages == [("表格 1 第 1 行", expected)]
    assert result.text == "[表格 1 第 1 行] " + expected
    retriever, pid = indexed(tmp_path, result)
    hits = retriever.search(pid, "张三")["results"]
    assert len(hits) == 1 and hits[0]["source_ref"] == "表格 1 第 1 行"
    assert hits[0]["text"].count("张三 | 09:00") == 1


def test_nested_order_and_two_equal_payments_are_preserved():
    doc = Document()
    parent = table(doc, [["经费清单"]]).cell(0, 0)
    inner = table(parent, [["采购"]]).cell(0, 0)
    budget = table(inner, [["设备费", "", "3000元", ""], ["材料费", "", "3000元", ""]])
    budget.cell(0, 0).merge(budget.cell(0, 1))
    budget.cell(0, 2).merge(budget.cell(0, 3))
    inner.add_paragraph("采购结束")
    parent.add_paragraph("审核通过")
    result = extract(doc)
    assert result.source_pages == [("表格 1 第 1 行",
        "经费清单\n采购\n设备费 |  | 3000元\n材料费 |  | 3000元\n采购结束\n审核通过")]
    assert result.text.count("3000元") == 2


def test_vertical_merge_and_empty_columns_keep_cost_attribution():
    doc = Document()
    t = table(doc, [["科目", "拨款", "自筹", "合计"], ["设备费", "", "1200元", "2400元"],
                    ["差旅费", "1200元", "", ""]])
    t.cell(1, 3).merge(t.cell(2, 3))
    t.add_row().cells[2].text = "备注"
    result = extract(doc)
    assert result.source_pages == [
        ("表格 1 第 1 行", "科目 | 拨款 | 自筹 | 合计"),
        ("表格 1 第 2 行", "设备费 |  | 1200元 | 2400元"),
        ("表格 1 第 3 行", "差旅费 | 1200元"),
        ("表格 1 第 4 行", " |  | 备注"),
    ]
    assert result.text.count("2400元") == 1


def test_skipped_grid_columns_are_distinct_from_leading_text():
    doc = Document()
    t = table(doc, [["项目", "金额"], ["", "1950元"]])
    row = t.rows[1]._tr
    row.remove(row.tc_lst[0])
    row.get_or_add_trPr().append(parse_xml(f'<w:gridBefore {nsdecls("w")} w:val="1"/>'))
    assert extract(doc).source_pages[-1] == ("表格 1 第 2 行", " | 1950元")


def test_long_table_and_text_continuations_keep_their_locations():
    for ref in ["表格 1 第 8 行", "行 6"]:
        text = f"[{ref}] " + "说明" * 1100 + "XZ1948"
        parts = located_chunks(text)
        assert len(parts) > 2 and all(r == ref and p in text for r, p in parts)


def _native_pdf(*pages):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for items in pages:
        page = writer.add_blank_page(width=460, height=600)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
        stream = DecodedStreamObject()
        stream.set_data("".join(f"BT /F1 14 Tf {x} {y} Td ({line}) Tj ET\n"
                                for x, y, line in items).encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return extract_file("预算.pdf", buf.getvalue())


def test_pdf_column_major_content_keeps_amounts_on_their_visual_rows():
    result = _native_pdf([(30, 560, "Item"), (30, 510, "Travel"), (30, 460, "Tuition"),
                          (235, 560, "Cost"), (235, 510, "4135"), (235, 460, "9286")])
    assert result.source_pages == [("第 1 页", "Item | Cost\nTravel | 4135\nTuition | 9286")]
    assert result.text.count("4135") == 1


def test_split_pdf_returns_two_distinct_page_sources_in_both_directions(tmp_path):
    result = _native_pdf([(20, 540, "Category                  Amount"), (20, 55, "Lab equipment")],
                         [(20, 520, "                     5432"), (20, 470, "Travel                   900")])
    retriever, pid = indexed(tmp_path, result, "预算.pdf")
    assert len(result.source_pages) == 2 and "跨页" in result.warning
    for query, first_ref in (("equipment", "第 1 页"), ("5432", "第 2 页")):
        hits = retriever.search(pid, query, top_k=2)["results"]
        assert hits[0]["source_ref"] == first_ref
        assert len(hits) == 2 and len({h["chunk_id"] for h in hits}) == 2
        assert {h["source_ref"]: h["text"] for h in hits} == {
            ref: f"[{ref}]\n{text}" for ref, text in result.source_pages}
        assert len(retriever.search(pid, query, top_k=1)["results"]) == 1


def _pdf_rows(*rows):
    return [(x, 550 - 45 * i, value) for i, row in enumerate(rows)
            for x, value in zip((30, 230), row) if value]


def test_middle_page_prefers_a_split_row_over_a_repeated_header(tmp_path):
    result = _native_pdf(
        _pdf_rows(("Item", "Cost"), ("Paper", "1350")),
        _pdf_rows(("Item", "Cost"), ("Goggles", "372"), ("Microscope",)),
        _pdf_rows(("", "5467"), ("Fees", "870")),
    )
    retriever, pid = indexed(tmp_path, result, "预算.pdf")
    hits = retriever.search(pid, "Microscope", top_k=2)["results"]
    assert [h["source_ref"] for h in hits] == ["第 2 页", "第 3 页"]
    assert hits[1]["context_only"] and hits[1]["score"] == 0
    assert "5467" in hits[1]["text"] and "5467" not in hits[0]["text"]
    assert hits[0]["chunk_id"] != hits[1]["chunk_id"]


def test_two_split_boundaries_follow_the_matched_value_or_label(tmp_path):
    result = _native_pdf(
        _pdf_rows(("Item", "Cost"), ("Paper",)),
        _pdf_rows(("", "1350"), ("Goggles", "372"), ("Item", "Cost"), ("Microscope",)),
        _pdf_rows(("", "5467"), ("Fees", "870")),
    )
    retriever, pid = indexed(tmp_path, result, "预算.pdf")
    for query, neighbor in (("1350", "第 1 页"), ("Microscope", "第 3 页")):
        hits = retriever.search(pid, query, top_k=2)["results"]
        assert [h["source_ref"] for h in hits] == ["第 2 页", neighbor]


def test_completed_budget_does_not_link_to_a_new_table_with_the_same_header(tmp_path):
    result = _native_pdf(
        _pdf_rows(("Department Alpha",), ("Item", "Cost"), ("Microscope", "1250"), ("Total", "1250")),
        _pdf_rows(("Item", "Cost"), ("Coral", "9999"), ("Total", "9999"), ("Department Bravo",)),
        _pdf_rows(("Microscope",), ("Study Notes",)),
    )
    retriever, pid = indexed(tmp_path, result, "预算.pdf")
    for limit in (2, 3):
        hits = retriever.search(pid, "Microscope Alpha", top_k=limit)["results"]
        assert [h["source_ref"] for h in hits] == ["第 1 页", "第 3 页"]
        assert all(h["score"] > 0 for h in hits)
    assert "跨页" not in result.warning


def test_table_context_can_fill_a_free_slot_but_never_replace_a_hit(tmp_path):
    result = _native_pdf(
        _pdf_rows(("Department Alpha",), ("Item", "Cost"), ("Microscope", "1250")),
        _pdf_rows(("Item", "Cost"), ("Coral", "9999")),
        _pdf_rows(("Microscope",), ("Study Notes",)),
    )
    retriever, pid = indexed(tmp_path, result, "预算.pdf")
    hits = retriever.search(pid, "Microscope Alpha", top_k=2)["results"]
    assert [h["source_ref"] for h in hits] == ["第 1 页", "第 3 页"]
    expanded = retriever.search(pid, "Microscope Alpha", top_k=3)["results"]
    assert expanded[:2] == hits
    assert expanded[2]["source_ref"] == "第 2 页" and expanded[2]["context_only"]


def test_budget_totals_close_the_table_without_hiding_ordinary_items():
    from server.proposal.pdf_tables import continuation

    right = "项目 | 金额\n耗材费 | 1200"
    for label in ("合 计", "总计：", "TOTAL", "Grand Total"):
        left = f"项目 | 金额\n设备费 | 3000\n{label} | 3000"
        assert not continuation(left, right)
        assert not continuation(left + "\n新项目", "1800\n图书 | 800")
    assert continuation("项目 | 金额\nTotal station | 3000", right)


def test_adjacent_pdf_tables_need_evidence_and_the_same_document():
    from server.proposal.pdf_tables import continuation

    left = "科目 | 金额（元）\n设备费 | 3000\n实验材料费"
    right = "1200\n差旅费 | 500"
    assert continuation(left, right)
    assert continuation("项目 | 金额\n设备费 | 3000", "项目 | 金额\n耗材费 | 1200")
    assert continuation("姓名 | 签到时间\n张三 | 09:00", "姓名 | 签到时间\n李四 | 09:01")
    assert not continuation(left, "1200")
    assert not continuation(left, "下一章\n1200\n差旅费 | 500")
    assert not continuation("上一页正文", right)
    assert not continuation("科目 | 金额\n设备费 | 3000", right)
    assert not continuation("项目 | 金额\n设备费 | 3000", "项目 | 数量\n耗材费 | 1200")

    class Store:
        def chunks_for_project(self, _pid):
            return [{"id": str(i), "document_id": doc, "source_name": "同名.pdf",
                     "content": f"[第 {n} 页]\n{body}", "source_ref": f"第 {n} 页"}
                    for i, (doc, n, body) in enumerate([("a", 1, left), ("b", 2, right), ("a", 3, right)])]

    hits = ProjectRetriever(Store(), object()).search("one", "实验材料费")["results"]
    assert [h["chunk_id"] for h in hits] == ["0"]


def test_native_split_signin_at_distinct_coordinates_keeps_original_sources(tmp_path):
    result = _native_pdf(
        [(30, 560, "Name"), (240, 560, "Time"), (30, 40, "Alice")],
        [(240, 560, "09:02"), (30, 510, "Bob"), (240, 510, "09:30")],
    )
    assert result.source_pages == [("第 1 页", "Name | Time\nAlice"),
                                   ("第 2 页", "09:02\nBob | 09:30")]
    retriever, pid = indexed(tmp_path, result, "签到.PDF")
    hits = retriever.search(pid, "Alice")["results"]
    assert [h["source_ref"] for h in hits] == ["第 1 页", "第 2 页"]
    assert hits[1]["context_only"] and hits[1]["score"] == 0
    assert "09:02" not in hits[0]["text"] and "Alice" not in hits[1]["text"]
    explicit = retriever.search(pid, "Alice 第1页")["results"]
    assert not any(h.get("context_only") for h in explicit)


def test_layout_failure_or_text_loss_preserves_the_native_text():
    from server.proposal.pdf_tables import native_table_text

    class Page:
        def extract_text(self, **_kwargs):
            return "Item     Cost\nBooks    800"

    class BrokenPage:
        def extract_text(self, **_kwargs):
            raise ValueError("unsupported font")

    plain = "Item\nBooks\nCost\n800\n800"
    for page in (Page(), BrokenPage()):
        assert native_table_text(page, plain) == plain


def test_incomplete_table_warns_without_pairing_a_page_number():
    from server.proposal.pdf_tables import boundary_warning, continuation

    left = "科目 | 金额\n设备费"
    for right in ("2\n图书 | 300", "1200\n正文", "09:00\n图书 | 300", "1200\n图书 | | 300"):
        assert not continuation(left, right)
        assert "未自动关联" in boundary_warning(left, right, 1)
    assert continuation("姓名 | 签到时间\n示例甲", "09:00\n示例乙 | 09:02")


def test_database_context_fetch_rechecks_scope_and_skips_stale_or_partial_pages(tmp_path, monkeypatch):
    from server.proposal.supabase_store import SupabaseStore

    monkeypatch.setenv("RAG_DB_SEARCH_ENABLED", "true")
    store = SupabaseStore("https://example.supabase.co", "test-key", tmp_path, service_role_key="")
    monkeypatch.setattr(store, "_identity", lambda: {"user_id": "test"})
    left = dict(id="a", document_id="one", source_name="预算.pdf", source_ref="第 1 页",
                content="[第 1 页]\n项目 | 金额\n设备费")
    right = dict(id="b", document_id="one", source_name="预算.pdf", source_ref="第 2 页",
                 content="[第 2 页]\n1200\n图书 | 300")
    candidates = [left, right]
    calls = []

    def rest(table, *args, **kwargs):
        if table == "rpc/rag_project_search":
            return [dict(left, lexical_score=1)]
        assert table == "chunks"
        params = kwargs["params"]
        assert params["project_id"] == params["documents.project_id"] == "eq.proj"
        assert params["document_id"] == "eq.one"
        assert params["documents.confirmed"] == "eq.true"
        assert params["documents.confirmation_origin"] == "eq.user"
        assert params["documents.kind"] == "neq.template"
        assert params["source_ref"] == 'in.("第 1 页","第 2 页")' and params["limit"] == "4"
        calls.append(table)
        return candidates

    monkeypatch.setattr(store, "_rest", rest)
    retriever = ProjectRetriever(store, object())

    def search():
        return [h["chunk_id"] for h in retriever.search("proj", "设备费")["results"]]

    assert search() == ["a", "b"] and calls == ["chunks"]
    candidates[:] = [dict(left, id="new"), right]
    assert search() == ["a"]
    candidates[:] = [left, right, dict(right, id="other", content="more from the same page")]
    assert search() == ["a"]
    candidates[:] = [left, dict(right, document_id="other")]
    assert search() == ["a"]


def test_table_search_cannot_cite_an_unrelated_heading_or_a_different_table(tmp_path):
    from server.proposal.claim_audit import located_hits

    doc = Document()
    doc.add_paragraph("本页有两组签到")
    table(doc, [["姓名", "签到时间"], ["示例甲", "08:00"]])
    table(doc, [["姓名", "签到时间"], ["示例乙", "11:45"]])
    doc.add_paragraph("活动结束")
    result = extract(doc)
    retriever, pid = indexed(tmp_path, result)
    hits = retriever.search(pid, "11:45")["results"]
    assert len(hits) == 1 and hits[0]["source_ref"] == "表格 2 第 1 行"
    assert "签到时间" in hits[0]["text"] and "示例甲" not in hits[0]["text"]
    document = {"id": hits[0]["document_id"], "extracted_text": result.text}
    assert [h["source_ref"] for h in located_hits(hits, [document]) if "11:45" in h["text"]] == ["表格 2 第 2 行"]
