"""Verify runtime survival, scheduler thread safety, ASGI shutdown, and stream cleanup."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from asgiref.testing import ApplicationCommunicator

from sports_ticker import asgi
from sports_ticker.application.runtime import BackendRuntime
from sports_ticker.application.scheduler import RefreshScheduler
from sports_ticker.bootstrap_v2 import create_backend_application
from sports_ticker.device_stream import DeviceStreamHub, SUBPROTOCOL, StreamProjection
from sports_ticker.domain import DisplaySettings, NewsEvent, TickerSnapshot
from sports_ticker.providers import ProviderHealth, ProviderResult

pytestmark = pytest.mark.critical


def test_runtime_run_survives_transient_run_once_errors() -> None:
    """Keep BackendRuntime.run alive after transient errors while run_once still raises."""

    calls = [0]

    class FlakyScheduler:
        def run_due(self, now: float) -> tuple[str, ...]:
            del now
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("transient sqlite lock")
            return ("t-1",)

    runtime: BackendRuntime | None = None

    def wait(timeout: float) -> bool:
        del timeout
        assert runtime is not None
        return calls[0] >= 2

    runtime = BackendRuntime(
        FlakyScheduler(),  # type: ignore[arg-type]
        SimpleNamespace(remove_expired=lambda: None),  # type: ignore[arg-type]
        0.01,
        wait=wait,
    )
    with pytest.raises(RuntimeError, match="transient sqlite lock"):
        runtime.run_once()

    calls[0] = 0
    runtime.run()
    assert calls[0] == 2
    assert runtime.status()["cycles"] == 1
    assert runtime.status()["last_error_type"] is None


def test_scheduler_thread_safety_failure_counters_and_recovery_cleanup() -> None:
    """Guard scheduler state across threads, keep counters on snapshot failure, and clean recovery."""

    entered = Event()
    release = Event()

    def slow_fetch(ticker_id: str, settings: DisplaySettings) -> ProviderResult:
        del settings
        if ticker_id == "t-1":
            entered.set()
            release.wait(timeout=2)
        return ProviderResult(content=(), health=ProviderHealth(provider="sports", healthy=True))

    def failing_refresh(ticker_id: str, settings: DisplaySettings, data: object) -> bool:
        del ticker_id, settings, data
        return False

    scheduler = RefreshScheduler(failing_refresh)
    scheduler.register_provider("sports", 10.0, slow_fetch)
    scheduler.register_provider("weather", 100.0, lambda _s: ProviderResult(content=(), health=ProviderHealth(provider="weather", healthy=True)))
    scheduler.register_ticker("t-1", lambda _tid: DisplaySettings())

    import threading

    errors: list[Exception] = []

    def worker() -> None:
        try:
            scheduler.run_due(now=100.0)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    assert entered.wait(timeout=2)
    scheduler.register_ticker("t-2", lambda _tid: DisplaySettings())
    scheduler.unregister_ticker("t-2")
    release.set()
    thread.join(timeout=2)
    assert not errors

    sports_health = scheduler.get_health("sports")
    assert sports_health.refresh_calls == 1
    assert sports_health.consecutive_failures == 1
    weather_health = scheduler.get_health("weather")
    assert weather_health.refresh_calls == 1
    assert weather_health.consecutive_failures == 1

    scheduler.recovery.failed("sports", "t-1", "k", now=100.0)
    assert ("sports", "t-1") in scheduler.recovery._circuits
    assert scheduler.unregister_ticker("t-1") is True
    assert ("sports", "t-1") not in scheduler.recovery._circuits


def test_delete_ticker_clears_snapshots_recovery_and_stream_states(tmp_path) -> None:
    """Clean snapshot store, recovery circuits, and stream hub states when deleting a ticker."""

    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=RefreshScheduler(lambda *_: True))
    backend = app.extensions["sports_ticker.backend_application"]
    adapted = asgi.BackendASGI(app)
    try:
        backend.register_device("t-del", name="Del")
        backend.scheduler.recovery.failed("sports", "t-del", "k", now=10.0)
        projection = StreamProjection.from_payload({"api_version": "v2", "settings": {"mode": "sports"}})
        sub, _ = adapted._stream_hub.subscribe("t-del", projection, resume_stream_id=None, after_seq=None)
        adapted._stream_hub.unsubscribe("t-del", sub)
        assert "t-del" in adapted._stream_hub._states
        assert backend.snapshot_store.get("t-del") is not None

        assert backend.delete_ticker("t-del") is True
        assert backend.snapshot_store.get("t-del") is None
        assert ("sports", "t-del") not in backend.scheduler.recovery._circuits
        assert "t-del" not in adapted._stream_hub._states
    finally:
        backend.close()


def test_device_stream_hub_evicts_idle_states_over_limit() -> None:
    """Bound retained idle ticker stream states to max_states."""

    hub = DeviceStreamHub(max_states=2)
    p = StreamProjection.from_payload({"api_version": "v2"})
    sub1, _ = hub.subscribe("active-1", p, resume_stream_id=None, after_seq=None)
    hub.publish("idle-1", StreamProjection.from_payload({"api_version": "v2", "n": 1}))
    hub.publish("idle-2", StreamProjection.from_payload({"api_version": "v2", "n": 2}))
    assert "active-1" in hub._states
    assert "idle-1" not in hub._states
    assert "idle-2" in hub._states
    hub.unsubscribe("active-1", sub1)


def test_project_data_skips_remove_expired_and_schedule_resolve_reads_once(tmp_path, monkeypatch) -> None:
    """Avoid SQLite writes in project_data and query schedule blocks/conditions once per resolve."""

    now = [1000.0]
    app = create_backend_application(tmp_path / "fleet.sqlite3", [], scheduler=None, clock=lambda: now[0])
    backend = app.extensions["sports_ticker.backend_application"]
    try:
        backend.register_device("t-proj", name="Proj")
        backend.publish_news_event(payload={"headline": "Fresh"}, ttl_seconds=60.0)
        backend.publish_news_event(payload={"headline": "SoonExpired"}, ttl_seconds=5.0)
        now[0] += 10.0

        def forbid_remove_expired():
            raise AssertionError("project_data should not write expired events")

        monkeypatch.setattr(backend.event_service, "remove_expired", forbid_remove_expired)

        block_calls = [0]
        cond_calls = [0]
        orig_blocks = backend.repository.list_ticker_schedule_blocks
        orig_conds = backend.repository.list_ticker_schedule_conditions

        def count_blocks(tid: str):
            block_calls[0] += 1
            return orig_blocks(tid)

        def count_conds(tid: str):
            cond_calls[0] += 1
            return orig_conds(tid)

        monkeypatch.setattr(backend.repository, "list_ticker_schedule_blocks", count_blocks)
        monkeypatch.setattr(backend.repository, "list_ticker_schedule_conditions", count_conds)

        projected = backend.project_data("t-proj", {"stale": False})
        assert [e["payload"]["headline"] for e in projected["events"]["news"]] == ["Fresh"]
        assert block_calls[0] == 1
        assert cond_calls[0] == 1
    finally:
        backend.close()


def test_asgi_shutdown_order_mutation_status_gate_and_single_ws_auth(tmp_path, monkeypatch) -> None:
    """Stop stream projector before runtime shutdown, ignore 4xx stream wakes, and auth WS once per frame."""

    app = create_backend_application(tmp_path / "asgi.sqlite3", [], scheduler=None)
    backend = app.extensions["sports_ticker.backend_application"]
    events: list[str] = []

    adapted = asgi.BackendASGI(app)
    orig_stop_projector = adapted._stop_stream_projector

    async def stop_projector():
        events.append("stop_projector")
        await orig_stop_projector()

    def stop_runtime():
        events.append("stop_runtime")
        backend.close()

    monkeypatch.setattr(adapted, "_stop_stream_projector", stop_projector)
    monkeypatch.setattr(asgi, "start_runtime", lambda _app: stop_runtime)

    async def verify_lifespan_and_ws():
        comm = ApplicationCommunicator(adapted, {"type": "lifespan"})
        await comm.send_input({"type": "lifespan.startup"})
        started = await comm.receive_output(timeout=2)
        assert started["type"] == "lifespan.startup.complete"
        await comm.send_input({"type": "lifespan.shutdown"})
        stopped = await comm.receive_output(timeout=2)
        assert stopped["type"] == "lifespan.shutdown.complete"
        await comm.wait(timeout=2)
        assert events[:2] == ["stop_projector", "stop_runtime"]

    asyncio.run(verify_lifespan_and_ws())

    # 4xx/5xx mutations must not mark stream hub dirty.
    app2 = create_backend_application(tmp_path / "asgi2.sqlite3", [], scheduler=None)
    backend2 = app2.extensions["sports_ticker.backend_application"]
    adapted2 = asgi.BackendASGI(app2)
    try:
        backend2.register_device("ws-1", name="WS", metadata={})
        adapted2._stream_hub._dirty_tickers.clear()
        adapted2._stream_hub._dirty_all = False
        client = app2.test_client()
        bad = client.patch(
            "/api/v2/tickers/ws-1",
            headers={"Authorization": "Bearer wrong"},
            json={"name": "Nope"},
        )
        assert bad.status_code == 403
        assert not adapted2._stream_hub._dirty_all
        assert not adapted2._stream_hub._dirty_tickers

        auth_calls = [0]
        orig_auth = backend2.authorize_device

        def count_auth(tid: str, tok: str) -> bool:
            auth_calls[0] += 1
            return orig_auth(tid, tok)

        monkeypatch.setattr(backend2, "authorize_device", count_auth)

        async def verify_ws_auth_calls():
            scope = {
                "type": "websocket",
                "path": "/api/v2/tickers/ws-1/stream",
                "subprotocols": [SUBPROTOCOL],
                "headers": [(b"x-device-token", b"default")],
                "query_string": b"",
            }
            # Seed credential for deterministic token check.
            from sports_ticker.fleet.device_credentials import device_token_hash

            backend2.enroll_device_credential("ws-1", device_token_hash("d" * 64))
            scope["headers"] = [(b"x-device-token", b"d" * 64)]
            comm = ApplicationCommunicator(adapted2, scope)
            await comm.send_input({"type": "websocket.connect"})
            accepted = await comm.receive_output(timeout=2)
            assert accepted["type"] == "websocket.accept"
            initial = await comm.receive_output(timeout=2)
            assert initial["type"] == "websocket.send"
            calls_after_connect = auth_calls[0]
            assert calls_after_connect == 1

            backend2.snapshot_store.replace(
                TickerSnapshot(
                    ticker_id="ws-1",
                    revision=2,
                    observed_at=datetime.now(timezone.utc),
                    content=(),
                    alerts=(),
                    news=(),
                    effective_settings=DisplaySettings(brightness=88),
                )
            )
            adapted2._stream_hub.publish(
                "ws-1",
                StreamProjection.from_payload(backend2.project_data("ws-1", {"stale": False})),
            )
            delta = await comm.receive_output(timeout=2)
            assert delta["type"] == "websocket.send"
            assert auth_calls[0] - calls_after_connect == 1
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=2)

        asyncio.run(verify_ws_auth_calls())
    finally:
        backend2.close()
