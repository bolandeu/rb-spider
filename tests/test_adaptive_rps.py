"""Unit tests for AIMD AdaptiveRpsController, resume overrides, and status telemetry."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from rb_spider.cli import app
from rb_spider.core import adaptive_rps, storage
from rb_spider.core import crawl as crawl_service
from rb_spider.core.adaptive_rps import AdaptiveRpsController, parse_retry_after, read_telemetry, write_telemetry
from rb_spider.core.settings import Settings


def test_aimd_additive_increase_on_fast_200_and_ceiling() -> None:
    now = [0.0]
    ctrl = AdaptiveRpsController(
        min_rps=1.0,
        start_rps=4.0,
        max_rps=10.0,
        target_ttfb_ms=1500,
        window_size=5,
        clock=lambda: now[0],
    )
    assert ctrl.current_rps == 4.0
    assert ctrl.ceiling == 10.0

    # Window 1: 5 fast 200s -> +max(1.0, 4*0.2=0.8) = +1.0 -> 5.0
    for _ in range(5):
        assert ctrl.record_response(200, 300) is None
    assert ctrl.current_rps == 5.0
    assert ctrl.backoff_events == 0

    # Window 2: 5 fast 200s -> +max(1.0, 5*0.2=1.0) = +1.0 -> 6.0
    for _ in range(5):
        ctrl.record_response(200, 400)
    assert ctrl.current_rps == 6.0

    # Keep ramping until ceiling 10.0
    for _ in range(30):
        ctrl.record_response(200, 200)
    assert ctrl.current_rps == 10.0


def test_aimd_holds_in_middle_band_and_soft_decreases_on_high_ttfb_or_timeouts() -> None:
    now = [0.0]
    ctrl = AdaptiveRpsController(
        min_rps=1.0,
        start_rps=8.0,
        max_rps=20.0,
        target_ttfb_ms=1000,
        window_size=5,
        clock=lambda: now[0],
    )

    # Middle band (1000 <= p90 <= 2500): no increase, no decrease
    for _ in range(5):
        ctrl.record_response(200, 1500)
    assert ctrl.current_rps == 8.0
    assert ctrl.backoff_events == 0

    # High TTFB (> 2.5 * 1000 = 2500 ms): soft decrease x0.75 -> 6.0
    for _ in range(5):
        ctrl.record_response(200, 3000)
    assert ctrl.current_rps == 6.0
    assert ctrl.backoff_events == 1

    # Series of >= 2 timeouts in one window: soft decrease x0.75 -> 4.5
    ctrl.record_timeout()
    ctrl.record_timeout()
    for _ in range(3):
        ctrl.record_response(200, 200)
    assert ctrl.current_rps == 4.5
    assert ctrl.backoff_events == 2


def test_aimd_hard_reset_on_429_and_503_with_retry_after_and_floor() -> None:
    now = [10.0]
    ctrl = AdaptiveRpsController(
        min_rps=1.0,
        start_rps=8.0,
        max_rps=20.0,
        window_size=20,
        clock=lambda: now[0],
    )

    # First 429 with Retry-After: 12 -> x0.5 (4.0) and pause 12s
    pause1 = ctrl.record_response(429, 250, retry_after="12")
    assert pause1 == 12.0
    assert ctrl.current_rps == 4.0
    assert ctrl.backoff_events == 1

    # Immediate 503 without Retry-After -> x0.5 (2.0), default pause escalates (10s)
    pause2 = ctrl.record_response(503, 500)
    assert pause2 == 10.0
    assert ctrl.current_rps == 2.0
    assert ctrl.backoff_events == 2

    # Repeated 502 hits floor 1.0 and never drops below min_rps
    ctrl.record_response(502, 500)
    ctrl.record_response(504, 500)
    assert ctrl.current_rps == 1.0
    assert ctrl.backoff_events == 4
    assert parse_retry_after("invalid", default_s=7.0) == 7.0


def test_aimd_respects_robots_crawl_delay_and_default_max_rps() -> None:
    # Default max_rps=None -> 20.0
    c_default = AdaptiveRpsController(min_rps=1.0, start_rps=4.0, max_rps=None)
    assert c_default.ceiling == 20.0

    # robots.txt Crawl-delay: 2 -> ceiling = 0.5, floor clamped to 0.5, start clamped to 0.5
    c_delay = AdaptiveRpsController(min_rps=1.0, start_rps=4.0, max_rps=20.0, crawl_delay=2)
    assert c_delay.ceiling == 0.5
    assert c_delay.floor == 0.5
    assert c_delay.current_rps == 0.5

    # Acquire completes smoothly without error
    asyncio.run(c_default.acquire())


def test_resume_overrides_and_status_telemetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPIDER_DATABASE_URL", "")
    db_file = tmp_path / "spider.sqlite"
    monkeypatch.setattr(storage, "db_path", lambda: db_file)

    settings = Settings()
    settings.crawl.max_urls = 500
    settings.crawl.adaptive_rps = False

    with storage.database() as engine:
        crawl_id = crawl_service.register_crawl(engine, "https://example.com/", "demo", settings)
        crawl_service.apply_resume_limit(
            engine,
            crawl_id,
            unlimited=True,
            adaptive_rps_flag=True,
            assignments=["crawl.max_rps=12", "crawl.target_ttfb_ms=1200"],
        )
        _, snap = storage.get_crawl(engine, crawl_id)
        assert snap is not None
        assert snap["crawl"]["max_urls"] is None
        assert snap["crawl"]["adaptive_rps"] is True
        assert snap["crawl"]["max_rps"] == 12.0
        assert snap["crawl"]["target_ttfb_ms"] == 1200

    # Telemetry file round-trip + `spider status --json`
    write_telemetry(db_file, crawl_id, {"current_rps": 7.5, "backoff_events": 2})
    tel = read_telemetry(db_file, crawl_id)
    assert tel is not None and tel["current_rps"] == 7.5 and tel["backoff_events"] == 2

    runner = CliRunner()
    res = runner.invoke(app, ["--json", "status", str(crawl_id)])
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["crawl"]["current_rps"] == 7.5
    assert payload["crawl"]["backoff_events"] == 2
    assert adaptive_rps.telemetry_path(db_file, crawl_id).is_file()
