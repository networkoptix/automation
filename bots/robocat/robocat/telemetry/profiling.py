## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

"""Profiling: where a slow event spent its time, what a stuck event is doing now, what used
much memory, and the last DEBUG lines of a failed or slow event."""

import ctypes
import faulthandler
import logging
import os
import resource
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from collections import defaultdict, deque
from collections.abc import Generator
from contextlib import contextmanager
from typing import Literal

import automation_tools
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from pyinstrument import Profiler
from pyinstrument.frame import Frame
from pyinstrument.renderers import ConsoleRenderer
from robocat.telemetry.prometheus_metrics import FUNCTION_SECONDS, LONG_EVENT, PEAK_MEMORY_BYTES

logger = logging.getLogger(__name__)

WATCHDOG_S: float = 600.0
SLOW_EVENT_S: float = 30.0
PROFILE_INTERVAL_S: float = 0.01
MUCH_MEMORY_MIB: float = 100.0
BYTES_PER_MIB:int = 1024 * 1024
MAX_RSS_UNIT_BYTES: Literal[1, 1024] = 1 if sys.platform == "darwin" else 1024
FLIGHT_RECORDER_LINES: int = 200
FLIGHT_RECORDER_FORMAT: str = "%(asctime)s %(name)s\t%(message)s"
PY_SPY: str = os.path.join(sysconfig.get_path("scripts"), "py-spy")
PY_SPY_TIMEOUT_S: float = 30.0
PR_SET_PTRACER: int = 0x59616D61
PR_SET_PTRACER_ANY: int = ctypes.c_ulong(-1).value
TELEMETRY_DIRECTORY: str = os.path.dirname(__file__) + os.sep
CODE_DIRECTORIES: tuple[str, ...] = (os.path.dirname(os.path.dirname(__file__)) + os.sep,
                                     os.path.dirname(automation_tools.__file__) + os.sep)
SLEEP_FUNCTION: str = "time.sleep"
OTHER_FUNCTION: str = "other"


def thread_stacks() -> str:
    """The Python stacks of all threads now, as faulthandler writes them."""
    with tempfile.TemporaryFile("w+") as file:
        faulthandler.dump_traceback(file, all_threads=True)
        file.seek(0)
        return file.read()


def allow_tracer(tracer: int) -> None:
    """Under Linux Yama, let the tracer read Robocat's memory: PR_SET_PTRACER_ANY or 0 for none."""
    if sys.platform == "linux":
        ctypes.CDLL(None).prctl(ctypes.c_int(PR_SET_PTRACER), ctypes.c_ulong(tracer),
                                ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0))


