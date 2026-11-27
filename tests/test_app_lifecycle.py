"""Lifecycle tests use real Runtime/session/YAML with offline adapter fixtures."""

import asyncio
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import phone_agent.app as app_module
from phone_agent.app import Application
from phone_agent.cli import main
from phone_agent.common.errors import AgentError
from phone_agent.common.models import ActionRequest, Observation
from phone_agent.config import AppConfig, MirrorConfig, WindowConfig, load_config, save_config
from phone_agent.device import mirror
from phone_agent.knowledge import KnowledgeStore
from phone_agent.server import create_server

SERIAL = "offline_lifecycle_fixture"
DEVICE = "android_" + hashlib.sha256(SERIAL.encode()).hexdigest()[:16]


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monitors, drivers = [], []

    def write_config(*, root="knowledge", pid=101, window_id=201):
        config = AppConfig.model_validate(
            {
                "knowledge_root": root,
                "device": {"serial": SERIAL},
                "window": {"pid": pid, "window_id": window_id},
            }
        )
        save_config(tmp_path / "config.yaml", config)
        store = KnowledgeStore(tmp_path / root)
        if not (store.root / "Memory" / "devices" / f"{DEVICE}.yaml").exists():
            store.write_knowledge("device", DEVICE, {"device_id": DEVICE})
        return config

    def monitor(*args, **kwargs):
        result = SimpleNamespace(stops=0, startup_diagnostics={}, snapshot=lambda: None)

        def stop():
            result.stops += 1

        result.stop = stop
        monitors.append(result)
        return result

    def driver(pid, window_id, *args, transport):
        result = SimpleNamespace(pid=pid, window_id=window_id, transport=transport)
        drivers.append(result)
        return result

    monkeypatch.setattr(app_module, "AdbClient", lambda *args: SimpleNamespace(serial=args[0]))
    monkeypatch.setattr(app_module, "ReadOnlyUiautomator", lambda *args, **kwargs: object())
    monkeypatch.setattr(app_module, "AndroidObserver", lambda *args: SimpleNamespace(evidence_dir=args[-1]))
    monkeypatch.setattr(app_module, "CuaDriver", driver)
    monkeypatch.setattr("phone_agent.device.input_monitor.start_input_monitor", monitor)
    # Any missing mirror stub must fail before launching a real process.
    monkeypatch.setattr(mirror, "start_mirror", lambda *args, **kwargs: pytest.fail("Unstubbed mirror start"))
    monkeypatch.setattr(mirror, "stop_mirror", lambda *args, **kwargs: pytest.fail("Unstubbed mirror stop"))
    write_config()
    app = Application(tmp_path / "config.yaml")
    yield SimpleNamespace(app=app, write_config=write_config, monitors=monitors, drivers=drivers)
    app.close()


def observation(runtime):
    result = Observation(
        observation_id="offline_origin",
        captured_at=1,
        screen_width=100,
        screen_height=200,
        layout_signature="offline_layout",
        device_generation=runtime.session.generation,
    )
    runtime.session.observations[result.observation_id] = result
    return result


async def test_state_and_repeated_stop_without_session_do_not_initialize_devices(offline, monkeypatch):
    app = offline.app
    monkeypatch.setattr(app, "runtime", lambda: pytest.fail("Initialized Runtime during state/stop"))
    initial = app.get_task_state()
    assert initial["status"] == initial["control_state"] == "not_started"
    assert initial["session_id"] is None and initial["queue_length"] == 0
    assert await app.stop() == await app.stop() == initial
    assert app._runtime is None and offline.monitors == []


async def test_first_start_refreshes_actual_config_and_store(offline):
    app = offline.app
    offline.write_config(root="refreshed_knowledge", pid=102, window_id=202)
    state = await app.start_session()
    runtime = app.runtime()
    assert state["session_id"] == runtime.session.session_id
    assert runtime.config == load_config(app.config_path) == app.config
    assert runtime.store is app.store and app.store.root.name == "refreshed_knowledge"
    assert (runtime.driver.pid, runtime.driver.window_id) == (102, 202)
    assert len(offline.monitors) == 1


