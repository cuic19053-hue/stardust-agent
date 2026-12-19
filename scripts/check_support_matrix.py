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

    for skill in skills:
        display_name = skill.get("display_name")
        if not display_name or display_name not in matrix:
            errors.append(f"支持矩阵缺少赛道：{display_name or skill.get('id', '<unknown>')}")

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
