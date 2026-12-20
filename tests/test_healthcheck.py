import io
import json
import os
import sys
from unittest.mock import Mock

import pytest
from celery import Celery
from celery.beat import PersistentScheduler

import beat_health
import healthcheck
from beat_scheduler import HealthScheduler


@pytest.mark.parametrize("payload,status,ok", [
    ({"service": "o3go-campaigner", "status": "ok"}, 200, True),
    ({"service": "other", "status": "ok"}, 200, False),
    ({"service": "o3go-campaigner", "status": "error"}, 200, False),
    ({"service": "o3go-campaigner", "status": "ok"}, 503, False),
])
def test_local_api_probe_checks_identity_and_ignores_proxy_env(monkeypatch, payload, status, ok):
    response = io.BytesIO(json.dumps(payload).encode())
    response.status = status
    opener = Mock()
    opener.open.return_value = response
    factory = Mock(return_value=opener)
    monkeypatch.setattr(healthcheck, "build_opener", factory)
    monkeypatch.setenv("PROJECT_PORT", "8123")
    monkeypatch.setenv("HTTP_PROXY", "http://wrong-proxy:99")
    monkeypatch.setattr(sys, "argv", ["healthcheck.py", "api"])
    if ok:
        healthcheck.main()
    else:
        with pytest.raises(RuntimeError):
            healthcheck.main()
    assert factory.call_args.args[0].proxies == {}
    opener.open.assert_called_once_with("http://127.0.0.1:8123/health/live", timeout=5)


@pytest.mark.parametrize("reply", ["self", "other", "empty", "error"])
def test_worker_probe_requires_its_own_pong_and_closes_client(monkeypatch, reply):
    import celery

    app = Mock()
    if reply == "error":
        app.control.ping.side_effect = RuntimeError("broker offline")
    else:
        app.control.ping.return_value = [] if reply == "empty" else [{
            "critical@test-container" if reply == "self" else "normal@other": {"ok": "pong"},
        }]
    factory = Mock(return_value=app)
    monkeypatch.setattr(celery, "Celery", factory)
    monkeypatch.setattr(healthcheck.socket, "gethostname", lambda: "test-container")
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://test-broker:6379/2")
    monkeypatch.setenv("CELERY_WORKER_NAME", "critical")
    monkeypatch.setattr(sys, "argv", ["healthcheck.py", "worker"])
    if reply == "self":
        healthcheck.main()
    else:
        with pytest.raises(RuntimeError):
            healthcheck.main()
    factory.assert_called_once_with("healthcheck", broker="redis://test-broker:6379/2")
    app.control.ping.assert_called_once_with(destination=["critical@test-container"], timeout=5)
    app.close.assert_called_once()


@pytest.fixture
def heartbeat(monkeypatch, tmp_path):
    path = tmp_path / "heartbeat.json"
    monkeypatch.setenv("BEAT_HEARTBEAT_PATH", str(path))
    return path


def test_beat_probe_reads_live_heartbeat(monkeypatch, heartbeat):
    beat_health.write_heartbeat()
    monkeypatch.setattr(sys, "argv", ["healthcheck.py", "beat"])
    healthcheck.main()
    assert not heartbeat.with_suffix(".tmp").exists()


@pytest.mark.parametrize("age", [-1, 61])
def test_beat_probe_rejects_stale_or_future_heartbeat(monkeypatch, heartbeat, age):
    monkeypatch.setattr(beat_health.time, "monotonic", lambda: 100)
    heartbeat.write_text(json.dumps({"pid": os.getpid(), "time": 100 - age}))
    with pytest.raises(RuntimeError):
        beat_health.check_heartbeat()


def test_beat_probe_rejects_missing_dead_and_corrupt_heartbeat(monkeypatch, heartbeat):
    with pytest.raises(FileNotFoundError):
        beat_health.check_heartbeat()
    heartbeat.write_text("broken")
    with pytest.raises(ValueError):
        beat_health.check_heartbeat()
    beat_health.write_heartbeat()
    monkeypatch.setattr(beat_health.os, "kill", Mock(side_effect=ProcessLookupError))
    with pytest.raises(ProcessLookupError):
        beat_health.check_heartbeat()


def test_scheduler_heartbeat_follows_successful_tick_and_is_removed_on_close(monkeypatch, heartbeat, tmp_path):
    beat_health.write_heartbeat()
    app = Celery("beat-test", broker="memory://")
    app.conf.timezone = "UTC"
    scheduler = HealthScheduler(app=app, schedule_filename=str(tmp_path / "schedule"))
    try:
        assert not heartbeat.exists()
        monkeypatch.setattr(PersistentScheduler, "tick", Mock(side_effect=RuntimeError("stalled")))
        with pytest.raises(RuntimeError):
            scheduler.tick()
        assert not heartbeat.exists()
        monkeypatch.setattr(PersistentScheduler, "tick", Mock(return_value=300))
        assert scheduler.tick() == 10
        beat_health.check_heartbeat()
    finally:
        scheduler.close()
        app.close()
    assert not heartbeat.exists()