def native_stacks() -> str:
    """The stacks of all threads now with their C frames, from py-spy; or why py-spy failed."""
    allow_tracer(PR_SET_PTRACER_ANY)
    try:
        result = subprocess.run([PY_SPY, "dump", "--native", "--pid", str(os.getpid())],
                                capture_output=True, text=True, timeout=PY_SPY_TIMEOUT_S,
                                check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"py-spy failed: {error!r}"
    finally:
        allow_tracer(0)
    if result.returncode != 0:
        return f"py-spy failed: {(result.stderr or result.stdout).strip()}"
    return result.stdout


def function_name(frame: Frame) -> str | None:
    """The metric name of a Robocat function or of time.sleep; None for library or telemetry
    code."""
    file_path = frame.file_path or ""
    if frame.function == "sleep" and file_path == "<built-in>":
        return SLEEP_FUNCTION
    if not file_path.startswith(CODE_DIRECTORIES) or file_path.startswith(TELEMETRY_DIRECTORY):
        return None
    return f"{frame.class_name}.{frame.function}" if frame.class_name else frame.function


def function_seconds(root: Frame | None) -> dict[str, float]:
    """The time of each Robocat function in a call tree; library time counts for the Robocat
    function that called it."""
    seconds: dict[str, float] = defaultdict(float)
    frames = [(root, OTHER_FUNCTION)] if root is not None else []
    while frames:
        frame, caller = frames.pop()
        if frame.is_synthetic:
            continue
        owner = function_name(frame) or caller
        seconds[owner] += frame.total_self_time
        frames.extend((child, owner) for child in frame.children)
    return seconds


@contextmanager
def slow_event_profile(label: str) -> Generator[None, None, None]:
    """Profile the event in this thread: count the time of each Robocat function; log the call
    tree when the event took SLOW_EVENT_S or longer."""
    profiler = Profiler(interval=PROFILE_INTERVAL_S, async_mode="disabled")
    profiler.start()
    try:
        yield
    finally:
        session = profiler.stop()
        try:
            for function, function_s in function_seconds(session.root_frame()).items():
                FUNCTION_SECONDS.labels(function).inc(function_s)
        except Exception as error:
            logger.warning(f"{label}: no function times: {error!r}")
        if session.duration >= SLOW_EVENT_S:
            tree = ConsoleRenderer(short_mode=True).render(session)
            logger.info(f"{label}: the event took {session.duration:.1f} s; its profile:\n{tree}")


def highest_rss_mib(who: int) -> float:
    """The highest RSS so far of Robocat (RUSAGE_SELF) or of its biggest finished git process
    (RUSAGE_CHILDREN), in MiB."""
    return resource.getrusage(who).ru_maxrss * MAX_RSS_UNIT_BYTES / BYTES_PER_MIB


@contextmanager
def event_memory(label: str) -> Generator[None, None, None]:
    """Log the event's memory when the highest RSS of Robocat or git grew by MUCH_MEMORY_MIB or
    more."""
    robocat_before_mib = highest_rss_mib(resource.RUSAGE_SELF)
    git_before_mib = highest_rss_mib(resource.RUSAGE_CHILDREN)
    try:
        yield
    finally:
        robocat_after_mib = highest_rss_mib(resource.RUSAGE_SELF)
        git_after_mib = highest_rss_mib(resource.RUSAGE_CHILDREN)
        PEAK_MEMORY_BYTES.labels("robocat").set(robocat_after_mib * BYTES_PER_MIB)
        PEAK_MEMORY_BYTES.labels("git").set(git_after_mib * BYTES_PER_MIB)
        if max(robocat_after_mib - robocat_before_mib,
               git_after_mib - git_before_mib) >= MUCH_MEMORY_MIB:
            logger.info(
                f"{label}: the event used much memory: "
                f"Robocat's highest RSS {robocat_before_mib:.0f} -> {robocat_after_mib:.0f} MiB; "
                f"git's highest RSS {git_before_mib:.0f} -> {git_after_mib:.0f} MiB")


@contextmanager
def event_watchdog(label: str) -> Generator[None, None, None]:
    """Show the event to Prometheus while it runs; log the stacks of all threads when it runs
    longer than WATCHDOG_S, and again after each further WATCHDOG_S, with the event's trace id."""
    thread_id = threading.get_ident()
    context = trace.get_current_span().get_span_context()
    done = threading.Event()

    def watch() -> None:
        """Wait for the end of the event; log the stacks after each WATCHDOG_S."""
        waited_s = 0.0
        while not done.wait(WATCHDOG_S):
            waited_s += WATCHDOG_S
            with trace.use_span(trace.NonRecordingSpan(context)):
                logger.warning(
                    f"{label}: the event still runs after {waited_s:.0f} s; event thread "
                    f"0x{thread_id:016x}; the stacks now:\n{thread_stacks()}")
                logger.warning(
                    f"{label}: the event still runs after {waited_s:.0f} s; the py-spy stacks "
                    f"now:\n{native_stacks()}")

    watcher = threading.Thread(target=watch, name="event watchdog", daemon=True)
    watcher.start()
    LONG_EVENT.event = (label, time.monotonic())
    try:
        yield
    finally:
        LONG_EVENT.event = None
        done.set()
        watcher.join()


class FlightRecorder(logging.Handler):
    """Keep the last FLIGHT_RECORDER_LINES DEBUG records of one thread in memory."""

    def __init__(self, thread_id: int):
        """Record only the DEBUG records of this thread."""
        super().__init__(level=logging.DEBUG)
        self.thread_id = thread_id
        self.records: deque[logging.LogRecord] = deque(maxlen=FLIGHT_RECORDER_LINES)
        self.setFormatter(logging.Formatter(FLIGHT_RECORDER_FORMAT))

    def emit(self, record: logging.LogRecord) -> None:
        """Keep the record when it is a DEBUG record of the thread."""
        if record.thread == self.thread_id and record.levelno < logging.INFO:
            self.records.append(record)

    def lines(self) -> str:
        """The kept records, one line each."""
        return "\n".join(self.format(record) for record in self.records)


@contextmanager
def event_flight_recorder(label: str) -> Generator[None, None, None]:
    """Keep the event's last DEBUG lines; log them when the event failed or took SLOW_EVENT_S or
    longer."""
    span = trace.get_current_span()
    recorder = FlightRecorder(threading.get_ident())
    root = logging.getLogger()
    root.addHandler(recorder)
    start_s = time.monotonic()
    try:
        yield
    finally:
        root.removeHandler(recorder)
        took_s = time.monotonic() - start_s
        failed = (isinstance(span, ReadableSpan)
                  and span.status.status_code is trace.StatusCode.ERROR)
        if recorder.records and (failed or took_s >= SLOW_EVENT_S):
            what = "failed" if failed else f"took {took_s:.1f} s"
            logger.info(f"{label}: the event {what}; its last {len(recorder.records)} DEBUG "
                        f"lines:\n{recorder.lines()}")
