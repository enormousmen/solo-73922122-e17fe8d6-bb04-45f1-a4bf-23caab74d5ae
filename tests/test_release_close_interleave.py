"""Interleaving tests: a delayed release racing a close from another tab.

Scenario under test (two browser tabs against the same report)::

    tab A: POST /release {"delay_ms": 1500}  -> begins, sleeps ...
    tab B: POST /close                        -> returns immediately
    tab A: release wakes up

The stale release must neither truncate WAL frames added after the close nor
overwrite the report's close record.  Normal (non-raced) release behaviour and
other reports' paging must stay intact.
"""

from __future__ import annotations

import threading
import time

from app.db import connect


def _open_report(client, *, order="newest", page_size=5):
    response = client.post("/api/reports", json={"order": order, "page_size": page_size})
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def _add_scan(client, waybill="YD20261129007", scanned_at="2026-11-29 18:00:00"):
    response = client.post(
        "/api/scans",
        json={
            "waybill_no": waybill,
            "scan_type": "揽收",
            "location": "测试网点",
            "scanned_at": scanned_at,
            "note": "交错测试补录",
        },
    )
    assert response.status_code == 201, response.get_json()
    return response.get_json()["scan"]


def _ids(payload):
    return [row["id"] for row in payload["page"]["rows"]]


def _run_in_threads(*targets):
    errors = []
    threads = []

    def wrapper(fn):
        def run():
            try:
                fn()
            except Exception as exc:  # pragma: no cover - surfaced via assertion
                errors.append(exc)
        return run

    for target in targets:
        thread = threading.Thread(target=wrapper(target))
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
        assert not thread.is_alive(), "交错操作线程超时"
    assert not errors, errors


def test_close_during_release_delay_skips_truncate_and_keeps_close_record(client, app):
    """The headline race: close lands while the release is sleeping."""

    report = _open_report(client)
    token = report["token"]
    registry = app.extensions["waybill_reports"]
    store = app.extensions["waybill_store"]

    _add_scan(client)  # WAL frames that the open report now pins
    assert store.current_wal_size() > 0

    release_response = {}
    close_response = {}
    close_elapsed = {}

    def tab_a_release():
        release_response["body"] = client.post(
            f"/api/reports/{token}/release",
            json={"simulate_failure": False, "delay_ms": 1500},
        ).get_json()

    def tab_b_close():
        time.sleep(0.4)  # let tab A enter its delay first
        started = time.monotonic()
        close_response["body"] = client.post(
            f"/api/reports/{token}/close"
        ).get_json()
        close_elapsed["value"] = time.monotonic() - started

    _run_in_threads(tab_a_release, tab_b_close)

    closed = close_response["body"]
    stale = release_response["body"]

    # The close does not wait for the 1.5s release delay.
    assert close_elapsed["value"] < 1.0, (
        f"关闭被解除延迟阻塞，耗时 {close_elapsed['value']:.2f}s"
    )
    assert closed["ok"] is True
    assert closed["kind"] == "close"
    assert closed["report"]["status"] == "closed"

    # The stale release never truncated and is marked as superseded.
    assert stale["ok"] is False
    assert stale["released"] is False
    assert stale["superseded_by_close"] is True
    assert stale["checkpoint"] is None
    assert stale["report"]["status"] == "closed"

    # Post-close write: its WAL frames must survive because the stale release
    # skipped its checkpoint.
    post_close = _add_scan(client, waybill="YD20261130010",
                           scanned_at="2026-11-30 09:00:00")
    assert store.current_wal_size() > 0
    external = connect(app.config["TEST_DB_PATH"])
    try:
        # The post-close commit is readable even though no checkpoint ran.
        count = external.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
        assert count >= 25
        row = external.execute(
            "SELECT id FROM scans WHERE waybill_no = ?", (post_close["waybill_no"],)
        ).fetchone()
        assert row is not None
    finally:
        external.close()

    # The close record must not have been overwritten by the late release.
    report_obj = registry._reports[token]
    assert report_obj.last_release["kind"] == "close"
    assert report_obj.last_release["report"]["status"] == "closed"
    kinds = [event["kind"] for event in report_obj.events]
    assert kinds.count("close") == 1
    assert "release-superseded" in kinds
    assert "release-ok" not in kinds

    # The closed report can no longer be paged from either tab.
    page = client.get(f"/api/reports/{token}/pages/1")
    assert page.status_code == 410


