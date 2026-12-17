"""校验 e2e/corpus 合成测试数据标识与真值完整性。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_ROOT = REPO_ROOT / "e2e" / "corpus"
EXPECTED_PACKS = ("finance", "gov", "legal", "medical")
SYNTHETIC_HEADER_PREFIX = "[合成测试数据 / SYNTHETIC TEST DATA]"


@pytest.mark.skipif(not CORPUS_ROOT.is_dir(), reason="仅在完整仓库检出包含 e2e/corpus 时运行")
def test_e2e_corpus_has_synthetic_markers_and_valid_ground_truth() -> None:
    """确认 e2e 语料目录说明、expected.json 元数据及每份语料首行均带合成数据标识。"""
    readme = CORPUS_ROOT / "README.md"
    assert readme.is_file(), "缺少 e2e/corpus/README.md"
    readme_text = readme.read_text(encoding="utf-8")
    assert "SYNTHETIC TEST DATA" in readme_text

    seen_txt: set[Path] = set()
    for pack in EXPECTED_PACKS:
        pack_dir = CORPUS_ROOT / pack
        expected_path = pack_dir / "expected.json"
        assert expected_path.is_file(), f"缺少 {expected_path}"
        expected = json.loads(expected_path.read_text(encoding="utf-8"))

        assert expected.get("_synthetic") is True, f"{pack}/expected.json 缺少 _synthetic: true"
        assert expected.get("_data_source") == "synthetic", f"{pack}/expected.json 缺少 _data_source: synthetic"
        assert str(expected.get("_disclaimer") or "").strip(), f"{pack}/expected.json 缺少 _disclaimer"

        for filename, groups in expected.items():
            if filename.startswith("_"):
                continue
            sample_path = pack_dir / filename
            assert sample_path.is_file(), f"expected.json 引用的样本不存在: {sample_path}"
            seen_txt.add(sample_path.resolve())

            content = sample_path.read_text(encoding="utf-8")
            first_line = content.splitlines()[0] if content.splitlines() else ""
            assert first_line.startswith(SYNTHETIC_HEADER_PREFIX), (
                f"{pack}/{filename} 首行缺少合成测试数据标识"
            )

            for category in ("identity", "standard", "domain"):
                for item in groups.get(category, []):
                    assert item["text"] in content, (
                        f"{pack}/{filename} 缺失真值文本: {item['text']}"
                    )

    # 防止目录下存在未在 expected.json 中登记且未标注的散落 .txt 文件
    all_txt = {path.resolve() for path in CORPUS_ROOT.rglob("*.txt")}
    assert all_txt == seen_txt, f"e2e/corpus 存在未登记或缺失的 .txt 样本: {all_txt ^ seen_txt}"