async def test_active_start_returns_same_session_and_preserves_snapshot(offline):
    app = offline.app
    first = await app.start_session()
    runtime, store = app.runtime(), app.store
    offline.write_config(root="next_knowledge", pid=102)
    assert await app.start_session() == first
    assert app.runtime() is runtime and app.store is store
    assert runtime.config.window.pid == 101 and len(offline.monitors) == 1


async def test_stopped_start_requires_explicit_new_session_and_keeps_records(offline):
    app = offline.app
    await app.start_session()
    runtime = app.runtime()
    obs = observation(runtime)
    stopped = await app.stop()
    assert stopped["control_state"] == "needs_takeover"
    assert stopped["session_generation"] == 2 and offline.monitors[0].stops == 1
    with pytest.raises(AgentError, match="new_session") as error:
        await app.start_session()
    assert error.value.code == "E_TASK_STOPPED"
    assert app.get_task_state() == stopped
    assert app.get_observation(obs.observation_id) == obs.model_dump(mode="json")


async def test_new_session_reloads_knowledge_and_discards_all_old_sources(offline):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    obs = observation(old)
    old.session.actions["old_action"] = {"status": "success"}
    old.session.trial_overlays["old_trial"] = []
    old.session.skill_jobs["old_job"] = object()
    old._handed_off.add(("old_target",))
    offline.write_config(root="next_knowledge", pid=102, window_id=202)
    updated_store = KnowledgeStore(app.config_path.parent / "next_knowledge")
    updated_store.write_knowledge(
        "device",
        DEVICE,
        {"device_id": DEVICE, "device_info": {"fixture": 2}},
        expected_hash=updated_store.query_knowledge("device", DEVICE)["content_hash"],
    )
    state = await app.new_session()
    new = app.runtime()
    assert state["session_id"] != old.session.session_id
    assert new.session.generation == 1 and new.session.control_state == "agent_active"
    assert old.session.control_state == "needs_takeover" and old.session.generation == 2
    assert new.config.window.pid == 102 and new.session.device_config.device_info == {"fixture": 2}
    assert new.store is app.store and new.store is not old.store
    assert new.session.observations == new.session.actions == new.session.trial_overlays == {}
    assert new.session.skill_jobs == {} and new._handed_off == set()
    assert old.session.observations[obs.observation_id] is obs
    assert (old.store.root / "Evidence" / "sessions" / old.session.session_id).is_dir()
    with pytest.raises(AgentError) as error:
        app.get_observation(obs.observation_id)
    assert error.value.code == "E_OBSERVATION_NOT_FOUND"
    request = ActionRequest(
        action_type="tap",
        target={"app_id": "offline_fixture", "coordinates": [10, 20]},
        origin={"observation_id": obs.observation_id, "device_generation": obs.device_generation},
    )
    with pytest.raises(AgentError) as error:
        new._remember_origin(request, obs)
    assert error.value.code == "E_STALE_OBSERVATION"
    with pytest.raises(AgentError) as error:
        new._check_session(request.model_copy(update={"session_id": old.session.session_id}))
    assert error.value.code == "E_STALE_GENERATION"


async def test_new_session_stops_before_drain_and_blocks_actions_until_old_execution_finishes(
    offline, monkeypatch
):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    obs = observation(old)
    stopped = asyncio.Event()
    stop = old.stop

    async def stop_and_signal():
        result = await stop()
        stopped.set()
        return result

    monkeypatch.setattr(old, "stop", stop_and_signal)
    await old._execution.acquire()
    transition = asyncio.create_task(app.new_session())
    try:
        await asyncio.wait_for(stopped.wait(), 1)
        assert not transition.done() and app._runtime is old
        assert old.session.control_state == "needs_takeover" and old.input_monitor.stops == 1
        assert app.get_observation(obs.observation_id)["observation_id"] == obs.observation_id
        with pytest.raises(AgentError) as error:
            app.runtime()
        assert error.value.code == "E_SESSION_TRANSITION"
        with pytest.raises(AgentError) as error:
            await app.act({})
        assert error.value.code == "E_SESSION_TRANSITION"
        assert len(offline.monitors) == 1
    finally:
        old._execution.release()
    state = await asyncio.wait_for(transition, 1)
    assert state["session_id"] != old.session.session_id
    assert old.input_monitor.stops >= 2 and len(offline.monitors) == 2


