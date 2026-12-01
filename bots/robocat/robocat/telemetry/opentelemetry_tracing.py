## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

"""Tracing with OpenTelemetry: spans of each event, its rules and its GitLab, Jira, git calls."""

import functools
import logging
import re
import threading
from collections import defaultdict
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any, NamedTuple
from urllib.parse import urlsplit

import git.cmd
from opentelemetry import trace
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider

logger = logging.getLogger(__name__)

TRACER_NAME = "robocat"
EVENT_SPAN = "event "
RULE_SPAN = "rule "
STEP_SPAN = "step "
GIT_SPAN = "git"
EVENT_LABEL = "robocat.event"
QUEUE_WAIT_S = "robocat.queue_wait_s"
DELIVERY_DELAY_S = "robocat.delivery_delay_s"
MERGE_REQUEST = "robocat.merge_request"
RULE_RESULT = "robocat.rule_result"
GIT_COMMAND_WORD = 1
NANOSECONDS_PER_SECOND = 1_000_000_000
FIRST_FAILED_STATUS = 400
SLOWEST_CALLS = 5
CALL_OK = "ok"
CALL_ERROR = "error"
NAME = ":name"
NAMED_COLLECTIONS = ("branches", "files", "tags")
API_PREFIX = re.compile(r"^.*?/(?:api/v\d+|rest/\w+/\d+(?:\.\d+)?)(?=/|$)")
PATH_PARTS = (
    (re.compile(r"\d+"), ":id"),
    (re.compile(r"[0-9a-f]{40}"), ":sha"),
    (re.compile(r"[A-Z][A-Z0-9]+-\d+"), ":key"),
    (re.compile(r".*%2[Ff].*"), ":project"),
    (re.compile(r"(?![A-Za-z_]+$).+"), NAME),
)


class Call(NamedTuple):
    """One GitLab, Jira or git call: its system, method, endpoint, status and failure."""

    system: str
    method: str
    endpoint: str
    status: str
    failed: bool

    @property
    def name(self) -> str:
        """The call as the Event trace line names it: "GET /projects/:id (404)" or "fetch"."""
        name = f"{self.method} {self.endpoint}".strip()
        return f"{name} ({self.status})" if self.failed and self.status.isdigit() else name


def start_tracing(service_name: str) -> TracerProvider:
    """Turn tracing on: spans for GitLab, Jira and git calls, the trace id on log records, and
    one summary line per event; give back the provider of the spans."""
    provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
    provider.add_span_processor(EventSummary())
    trace.set_tracer_provider(provider)
    RequestsInstrumentor().instrument()
    LoggingInstrumentor().instrument(
        inject_trace_context=True, enable_log_auto_instrumentation=False)
    trace_git_commands()
    return provider


def step_span(name: str) -> AbstractContextManager[trace.Span]:
    """A span for one of Robocat's steps outside the rules, for example "rebase"."""
    return tracer().start_as_current_span(f"{STEP_SPAN}{name}")


def traced_step[**Arguments, Result](
        name: str) -> Callable[[Callable[Arguments, Result]], Callable[Arguments, Result]]:
    """Run the decorated function inside the span of the step with this name."""
    def decorate(function: Callable[Arguments, Result]) -> Callable[Arguments, Result]:
        """Wrap the function in its step span."""
        @functools.wraps(function)
        def traced(*args: Arguments.args, **kwargs: Arguments.kwargs) -> Result:
            """Call the function inside the step span."""
            with step_span(name):
                return function(*args, **kwargs)
        return traced
    return decorate


def trace_git_commands() -> None:
    """Make every git command a span: GitPython runs each of them through Git.execute."""
    execute = git.cmd.Git.execute
    if getattr(execute, "__wrapped__", None) is not None:
        return

    @functools.wraps(execute)
    def traced(self: git.cmd.Git, command: Any, *args: Any, **kwargs: Any) -> Any:
        """Run one git command in a span named after it; its arguments stay out of the span."""
        words = command if isinstance(command, list | tuple) else str(command).split()
        name = f"git {words[GIT_COMMAND_WORD]}" if len(words) > GIT_COMMAND_WORD else "git"
        with tracer().start_as_current_span(name):
            return execute(self, command, *args, **kwargs)

    git.cmd.Git.execute = traced


