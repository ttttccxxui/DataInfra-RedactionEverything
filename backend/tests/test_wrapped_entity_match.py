"""Wrapped address values (newline dropped by HaS) still map to OCR boxes."""
from app.services.ocr_has_vision_service import OCRTextBlock
from app.services.vision.ocr_entity_match import match_entities_to_ocr


def _blk(text, top, left=10, width=500):
    return OCRTextBlock(
        text=text,
        polygon=[[left, top], [left + width, top], [left + width, top + 30], [left, top + 30]],
    )


def test_wrapped_address_matches_across_adjacent_blocks():
    blocks = [
        _blk("甲方：云浮市某某智惠企业管理咨询有限公司，法定代表人：张某，统一社", 100),
        _blk("会信用代码：91445303MA52YQGBAE，地址：示例市示例区示例镇示例路 22号三", 140),
        _blk("楼302室。", 180),
    ]
    regions = match_entities_to_ocr(
        blocks,
        [{"text": "示例市示例区示例镇示例路 22号三楼302室", "type": "ADDRESS"}],
    )
    assert len(regions) == 2
    texts = "".join(r.text for r in regions)
    assert "示例路" in texts and "302" in texts


def test_unrelated_blocks_do_not_match_across_gap():
    blocks = [
        _blk("地址：示例市示例区示例镇示例路 22号三", 100),
        _blk("楼302室。", 600),
    ]
    regions = match_entities_to_ocr(
        blocks,
        [{"text": "示例市示例区示例镇示例路 22号三楼302室", "type": "ADDRESS"}],
    )
    assert regions == []
