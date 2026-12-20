import json
import logging
from pathlib import Path
from queue import Empty
from threading import Event

from wiight import CornerReading, SensorSample, TareCalibration
from wiight import bluezutils
from wiight.config import (
    BoardConfig,
    CalibrationSettings,
    MeasurementSettings,
    MqttConfig,
    ServiceConfig,
)
from wiight.daemon import DaemonEngine, DaemonService, DaemonState
from wiight.mqtt import Command, PairCommand, PublishMessage, TareCommand
from wiight.worker import (
    WorkerDisconnected,
    WorkerError,
    WorkerEvent,
    WorkerMailbox,
    WorkerSample,
    WorkerStarted,
    WorkerStopped,
)


class RecordingPublisher:
    def __init__(self) -> None:
        self.messages: list[PublishMessage] = []
        self.started = False
        self.stopped = False
        self.flushed = False
        self.commands: list[Command] = []

    def start(self) -> None:
        self.started = True

    def publish(self, message: PublishMessage) -> None:
        self.messages.append(message)

    def get_command(self, timeout: float = 0.0) -> Command | None:
        return self.commands.pop(0) if self.commands else None

    def flush(self, timeout: float = 5.0) -> None:
        self.flushed = True

    def stop(self, timeout: float = 5.0) -> None:
        self.stopped = True


LOADED = CornerReading(250, 250, 250, 250)
UNLOADED = CornerReading(3, 2, 4, 1)


def worker_sample(timestamp: float, corners: CornerReading) -> WorkerSample:
    return WorkerSample(1_786_454_600 + timestamp, SensorSample(timestamp, corners))


def engine(
    measurement: MeasurementSettings | None = None,
) -> tuple[DaemonEngine, RecordingPublisher]:
    publisher = RecordingPublisher()
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
        measurement=measurement or MeasurementSettings(),
    )
    return (
        DaemonEngine(
            config,
            TareCalibration(CornerReading(0, 0, 0, 0), 100, 0),
            publisher,
        ),
        publisher,
    )


def test_daemon_tracks_worker_lifecycle(caplog) -> None:
    caplog.set_level(logging.INFO, logger="wiight.daemon")
    daemon, publisher = engine()

    daemon.handle(WorkerStarted(0, "/device"))
    assert daemon.state is DaemonState.MEASURING
    assert json.loads(publisher.messages[-1].payload)["board_connected"] is True

    daemon.handle(WorkerDisconnected(0.5))
    assert daemon.state is DaemonState.WAITING_FOR_BOARD
    assert json.loads(publisher.messages[-1].payload)["board_connected"] is False

    daemon.handle(WorkerError(1, "lost board"))
    assert daemon.state is DaemonState.DEGRADED
    assert json.loads(publisher.messages[-1].payload)["error"] == "lost board"

    daemon.handle(WorkerStopped(2))
    assert daemon.state is DaemonState.STOPPED
    assert "Balance board connected at /device" in caplog.messages
    assert "Balance board disconnected; waiting for reconnection" in caplog.messages
    assert "Hardware worker error: lost board" in caplog.messages
    error_record = next(
        record for record in caplog.records if "lost board" in record.message
    )
    assert error_record.levelno == logging.WARNING


def test_daemon_publishes_only_stable_weight() -> None:
    daemon, publisher = engine()
    daemon.handle(WorkerStarted(0, "/device"))

    for timestamp in (1.0, 2.0, 3.0):
        daemon.handle(
            WorkerSample(
                1_786_454_600 + timestamp,
                SensorSample(timestamp, CornerReading(250, 250, 250, 250)),
            )
        )

    weight_messages = [
        message for message in publisher.messages if message.topic.endswith("/weight")
    ]
    assert len(weight_messages) == 1
    assert json.loads(weight_messages[0].payload)["weight_kg"] == 10.0


def test_daemon_uses_zero_tare_and_reports_uncalibrated() -> None:
    publisher = RecordingPublisher()
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
    )
    daemon = DaemonEngine(config, None, publisher)

    daemon.handle(WorkerStarted(0, "/device"))
    for timestamp in (1.0, 2.0, 3.0):
        daemon.handle(
            WorkerSample(
                1_786_454_600 + timestamp,
                SensorSample(timestamp, CornerReading(250, 250, 250, 250)),
            )
        )

    status = json.loads(publisher.messages[0].payload)
    weight = next(
        json.loads(message.payload)
        for message in publisher.messages
        if message.topic.endswith("/weight")
    )
    assert status["calibrated"] is False
    assert weight["weight_kg"] == 10.0


def idle_engine() -> tuple[DaemonEngine, RecordingPublisher]:
    return engine(MeasurementSettings(idle_disconnect_seconds=5))


def weight_messages(publisher: RecordingPublisher) -> list[PublishMessage]:
    return [
        message for message in publisher.messages if message.topic.endswith("/weight")
    ]


