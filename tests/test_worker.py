from __future__ import annotations

import logging
from contextlib import AbstractContextManager
from threading import Event

import pytest

from wiight import CornerReading
from wiight.config import BoardConfig
from wiight.hardware import BalanceBoardError, BalanceBoardNotFoundError, CapturedEvent
from wiight.worker import (
    HardwareWorker,
    WorkerConfig,
    WorkerDisconnected,
    WorkerError,
    WorkerMailbox,
    WorkerSample,
    WorkerStarted,
    WorkerStopped,
)


class FakeReader(AbstractContextManager):
    def __init__(self, path: str, events: list[CapturedEvent]) -> None:
        self.path = path
        self.events = events
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def capture_events(self, **kwargs):
        yield from self.events


def captured(timestamp: float) -> CapturedEvent:
    return CapturedEvent(
        wall_time=100 + timestamp,
        monotonic_time=timestamp,
        event_type=3,
        corners=CornerReading(1, 2, 3, 4),
    )


def test_worker_run_once_emits_lifecycle_and_samples(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="wiight.worker")
    reader = FakeReader("/device", [captured(1), captured(2)])
    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        discover=lambda address, adapter: "/device",
        reader_factory=lambda path: reader,
    )

    worker.run_once()

    started = worker.events.get_nowait()
    assert isinstance(started, WorkerStarted)
    assert started.device_path == "/device"
    assert isinstance(worker.events.get_nowait(), WorkerSample)
    assert isinstance(worker.events.get_nowait(), WorkerSample)
    assert reader.closed
    assert worker.dropped_samples == 0
    assert caplog.messages == []


DROP_WARNING = "Sample mailbox is full; dropping samples until the service catches up"


def drained(mailbox: WorkerMailbox) -> list[object]:
    events: list[object] = []
    while mailbox.qsize():
        events.append(mailbox.get_nowait())
    return events


def test_worker_warns_once_per_session_and_logs_dropped_count(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="wiight.worker")
    mailbox = WorkerMailbox(maxsize=2)
    reader = FakeReader("/device", [captured(1), captured(2), captured(3)])
    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        event_queue=mailbox,
        discover=lambda address, adapter: "/device",
        reader_factory=lambda path: reader,
    )

    worker.run_once()
    first_session = drained(mailbox)
    worker.run_once()

    assert [type(event) for event in first_session] == [WorkerStarted, WorkerSample]
    assert worker.dropped_samples == 4
    assert (
        caplog.messages
        == [
            DROP_WARNING,
            "Samples dropped during capture because the service fell behind: 2",
        ]
        * 2
    )


def test_worker_logs_dropped_count_when_capture_fails(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="wiight.worker")
    reader = FakeReader("/device", [])

    def capture_events(**kwargs):
        yield captured(1)
        yield captured(2)
        raise BalanceBoardError("no events")

    reader.capture_events = capture_events
    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        event_queue=WorkerMailbox(maxsize=2),
        discover=lambda address, adapter: "/device",
        reader_factory=lambda path: reader,
    )

    with pytest.raises(BalanceBoardError, match="no events"):
        worker.run_once()

    assert reader.closed
    assert caplog.messages == [
        DROP_WARNING,
        "Samples dropped during capture because the service fell behind: 1",
    ]


def test_worker_disconnect_closes_reader_then_disconnects_bluez() -> None:
    reader = FakeReader("/device", [captured(1), captured(2)])
    disconnect_calls: list[tuple[str, str | None, bool]] = []
    worker: HardwareWorker

    def capture_events(**kwargs):
        yield captured(1)
        worker.disconnect()
        if not kwargs["stop_event"].is_set():
            yield captured(2)

    reader.capture_events = capture_events

    def disconnect(address: str, adapter: str | None) -> None:
        disconnect_calls.append((address, adapter, reader.closed))

    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB", adapter="hci0"),
        discover=lambda address, adapter: "/device",
        disconnect=disconnect,
        reader_factory=lambda path: reader,
    )

    worker.run_once()

    assert isinstance(worker.events.get_nowait(), WorkerStarted)
    assert isinstance(worker.events.get_nowait(), WorkerSample)
    assert isinstance(worker.events.get_nowait(), WorkerDisconnected)
    assert disconnect_calls == [("00:22:4C:60:0C:DB", "hci0", True)]


