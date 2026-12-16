"""Tests for the macOS visual sidecar's Apple Vision + PP-DocLayoutV3 detectors."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image


def test_mac_visual_query_predicates() -> None:
    import scripts.mac_visual_server as mv

    assert mv._is_face_query("face")
    assert mv._is_face_query("human face")
    assert mv._is_face_query("人脸")
    assert not mv._is_face_query("surface")
    assert mv._is_barcode_query("barcode")
    assert mv._is_barcode_query("条形码")
    assert not mv._is_barcode_query("qr_code")
    assert not mv._is_barcode_query("二维码")
    assert mv._is_signature_query("signature")
    assert mv._is_signature_query("签字")
    assert mv._is_signature_query("手写签名")
    assert not mv._is_signature_query("official_seal")
    assert mv._card_category("身份证") == "id_card"
    assert mv._card_category("id_card") == "id_card"
    assert mv._card_category("bank card") == "bank_card"
    assert mv._card_category("护照") == "passport"
    assert mv._card_category("公章") is None


def test_mac_visual_seal_geometry_filters() -> None:
    import scripts.mac_visual_server as mv

    circular = {"x": 0.5, "y": 0.74, "width": 0.184, "height": 0.139}
    assert mv._is_plausible_seal_box(circular, 1240, 1753)
    # Red UI block on a transfer screenshot (aspect 1.71) must be rejected.
    banner = {"x": 0.72, "y": 0.19, "width": 0.23, "height": 0.10}
    assert not mv._is_plausible_seal_box(banner, 960, 1280)
    # Narrow binding-seal sliver hugging the right edge must survive.
    binding = {"x": 0.98, "y": 0.40, "width": 0.018, "height": 0.103}
    assert mv._is_plausible_seal_box(binding, 1240, 1753)
    assert mv._is_edge_binding_seal(binding, 1240, 1753)
    # WeChat red avatar / bubble (interior, not a sliver) is not an edge binding seal.
    chat_blob = {"x": 0.29, "y": 0.55, "width": 0.35, "height": 0.15}
    assert not mv._is_edge_binding_seal(chat_blob, 1440, 3088)


def test_mac_visual_doc_orientation_helpers() -> None:
    import numpy as np

    from scripts.mac_doc_orientation import preprocess_orientation_image, rotation_from_scores

    arr = preprocess_orientation_image(Image.new("RGB", (300, 200), (255, 255, 255)))
    assert arr.shape == (1, 3, 224, 224)
    assert arr.dtype == np.float32
    angle, conf = rotation_from_scores(np.array([[0.1, 8.0, 0.2, 0.3]]), min_conf=0.5)
    assert angle == 90 and conf > 0.9
    angle, conf = rotation_from_scores(np.array([[0.0, 0.0, 0.0, 0.0]]), min_conf=0.5)
    assert angle == 0 and conf == pytest.approx(0.25)


def test_mac_visual_seal_layout_gating_removes_ui_false_positives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mac_visual_server as mv

    svc = mv.MacVisualService()
    svc.ready = True
    svc.device = "cpu"
    monkeypatch.setattr(mv.MacVisualService, "_set_classes_cached", lambda self, prompts: None)

    class FakeYolo:
        def predict(self, **_kwargs):
            return []

    class FakeLayoutNoSeal:
        ready = True

        def detect_seals(self, _image):
            return []

    svc.model = FakeYolo()
    svc.layout_detector = FakeLayoutNoSeal()
    # OpenCV red heuristic sees many red UI blobs on a chat screenshot.
    monkeypatch.setattr(mv, "_detect_red_seals", lambda _bgr: [
        {"x": 0.29, "y": 0.55, "width": 0.35, "height": 0.15, "confidence": 0.85},
        {"x": 0.0, "y": 0.52, "width": 0.04, "height": 0.05, "confidence": 0.87},
    ])
    monkeypatch.setattr(mv, "_detect_qr_codes", lambda _bgr: [])

    image = Image.new("RGB", (720, 1544), "white")
    boxes = svc._detect_sync(image, [("official_seal", "公章")], 0.25, 1280)
    assert boxes == []


def test_mac_visual_orientation_card_docseg_and_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    import scripts.mac_visual_server as mv

    class FakeYolo:
        def predict(self, **_kwargs):
            return []

    def new_service():
        svc = mv.MacVisualService()
        svc.ready = True
        svc.device = "cpu"
        svc.model = FakeYolo()
        return svc

    monkeypatch.setattr(mv.MacVisualService, "_set_classes_cached", lambda self, prompts: None)
    monkeypatch.setattr(mv, "_detect_qr_codes", lambda _bgr: [])
    monkeypatch.setattr(mv, "_detect_red_seals", lambda _bgr: [])
    monkeypatch.setattr(mv, "_detect_card_rectangles_vision", lambda _img: [])

    # 1) Document segmentation proposer -> bank card box (aspect 1.58).
    svc = new_service()
    monkeypatch.setattr(
        mv,
        "_detect_document_segmentation_vision",
        lambda _img: [{"x": 0.1, "y": 0.2, "width": 0.6, "height": 0.38, "confidence": 0.8}],
    )
    image = Image.new("RGB", (400, 400), "white")
    boxes = svc._detect_sync(image, [("bank_card", "银行卡")], 0.25, 1280)
    assert len(boxes) == 1 and boxes[0]["category"] == "bank_card"
    assert boxes[0]["confidence"] == 0.8

    # Whole-page rectangle (aspect 1.0) is not accepted as a card.
    monkeypatch.setattr(
        mv,
        "_detect_document_segmentation_vision",
        lambda _img: [{"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0, "confidence": 0.9}],
    )
    assert svc._detect_sync(image, [("bank_card", "银行卡")], 0.25, 1280) == []

    # 2) Signature detector boxes echo the requested signature category.
    svc = new_service()
    monkeypatch.setattr(mv, "_signature_box_has_ink", lambda _img, _box: True)
    monkeypatch.setattr(
        svc,
        "_detect_signatures",
        lambda _img: [{"x": 0.5, "y": 0.7, "width": 0.2, "height": 0.05, "confidence": 0.79}],
    )
    boxes = svc._detect_sync(image, [("signature", "签字")], 0.25, 1280)
    assert len(boxes) == 1 and boxes[0]["category"] == "signature"
    assert boxes[0]["confidence"] == 0.79

    # 3) Orientation classifier rotates sideways pages before detectors run.
    svc = new_service()
    seen_sizes: list[tuple[int, int]] = []

    class FakeOrientation:
        ready = True

        def predict_rotation(self, _image):
            return 90, 0.45

    svc.orientation_classifier = FakeOrientation()

    def fake_faces(img):
        seen_sizes.append(img.size)
        return []

    monkeypatch.setattr(mv, "_detect_faces_vision", fake_faces)
    wide = Image.new("RGB", (200, 100), "white")
    svc._detect_sync(wide, [("face", "人脸")], 0.25, 1280)
    assert seen_sizes == [(100, 200)]


def test_barcode_kind_mapping() -> None:
    import scripts.mac_visual_server as mv

    assert mv._barcode_kind("VNBarcodeSymbologyQR") == "qr"
    assert mv._barcode_kind("VNBarcodeSymbologyDataMatrix") == "qr"
    assert mv._barcode_kind("VNBarcodeSymbologyPDF417") == "qr"
    assert mv._barcode_kind("VNBarcodeSymbologyCode128") == "barcode"
    assert mv._barcode_kind("VNBarcodeSymbologyEAN13") == "barcode"


def test_mac_visual_vision_rect_to_top_left() -> None:
    import scripts.mac_visual_server as mv

    x, y, w, h = mv._vision_rect_to_top_left(0.1, 0.2, 0.5, 0.1)
    assert (x, y, w, h) == pytest.approx((0.1, 0.7, 0.5, 0.1))


def test_doclayout_preprocess_shape() -> None:
    from scripts.mac_doclayout_detector import preprocess_image

    image = Image.new("RGB", (123, 45), (255, 255, 255))
    arr = preprocess_image(image)
    assert arr.shape == (1, 3, 800, 800)
    assert arr.dtype == np.float32
    assert float(arr.max()) == pytest.approx(1.0)
    assert float(arr.min()) == pytest.approx(1.0)


def test_doclayout_postprocess_seal_boxes() -> None:
    from scripts.mac_doclayout_detector import postprocess_seal_boxes

    logits = np.full((1, 4, 25), -6.0, dtype=np.float32)
    boxes = np.zeros((1, 4, 4), dtype=np.float32)
    logits[0, 0, 20] = 2.0  # seal, high score
    boxes[0, 0] = [0.5, 0.5, 0.2, 0.1]
    logits[0, 1, 22] = 5.0  # text query (ignored)
    boxes[0, 1] = [0.5, 0.5, 0.4, 0.4]
    logits[0, 2, 20] = -2.0  # seal below threshold
    boxes[0, 2] = [0.2, 0.2, 0.1, 0.1]
    logits[0, 3, 20] = 2.0  # box partially outside the page -> clamped
    boxes[0, 3] = [0.95, 0.95, 0.4, 0.4]

    out = postprocess_seal_boxes(logits, boxes, seal_label_id=20, threshold=0.5)
    assert len(out) == 2
    expected_conf = round(1.0 / (1.0 + np.exp(-2.0)), 4)
    assert out[0]["x"] == pytest.approx(0.4, abs=1e-6)
    assert out[0]["y"] == pytest.approx(0.45, abs=1e-6)
    assert out[0]["width"] == pytest.approx(0.2, abs=1e-6)
    assert out[0]["height"] == pytest.approx(0.1, abs=1e-6)
    assert out[0]["confidence"] == expected_conf
    assert out[1]["x"] == pytest.approx(0.75, abs=1e-6)
    assert out[1]["y"] == pytest.approx(0.75, abs=1e-6)
    assert out[1]["width"] == pytest.approx(0.25, abs=1e-6)
    assert out[1]["height"] == pytest.approx(0.25, abs=1e-6)


def test_detect_sync_merges_vision_layout_and_open_cv(monkeypatch: pytest.MonkeyPatch) -> None:
    import scripts.mac_visual_server as mv

    svc = mv.MacVisualService()
    svc.ready = True
    svc.device = "cpu"
    monkeypatch.setattr(mv.MacVisualService, "_set_classes_cached", lambda self, prompts: None)

    class FakeYolo:
        def predict(self, **_kwargs):
            return []

    svc.model = FakeYolo()
    calls = {"faces": 0, "barcodes": 0, "seals": 0}

    def fake_faces(_image):
        calls["faces"] += 1
        return [{"x": 0.1, "y": 0.2, "width": 0.3, "height": 0.3, "confidence": 0.95}]

    def fake_barcodes(_image):
        calls["barcodes"] += 1
        return [
            {"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2, "confidence": 0.99, "kind": "qr"},
            {"x": 0.6, "y": 0.1, "width": 0.2, "height": 0.1, "confidence": 0.98, "kind": "barcode"},
        ]

    class FakeLayout:
        ready = True

        def detect_seals(self, _image):
            calls["seals"] += 1
            return [{"x": 0.5, "y": 0.6, "width": 0.2, "height": 0.2, "confidence": 0.88}]

    svc.layout_detector = FakeLayout()
    monkeypatch.setattr(mv, "_detect_faces_vision", fake_faces)
    monkeypatch.setattr(mv, "_detect_barcodes_vision", fake_barcodes)
    monkeypatch.setattr(mv, "_detect_qr_codes", lambda _bgr: [])
    # OpenCV sees the same seal at lower confidence; layout's 0.88 must win dedupe.
    monkeypatch.setattr(
        mv,
        "_detect_red_seals",
        lambda _bgr: [{"x": 0.5, "y": 0.6, "width": 0.2, "height": 0.2, "confidence": 0.70}],
    )

    image = Image.new("RGB", (128, 128), "white")
    targets = [
        ("face", "人脸"),
        ("qr_code", "二维码"),
        ("barcode", "条形码"),
        ("official_seal", "公章"),
    ]
    boxes = svc._detect_sync(image, targets, 0.25, 1280)
    assert calls == {"faces": 1, "barcodes": 1, "seals": 1}

    by_cat: dict[str, list[dict]] = {}
    for box in boxes:
        by_cat.setdefault(box["category"], []).append(box)
    assert len(by_cat["face"]) == 1 and by_cat["face"][0]["confidence"] == 0.95
    assert len(by_cat["qr_code"]) == 1 and abs(by_cat["qr_code"][0]["width"] - 0.2) < 1e-6
    assert len(by_cat["barcode"]) == 1 and abs(by_cat["barcode"][0]["x"] - 0.6) < 1e-6
    assert len(by_cat["official_seal"]) == 1
    assert by_cat["official_seal"][0]["confidence"] == 0.88


MODEL_PATH = (
    Path(__file__).resolve().parents[1]
    / "models"
    / "vision"
    / "pp_doclayoutv3"
    / "PP-DocLayoutV3.onnx"
)


@pytest.mark.skipif(not MODEL_PATH.is_file(), reason="PP-DocLayoutV3 ONNX weights not downloaded")
def test_doclayout_detector_loads_and_runs_on_blank_page() -> None:
    pytest.importorskip("onnxruntime")
    from scripts.mac_doclayout_detector import DocLayoutSealDetector

    detector = DocLayoutSealDetector(threads=1)
    assert detector.load() is True
    image = Image.new("RGB", (400, 600), "white")
    assert isinstance(detector.detect_seals(image), list)


def test_card_classification_and_strip_geometry() -> None:
    import scripts.mac_visual_server as mv

    assert mv._classify_card_category([{"text": "中国建设银行 龙卡 持卡人签名 AUTHORIZED SIGNATURE"}]) == "bank_card"
    assert mv._classify_card_category([{"text": "中华人民共和国 居民身份证 签发机关 有效期限"}]) == "id_card"
    assert mv._classify_card_category([{"text": "95533 www.ccb.com"}]) is None
    card_box = {"x": 0.24, "y": 0.58, "width": 0.42, "height": 0.19}
    label = {"text": "持卡人签名", "x": 0.797, "y": 0.386, "width": 0.116, "height": 0.042}
    strip = mv._bank_card_signature_strip_box(card_box, [label])
    assert strip is not None
    assert strip["x"] >= card_box["x"] and strip["y"] >= card_box["y"]
    assert strip["x"] + strip["width"] <= card_box["x"] + card_box["width"]
    assert strip["y"] + strip["height"] <= card_box["y"] + card_box["height"]
    assert strip["width"] > 0.15 and strip["height"] > 0.02
    logo = {"x": 0.547, "y": 0.709, "width": 0.114, "height": 0.045}
    assert mv._box_mostly_inside(logo, card_box)
    outside = {"x": 0.62, "y": 0.423, "width": 0.139, "height": 0.05}
    assert not mv._box_mostly_inside(outside, card_box)


def test_card_category_not_duplicated_and_logo_signature_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.mac_visual_server as mv

    class FakeYolo:
        def predict(self, **_kwargs):
            return []

    svc = mv.MacVisualService()
    svc.ready = True
    svc.device = "cpu"
    svc.model = FakeYolo()
    monkeypatch.setattr(mv.MacVisualService, "_set_classes_cached", lambda self, prompts: None)
    monkeypatch.setattr(mv, "_detect_faces_vision", lambda _img: [])
    monkeypatch.setattr(mv, "_detect_barcodes_vision", lambda _img: [])
    monkeypatch.setattr(mv, "_detect_qr_codes", lambda _bgr: [])
    monkeypatch.setattr(mv, "_detect_red_seals", lambda _bgr: [])

    card_box = {"x": 0.1, "y": 0.4, "width": 0.6, "height": 0.38, "confidence": 0.8}
    monkeypatch.setattr(mv, "_detect_document_segmentation_vision", lambda _img: [dict(card_box)])
    monkeypatch.setattr(
        mv,
        "_detect_card_rectangles_vision",
        lambda _img: [{**card_box, "confidence": 0.7}],
    )
    ocr_calls = {"n": 0}

    def fake_card_ocr(_crop):
        ocr_calls["n"] += 1
        return [
            {"text": "中国建设银行 龙卡 持卡人签名 AUTHORIZED SIGNATURE", "x": 0.79, "y": 0.39, "width": 0.12, "height": 0.05, "confidence": 0.9},
        ]

    monkeypatch.setattr(mv, "_vision_ocr_lines", fake_card_ocr)
    logo_sig = {"x": 0.55, "y": 0.71, "width": 0.1, "height": 0.04, "confidence": 0.32}
    real_sig = {"x": 0.78, "y": 0.2, "width": 0.12, "height": 0.05, "confidence": 0.83}
    monkeypatch.setattr(svc, "_detect_signatures", lambda _img: [dict(logo_sig), dict(real_sig)])
    monkeypatch.setattr(mv, "_signature_box_has_ink", lambda _img, _box: True)

    image = Image.new("RGB", (400, 400), "white")
    targets = [
        ("bank_card", "银行卡"),
        ("id_card", "身份证"),
        ("signature", "签字"),
    ]
    boxes = svc._detect_sync(image, targets, 0.25, 1280)
    assert ocr_calls["n"] == 1
    by_cat: dict[str, list[dict]] = {}
    for box in boxes:
        by_cat.setdefault(box["category"], []).append(box)
    assert len(by_cat.get("bank_card", [])) == 1
    assert "id_card" not in by_cat
    sigs = by_cat.get("signature", [])
    assert len(sigs) == 2  # real outside signature + OCR-derived strip; logo inside card dropped
    assert not any(abs(b["x"] - logo_sig["x"]) < 1e-6 for b in sigs)
    assert any(abs(b["confidence"] - 0.75) < 1e-6 for b in sigs)


def test_signature_ink_gate_rejects_blank_paper() -> None:
    import numpy as np

    import scripts.mac_visual_server as mv

    image = Image.new("RGB", (200, 200), "white")
    arr = np.asarray(image).copy()
    arr[100:106, 60:120] = 20
    inked = Image.fromarray(arr)
    box = {"x": 0.25, "y": 0.45, "width": 0.4, "height": 0.1}
    assert mv._signature_box_has_ink(inked, box)
    assert not mv._signature_box_has_ink(image, box)

def test_mac_visual_feature_gates_skip_expensive_detectors(monkeypatch: pytest.MonkeyPatch) -> None:
    import scripts.mac_visual_server as mv

    class FakeYolo:
        def predict(self, **_kwargs):
            return []

    def new_service():
        svc = mv.MacVisualService()
        svc.ready = True
        svc.device = "cpu"
        svc.model = FakeYolo()
        return svc

    monkeypatch.setattr(mv.MacVisualService, "_set_classes_cached", lambda self, prompts: None)
    monkeypatch.setattr(mv, "_detect_qr_codes", lambda _bgr: [])
    monkeypatch.setattr(mv, "_detect_red_seals", lambda _bgr: [])
    image = Image.new("RGB", (400, 400), "white")

    # PP-DocLayoutV3 seal pass is skipped when doclayout_seal is false.
    seal_calls = {"n": 0}

    class CountingLayout:
        ready = True

        def detect_seals(self, _image):
            seal_calls["n"] += 1
            return []

    svc = new_service()
    svc.layout_detector = CountingLayout()
    svc._detect_sync(image, [("official_seal", "公章")], 0.25, 1280, {"doclayout_seal": False})
    assert seal_calls["n"] == 0
    svc._detect_sync(image, [("official_seal", "公章")], 0.25, 1280, {"doclayout_seal": True})
    assert seal_calls["n"] == 1

    # YOLO11n signature pass is skipped when signature_model is false.
    sig_calls = {"n": 0}
    svc = new_service()
    monkeypatch.setattr(mv, "_signature_box_has_ink", lambda _img, _box: True)

    def fake_signatures(_img):
        sig_calls["n"] += 1
        return []

    monkeypatch.setattr(svc, "_detect_signatures", fake_signatures)
    svc._detect_sync(image, [("signature", "签字")], 0.25, 1280, {"signature_model": False})
    assert sig_calls["n"] == 0
    svc._detect_sync(image, [("signature", "签字")], 0.25, 1280, {"signature_model": True})
    assert sig_calls["n"] == 1

    # Apple Vision card segmentation + OCR only runs when card_docseg is allowed.
    seg_calls = {"n": 0}
    svc = new_service()

    def fake_segmentation(_img):
        seg_calls["n"] += 1
        return []

    monkeypatch.setattr(mv, "_detect_document_segmentation_vision", fake_segmentation)
    monkeypatch.setattr(mv, "_detect_card_rectangles_vision", lambda _img: [])
    assert svc._detect_sync(image, [("bank_card", "银行卡")], 0.25, 1280, {"card_docseg": False}) == []
    assert seg_calls["n"] == 0
    svc._detect_sync(image, [("bank_card", "银行卡")], 0.25, 1280, {"card_docseg": True})
    assert seg_calls["n"] == 1

    # Orientation classifier, Apple Vision face and barcode detectors honor their gates.
    svc = new_service()
    orient_calls = {"n": 0}

    class CountingOrientation:
        ready = True

        def predict_rotation(self, _image):
            orient_calls["n"] += 1
            return 0, 0.1

    svc.orientation_classifier = CountingOrientation()
    monkeypatch.setattr(mv, "_detect_faces_vision", lambda _img: [])
    monkeypatch.setattr(mv, "_detect_barcodes_vision", lambda _img: [])
    svc._detect_sync(image, [("official_seal", "公章")], 0.25, 1280, {"orientation": False})
    assert orient_calls["n"] == 0
    svc._detect_sync(image, [("official_seal", "公章")], 0.25, 1280, {"orientation": True})
    assert orient_calls["n"] == 1

    face_calls = {"n": 0}
    barcode_calls = {"n": 0}

    def fake_faces(_img):
        face_calls["n"] += 1
        return []

    def fake_barcodes(_img):
        barcode_calls["n"] += 1
        return []

    monkeypatch.setattr(mv, "_detect_faces_vision", fake_faces)
    monkeypatch.setattr(mv, "_detect_barcodes_vision", fake_barcodes)
    svc._detect_sync(image, [("face", "人脸")], 0.25, 1280, {"face_vision": False})
    svc._detect_sync(image, [("qr_code", "二维码")], 0.25, 1280, {"barcode_vision": False})
    assert face_calls["n"] == 0
    assert barcode_calls["n"] == 0
    svc._detect_sync(image, [("face", "人脸")], 0.25, 1280, {"face_vision": True})
    svc._detect_sync(image, [("qr_code", "二维码")], 0.25, 1280, {"barcode_vision": True})
    assert face_calls["n"] == 1
    assert barcode_calls["n"] == 1
