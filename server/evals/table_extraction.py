"""Offline checks on three public university forms. Supply the files in --template-dir.

The blank originals stay on disk. Synthetic values are added to in-memory copies.
Run python -m server.evals.table_extraction --template-dir <directory>.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path

from docx import Document

from ..proposal.documents import extract_file

FORMS = {
    "research.docx": (
        "https://cxcygl.csu.edu.cn/cms/front/article/download?aid=121&id=112",
        "acff9679ec0d4771556f1c1da572afe39aa69a868361fb7b77bf4abfcf52b010",
    ),
    "scholarship.docx": (
        "https://info.zzuli.edu.cn/_upload/article/files/86/2c/5b6e061d4814bd1c0e751659cc2e/"
        "107cf5c6-e220-4127-b346-e0fdba4b0b58.docx",
        "f9e6dd5a73946999fbbb3c78cf1f6e4df3ca2bac1798133088b5e97f697655ae",
    ),
    "challenge.pdf": (
        "https://me.seu.edu.cn/_upload/article/files/e7/67/4ace5c2149ba8158bb1967abd7c8/"
        "0f27a944-479c-42ca-b05c-cb6e9c4bceaf.pdf",
        "ea3ea0cf2139fa418ebdff6148e696398111a3212d3da007cf008ef5e6cd93ad",
    ),
}


def _fill(name, data):
    if name.endswith(".pdf"):
        return data
    doc = Document(io.BytesIO(data))
    if name == "research.docx":
        budget = doc.tables[2]
        budget.cell(9, 3).text = "1357元"
        budget.cell(11, 4).text = "1357元"
    else:
        awards = doc.tables[0]
        awards.cell(8, 2).text = "测试奖项A"
        awards.cell(8, 14).text = "测试单位B"
        nested = awards.cell(12, 1).add_table(rows=2, cols=2)
        for row, values in zip(nested.rows, [("姓名", "签到时间"), ("示例甲", "09:17")]):
            for cell, value in zip(row.cells, values):
                cell.text = value
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def evaluate(directory: Path):
    results = {}
    for name, (url, sha) in FORMS.items():
        data = (directory / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != sha:
            raise ValueError(f"Unexpected form version for {name}. Reference: {url}")
        extracted = extract_file(name, _fill(name, data))
        parts = dict(extracted.source_pages or [])
        if name == "research.docx":
            checks = {
                "two_level_header": parts["表格 3 第 2 行"] == " |  |  | 前半阶段 | 后半阶段",
                "first_period": parts["表格 3 第 10 行"].split(" | ")[1:] == ["", "", "1357元"],
                "second_period": parts["表格 3 第 12 行"].split(" | ")[1:] == ["", "", "", "1357元"],
                "independent_equal_values": extracted.text.count("1357元") == 2,
            }
        elif name == "scholarship.docx":
            awards = parts["表格 1 第 9 行"].split(" | ")
            checks = {
                "vertical_merge": extracted.text.count("主要获奖情况") == 1,
                "horizontal_merge": extracted.text.count("测试奖项A") == extracted.text.count("测试单位B") == 1,
                "grid_positions": len(awards) == 15 and awards[2] == "测试奖项A" and awards[14] == "测试单位B",
                "nested_in_merged_cell": "示例甲 | 09:17" in parts["表格 1 第 13 行"] and extracted.text.count("示例甲") == 1,
            }
        else:
            checks = {f"page_{n}": token in "".join(parts[f"第 {n} 页"].split())
                      for n, token in [(11, "自然科学类学术论文"), (12, "学术论文文摘"),
                                       (14, "社会科学类调查报告"), (17, "科技发明制作")]}
        results[name] = {"source": url, "sha256": sha, "checks": checks}
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template-dir", type=Path, required=True)
    results = evaluate(parser.parse_args().template_dir)
    print(json.dumps(results, indent=2, ensure_ascii=False))
    if not all(all(result["checks"].values()) for result in results.values()):
        raise SystemExit(1)