def test_close_during_simulated_failure_delay_does_not_fake_failure(client, app):
    """A simulated-failure release superseded by close must not record a fail."""

    report = _open_report(client)
    token = report["token"]
    registry = app.extensions["waybill_reports"]
    _add_scan(client)

    release_response = {}

    def tab_a_release():
        release_response["body"] = client.post(
            f"/api/reports/{token}/release",
            json={"simulate_failure": True, "delay_ms": 1200},
        ).get_json()

    def tab_b_close():
        time.sleep(0.3)
        client.post(f"/api/reports/{token}/close")

    _run_in_threads(tab_a_release, tab_b_close)

    stale = release_response["body"]
    assert stale["ok"] is False
    assert stale["superseded_by_close"] is True
    assert stale["checkpoint"] is None
    assert stale["report"]["status"] == "closed"

    report_obj = registry._reports[token]
    kinds = [event["kind"] for event in report_obj.events]
    assert "release-fail" not in kinds, "已关闭报表上不应追加模拟失败事件"
    assert "release-superseded" in kinds
    assert report_obj.last_release["kind"] == "close"


def test_wal_frames_after_close_are_preserved_under_interleave(client, app):
    """Explicit WAL-level assertion for the skip-truncate requirement."""

    report = _open_report(client)
    token = report["token"]
    store = app.extensions["waybill_store"]
    _add_scan(client)

    def tab_a_release():
        client.post(
            f"/api/reports/{token}/release",
            json={"delay_ms": 1000},
        )

    def tab_b_close():
        time.sleep(0.3)
        client.post(f"/api/reports/{token}/close")

    _run_in_threads(tab_a_release, tab_b_close)

    wal_after_close = store.current_wal_size()
    _add_scan(client, waybill="YD20261130011", scanned_at="2026-11-30 10:00:00")
    wal_after_write = store.current_wal_size()
    assert wal_after_write >= wal_after_close

    # A manual checkpoint now still succeeds (the report no longer pins),
    # proving the frames were real committed WAL, not a locked snapshot.
    checkpoint = client.post("/api/checkpoint").get_json()["checkpoint"]
    assert checkpoint["busy"] == 0
    assert checkpoint["after_bytes"] == 0


def test_release_that_truncated_first_still_does_not_overwrite_close(client, app):
    """Narrow window: close overlaps the release's own checkpoint call.

    Even when the release truncates first, its late result must not overwrite
    the close record (the close's checkpoint follows afterwards).
    """

    report = _open_report(client)
    token = report["token"]
    registry = app.extensions["waybill_reports"]
    store = app.extensions["waybill_store"]
    _add_scan(client)

    real_checkpoint = store.try_checkpoint
    close_done = threading.Event()

    def racing_close():
        # Wait until the release is inside try_checkpoint, then close from a
        # separate thread.  report.close() takes the report lock immediately;
        # the close's own checkpoint blocks on the store write lock until the
        # release truncate returns.
        close_done.wait(8)
        return client.post(f"/api/reports/{token}/close").get_json()

    close_thread = threading.Thread(target=racing_close)
    close_thread.start()

    def checkpoint_with_racing_close(trigger):
        if trigger.startswith("release:"):
            close_done.set()  # release holds the store write lock here
            time.sleep(0.3)   # give the racing close time to take report.close()
        return real_checkpoint(trigger=trigger)

    store.try_checkpoint = checkpoint_with_racing_close
    try:
        stale = client.post(f"/api/reports/{token}/release", json={}).get_json()
    finally:
        store.try_checkpoint = real_checkpoint
    close_thread.join(timeout=8)
    assert not close_thread.is_alive()

    assert stale["ok"] is False
    assert stale["superseded_by_close"] is True
    # The truncate did happen before the release noticed the close; the raw
    # result is carried for visibility but never written into last_release.
    assert stale["checkpoint"] is not None

    report_obj = registry._reports[token]
    assert report_obj.status == "closed"
    assert report_obj.last_release["kind"] == "close"
    assert "release-superseded" in [event["kind"] for event in report_obj.events]

    # The close's own checkpoint still ran and left the WAL truncated.
    assert store.current_wal_size() == 0