def test_worker_quietly_waits_when_intentionally_disconnected() -> None:
    stop_event = Event()

    def connect(address: str, adapter: str | None) -> None:
        stop_event.set()
        raise BalanceBoardNotFoundError("board unavailable")

    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        stop_event=stop_event,
        connect=connect,
    )
    worker._waiting_for_reconnect = True

    worker._run()

    assert isinstance(worker.events.get_nowait(), WorkerStopped)
    assert worker.events.qsize() == 0


def test_worker_connects_profile_before_rediscovering_after_disconnect() -> None:
    stop_event = Event()
    calls: list[str] = []

    def connect(address: str, adapter: str | None) -> None:
        calls.append("connect")

    def discover(address: str, adapter: str | None) -> str:
        calls.append("discover")
        stop_event.set()
        raise BalanceBoardNotFoundError("xwiimote device pending")

    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        stop_event=stop_event,
        connect=connect,
        discover=discover,
    )
    worker._waiting_for_reconnect = True

    worker._run()

    assert calls == ["connect", "discover"]


def test_worker_drops_samples_when_bounded_queue_is_full() -> None:
    event_queue = WorkerMailbox(maxsize=1)
    event_queue.put_control(WorkerStarted(0, "/device"))
    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        event_queue=event_queue,
    )

    worker._put_sample(captured(1))

    assert worker.dropped_samples == 1
    assert isinstance(event_queue.get_nowait(), WorkerStarted)


def test_worker_control_event_evicts_sample_from_full_mailbox() -> None:
    mailbox = WorkerMailbox(maxsize=1)
    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        event_queue=mailbox,
    )
    worker._put_sample(captured(1))

    worker._put_control(WorkerStopped(2))

    assert isinstance(mailbox.get_nowait(), WorkerStopped)
    assert worker.dropped_samples == 1


def test_worker_retries_transient_hardware_error_and_stops() -> None:
    stop_event = Event()
    attempts = 0

    def discover(address: str, adapter: str | None) -> str:
        nonlocal attempts
        attempts += 1
        stop_event.set()
        raise BalanceBoardError("board unavailable")

    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        stop_event=stop_event,
        discover=discover,
    )

    worker._run()

    assert attempts == 1
    assert isinstance(worker.events.get_nowait(), WorkerError)
    assert isinstance(worker.events.get_nowait(), WorkerStopped)


def test_worker_reports_unexpected_error_with_traceback_and_stops(caplog) -> None:
    caplog.set_level(logging.ERROR, logger="wiight.worker")

    def discover(address: str, adapter: str | None) -> str:
        raise RuntimeError("bug")

    worker = HardwareWorker(BoardConfig("00:22:4C:60:0C:DB"), discover=discover)

    worker._run()

    error = worker.events.get_nowait()
    assert isinstance(error, WorkerError)
    assert error.message == "fatal worker error: bug"
    assert isinstance(worker.events.get_nowait(), WorkerStopped)
    assert caplog.messages == ["Hardware worker stopped by an unexpected error"]
    assert caplog.records[0].exc_info is not None


def test_worker_quietly_retries_initially_disconnected_board(caplog) -> None:
    caplog.set_level(logging.INFO, logger="wiight.worker")
    stop_event = Event()
    attempts = 0

    def discover(address: str, adapter: str | None) -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            stop_event.set()
        raise BalanceBoardNotFoundError("board is not connected")

    worker = HardwareWorker(
        BoardConfig("00:22:4C:60:0C:DB"),
        config=WorkerConfig(retry_delay=0.001),
        stop_event=stop_event,
        discover=discover,
    )

    worker._run()

    assert attempts == 2
    assert isinstance(worker.events.get_nowait(), WorkerStopped)
    assert worker.events.qsize() == 0
    assert caplog.messages == [
        "Balance board is not connected; waiting for connection: board is not connected"
    ]


def test_worker_stop_before_start_is_safe() -> None:
    worker = HardwareWorker(BoardConfig("00:22:4C:60:0C:DB"))

    worker.stop()

    assert not worker.is_alive


def test_worker_config_rejects_invalid_limits() -> None:
    try:
        WorkerConfig(queue_size=0)
    except ValueError as error:
        assert "queue_size" in str(error)
    else:
        raise AssertionError("invalid queue size should be rejected")