def record_failure(error: Exception) -> None:
    """Mark the span of now as failed, with its error."""
    span = trace.get_current_span()
    span.record_exception(error)
    span.set_status(trace.Status(trace.StatusCode.ERROR, str(error)))


def name_merge_request(merge_request: int) -> None:
    """Name the MR of the event in its span: a job event finds its MR only while it runs."""
    trace.get_current_span().set_attribute(MERGE_REQUEST, merge_request)


def tracer() -> trace.Tracer:
    """The tracer of Robocat's own spans: events, rules and git commands."""
    return trace.get_tracer(TRACER_NAME)


def seconds(span: ReadableSpan) -> float:
    """How long a span took, in seconds."""
    return ((span.end_time or 0) - (span.start_time or 0)) / NANOSECONDS_PER_SECOND


def system_of(host: str) -> str:
    """The system behind a host: GitLab, Jira, or the host itself."""
    if "jira" in host or "atlassian" in host:
        return "Jira"
    return "GitLab" if "gitlab" in host else host


def path_of(url: str) -> str:
    """A URL's path without its query, API prefix, ids and names: /projects/:project/jobs/:id."""
    parts = API_PREFIX.sub("", urlsplit(url).path, count=1).split("/")
    masked = [NAME if part and index and parts[index - 1] in NAMED_COLLECTIONS
              else next((name for pattern, name in PATH_PARTS if pattern.fullmatch(part)), part)
              for index, part in enumerate(parts)]
    return "/".join(masked) or "/"


def url_of(span: ReadableSpan) -> str:
    """The full URL of an HTTP call span; empty for any other span."""
    attributes = span.attributes or {}
    return str(attributes.get("url.full") or attributes.get("http.url") or "")


def call_of(span: ReadableSpan) -> Call | None:
    """The GitLab, Jira or git call of a span; None for any other span."""
    attributes = span.attributes or {}
    method = attributes.get("http.request.method") or attributes.get("http.method")
    if method:
        url = url_of(span)
        status = attributes.get("http.response.status_code") or attributes.get("http.status_code")
        failed = isinstance(status, int) and status >= FIRST_FAILED_STATUS
        return Call(system_of(urlsplit(url).hostname or ""), str(method), path_of(url),
                    str(status) if status else CALL_ERROR, failed or not span.status.is_ok)
    if span.name.startswith(GIT_SPAN):
        failed = not span.status.is_ok
        return Call(GIT_SPAN, "", span.name.removeprefix(GIT_SPAN).strip(),
                    CALL_ERROR if failed else CALL_OK, failed)
    return None


def result_of(span: ReadableSpan) -> str:
    """The result of a rule span in brackets, for example " (not_approved)"; empty if none."""
    result = (span.attributes or {}).get(RULE_RESULT)
    return f" ({result})" if result else ""


def timed_names(spans: list[ReadableSpan], prefix: str) -> list[str]:
    """Name, time and result of each span with this prefix, in start order: "rebase 2.1 s"."""
    return [f"{span.name.removeprefix(prefix)} {seconds(span):.1f} s{result_of(span)}"
            for span in sorted(spans, key=lambda span: span.start_time or 0)
            if span.name.startswith(prefix)]


