"""Explicit preparation and read-only lookup of host native components.

``phone-agent native-prepare`` is the only build entry point. Runtime lookup
never starts a compiler, creates a directory or touches the host clipboard.
Set PHONE_AGENT_NATIVE_CACHE or pass cache_dir for an alternate persistent cache.
Packaged resources use the same <platform>-<arch>/<component>/<key>/ layout and
manifest as the cache; no precompiled resources are shipped yet.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from phone_agent.common.errors import AgentError


@dataclass(frozen=True)
class NativeComponent:
    name: str
    source: Path
    compiler: str
    options: tuple[str, ...]
    filename: str
    kind: str = "executable"


def components() -> dict[str, NativeComponent]:
    root = Path(__file__).resolve().parent
    return {
        "clipboard": NativeComponent(
            "clipboard", root / "device/clipboard_lease.swift", "/usr/bin/swiftc", (), "clipboard_lease"
        ),
        "vision_ocr": NativeComponent(
            "vision_ocr", root / "perception/vision_ocr.swift", "/usr/bin/swiftc", ("-O",), "vision_ocr"
        ),
        "sdl_ingress": NativeComponent(
            "sdl_ingress",
            root / "device/cua_sdl_ingress.m",
            "/usr/bin/clang",
            ("-fobjc-arc", "-fblocks", "-dynamiclib", "-framework", "AppKit", "-framework", "Foundation"),
            "ingress.dylib",
            "library",
        ),
    }


def cache_root(cache_dir: Path | None = None) -> Path:
    if cache_dir is not None:
        return Path(cache_dir).expanduser().resolve()
    configured = os.environ.get("PHONE_AGENT_NATIVE_CACHE")
    if configured:
        return Path(configured).expanduser().resolve()
    if platform.system() == "Darwin":
        return (Path.home() / "Library/Caches/phone-agent/native").resolve()
    return (Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "phone-agent/native").resolve()


def _inputs(component: str) -> tuple[NativeComponent, bytes, dict, str]:
    try:
        spec = components()[component]
    except KeyError as exc:
        raise AgentError("E_NATIVE_COMPONENT", "Unknown native component", component=component) from exc
    try:
        source = spec.source.read_bytes()
    except OSError as exc:
        raise AgentError(
            "E_NATIVE_SOURCE_UNAVAILABLE", "Native source is missing or unreadable", source=str(spec.source)
        ) from exc
    identity = {
        "format": 1,
        "component": component,
        "platform": platform.system(),
        "architecture": platform.machine().lower(),
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "options": list(spec.options),
        "filename": spec.filename,
        "kind": spec.kind,
    }
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return spec, source, identity, key


def _directory(root: Path, identity: dict, key: str) -> Path:
    return (
        root / (identity["platform"].lower() + "-" + identity["architecture"]) / identity["component"] / key
    )


def _artifact_status(directory: Path, spec: NativeComponent, identity: dict, key: str) -> tuple[str, bool]:
    artifact = directory / spec.filename
    executable = False
    try:
        if not artifact.is_file():
            return "missing", False
        executable = os.access(artifact, os.X_OK)
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("identity") != identity or manifest.get("key") != key:
            return "identity_mismatch", executable
        if artifact.stat().st_size == 0 or not executable:
            return "not_executable", executable
        with artifact.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if manifest.get("sha256") != digest:
            return "checksum_mismatch", executable
        return "ready", executable
    except (OSError, ValueError, TypeError, AttributeError):
        return "invalid", executable


def _inspect(spec, identity, key, cache_dir, packaged_dir) -> dict:
    cache = cache_root(cache_dir)
    packaged = (
        Path(packaged_dir).expanduser().resolve()
        if packaged_dir is not None
        else Path(__file__).resolve().parent / "native"
    )
    candidates = []
    for origin, root in (("package", packaged), ("cache", cache)):
        directory = _directory(root, identity, key)
        status, executable = _artifact_status(directory, spec, identity, key)
        candidate = {
            "source": origin,
            "path": str(directory / spec.filename),
            "status": status,
            "executable": executable,
        }
        candidates.append(candidate)
        if status == "ready" and identity["platform"] == "Darwin":
            selected = candidate
            break
    else:
        selected = candidates[-1]
    command = ["phone-agent", "native-prepare", spec.name]
    if cache_dir is not None or os.environ.get("PHONE_AGENT_NATIVE_CACHE"):
        command.extend(["--cache-dir", str(cache)])
    ready = selected["status"] == "ready" and identity["platform"] == "Darwin"
    return {
        "component": spec.name,
        "platform": identity["platform"],
        "architecture": identity["architecture"],
        "key": key,
        "path": selected["path"],
        "source": selected["source"],
        "kind": spec.kind,
        "ready": ready,
        "executable": selected["executable"],
        "status": selected["status"] if identity["platform"] == "Darwin" else "unsupported_platform",
        "repair_command": shlex.join(command),
        "candidates": candidates,
    }


def inspect_resource(
    component: str, *, cache_dir: Path | None = None, packaged_dir: Path | None = None
) -> dict:
    """Report a matching artifact without writing files or executing anything."""
    spec, _, identity, key = _inputs(component)
    return _inspect(spec, identity, key, cache_dir, packaged_dir)


def resolve_resource(
    component: str, *, cache_dir: Path | None = None, packaged_dir: Path | None = None
) -> Path:
    resource = inspect_resource(component, cache_dir=cache_dir, packaged_dir=packaged_dir)
    if not resource["ready"]:
        raise AgentError(
            "E_NATIVE_RESOURCE_UNAVAILABLE",
            f"Native component {component} is unavailable; run: {resource['repair_command']}",
            **resource,
        )
    return Path(resource["path"])


def prepare_resource(
    component: str,
    *,
    cache_dir: Path | None = None,
    packaged_dir: Path | None = None,
    timeout: float = 180,
    compiler: str | None = None,
) -> dict:
    """Build only the requested component; lock wait and build share a budget.

    Compiler identity is recorded as provenance. The portable artifact key uses
    source/target/options, so lookup also works on hosts without a toolchain.
    """
    if isinstance(timeout, bool) or not math.isfinite(timeout) or not 0 < timeout <= 300:
        raise ValueError("native preparation timeout must be within (0,300] seconds")
    spec, source, identity, key = _inputs(component)
    state = _inspect(spec, identity, key, cache_dir, packaged_dir)
    if state["status"] == "unsupported_platform":
        raise AgentError("E_NATIVE_PLATFORM", "Native preparation requires macOS", **state)
    if state["ready"]:
        return {**state, "preparation": "reused"}
    import fcntl  # Host components currently target macOS only.

    deadline = time.monotonic() + timeout
    directory = _directory(cache_root(cache_dir), identity, key)
    phase = "lock"
    try:
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory.with_suffix(".lock").open("a+b") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(component, timeout)
                    time.sleep(min(0.05, remaining))
            state = _inspect(spec, identity, key, cache_dir, packaged_dir)
            if state["ready"]:
                return {**state, "preparation": "reused"}
            phase = "compile"
            selected = shutil.which(compiler or spec.compiler)
            if selected is None:
                raise AgentError(
                    "E_NATIVE_COMPILER_UNAVAILABLE",
                    "Install Xcode Command Line Tools, then run native-prepare",
                    component=component,
                    compiler=compiler or spec.compiler,
                    repair_command=state["repair_command"],
                )
            with tempfile.TemporaryDirectory(prefix="building_", dir=directory.parent) as staging:
                staging = Path(staging)
                helper = staging / spec.source.name
                helper.write_bytes(source)
                artifact = staging / spec.filename
                command = [selected, *spec.options]
                if spec.source.suffix == ".swift":
                    command.extend(["-module-cache-path", str(directory.parent / "modules")])
                command.extend([str(helper), "-o", str(artifact)])
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(component, timeout)
                result = subprocess.run(
                    command,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=remaining,
                    check=False,
                )
                if result.returncode or not artifact.is_file() or artifact.stat().st_size == 0:
                    raise AgentError(
                        "E_NATIVE_BUILD_FAILED",
                        "Native compiler did not produce a usable artifact",
                        component=component,
                        returncode=result.returncode,
                        stderr=result.stderr[-4000:],
                    )
                artifact.chmod(0o700)
                manifest = staging / "manifest.json"
                manifest.write_text(
                    json.dumps(
                        {
                            "key": key,
                            "identity": identity,
                            "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                            "compiler": str(Path(selected).resolve()),
                        },
                        sort_keys=True,
                    ),
                    encoding="utf-8",
                )
                directory.mkdir(mode=0o700, exist_ok=True)
                # The binary is complete before publication. The atomic manifest
                # replacement commits it; readers reject absent/mismatched hashes.
                artifact.replace(directory / spec.filename)
                manifest.replace(directory / "manifest.json")
        state = _inspect(spec, identity, key, cache_dir, packaged_dir)
        if not state["ready"]:
            raise AgentError("E_NATIVE_BUILD_FAILED", "Published artifact failed validation", **state)
        return {**state, "preparation": "built"}
    except subprocess.TimeoutExpired as exc:
        raise AgentError(
            "E_NATIVE_BUILD_TIMEOUT",
            "Native preparation exceeded its time limit",
            component=component,
            timeout_seconds=timeout,
            phase=phase,
        ) from exc
    except OSError as exc:
        raise AgentError(
            "E_NATIVE_BUILD_FAILED", "Cannot prepare native component", component=component, reason=str(exc)
        ) from exc
