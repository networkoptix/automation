## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

"""Prometheus numbers from the spans: events, queue waits, rules and GitLab, Jira, git calls."""

import logging

from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from prometheus_client import Counter, Histogram, start_http_server
from robocat.telemetry.opentelemetry_tracing import (
    DELIVERY_DELAY_S,
    EVENT_SPAN,
    QUEUE_WAIT_S,
    RULE_SPAN,
    STEP_SPAN,
    call_of,
    seconds,
)

logger = logging.getLogger(__name__)

METRICS_PORT = 8081
EVENT_BUCKETS_S = (0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300, 600)
WAIT_BUCKETS_S = (1, 5, 10, 30, 60, 120, 300, 600, 1800, 3600)
CALL_BUCKETS_S = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60)
DELIVERY_BUCKETS_S = (0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800)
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


def start_metrics(provider: TracerProvider) -> None:
    """Count the spans of the provider as Prometheus numbers; serve them on port METRICS_PORT."""
    provider.add_span_processor(SpanMetrics())
    start_http_server(METRICS_PORT)


class SpanMetrics(SpanProcessor):
    """Turns each finished span into Prometheus numbers: events, queue waits, rules, steps and
    calls."""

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
            elif span.name.startswith(RULE_SPAN):
                RULE_SECONDS.labels(span.name.removeprefix(RULE_SPAN)).observe(seconds(span))
            elif span.name.startswith(STEP_SPAN):
                STEP_SECONDS.labels(span.name.removeprefix(STEP_SPAN)).observe(seconds(span))
            elif (call := call_of(span)) is not None:
                CALL_SECONDS.labels(call.system, call.method, call.endpoint, call.status).observe(
                    seconds(span))
                if call.failed:
                    FAILED_CALLS.labels(call.system).inc()
        except Exception as error:
            logger.warning(f"No span metrics: {error!r}")