async def test_stop_does_not_wait_for_execution_and_invalidates_queued_action(offline):
    app = offline.app
    await app.start_session()
    runtime = app.runtime()
    await runtime._execution.acquire()
    action = asyncio.create_task(
        app.act({"action_type": "press_key", "key": "android_home", "target": {"app_id": "offline_fixture"}})
    )
    await asyncio.sleep(0)
    try:
        state = await asyncio.wait_for(app.stop(), 1)
        assert state["queue_length"] == 1 and state["control_state"] == "needs_takeover"
        assert runtime.input_monitor.stops == 1 and not action.done()
    finally:
        runtime._execution.release()
    result = await asyncio.wait_for(action, 1)
    assert result["error"] == "E_TASK_STOPPED" and len(runtime.session.actions) == 1


async def test_concurrent_new_sessions_are_serialized(offline):
    app = offline.app
    initial = await app.start_session()
    first, second = await asyncio.gather(app.new_session(), app.new_session())
    assert len({initial["session_id"], first["session_id"], second["session_id"]}) == 3
    assert app.get_task_state()["session_id"] == second["session_id"]
    assert [monitor.stops > 0 for monitor in offline.monitors] == [True, True, False]


async def test_cancelled_drain_keeps_old_stopped_runtime_and_releases_lifecycle(offline, monkeypatch):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    stopped = asyncio.Event()
    stop = old.stop

    async def stop_and_signal():
        result = await stop()
        stopped.set()
        return result

    monkeypatch.setattr(old, "stop", stop_and_signal)
    await old._execution.acquire()
    transition = asyncio.create_task(app.new_session())
    await asyncio.wait_for(stopped.wait(), 1)
    assert old.session.control_state == "needs_takeover"
    transition.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await transition
        assert app.runtime() is old and not app._lifecycle_lock.locked()
        assert old.input_monitor.stops > 0 and len(offline.monitors) == 1
    finally:
        old._execution.release()
    assert (await app.new_session())["session_id"] != old.session.session_id


async def test_invalid_config_does_not_reuse_stopped_runtime_and_can_be_retried(offline):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    app.config_path.write_text("window: {pid: invalid}\n")
    with pytest.raises(AgentError) as error:
        await app.new_session()
    assert error.value.code == "E_CONFIG"
    assert old.session.control_state == "needs_takeover" and app._runtime is None
    assert not app._lifecycle_transition and not app._lifecycle_lock.locked()
    offline.write_config(pid=102)
    assert (await app.start_session())["session_id"] != old.session.session_id


@pytest.mark.parametrize("operation", ["start", "append", "stop"])
@pytest.mark.parametrize("has_session", [False, True])
async def test_recording_entry_refuses_lifecycle_transition(offline, operation, has_session):
    app = offline.app
    if has_session:
        await app.start_session()
    runtime = app._runtime
    async with app._lifecycle_operation():
        with pytest.raises(AgentError) as error:
            await app.record_demo(operation, skill_id="offline_recording_fixture")
        assert error.value.code == "E_SESSION_TRANSITION"
        assert app._recorder is None and not app._recording
        assert app._runtime is runtime
        if runtime is not None:
            assert not runtime.session.recording_active


async def test_recording_rechecks_transition_after_waiting_for_dispatch(offline, monkeypatch):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    recording_waiting, stop_waiting = asyncio.Event(), asyncio.Event()
    acquire, stop = old._dispatch.acquire, old.stop

    async def acquire_and_signal():
        recording_waiting.set()
        return await acquire()

    async def stop_and_signal():
        stop_waiting.set()
        return await stop()

    await old._dispatch.acquire()
    monkeypatch.setattr(old._dispatch, "acquire", acquire_and_signal)
    monkeypatch.setattr(old, "stop", stop_and_signal)
    recording = asyncio.create_task(app.record_demo("start", skill_id="offline_recording_fixture"))
    try:
        await asyncio.wait_for(recording_waiting.wait(), 1)
        transition = asyncio.create_task(app.new_session())
        await asyncio.wait_for(stop_waiting.wait(), 1)
        assert app._lifecycle_transition and not recording.done()
    finally:
        old._dispatch.release()
    with pytest.raises(AgentError) as error:
        await asyncio.wait_for(recording, 1)
    assert error.value.code == "E_SESSION_TRANSITION"
    state = await asyncio.wait_for(transition, 1)
    assert state["session_id"] != old.session.session_id
    assert app._recorder is None and not app._recording
    assert not old.session.recording_active and not app.runtime().session.recording_active


