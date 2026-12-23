"""支持矩阵必须准确反映每个赛道的等级。"""
import json

from scripts import check_support_matrix


def test_matrix_rejects_swapped_levels(tmp_path, monkeypatch):
    matrix = check_support_matrix.MATRIX.read_text(encoding="utf-8")
    matrix = matrix.replace(
        "大创·创新训练 | 国家级项目立项逻辑评测",
        "国家级项目立项逻辑评测 | 大创·创新训练",
    )
    path = tmp_path / "matrix.md"
    path.write_text(matrix, encoding="utf-8")
    monkeypatch.setattr(check_support_matrix, "MATRIX", path)
    errors = check_support_matrix.check()
    assert any("大创·创新训练" in error and "等级不符" in error for error in errors)
    assert any("国家级项目立项逻辑评测" in error and "等级不符" in error for error in errors)


def test_matrix_rejects_unknown_support_level(tmp_path, monkeypatch):
    index = json.loads(check_support_matrix.INDEX.read_text(encoding="utf-8"))
    index["skills"][0]["support_level"] = "unknown"
    path = tmp_path / "index.json"
    path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(check_support_matrix, "INDEX", path)
    assert any("支持等级无效" in error for error in check_support_matrix.check())