def test_daemon_requests_disconnect_after_unloaded_idle_timeout(caplog) -> None:
    caplog.set_level(logging.INFO, logger="wiight.daemon")
    daemon, publisher = idle_engine()
    daemon.handle(WorkerStarted(10, "/device"))

    requests = [
        daemon.handle(worker_sample(timestamp, UNLOADED))
        for timestamp in (11, 13, 14.9, 15, 16, 80)
    ]

    # One request per capture session; later samples are already disconnecting.
    assert requests == [False, False, False, True, False, False]
    assert "Balance board unloaded for 5 seconds; disconnecting" in caplog.messages
    assert weight_messages(publisher) == []


def test_daemon_idle_timer_restarts_whenever_board_is_loaded() -> None:
    daemon, publisher = idle_engine()
    daemon.handle(WorkerStarted(0, "/device"))
    # Loaded but never stable: totals alternate far beyond the stddev limit.
    unstable = (LOADED, CornerReading(400, 400, 400, 400))

    for step in range(20):
        assert not daemon.handle(worker_sample(1 + step, unstable[step % 2]))
    assert not daemon.handle(worker_sample(24.9, UNLOADED))
    assert daemon.handle(worker_sample(25, UNLOADED))
    assert weight_messages(publisher) == []


def test_daemon_idle_timer_rearms_for_each_capture_session() -> None:
    daemon, _ = idle_engine()
    daemon.handle(WorkerStarted(0, "/device"))
    assert daemon.handle(worker_sample(5, UNLOADED))
    daemon.handle(WorkerDisconnected(5.2))

    daemon.handle(WorkerStarted(100, "/device"))
    assert not daemon.handle(worker_sample(102, UNLOADED))
    daemon.handle(WorkerError(103, "lost board"))

    daemon.handle(WorkerStarted(200, "/device"))
    assert not daemon.handle(worker_sample(204.9, UNLOADED))
    assert daemon.handle(worker_sample(205, UNLOADED))


def test_daemon_stable_measurement_replaces_idle_disconnect() -> None:
    daemon, publisher = idle_engine()
    daemon.handle(WorkerStarted(0, "/device"))

    assert [
        daemon.handle(worker_sample(timestamp, LOADED)) for timestamp in (1, 2, 3)
    ] == [False, False, True]
    assert not daemon.handle(worker_sample(60, UNLOADED))
    assert len(weight_messages(publisher)) == 1


def test_daemon_mark_active_restarts_only_an_armed_idle_timer() -> None:
    daemon, _ = idle_engine()
    daemon.mark_active(0)
    assert not daemon.handle(worker_sample(100, UNLOADED))

    daemon.handle(WorkerStarted(200, "/device"))
    daemon.mark_active(204)
    assert not daemon.handle(worker_sample(208.9, UNLOADED))
    assert daemon.handle(worker_sample(209, UNLOADED))


class FiniteMailbox(WorkerMailbox):
    """Stop the service once it has consumed every queued event.

    Without this, a service test whose expected disconnect never happens would
    wait for events forever instead of failing.
    """

    def __init__(self, maxsize: int, stop_event: Event) -> None:
        super().__init__(maxsize)
        self.stop_event = stop_event

    def get(self, timeout: float | None = None) -> WorkerEvent:
        try:
            return super().get(timeout=0)
        except Empty:
            self.stop_event.set()
            raise


class FakeWorker:
    def __init__(
        self,
        stop_event: Event,
        samples: list[tuple[float, CornerReading]] | None = None,
    ) -> None:
        self.events: WorkerMailbox = FiniteMailbox(16, stop_event)
        self.stop_event = stop_event
        self.samples = (
            samples
            if samples is not None
            else [(timestamp, LOADED) for timestamp in (1.0, 2.0, 3.0)]
        )
        self.started = False
        self.disconnected = False
        self.stopped = False
        self.unconsumed_sample_times: list[float] = []

    def start(self) -> None:
        self.started = True
        self.events.put_control(WorkerStarted(0, "/device"))
        for timestamp, corners in self.samples:
            self.events.put_sample(worker_sample(timestamp, corners))

    def disconnect(self) -> None:
        # Record which samples the service had not consumed when it asked.
        self.disconnected = True
        while self.events.qsize():
            event = self.events.get_nowait()
            if isinstance(event, WorkerSample):
                self.unconsumed_sample_times.append(event.sample.monotonic_time)
        self.stop_event.set()

    def stop(self, timeout: float = 5.0) -> None:
        self.stopped = True
        self.events.put_control(WorkerStopped(4))


class FakePairer:
    def __init__(self, stop_event: Event, error: str | None = None) -> None:
        self.stop_event = stop_event
        self.error = error
        self.calls: list[tuple[str, str | None, float]] = []

    def pair(
        self, address: str, adapter: str | None, *, timeout: float
    ) -> str:
        self.calls.append((address, adapter, timeout))
        self.stop_event.set()
        if self.error is not None:
            raise bluezutils.BlueZPairingError(self.error)
        return "/org/bluez/hci0/dev_00_22_4C_60_0C_DB"