@pytest.mark.parametrize("method", ["stop", "new_session"])
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_lifecycle_finishes_stop_waiting_for_dispatch(
    offline, monkeypatch, method, cancel_count
):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    entered = asyncio.Event()
    stop = old.stop

    async def stop_and_signal():
        entered.set()
        return await stop()

    monkeypatch.setattr(old, "stop", stop_and_signal)
    await old._dispatch.acquire()
    transition = asyncio.create_task(getattr(app, method)())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        for _ in range(cancel_count):
            transition.cancel()
            await asyncio.sleep(0)
            assert not transition.done() and app._lifecycle_transition
        with pytest.raises(AgentError) as error:
            await app.record_demo("start", skill_id="offline_recording_fixture")
        assert error.value.code == "E_SESSION_TRANSITION"
    finally:
        old._dispatch.release()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(transition, 1)
    assert app.runtime() is old and old.session.control_state == "needs_takeover"
    assert old.input_monitor.stops == 1 and len(offline.monitors) == 1
    assert not app._lifecycle_transition and not app._lifecycle_lock.locked()


@pytest.mark.parametrize("method", ["start_session", "new_session"])
@pytest.mark.parametrize("failure", ["constructor", "constructor_cancel", "archive_directory", "task_state"])
async def test_failed_session_start_releases_every_started_listener(offline, monkeypatch, method, failure):
    app = offline.app
    old = None
    if method == "new_session":
        await app.start_session()
        old = app.runtime()
    runtime_type, mkdir = app_module.Runtime, Path.mkdir
    error_type = asyncio.CancelledError if failure == "constructor_cancel" else RuntimeError

    def fail(*args, **kwargs):
        raise error_type("offline session startup failure")

    def build(*args, **kwargs):
        if failure.startswith("constructor"):
            fail()
        runtime = runtime_type(*args, **kwargs)
        if failure == "task_state":
            monkeypatch.setattr(runtime, "get_task_state", fail)
        return runtime

    def mkdir_or_fail(path, *args, **kwargs):
        if path.name.startswith("session_") and path.parent.name == "sessions":
            fail()
        return mkdir(path, *args, **kwargs)

    with monkeypatch.context() as startup:
        startup.setattr(app_module, "Runtime", build)
        if failure == "archive_directory":
            startup.setattr(Path, "mkdir", mkdir_or_fail)
        with pytest.raises(error_type, match="offline session startup failure"):
            await getattr(app, method)()
    assert app._runtime is None and app.get_task_state()["control_state"] == "not_started"
    assert len(offline.monitors) == 1 + int(old is not None)
    assert all(monitor.stops > 0 for monitor in offline.monitors)
    assert not app._lifecycle_transition and not app._lifecycle_lock.locked()
    if old is not None:
        assert old.session.control_state == "needs_takeover"
    state = await app.start_session()
    assert app.runtime().input_monitor.stops == 0
    if old is not None:
        assert state["session_id"] != old.session.session_id


@pytest.mark.parametrize("method", ["start_session", "new_session", "stop", "start_mirror", "stop_mirror"])
@pytest.mark.parametrize("has_session", [False, True])
async def test_lifecycle_refuses_active_manual_recording(offline, method, has_session):
    app = offline.app
    if has_session:
        await app.start_session()
    runtime = app._runtime
    await app.record_demo("start", skill_id="offline_recording_fixture")
    with pytest.raises(AgentError) as error:
        await getattr(app, method)()
    assert error.value.code == "E_RECORDING_ACTIVE"
    assert app._runtime is runtime and app._recording
    assert all(monitor.stops == 0 for monitor in offline.monitors)
    assert not app._lifecycle_lock.locked()


