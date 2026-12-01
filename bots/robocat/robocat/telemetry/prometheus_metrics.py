## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

"""Prometheus numbers from the spans (events, queue waits, rules and GitLab, Jira, git calls), from
the event queue and from the profiling."""

import logging
import queue
import time
from collections import defaultdict
from collections.abc import Iterator

from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from prometheus_client import REGISTRY, Counter, Gauge, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from robocat.telemetry.opentelemetry_tracing import (
    DELIVERY_DELAY_S,
    EVENT_SPAN,
    QUEUE_WAIT_S,
    RULE_SPAN,
    STEP_SPAN,
    Call,
    call_of,
    seconds,
    url_of,
)

logger = logging.getLogger(__name__)

METRICS_PORT = 8081
EVENT_BUCKETS_S = (0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600)
WAIT_BUCKETS_S = (1, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
CALL_BUCKETS_S = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60)
DELIVERY_BUCKETS_S = (0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800)
LONG_EVENT_S = 60.0
EVENT_SECONDS = Histogram("robocat_event_duration_seconds", "How long Robocat worked on an event.",
                          ["event_type"], buckets=EVENT_BUCKETS_S)
DELIVERY_SECONDS = Histogram("robocat_webhook_delivery_seconds",
                             "How long after the GitLab event Robocat received its webhook.",
                             ["event_type"], buckets=DELIVERY_BUCKETS_S)
WAIT_SECONDS = Histogram("robocat_queue_wait_seconds", "How long an event waited in the queue.",
                         ["event_type"], buckets=WAIT_BUCKETS_S)
RULE_SECONDS = Histogram("robocat_rule_duration_seconds", "How long a rule took.",
                         ["rule"], buckets=EVENT_BUCKETS_S)
STEP_SECONDS = Histogram("robocat_step_duration_seconds",
                         "How long a step outside the rules took, for example a rebase.",
                         ["step"], buckets=EVENT_BUCKETS_S)
CALL_SECONDS = Histogram("robocat_call_duration_seconds",
                         "How long a GitLab, Jira or git call took, per endpoint and status.",
                         ["system", "method", "endpoint", "status"], buckets=CALL_BUCKETS_S)
FAILED_EVENTS = Counter("robocat_failed_events", "Events that ended with an error.",
                        ["event_type"])
FAILED_CALLS = Counter("robocat_failed_calls", "GitLab, Jira or git calls that failed.",
                       ["system"])
FUNCTION_SECONDS = Counter("robocat_function_seconds",
                           "How long Robocat's functions ran in events, with their library calls.",
                           ["function"])
PEAK_MEMORY_BYTES = Gauge("robocat_peak_memory_bytes",
                          "The highest RSS so far of Robocat or of its biggest git process.",
                          ["process"])
REPEATED_CALLS = Counter("robocat_repeated_calls",
                         "GET calls of a URL that the same event had already read.",
                         ["system", "endpoint"])
QUEUED_EVENTS = Gauge("robocat_queued_events", "Events that wait in the queue now.")


class LongEvent(Collector):
    """The event that Robocat works on now, as a Prometheus number while it takes longer than
    LONG_EVENT_S."""

    def __init__(self) -> None:
        """No event runs."""
        self.event: tuple[str, float] | None = None

    def collect(self) -> Iterator[GaugeMetricFamily]:
        """How long Robocat has worked on the current event, with the event's label, when longer
        than LONG_EVENT_S."""
        family = GaugeMetricFamily(
            "robocat_long_event_seconds",
            "How long Robocat has worked on the current event, while longer than a minute.",
            labels=["event"])
        if (event := self.event) is not None:
            label, start_s = event
            if (running_s := time.monotonic() - start_s) > LONG_EVENT_S:
                family.add_metric([label], running_s)
        yield family


LONG_EVENT = LongEvent()
REGISTRY.register(LONG_EVENT)


def start_metrics(provider: TracerProvider, events: queue.Queue) -> None:
    """Count the spans of the provider and the events in the queue as Prometheus numbers; serve
    them on port METRICS_PORT."""
    provider.add_span_processor(SpanMetrics())
    QUEUED_EVENTS.set_function(events.qsize)
    start_http_server(METRICS_PORT)


class SpanMetrics(SpanProcessor):
    """Turns each finished span into Prometheus numbers: events, queue waits, rules, steps and
    calls."""

    def __init__(self) -> None:
        """No URL read yet."""
        self.read_urls: defaultdict[int, set[str]] = defaultdict(set)

    def on_end(self, span: ReadableSpan) -> None:
        """Count an event, rule or call span; a broken count only warns."""
        try:
            if span.name.startswith(EVENT_SPAN):
                event_type = span.name.removeprefix(EVENT_SPAN)
                EVENT_SECONDS.labels(event_type).observe(seconds(span))
                wait = (span.attributes or {}).get(QUEUE_WAIT_S)
                if isinstance(wait, float | int):
                    WAIT_SECONDS.labels(event_type).observe(wait)
                delivery = (span.attributes or {}).get(DELIVERY_DELAY_S)
                if isinstance(delivery, float | int):
                    DELIVERY_SECONDS.labels(event_type).observe(delivery)
                if not span.status.is_ok:
                    FAILED_EVENTS.labels(event_type).inc()
                self.read_urls.clear()
            elif span.name.startswith(RULE_SPAN):
                RULE_SECONDS.labels(span.name.removeprefix(RULE_SPAN)).observe(seconds(span))
            elif span.name.startswith(STEP_SPAN):
                STEP_SECONDS.labels(span.name.removeprefix(STEP_SPAN)).observe(seconds(span))
            elif (call := call_of(span)) is not None:
                CALL_SECONDS.labels(call.system, call.method, call.endpoint, call.status).observe(
                    seconds(span))
                if call.failed:
                    FAILED_CALLS.labels(call.system).inc()
                if call.method == "GET" and span.context is not None:
                    self.count_repeated_read(span.context.trace_id, url_of(span), call)
        except Exception as error:
            logger.warning(f"No span metrics: {error!r}")

    def count_repeated_read(self, trace_id: int, url: str, call: Call) -> None:
        """Count a GET of a URL that the event already read with success; a retry after a
        failed GET does not count."""
        read_urls = self.read_urls[trace_id]
        if url in read_urls:
            REPEATED_CALLS.labels(call.system, call.endpoint).inc()
        if not call.failed:
            read_urls.add(url)
