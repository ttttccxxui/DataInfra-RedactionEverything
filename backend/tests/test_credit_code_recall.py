"""统一社会信用代码：模型值校验 + 标签直读兜底。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.services.ocr_has_vision_service import OcrHasVisionService, OCRTextBlock
from app.services.vision.ocr_credit_code import (
    extract_labeled_credit_codes,
    normalize_credit_code_candidate,
)
from app.services.vision.ocr_pipeline import run_has_text_analysis

CODE = "91441900000000000X"  # 形状合法、校验位故意不合法


def test_credit_code_is_default_enabled_in_both_presets() -> None:
    config_dir = Path(__file__).resolve().parents[1] / "config"
    pipeline = json.loads((config_dir / "preset_pipeline_types.json").read_text(encoding="utf-8"))
    entity = json.loads((config_dir / "preset_entity_types.json").read_text(encoding="utf-8"))

    assert next(item for item in pipeline["ocr_has"] if item["id"] == "CREDIT_CODE")["default_enabled"] is True
    assert entity["CREDIT_CODE"]["default_enabled"] is True



def _block(text: str, left: int = 40, top: int = 200, char_width: int = 12) -> OCRTextBlock:
    chars = []
    cursor = left
    for char in text:
        chars.append({
            "c": char,
            "x1": cursor,
            "y1": top,
            "x2": cursor + char_width,
            "y2": top + 20,
        })
        cursor += char_width
    return OCRTextBlock(
        text=text,
        polygon=[[left, top], [cursor, top], [cursor, top + 20], [left, top + 20]],
        confidence=0.98,
        chars=chars,
    )


class _CreditCodeType:
    id = "CREDIT_CODE"
    name = "统一社会信用代码"


class _StubHasClient:
    def __init__(self, result: dict[str, list[str]]) -> None:
        self.result = result
        self.requested_types: list[str] | None = None

    def ner(self, text: str, entity_types=None, **kwargs) -> dict[str, list[str]]:
        self.requested_types = list(entity_types or [])
        return dict(self.result)


def test_normalize_accepts_official_code() -> None:
    assert normalize_credit_code_candidate(CODE) == CODE
    assert normalize_credit_code_candidate(CODE.lower()) == CODE
    assert normalize_credit_code_candidate(f"  {CODE}\n") == CODE


def test_normalize_strips_label_and_punctuation() -> None:
    assert normalize_credit_code_candidate(f"统一社会信用代码：{CODE}") == CODE
    assert normalize_credit_code_candidate(f"统一社会信用代码/纳税人识别号：{CODE}。") == CODE


def test_normalize_folds_ocr_confusables() -> None:
    # O/I/S/V/Z 是官方字母表刻意排除的易混字符，OCR 常见误读折回后可召回。
    assert normalize_credit_code_candidate("91441900000000000O") == "914419000000000000"
    assert normalize_credit_code_candidate("91441900000000000Z") == "914419000000000002"


def test_normalize_rejects_label_page_number_and_case_number() -> None:
    for value in (
        "统一社会信用代码：",
        "法定代表人：",
        "第1页",
        "某某律所某诉字（2026）第号",
        "91310115MA1K3X3BL",  # 17 位 OCR 漏字，交由既有 fuzzy 召回链路，不在这里放行
    ):
        assert normalize_credit_code_candidate(value) is None


def test_extract_labeled_code_joins_ocr_spacing_and_label_variants() -> None:
    assert extract_labeled_credit_codes("统一社会信用代码：9144 1900 0000 0000 0X") == [CODE]
    assert extract_labeled_credit_codes("统一社会信用代码\n91441900000000000X") == [CODE]
    assert extract_labeled_credit_codes("统一社会信用代码/纳税人识别号：91441900000000000X") == [CODE]


def test_extract_labeled_code_requires_the_label_to_own_the_value() -> None:
    assert extract_labeled_credit_codes("合同编号：91441900000000000X") == []
    assert extract_labeled_credit_codes(
        "统一社会信用代码：详见营业执照复印件，附件编号91441900000000000X"
    ) == []


def test_service_recall_crops_the_value_and_respects_selection() -> None:
    block = _block(f"统一社会信用代码：{CODE}")
    service = OcrHasVisionService.__new__(OcrHasVisionService)

    regions = service._apply_credit_code_recall([block], ["CREDIT_CODE"], [])

    assert len(regions) == 1
    region = regions[0]
    assert region.text == CODE
    assert region.left > block.left  # 标签不进入遮挡框
    assert service._apply_credit_code_recall([block], ["PERSON"], []) == []


def test_ner_drops_hallucinated_credit_code_values() -> None:
    lines = [
        f"统一社会信用代码：{CODE}",
        "住所地：某省某市某园区",
        "法定代表人：张三",
        "本合同由双方于某年某月某日签订，双方均应遵守。",
    ]
    blocks = [_block(line, top=40 * i) for i, line in enumerate(lines)]
    client = _StubHasClient({
        "统一社会信用代码": [
            CODE,
            "统一社会信用代码：",
            "法定代表人：",
            "第1页",
            "某某律所某诉字（2026）第\n号",
        ],
    })

    entities = asyncio.run(
        run_has_text_analysis(blocks, client, vision_types=[_CreditCodeType()])
    )

    credit_values = [e["text"] for e in entities if e["type"] == "CREDIT_CODE"]
    assert credit_values == [CODE]
