import importlib.util
import json
from pathlib import Path

import pytest


def checker():
    path = Path(__file__).parents[1] / "scripts" / "check_architecture.py"
    spec = importlib.util.spec_from_file_location("architecture_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_actual_project_boundaries():
    assert checker().main() == 0


def test_static_guard_catches_bypass_and_dependency_reversal():
    check = checker().check_source
    assert check("import uiautomator2", "runtime/bad.py")
    assert check("from phone_agent.knowledge import KnowledgeStore", "perception/bad.py")
    assert check("d.click(1, 2)", "device/bad.py")
    assert check("d.shell('input tap 1 2')", "device/bad.py")
    assert check("store.write_learning('x', update)", "server.py")
    assert check("store.write_learning('x', update)", "runtime/pipeline.py")
    assert not check("store.write_learning('x', update)", "runtime/coordinate_learning.py")
    assert check("runtime.cascade.ocr_backend.read_candidates(path)", "skills/hema_ui.py")
    assert check("from phone_agent.perception.ocr import OCRBackend", "skills/bad.py")
    assert not check("await runtime.observe(app, page_id=page, accept=complete)", "skills/hema_ui.py")


@pytest.mark.parametrize(
    "relative",
    [
        "skills/bad.py",
        "src/phone_agent/skills/bad.py",
        "knowledge/Memory/skills/search_settings/scripts/run.py",
    ],
)
@pytest.mark.parametrize(
    "source",
    [
        "runtime.cascade.ocr_backend.recognize(path)",
        "await asyncio.to_thread(runtime.cascade.ocr_backend.recognize, path)",
        "await executor.run_in_executor(None, backend.recognize_with_hints, path, hints)",
        "reader = backend.read_region_candidates\nawait asyncio.to_thread(reader, path, region)",
        "work = functools.partial(backend.read_candidates, path)",
        "backend = runtime.cascade.ocr_backend",
        "from phone_agent.perception import ocr",
        "from phone_agent.perception.rapid import RapidOCRBackend",
    ],
)
def test_business_ocr_calls_imports_and_callable_references_are_rejected(relative, source):
    issues = checker().check_source(source, relative)
    assert issues and all("business bypasses Runtime perception" in issue for issue in issues)
    assert len(issues) == len(set(issues))


@pytest.mark.parametrize(
    "relative",
    [
        "perception/native_ocr.py",
        "src/phone_agent/perception/rapid.py",
        "runtime/observation.py",
        "scripts/benchmark_ocr.py",
        "scripts/benchmark_vision_profiles.py",
    ],
)
def test_perception_adapters_runtime_and_benchmarks_may_call_ocr(relative):
    source = (
        "from phone_agent.perception import ocr\n"
        "reader = backend.recognize_with_hints\n"
        "await asyncio.to_thread(reader, path, hints)\n"
    )
    assert checker().check_source(source, relative) == []


def test_managed_skills_keep_legal_matching_and_runtime_observation():
    source = (
        "from phone_agent.perception.matching import matching_elements\n"
        "await runtime.observe(app, page_id=page, initial=after, accept=ready, purpose='business')\n"
    )
    assert checker().check_source(source, "knowledge/Memory/skills/search_settings/scripts/run.py") == []


def test_main_scans_managed_skill_helpers_without_scanning_benchmarks(tmp_path, monkeypatch, capsys):
    module = checker()
    monkeypatch.setattr(module, "ROOT", tmp_path)
    adapter = tmp_path / "src/phone_agent/perception/adapter.py"
    benchmark = tmp_path / "scripts/benchmark_ocr.py"
    managed = tmp_path / "knowledge/Memory/skills/synthetic/scripts/helpers/reader.py"
    for path in [adapter, benchmark, managed]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("await asyncio.to_thread(backend.recognize, path)\n", encoding="utf-8")

    assert module.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert report["issues"] == [
        "knowledge/Memory/skills/synthetic/scripts/helpers/reader.py:1: business bypasses Runtime perception"
    ]

    managed.write_text("await runtime.observe(app, accept=ready)\n", encoding="utf-8")
    assert module.main() == 0
    assert json.loads(capsys.readouterr().out) == {"issues": [], "passed": True}