def test_daemon_service_publishes_startup_measurement_and_offline_shutdown() -> None:
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
    )
    calibration = TareCalibration(CornerReading(0, 0, 0, 0), 100, 0)
    publisher = RecordingPublisher()
    stop_event = Event()
    worker = FakeWorker(stop_event)
    service = DaemonService(config, calibration, publisher, worker)

    service.run(stop_event)

    assert worker.started and worker.disconnected and worker.stopped
    assert publisher.started and publisher.flushed and publisher.stopped
    assert publisher.messages[0].topic.endswith("/config")
    assert publisher.messages[1].payload == "online"
    assert any(message.topic.endswith("/weight") for message in publisher.messages)
    assert publisher.messages[-1].payload == "offline"
    assert publisher.messages[-1].retain


def test_daemon_service_disconnects_unloaded_board_after_idle_timeout() -> None:
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
        measurement=MeasurementSettings(idle_disconnect_seconds=5),
    )
    publisher = RecordingPublisher()
    stop_event = Event()
    worker = FakeWorker(
        stop_event, [(float(timestamp), UNLOADED) for timestamp in range(1, 8)]
    )
    service = DaemonService(config, None, publisher, worker)

    service.run(stop_event)

    assert worker.disconnected and worker.stopped
    assert worker.unconsumed_sample_times == [6.0, 7.0]
    assert weight_messages(publisher) == []


def test_daemon_service_tare_samples_restart_idle_timer(tmp_path: Path) -> None:
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
        measurement=MeasurementSettings(idle_disconnect_seconds=5),
        calibration=CalibrationSettings(
            path=tmp_path / "calibration.json",
            minimum_samples=3,
            maximum_corner_stddev_centikilograms=1,
        ),
    )
    publisher = RecordingPublisher()
    publisher.commands.append(TareCommand())
    stop_event = Event()
    noisy = CornerReading(50, 2, 4, 1)
    worker = FakeWorker(
        stop_event,
        [
            (10.0, UNLOADED),
            (11.0, noisy),
            (12.0, UNLOADED),
            (13.0, UNLOADED),
            (16.0, UNLOADED),
            (17.0, UNLOADED),
            (18.0, UNLOADED),
        ],
    )
    service = DaemonService(config, None, publisher, worker)

    service.run(stop_event)

    tare_states = [
        json.loads(message.payload)["state"]
        for message in publisher.messages
        if message.topic.endswith("/tare/status")
    ]
    assert tare_states == ["idle", "taring", "failed"]
    # The failed tare ended at 12, so the idle period runs until 17, not 5.
    assert worker.unconsumed_sample_times == [18.0]


def test_daemon_service_handles_pair_command_and_publishes_result() -> None:
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB", adapter="hci0"),
        mqtt=MqttConfig(host="mqtt.local"),
    )
    publisher = RecordingPublisher()
    publisher.commands.append(PairCommand())
    stop_event = Event()
    worker = FakeWorker(Event())
    pairer = FakePairer(stop_event)
    service = DaemonService(config, None, publisher, worker, pairer)

    service.run(stop_event)

    assert pairer.calls == [("00:22:4C:60:0C:DB", "hci0", 30.0)]
    pairing_states = [
        json.loads(message.payload)["state"]
        for message in publisher.messages
        if message.topic.endswith("/pair/status")
    ]
    assert pairing_states == ["idle", "pairing", "paired"]


def test_daemon_service_disconnects_after_successful_tare(tmp_path: Path) -> None:
    calibration_path = tmp_path / "calibration.json"
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
        calibration=CalibrationSettings(
            path=calibration_path,
            minimum_samples=3,
            maximum_corner_stddev_centikilograms=10,
        ),
    )
    publisher = RecordingPublisher()
    publisher.commands.append(TareCommand())
    stop_event = Event()
    worker = FakeWorker(stop_event)
    service = DaemonService(config, None, publisher, worker)

    service.run(stop_event)

    stored = json.loads(calibration_path.read_text(encoding="utf-8"))
    tare_states = [
        json.loads(message.payload)["state"]
        for message in publisher.messages
        if message.topic.endswith("/tare/status")
    ]
    assert stored["offsets"] == [250.0, 250.0, 250.0, 250.0]
    assert service.engine.calibrated
    assert worker.disconnected
    assert tare_states == ["idle", "taring", "tared"]
    assert not any(message.topic.endswith("/weight") for message in publisher.messages)


def test_daemon_service_reports_pair_failure_without_stopping_early() -> None:
    config = ServiceConfig(
        board=BoardConfig("00:22:4C:60:0C:DB"),
        mqtt=MqttConfig(host="mqtt.local"),
    )
    publisher = RecordingPublisher()
    publisher.commands.append(PairCommand())
    stop_event = Event()
    worker = FakeWorker(Event())
    service = DaemonService(
        config,
        None,
        publisher,
        worker,
        FakePairer(stop_event, "autopair plugin unavailable"),
    )

    service.run(stop_event)

    pairing = next(
        json.loads(message.payload)
        for message in publisher.messages
        if message.topic.endswith("/pair/status")
        and json.loads(message.payload)["state"] == "failed"
    )
    assert pairing["error"] == "autopair plugin unavailable"
    assert worker.stopped and publisher.stopped