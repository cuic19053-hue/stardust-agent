"""检查赛道支持矩阵是否覆盖当前 index.json 中的全部赛道。"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "index.json"
MATRIX = ROOT / "docs" / "SUPPORT_MATRIX.md"


def check() -> list[str]:
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    matrix = MATRIX.read_text(encoding="utf-8")
    skills = index.get("skills") or []
    errors: list[str] = []

    expected_counts = Counter(skill.get("support_level") for skill in skills)
    count_line = (
        f"当前索引包含 **{len(skills)} 个赛道**，其中 "
        f"**{expected_counts.get('specialized_draft', 0)} 个为 `specialized_draft`，"
        f"{expected_counts.get('standard_draft', 0)} 个为 `standard_draft`**"
    )
    if count_line not in matrix:
        errors.append("支持矩阵中的赛道数量或支持等级统计与 index.json 不一致")

    # 只读取矩阵表格，而不是在整篇文档中搜索名称；每个名称必须落在正确的等级列。
    table = matrix.partition("## 当前矩阵")[2].partition("\n## ")[0]
    entries: dict[str, list[str]] = {}
    levels = ("specialized_draft", "standard_draft")
    for line in table.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 4 or not cells[1].isdigit():
            continue
        names_in_row = 0
        for level, cell in zip(levels, cells[2:]):
            names = [] if cell == "—" else [name.strip() for name in cell.split("、")]
            names_in_row += len(names)
            for name in names:
                entries.setdefault(name, []).append(level)
        if names_in_row != int(cells[1]):
            errors.append(f"支持矩阵分类 {cells[0]} 的数量不正确")

    expected_names = set()
    for skill in skills:
        name = skill.get("display_name")
        level = skill.get("support_level")
        if not name or level not in levels:
            errors.append(f"赛道名称或支持等级无效：{name or skill.get('id', '<unknown>')}")
            continue
        expected_names.add(name)
        if entries.get(name) != [level]:
            errors.append(f"支持矩阵中赛道 {name} 缺失、重复或支持等级不符：期望 {level}")
    for name in entries.keys() - expected_names:
        errors.append(f"支持矩阵包含索引中不存在的赛道：{name}")

    declared_total = re.search(r"当前索引包含 \*\*(\d+) 个赛道", matrix)
    if declared_total and int(declared_total.group(1)) != len(skills):
        errors.append("支持矩阵声明的赛道总数与 index.json 不一致")

    return errors


def main() -> int:
    errors = check()
    if errors:
        for error in errors:
            print(f"ERROR: {error}")
        return 1
    print("支持矩阵检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