def event_summary(event: ReadableSpan, spans: list[ReadableSpan]) -> str:
    """One line about an event: its time and wait, its rules and steps, its calls and the slowest
    calls."""
    attributes = event.attributes or {}
    label = str(attributes.get(EVENT_LABEL, event.name))
    merge_request = attributes.get(MERGE_REQUEST)
    if merge_request and f"!{merge_request}" not in label:
        label += f", MR !{merge_request}"
    rules = timed_names(spans, RULE_SPAN)
    steps = timed_names(spans, STEP_SPAN)
    calls = [(call, span) for span in spans if (call := call_of(span)) is not None]
    totals: dict[str, list[float]] = defaultdict(list)
    for call, span in calls:
        totals[call.system].append(seconds(span))
    wait = attributes.get(QUEUE_WAIT_S)
    waited = wait if isinstance(wait, float | int) else 0.0
    delivery = attributes.get(DELIVERY_DELAY_S)
    delivered = f", delivered after {delivery:.1f} s" if isinstance(delivery, float | int) else ""
    parts = [f"{seconds(event):.1f} s, waited {waited:.1f} s{delivered}",
             "rules: " + (", ".join(rules) or "none")]
    if steps:
        parts.append("steps: " + ", ".join(steps))
    parts.append("calls: " + (", ".join(f"{system} {len(times)} ({sum(times):.1f} s)"
                                        for system, times in totals.items()) or "none"))
    if calls:
        slowest = sorted(calls, key=lambda item: (-seconds(item[1]), item[1].start_time or 0))
        parts.append("slowest: " + ", ".join(f"{call.system} {call.name} {seconds(span):.1f} s"
                                             for call, span in slowest[:SLOWEST_CALLS]))
    failed = [f"{call.system} {call.name}" for call, _ in calls if call.failed]
    if failed:
        parts.append("failed: " + ", ".join(failed))
    if not event.status.is_ok:
        parts.append("the event failed")
    if event.context is not None:
        parts.append(f"trace {event.context.trace_id:032x}")
    return f"Event trace: {label}: " + "; ".join(parts)


def event_fields(event: ReadableSpan, spans: list[ReadableSpan]) -> dict[str, Any]:
    """The numbers of an event as Graylog fields: its time, its wait and its calls per system."""
    attributes = event.attributes or {}
    wait = attributes.get(QUEUE_WAIT_S)
    fields: dict[str, Any] = {
        "robocat_event_type": event.name.removeprefix(EVENT_SPAN),
        "robocat_event_seconds": round(seconds(event), 3),
        "robocat_wait_seconds": round(float(wait) if isinstance(wait, float | int) else 0.0, 3),
        "robocat_event_failed": not event.status.is_ok,
    }
    for system in ("GitLab", "Jira", GIT_SPAN):
        times = [seconds(span) for span in spans
                 if (call := call_of(span)) is not None and call.system == system]
        fields[f"robocat_{system.lower()}_calls"] = len(times)
        fields[f"robocat_{system.lower()}_seconds"] = round(sum(times, 0.0), 3)
    if merge_request := attributes.get(MERGE_REQUEST):
        fields["robocat_merge_request"] = merge_request
    if isinstance(delivery := attributes.get(DELIVERY_DELAY_S), float | int):
        fields["robocat_delivery_seconds"] = round(float(delivery), 3)
    return fields


class EventSummary(SpanProcessor):
    """Keeps the finished spans of each event; logs one summary line when the event ends."""

    def __init__(self) -> None:
        """Start with no spans kept."""
        self.spans: dict[int, list[ReadableSpan]] = defaultdict(list)
        self.lock = threading.Lock()

    def on_end(self, span: ReadableSpan) -> None:
        """Keep an inner span; at the end of an event span, log the summary and forget it all."""
        try:
            if span.context is None:
                return
            with self.lock:
                if span.parent is not None:
                    self.spans[span.context.trace_id].append(span)
                    return
                inner = self.spans.pop(span.context.trace_id, [])
            if span.name.startswith(EVENT_SPAN):
                with trace.use_span(trace.NonRecordingSpan(span.context)):
                    logger.info(event_summary(span, inner), extra=event_fields(span, inner))
        except Exception as error:
            logger.warning(f"No event trace: {error!r}")

