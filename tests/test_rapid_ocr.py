from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image

from phone_agent.common.models import NormalizedRegion
from phone_agent.common.timing import TimingRecorder
from phone_agent.config import AppConfig
from phone_agent.perception import rapid
from phone_agent.perception.ocr import MacVisionOCRBackend, PaddleOCRBackend, create_ocr_backend
from phone_agent.perception.rapid import RapidOCRBackend


def box(left, top, right, bottom):
    return [(left, top), (right, top), (right, bottom), (left, bottom)]


def test_default_ocr_and_previous_explicit_choices():
    config = AppConfig().perception
    assert config.ocr_enabled
    assert isinstance(create_ocr_backend(config.ocr_backend), RapidOCRBackend)
    assert isinstance(create_ocr_backend("macos_vision"), MacVisionOCRBackend)
    assert isinstance(create_ocr_backend("paddle"), PaddleOCRBackend)


def test_rapid_ocr_reuses_pixels_and_uses_observed_geometry_for_hints(tmp_path):
    screenshot = tmp_path / "original.png"
    Image.new("RGB", (100, 200)).save(screenshot)
    result = SimpleNamespace(
        txts=("点菜不", "¥19起"),
        scores=(0.9, 0.3),
        boxes=[box(2, 5, 35, 22), box(4, 30, 36, 46)],
        word_results=[
            [
                ("点", 0.98, box(2, 5, 12, 22)),
                ("菜", 0.85, box(13, 5, 23, 22)),
                ("不", 0.8, box(24, 5, 35, 22)),
            ],
            [
                ("¥", 0.3, box(4, 30, 12, 46)),
                ("1", 0.3, box(12, 30, 20, 46)),
                ("9", 0.3, box(20, 30, 28, 46)),
                ("起", 0.3, box(28, 30, 36, 46)),
            ],
        ],
    )
    image_sizes = []

    def infer(image, **kwargs):
        image_sizes.append(image.size)
        assert kwargs["return_single_char_box"]
        return result

    backend = RapidOCRBackend(enabled=True)
    backend._engines = {"full": Mock(side_effect=infer), "region": Mock(side_effect=infer)}
    full = backend.recognize_with_hints(str(screenshot), ["点菜不", "点菜", "找不到"])
    assert [(e.text, e.source, e.bounds.center) for e in full] == [
        ("点菜不", "T1", (18.5, 13.5)),
        ("点菜", "T1", (12.5, 13.5)),
        ("点菜不", "T1", (18.5, 13.5)),
    ]
    assert full[1].confidence == 0.85
    assert full[0].ocr_source.derived is False
    assert full[2].ocr_source.derived is True

    region = NormalizedRegion(left=0.1, top=0.3, right=0.7, bottom=0.6)
    cropped = backend.read_region_candidates(str(screenshot), region, hints=["点菜"])
    assert [(e.text, e.bounds.center) for e in cropped] == [
        ("点菜不", (28.5, 73.5)),
        ("¥19起", (30.0, 98.0)),
        ("点菜", (22.5, 73.5)),
    ]
    assert image_sizes == [(100, 200), (60, 60)]
    assert list(tmp_path.iterdir()) == [screenshot]


def test_rapid_ocr_sizes_region_without_upscaling_and_reuses_each_engine(tmp_path, monkeypatch):
    screenshot = tmp_path / "original.png"
    Image.new("RGB", (1240, 2772)).save(screenshot)
    region = NormalizedRegion(left=0.8, top=0.13, right=1, bottom=0.2)
    engine_factory = Mock(
        side_effect=lambda **kw: Mock(return_value=SimpleNamespace(txts=(), elapse_list=[]))
    )
    monkeypatch.setattr(rapid, "_bundled_models", lambda: {"det": "det.onnx", "rec": "rec.onnx"})
    monkeypatch.setattr(
        rapid,
        "_rapid_modules",
        lambda: SimpleNamespace(RapidOCR=engine_factory, ModelType=SimpleNamespace(TINY="tiny")),
    )
    backend = RapidOCRBackend(enabled=True)
    timings = TimingRecorder()
    with timings.activate():
        backend.recognize(str(screenshot))
        backend.read_region_candidates(str(screenshot), region)
        backend.recognize(str(screenshot))
        backend.read_region_candidates(str(screenshot), region)

    assert [
        (call.kwargs["params"]["Det.limit_type"], call.kwargs["params"]["Det.limit_side_len"])
        for call in engine_factory.call_args_list
    ] == [("min", 736), ("max", 2000)]
    assert backend._engines["full"].call_count == backend._engines["region"].call_count == 2
    assert [
        (span["details"]["image_size"], span["details"]["detector_limit_type"])
        for span in timings.snapshot()["spans"]
        if span["name"] == "ocr.process"
    ] == [([1240, 2772], "min"), ([248, 195], "max")] * 2