def test_close_returns_immediately_while_release_delay_runs(client):
    """Timing guarantee: closing never waits for the release delay to finish."""

    report = _open_report(client)
    token = report["token"]
    _add_scan(client)

    release_started = threading.Event()

    def tab_a_release():
        release_started.set()
        client.post(
            f"/api/reports/{token}/release",
            json={"delay_ms": 3000},
        )

    thread = threading.Thread(target=tab_a_release)
    thread.start()
    assert release_started.wait(2)
    time.sleep(0.2)

    started = time.monotonic()
    closed = client.post(f"/api/reports/{token}/close").get_json()
    close_elapsed = time.monotonic() - started
    thread.join(timeout=8)

    assert close_elapsed < 1.0, f"关闭耗时 {close_elapsed:.2f}s，被解除延迟拖住"
    assert closed["ok"] is True
    assert closed["report"]["status"] == "closed"


def test_other_report_paging_unaffected_by_raced_release(client):
    """Paging a different report keeps working throughout the interleave."""

    first = _open_report(client, page_size=4)
    other = _open_report(client, page_size=4)
    token = first["token"]
    other_token = other["token"]
    _add_scan(client)

    other_page_two = {}

    def tab_a_release():
        client.post(
            f"/api/reports/{token}/release",
            json={"delay_ms": 1200},
        )

    def tab_b_close():
        time.sleep(0.4)
        client.post(f"/api/reports/{token}/close")

    def tab_c_page_other_report():
        time.sleep(0.2)
        other_page_two["body"] = client.get(
            f"/api/reports/{other_token}/pages/2"
        ).get_json()

    _run_in_threads(tab_a_release, tab_b_close, tab_c_page_other_report)

    payload = other_page_two["body"]
    assert payload["ok"] is True
    assert payload["page"]["page"] == 2
    assert payload["report"]["token"] == other_token
    # The other report is still pinned and serves from its read transaction.
    assert payload["page"]["served_from"] == "wal-read-transaction"
    assert payload["report"]["wal_pinned"] is True


def test_stale_release_does_not_resurrect_pruned_closed_report(client, app):
    """If the closed report was pruned, the stale release must not bring it back."""

    report = _open_report(client)
    token = report["token"]
    registry = app.extensions["waybill_reports"]
    _add_scan(client)

    stale = {}

    def tab_a_release():
        stale["body"] = client.post(
            f"/api/reports/{token}/release",
            json={"delay_ms": 800},
        ).get_json()

    thread = threading.Thread(target=tab_a_release)
    thread.start()
    time.sleep(0.25)
    client.post(f"/api/reports/{token}/close")
    # Simulate the sweeper pruning the closed report before the release wakes.
    registry.keep_closed = 0
    registry.prune_closed()
    assert token not in registry._reports
    thread.join(timeout=8)

    assert stale["body"]["superseded_by_close"] is True
    assert token not in registry._reports, "迟到解除不应复活已被清理的关闭报表"


def test_normal_release_still_paginates_snapshot(client):
    """Regression: a release with no racing close keeps all original behaviour."""

    report = _open_report(client, page_size=5)
    token = report["token"]
    first_ids = _ids(report)
    added = _add_scan(client)

    released = client.post(
        f"/api/reports/{token}/release", json={"delay_ms": 200}
    ).get_json()
    assert released["ok"] is True
    assert released.get("superseded_by_close", False) is False
    assert released["checkpoint"]["busy"] == 0
    assert released["checkpoint"]["after_bytes"] == 0
    assert released["report"]["status"] == "released"

    page_two = client.get(f"/api/reports/{token}/pages/2").get_json()
    assert page_two["page"]["served_from"] == "memory-snapshot"
    assert added["id"] not in _ids(page_two)
    assert first_ids == _ids(report)