async def test_start_mirror_requires_explicit_stop_of_active_session(offline):
    app = offline.app
    state = await app.start_session()
    with pytest.raises(AgentError, match="stop") as error:
        await app.start_mirror()
    assert error.value.code == "E_SESSION_ACTIVE"
    assert app.get_task_state() == state and offline.monitors[0].stops == 0


@pytest.mark.parametrize("has_session", [False, True])
async def test_start_mirror_reuses_existing_function_and_reloads_saved_window(
    offline, monkeypatch, has_session
):
    app = offline.app
    old = None
    if has_session:
        await app.start_session()
        old = app.runtime()
        await app.stop()
    offline.write_config(root="mirror_knowledge", pid=102)
    calls = []

    def start(config, config_path, artifacts, *, transport):
        calls.append((config, config_path, artifacts))
        assert transport is app.driver_transport(config.driver)
        assert app._lifecycle_transition and app._runtime is old
        updated = config.model_copy(update={"window": WindowConfig(pid=103, window_id=203)})
        save_config(config_path, updated)
        return {"status": "started", "ownership_path": str(artifacts / "mirror.json")}

    monkeypatch.setattr(mirror, "start_mirror", start)
    result = await app.start_mirror(mouse="uhid", keyboard="sdk")
    config, path, artifacts = calls[0]
    assert result["status"] == "started"
    assert (config.mirror.mouse_mode, config.mirror.keyboard_mode) == ("uhid", "sdk")
    assert config.knowledge_root == "mirror_knowledge" and config.window.pid == 102
    assert path == app.config_path and artifacts == path.parent / "artifacts" / "mirror"
    assert app.config.window.pid == 103 and app.store.root.name == "mirror_knowledge"
    assert app._runtime is None and not app._lifecycle_transition
    assert len(offline.monitors) == int(has_session)
    state = await app.start_session()
    assert app.runtime().driver.pid == 103
    if old is not None:
        assert state["session_id"] != old.session.session_id
        assert app.runtime().driver.transport is old.driver.transport


@pytest.mark.parametrize("entry_point", ["application", "mcp", "cli"])
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, ("uhid", "aoa")),
        ({"mouse": "sdk"}, ("sdk", "aoa")),
        ({"keyboard": "sdk"}, ("uhid", "sdk")),
        ({"mouse": "aoa", "keyboard": "uhid"}, ("aoa", "uhid")),
    ],
)
async def test_start_mirror_uses_yaml_with_independent_overrides(
    offline, monkeypatch, capsys, entry_point, overrides, expected
):
    app = offline.app
    path = app.config_path
    config = app.config.model_copy(update={"mirror": MirrorConfig(mouse_mode="uhid", keyboard_mode="aoa")})
    save_config(path, config)

    def start(config, config_path, _artifacts, *, transport):
        assert transport is not None
        assert (config.mirror.mouse_mode, config.mirror.keyboard_mode) == expected
        save_config(config_path, config)
        return {"status": "started"}

    monkeypatch.setattr(mirror, "start_mirror", start)
    if entry_point == "mcp":
        result = await create_server(path).call_tool("start_mirror", overrides)
        content = result[0] if isinstance(result, tuple) else result
        assert json.loads(content[0].text)["status"] == "started"
    elif entry_point == "cli":
        args = ["--config", str(path), "mirror"]
        for name, value in overrides.items():
            args.extend((f"--{name}", value))
        with pytest.raises(SystemExit) as exit_info:
            await asyncio.to_thread(main, args)
        assert exit_info.value.code == 0
        assert json.loads(capsys.readouterr().out)["status"] == "started"
    else:
        assert (await app.start_mirror(**overrides))["status"] == "started"
    saved = load_config(path).mirror
    assert (saved.mouse_mode, saved.keyboard_mode) == expected
    assert offline.monitors == []


async def test_start_mirror_preserves_unselected_mode_defaults(offline, monkeypatch):
    def start(config, *args, transport):
        assert (config.mirror.mouse_mode, config.mirror.keyboard_mode) == (None, None)
        return {"status": "started"}

    monkeypatch.setattr(mirror, "start_mirror", start)
    assert (await offline.app.start_mirror())["status"] == "started"
    assert offline.monitors == []


