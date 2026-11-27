"""Host resource preparation uses fake compilers; no native program is run."""

import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from phone_agent import native_resources as native
from phone_agent.common.errors import AgentError


@pytest.fixture
def build(tmp_path, monkeypatch):
    monkeypatch.setattr(native.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(native.platform, "machine", lambda: "arm64")
    monkeypatch.setenv("PHONE_AGENT_NATIVE_CACHE", str(tmp_path / "cache"))
    specs = native.components()
    for name, spec in specs.items():
        source = tmp_path / name / spec.source.name
        source.parent.mkdir()
        source.write_bytes(spec.source.read_bytes())
        specs[name] = replace(spec, source=source)
    monkeypatch.setattr(native, "components", lambda: specs)
    monkeypatch.setattr(native.shutil, "which", lambda name: "/offline/" + Path(name).name)
    state = SimpleNamespace(
        specs=specs, calls=[], error=None, output=b"fake compiled artifact", returncode=0, on_compile=None
    )

    def compile_mock(command, **options):
        state.calls.append((command, options))
        if state.on_compile:
            state.on_compile(command)
        if state.output is not None:
            Path(command[-1]).write_bytes(state.output)
        if state.error:
            raise state.error
        return SimpleNamespace(returncode=state.returncode, stdout="", stderr="fake compiler diagnostic")

    monkeypatch.setattr(native.subprocess, "run", compile_mock)
    state.prepare = lambda component="vision_ocr", **kw: native.prepare_resource(component, **kw)
    return state


def test_cold_resolution_is_read_only_and_actionable(build, tmp_path):
    root = native.cache_root()
    assert not root.exists()
    state = native.inspect_resource("clipboard")
    assert not state["ready"] and state["status"] == "missing"
    assert Path(state["path"]).is_absolute() and state["source"] == "cache"
    assert state["platform"] == "Darwin" and state["architecture"] == "arm64"
    assert len(state["key"]) == 64
    with pytest.raises(AgentError) as caught:
        native.resolve_resource("clipboard")
    assert caught.value.code == "E_NATIVE_RESOURCE_UNAVAILABLE"
    assert "phone-agent native-prepare clipboard" in str(caught.value)
    assert caught.value.details["repair_command"] == state["repair_command"]
    assert not root.exists() and build.calls == []


@pytest.mark.parametrize("component", ["clipboard", "vision_ocr", "sdl_ingress"])
def test_explicit_prepare_publishes_source_snapshot_and_reuses_without_compiler(
    build, monkeypatch, component
):
    source = build.specs[component].source.read_bytes()

    def inspect_staging(command):
        assert not native.inspect_resource(component)["ready"]
        assert Path(command[-3]).read_bytes() == source

    build.on_compile = inspect_staging
    ready = build.prepare(component)
    path = native.resolve_resource(component)
    assert ready["preparation"] == "built" and ready["ready"] and ready["executable"]
    assert path.read_bytes() == build.output and path.stat().st_mode & 0o777 == 0o700
    assert Path(ready["path"]).is_absolute()
    assert all(not native.inspect_resource(other)["ready"] for other in build.specs if other != component)
    command, options = build.calls[0]
    assert command[1 : 1 + len(build.specs[component].options)] == list(build.specs[component].options)
    assert ("-module-cache-path" in command) == (component != "sdl_ingress")
    assert options["stdin"] == subprocess.DEVNULL and options["check"] is False
    assert options["capture_output"] and options["encoding"] == "utf-8"
    assert 0 < options["timeout"] <= 180
    monkeypatch.setattr(native.shutil, "which", lambda _: pytest.fail("lookup must not require a compiler"))
    assert build.prepare(component)["preparation"] == "reused"
    assert native.resolve_resource(component) == path
    assert len(build.calls) == 1
    assert list(path.parent.parent.glob("building_*")) == []


@pytest.mark.parametrize("change", ["source", "architecture", "platform", "options"])
def test_key_tracks_source_platform_architecture_and_build_options(build, monkeypatch, change):
    first = build.prepare()
    if change == "source":
        build.specs["vision_ocr"].source.write_bytes(b"// changed source")
    elif change == "architecture":
        monkeypatch.setattr(native.platform, "machine", lambda: "x86_64")
    elif change == "platform":
        monkeypatch.setattr(native.platform, "system", lambda: "Linux")
    else:
        build.specs["vision_ocr"] = replace(build.specs["vision_ocr"], options=("-O", "-D", "FAKE"))
    changed = native.inspect_resource("vision_ocr")
    assert changed["key"] != first["key"] and not changed["ready"]
    assert Path(first["path"]).read_bytes() == build.output
    assert len(build.calls) == 1


@pytest.mark.parametrize(
    "damage,status",
    [
        ("empty", "not_executable"),
        ("mode", "not_executable"),
        ("bytes", "checksum_mismatch"),
        ("architecture", "identity_mismatch"),
        ("key", "identity_mismatch"),
        ("manifest", "invalid"),
    ],
)
def test_invalid_artifact_is_rejected_and_explicit_prepare_repairs(build, damage, status):
    ready = build.prepare()
    artifact = Path(ready["path"])
    manifest = artifact.parent / "manifest.json"
    if damage == "empty":
        artifact.write_bytes(b"")
    elif damage == "mode":
        artifact.chmod(0o600)
    elif damage == "bytes":
        artifact.write_bytes(b"corrupted")
    elif damage == "manifest":
        manifest.write_text("not json")
    else:
        data = json.loads(manifest.read_text())
        if damage == "key":
            data["key"] = "stale"
        else:
            data["identity"]["architecture"] = "x86_64"
        manifest.write_text(json.dumps(data))
    state = native.inspect_resource("vision_ocr")
    assert state["status"] == status and not state["ready"]
    with pytest.raises(AgentError):
        native.resolve_resource("vision_ocr")
    assert len(build.calls) == 1
    assert build.prepare()["preparation"] == "built" and len(build.calls) == 2


def test_matching_package_has_priority_and_requires_no_compiler(build, tmp_path, monkeypatch):
    cached = build.prepare("clipboard")
    root = native.cache_root()
    package = tmp_path / "package"
    relative = Path(cached["path"]).parent.relative_to(root)
    shutil.copytree(root / relative, package / relative)
    monkeypatch.setattr(native.shutil, "which", lambda _: pytest.fail("compiler lookup"))
    packaged = native.inspect_resource("clipboard", packaged_dir=package)
    assert packaged["source"] == "package" and packaged["ready"]
    assert (
        native.resolve_resource("clipboard", packaged_dir=package) == package / relative / "clipboard_lease"
    )
    assert build.prepare("clipboard", packaged_dir=package)["preparation"] == "reused"
    (package / relative / "clipboard_lease").write_bytes(b"damaged package")
    fallback = native.inspect_resource("clipboard", packaged_dir=package)
    assert fallback["source"] == "cache" and fallback["ready"]
    assert fallback["candidates"][0]["status"] == "checksum_mismatch"
    assert len(build.calls) == 1


@pytest.mark.parametrize("failure", ["timeout", "oserror", "returncode", "no_output", "empty"])
def test_build_failure_cleans_staging_does_not_publish_and_can_retry(build, failure):
    if failure == "timeout":
        build.error = subprocess.TimeoutExpired("fake swiftc", 7)
    elif failure == "oserror":
        build.error = OSError("fake compiler failed to start")
    elif failure == "returncode":
        build.returncode = 1
    else:
        build.output = None if failure == "no_output" else b""
    with pytest.raises(AgentError) as caught:
        build.prepare(timeout=7)
    expected = "E_NATIVE_BUILD_TIMEOUT" if failure == "timeout" else "E_NATIVE_BUILD_FAILED"
    assert caught.value.code == expected
    if failure == "timeout":
        assert caught.value.details["phase"] == "compile"
    if failure == "returncode":
        assert caught.value.details["stderr"] == "fake compiler diagnostic"
    assert not native.inspect_resource("vision_ocr")["ready"]
    assert not list(native.cache_root().rglob("building_*"))
    assert not list(native.cache_root().rglob("manifest.json"))
    build.error, build.returncode, build.output = None, 0, b"recovered"
    assert build.prepare()["ready"]


def test_missing_compiler_has_explicit_install_and_prepare_instructions(build, monkeypatch):
    monkeypatch.setattr(native.shutil, "which", lambda _: None)
    with pytest.raises(AgentError) as caught:
        build.prepare("clipboard")
    assert caught.value.code == "E_NATIVE_COMPILER_UNAVAILABLE"
    assert "Xcode Command Line Tools" in str(caught.value)
    assert "native-prepare clipboard" in caught.value.details["repair_command"]
    assert build.calls == []


def test_concurrent_threads_share_one_build(build):
    entered, release = Event(), Event()

    def pause(command):
        entered.set()
        assert release.wait(5)

    build.on_compile = pause
    with ThreadPoolExecutor(max_workers=5) as pool:
        first = pool.submit(build.prepare)
        try:
            assert entered.wait(5)
            others = [pool.submit(build.prepare) for _ in range(4)]
        finally:
            release.set()
        results = [future.result(timeout=5) for future in [first, *others]]
    assert len({r["path"] for r in results}) == 1
    assert sum(r["preparation"] == "built" for r in results) == 1
    assert len(build.calls) == 1


def test_cross_process_lock_is_bounded_and_released_after_timeout(build):
    import fcntl

    state = native.inspect_resource("vision_ocr")
    directory = Path(state["path"]).parent
    directory.parent.mkdir(parents=True)
    with directory.with_suffix(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(AgentError) as caught:
            build.prepare(timeout=0.02)
    assert caught.value.code == "E_NATIVE_BUILD_TIMEOUT" and caught.value.details["phase"] == "lock"
    assert build.calls == []
    assert build.prepare()["ready"]


def test_independent_processes_share_one_persistent_build(build, tmp_path):
    script = tmp_path / "fake_prepare.py"
    script.write_text("""import json, sys, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from phone_agent import native_resources as n
root = Path(sys.argv[1])
def compiler(command, **options):
    with (root / "count").open("a") as log:
        log.write("compile\\n")
    Path(command[-1]).write_bytes(b"fake child artifact")
    time.sleep(0.1)
    return SimpleNamespace(returncode=0, stdout="", stderr="")
with (
    patch.object(n.platform, "system", lambda: "Darwin"),
    patch.object(n.platform, "machine", lambda: "arm64"),
    patch.object(n.shutil, "which", lambda _: "/fake/swiftc"),
    patch.object(n.subprocess, "run", compiler),
):
    print(json.dumps(n.prepare_resource("vision_ocr", cache_dir=root / "child-cache", timeout=10)))
""")

    # Save Popen since subprocess.run is patched only; children patch their own compiler.
    def collect(count):
        children = [
            subprocess.Popen(
                [sys.executable, str(script), str(tmp_path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(count)
        ]
        try:
            results = []
            for child in children:
                stdout, stderr = child.communicate(timeout=15)
                assert child.returncode == 0, stderr
                results.append(json.loads(stdout))
            return results
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=5)

    results = collect(4)
    assert sum(r["preparation"] == "built" for r in results) == 1
    assert len({r["path"] for r in results}) == 1
    assert collect(1)[0]["preparation"] == "reused"
    assert (tmp_path / "count").read_text().splitlines() == ["compile"]


def test_explicit_cache_overrides_environment_and_default_is_persistent(build, monkeypatch, tmp_path):
    custom = tmp_path / "explicit"
    ready = build.prepare("clipboard", cache_dir=custom)
    assert Path(ready["path"]).is_relative_to(custom)
    assert not native.inspect_resource("clipboard")["ready"]
    monkeypatch.delenv("PHONE_AGENT_NATIVE_CACHE")
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "user")
    assert native.cache_root() == tmp_path / "user/Library/Caches/phone-agent/native"


@pytest.mark.parametrize("timeout", [0, -1, 301, float("nan"), float("inf"), True])
def test_invalid_budget_has_no_side_effects(build, timeout):
    with pytest.raises(ValueError):
        build.prepare(timeout=timeout)
    assert build.calls == [] and not native.cache_root().exists()


def test_failed_manifest_publication_never_exposes_ready_artifact_and_keeps_previous_key(build, monkeypatch):
    previous = build.prepare()
    source = build.specs["vision_ocr"].source
    original_source = source.read_bytes()
    source.write_bytes(b"// next version")
    replace_path = Path.replace

    def fail_manifest(path, target):
        if path.name == "manifest.json":
            raise OSError("fake manifest publication failure")
        return replace_path(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_manifest)
        with pytest.raises(AgentError) as caught:
            build.prepare()
    assert caught.value.code == "E_NATIVE_BUILD_FAILED"
    state = native.inspect_resource("vision_ocr")
    assert not state["ready"] and state["status"] == "invalid"
    assert state["executable"]  # A complete file is present; its manifest has not committed it.
    assert not list(native.cache_root().rglob("building_*"))
    assert Path(previous["path"]).read_bytes() == build.output
    assert build.prepare()["ready"]
    source.write_bytes(original_source)
    assert native.resolve_resource("vision_ocr") == Path(previous["path"])


def test_source_errors_and_unsupported_platform_never_start_compiler(build, monkeypatch):
    source = build.specs["clipboard"].source
    source.unlink()
    with pytest.raises(AgentError) as caught:
        native.inspect_resource("clipboard")
    assert caught.value.code == "E_NATIVE_SOURCE_UNAVAILABLE"
    with pytest.raises(AgentError) as caught:
        native.inspect_resource("unknown")
    assert caught.value.code == "E_NATIVE_COMPONENT"
    monkeypatch.setattr(native.platform, "system", lambda: "Linux")
    with pytest.raises(AgentError) as caught:
        build.prepare()
    assert caught.value.code == "E_NATIVE_PLATFORM"
    assert build.calls == [] and not native.cache_root().exists()