async def test_start_mirror_failure_preserves_stopped_session_and_error(offline, monkeypatch):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    obs = observation(old)
    await app.stop()

    def failed(*args, transport):
        raise AgentError("E_MIRROR_EXISTS", "offline owned mirror fixture already exists")

    monkeypatch.setattr(mirror, "start_mirror", failed)
    with pytest.raises(AgentError) as error:
        await app.start_mirror()
    assert error.value.code == "E_MIRROR_EXISTS"
    assert app.runtime() is old and app.config.window.pid == 101
    assert app.get_observation(obs.observation_id)["observation_id"] == obs.observation_id
    assert not app._lifecycle_transition and not app._lifecycle_lock.locked()


@pytest.mark.parametrize("fails", [False, True])
async def test_stop_mirror_drains_before_owned_stop_and_retains_session_records(offline, monkeypatch, fails):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    obs = observation(old)
    stopped, mirror_called = asyncio.Event(), []
    stop = old.stop

    async def stop_and_signal():
        result = await stop()
        stopped.set()
        return result

    def owned_stop(config, config_path, artifacts, *, transport):
        assert transport is old.driver.transport
        assert not old._execution.locked() and old.input_monitor.stops > 0
        assert old.session.control_state == "needs_takeover"
        assert app._runtime is old and app._lifecycle_transition
        assert config_path == app.config_path and artifacts == config_path.parent / "artifacts" / "mirror"
        mirror_called.append(config.window.pid)
        if fails:
            raise AgentError("E_MIRROR_NOT_OWNED", "offline ownership failure")
        save_config(config_path, config.model_copy(update={"window": WindowConfig()}))
        return {"status": "stopped", "pid": config.window.pid}

    monkeypatch.setattr(old, "stop", stop_and_signal)
    monkeypatch.setattr(mirror, "stop_mirror", owned_stop)
    await old._execution.acquire()
    pending = asyncio.create_task(app.stop_mirror())
    try:
        await asyncio.wait_for(stopped.wait(), 1)
        assert mirror_called == [] and not pending.done()
        with pytest.raises(AgentError) as error:
            app.runtime()
        assert error.value.code == "E_SESSION_TRANSITION"
    finally:
        old._execution.release()
    if fails:
        with pytest.raises(AgentError) as error:
            await asyncio.wait_for(pending, 1)
        assert error.value.code == "E_MIRROR_NOT_OWNED"
    else:
        assert (await asyncio.wait_for(pending, 1))["status"] == "stopped"
        assert app.config.window.pid is None
    assert mirror_called == [101]
    assert app.runtime() is old and app.get_task_state()["session_id"] == old.session.session_id
    assert app.get_observation(obs.observation_id) == obs.model_dump(mode="json")
    with pytest.raises(AgentError) as error:
        await app.start_session()
    assert error.value.code == "E_TASK_STOPPED"


async def test_stop_mirror_without_session_does_not_initialize_runtime(offline, monkeypatch):
    app = offline.app
    monkeypatch.setattr(mirror, "stop_mirror", lambda *args, **kwargs: {"status": "already_stopped"})
    assert await app.stop_mirror() == {"status": "already_stopped"}
    assert app.get_task_state()["control_state"] == "not_started" and offline.monitors == []


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_mirror_start_finishes_config_reload_before_unlocking(
    offline, monkeypatch, cancel_count
):
    app = offline.app
    await app.start_session()
    old = app.runtime()
    await app.stop()
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def start(config, config_path, artifacts, *, transport):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2), "offline mirror worker was never released"
        save_config(config_path, config.model_copy(update={"window": WindowConfig(pid=103, window_id=203)}))
        return {"status": "started"}

    monkeypatch.setattr(mirror, "start_mirror", start)
    pending = asyncio.create_task(app.start_mirror())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        for _ in range(cancel_count):
            pending.cancel()
            await asyncio.sleep(0)
            assert not pending.done() and app._lifecycle_transition and app._lifecycle_lock.locked()
        with pytest.raises(AgentError) as error:
            app.runtime()
        assert error.value.code == "E_SESSION_TRANSITION"
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(pending, 1)
    assert app._runtime is None and app.config.window.pid == 103
    assert not app._lifecycle_transition and not app._lifecycle_lock.locked()
    assert (await app.start_session())["session_id"] != old.session.session_id
