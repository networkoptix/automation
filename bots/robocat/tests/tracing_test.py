## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import logging
import re

import git.cmd
import pytest
import robocat.telemetry.opentelemetry_tracing as tracing
import robocat.telemetry.prometheus_metrics as metrics
from automation_tools.tests.fixtures import repo_accessor
from opentelemetry import trace
from opentelemetry.instrumentation.logging import LoggingInstrumentor
from opentelemetry.instrumentation.requests import RequestsInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from prometheus_client import REGISTRY

from tests.fixtures import (
    bot_config,
    essential_rule,
    mr_manager,
    mr_state,
    project,
    project_manager,
)
from tests.network_error_test import (
    GITLAB_URL,
    MERGE_REQUEST,
    TIMEOUT,
    GitLabServer,
    answers,
    make_bot,
    mr_event,
)

SECOND = 1_000_000_000


def summary_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The event summary lines that tracing logged."""
    return [record.getMessage() for record in caplog.records
            if record.getMessage().startswith("Event trace:")]


def ended(tracer: trace.Tracer, name: str, parent: trace.Span, start_s: int, end_s: int,
          **attributes: str | int) -> None:
    """A finished span inside a parent, with fixed times."""
    span = tracer.start_span(name, context=trace.set_span_in_context(parent),
                             start_time=start_s * SECOND, attributes=attributes)
    span.end(end_time=end_s * SECOND)


def metric_values(numbers: list[tuple[str, dict[str, str]]]) -> list[float]:
    """Robocat's Prometheus numbers now; 0 for a number that has no value yet."""
    return [REGISTRY.get_sample_value(name, labels) or 0.0 for name, labels in numbers]


@pytest.fixture
def trace_ids_on_logs():
    """The trace id on each log record, as start_tracing puts it there; off after the test."""
    LoggingInstrumentor().instrument(
        inject_trace_context=True, enable_log_auto_instrumentation=False)
    yield
    LoggingInstrumentor().uninstrument()


@pytest.fixture
def traced_robocat(monkeypatch):
    """Tracing on for one test, as start_tracing turns it on; off again after the test."""
    provider = TracerProvider()
    provider.add_span_processor(tracing.EventSummary())
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    monkeypatch.setattr(git.cmd.Git, "execute", git.cmd.Git.execute)
    tracing.trace_git_commands()
    RequestsInstrumentor().instrument(tracer_provider=provider)
    yield
    RequestsInstrumentor().uninstrument()


class TestEventSummary:
    """One line per event: its time, its rules and calls, the slowest and the failed calls."""

    def test_the_line_adds_up_the_spans_of_an_event(self, trace_ids_on_logs, monkeypatch, caplog):
        """Rules with their results and steps in their order, calls per system and the slowest
        ones, ids and names masked, the query cut, the MR named; the numbers as Graylog fields and
        Prometheus metrics per endpoint, and the event's trace id."""
        monkeypatch.setattr(tracing, "SLOWEST_CALLS", 3)
        provider = TracerProvider()
        provider.add_span_processor(tracing.EventSummary())
        provider.add_span_processor(metrics.SpanMetrics())
        tracer = provider.get_tracer("test")
        jobs_endpoint = {"system": "GitLab", "method": "GET", "status": "200",
                         "endpoint": "/projects/:project/pipelines/:id/jobs"}
        branch_endpoint = {"system": "GitLab", "method": "GET", "status": "200",
                           "endpoint": "/projects/:id/repository/branches/:name"}
        merge_endpoint = {"system": "GitLab", "method": "PUT", "status": "405",
                          "endpoint": "/projects/:id/merge_requests/:id/merge"}
        numbers = [("robocat_event_duration_seconds_sum", {"event_type": "job"}),
                   ("robocat_queue_wait_seconds_sum", {"event_type": "job"}),
                   ("robocat_rule_duration_seconds_sum", {"rule": "job_status"}),
                   ("robocat_call_duration_seconds_sum", jobs_endpoint),
                   ("robocat_call_duration_seconds_count", branch_endpoint),
                   ("robocat_call_duration_seconds_count", merge_endpoint),
                   ("robocat_call_duration_seconds_sum",
                    {"system": "git", "method": "", "endpoint": "fetch", "status": "ok"}),
                   ("robocat_failed_calls_total", {"system": "GitLab"}),
                   ("robocat_failed_events_total", {"event_type": "job"}),
                   ("robocat_step_duration_seconds_sum", {"step": "merge"}),
                   ("robocat_webhook_delivery_seconds_sum", {"event_type": "job"})]
        before = metric_values(numbers)
        event = tracer.start_span("event job", start_time=0, attributes={
            tracing.EVENT_LABEL: "job 'Unit tests', pipeline 7", tracing.QUEUE_WAIT_S: 4.2,
            tracing.DELIVERY_DELAY_S: 1.3, tracing.MERGE_REQUEST: 5})
        jobs = f"{GITLAB_URL}/api/v4/projects/dev%2Fnx/pipelines/7/jobs?private_token=secret"
        merge = f"{GITLAB_URL}/api/v4/projects/1/merge_requests/5/merge"
        branch = f"{GITLAB_URL}/api/v4/projects/1/repository/branches/master"
        rule = tracer.start_span("rule job_status", context=trace.set_span_in_context(event),
                                 start_time=1 * SECOND,
                                 attributes={tracing.RULE_RESULT: "in_progress"})
        ended(tracer, "GET", rule, 1, 21, **{"http.method": "GET", "http.url": jobs,
                                             "http.status_code": 200})
        ended(tracer, "git fetch", rule, 21, 23)
        ended(tracer, "GET", rule, 23, 24, **{"http.method": "GET", "http.url": branch,
                                              "http.status_code": 200})
        rule.end(end_time=26 * SECOND)
        ended(tracer, "rule essential", event, 26, 29, **{tracing.RULE_RESULT: "not_approved"})
        step = tracer.start_span("step merge", context=trace.set_span_in_context(event),
                                 start_time=29 * SECOND)
        ended(tracer, "PUT", step, 29, 30, **{"http.method": "PUT", "http.url": merge,
                                              "http.status_code": 405})
        step.end(end_time=30 * SECOND)
        event.end(end_time=30 * SECOND)
        trace_id = f"{event.get_span_context().trace_id:032x}"

        assert summary_lines(caplog) == [
            "Event trace: job 'Unit tests', pipeline 7, MR !5: 30.0 s, waited 4.2 s, "
            "delivered after 1.3 s; "
            "rules: job_status 25.0 s (in_progress), essential 3.0 s (not_approved); "
            "steps: merge 1.0 s; "
            "calls: GitLab 3 (22.0 s), git 1 (2.0 s); "
            "slowest: GitLab GET /projects/:project/pipelines/:id/jobs 20.0 s, git fetch 2.0 s, "
            "GitLab GET /projects/:id/repository/branches/:name 1.0 s; "
            "failed: GitLab PUT /projects/:id/merge_requests/:id/merge (405); "
            f"trace {trace_id}"]
        record = next(record for record in caplog.records
                      if record.getMessage().startswith("Event trace:"))
        fields = {key: value for key, value in vars(record).items() if key.startswith("robocat_")}
        assert fields == {
            "robocat_event_type": "job", "robocat_event_seconds": 30.0,
            "robocat_wait_seconds": 4.2, "robocat_event_failed": False,
            "robocat_gitlab_calls": 3, "robocat_gitlab_seconds": 22.0,
            "robocat_jira_calls": 0, "robocat_jira_seconds": 0.0,
            "robocat_git_calls": 1, "robocat_git_seconds": 2.0, "robocat_merge_request": 5,
            "robocat_delivery_seconds": 1.3}
        assert all(isinstance(value, float) for key, value in fields.items()
                   if key.endswith("_seconds"))
        assert record.otelTraceID == trace_id
        assert [round(after - first, 3) for after, first
                in zip(metric_values(numbers), before, strict=True)] == [
            30.0, 4.2, 25.0, 20.0, 1.0, 1.0, 2.0, 1.0, 0.0, 1.0, 1.3]

    def test_a_get_of_a_url_the_event_already_read_counts_as_repeated(self):
        """Two more GETs of a URL that the event read count twice; the retry after a failed GET,
        another page and the same GET in the next event do not count; the event's end forgets
        its URLs."""
        provider = TracerProvider()
        span_metrics = metrics.SpanMetrics()
        provider.add_span_processor(span_metrics)
        tracer = provider.get_tracer("test")
        repeated = [("robocat_repeated_calls_total",
                     {"system": "GitLab", "endpoint": "/projects/:id/pipelines/:id/jobs"})]
        [before] = metric_values(repeated)
        page_1 = f"{GITLAB_URL}/api/v4/projects/1/pipelines/7/jobs?page=1"
        page_2 = f"{GITLAB_URL}/api/v4/projects/1/pipelines/7/jobs?page=2"
        event = tracer.start_span("event pipeline", start_time=0)
        for start_s, (url, status) in enumerate([(page_1, 500), (page_1, 200), (page_2, 200),
                                                 (page_1, 200), (page_1, 200)]):
            ended(tracer, "GET", event, start_s, start_s + 1,
                  **{"http.method": "GET", "http.url": url, "http.status_code": status})
        event.end(end_time=5 * SECOND)

        assert metric_values(repeated) == [before + 2]
        assert span_metrics.read_urls == {}

        next_event = tracer.start_span("event pipeline", start_time=6 * SECOND)
        ended(tracer, "GET", next_event, 6, 7,
              **{"http.method": "GET", "http.url": page_1, "http.status_code": 200})
        next_event.end(end_time=7 * SECOND)

        assert metric_values(repeated) == [before + 2]

    @pytest.mark.parametrize(("path", "endpoint"), [
        ("/api/v4/projects/1/repository/commits/vms_6.1_patch",
         "/projects/:id/repository/commits/:name"),
        ("/api/v5/projects/1/merge_requests/5", "/projects/:id/merge_requests/:id"),
        ("/rest/api/3/issue/TEST-1/transitions", "/issue/:key/transitions"),
        ("/ex/jira/5398bdff-e3c1-43b8-9c13-6c56864b4a08/rest/api/2/issue/TEST-1", "/issue/:key"),
    ])
    def test_a_path_loses_its_api_prefix_and_free_text(self, path, endpoint):
        """Any API version prefix goes, also behind the Jira gateway, and a name becomes :name, so
        that Prometheus gets a fixed set of endpoints."""
        assert tracing.path_of(f"{GITLAB_URL}{path}") == endpoint

    def test_a_broken_summary_never_stops_the_event(self, monkeypatch, caplog):
        """The summary fails: the event span still ends, and only a warning says so."""
        def broken(*_):
            """A summary that fails."""
            raise ValueError("broken")

        monkeypatch.setattr(tracing, "event_summary", broken)
        provider = TracerProvider()
        provider.add_span_processor(tracing.EventSummary())

        with provider.get_tracer("test").start_as_current_span("event job"):
            pass

        assert summary_lines(caplog) == []
        assert "No event trace: ValueError('broken')" in caplog.text


class TestRobocatTraces:
    """The real Robocat on a fake GitLab server: its events and GitLab calls are traced."""

    def test_an_event_and_its_gitlab_calls_give_one_line(self, traced_robocat, make_bot, caplog):
        """An MR that is not Robocat's: one event, its GitLab calls, one summary line."""
        server = GitLabServer(answers({**MERGE_REQUEST, "assignees": []}), failure=TIMEOUT)
        bot = make_bot(server)
        calls_before = len(server.calls)
        caplog.clear()

        bot.process_event(mr_event())

        lines = summary_lines(caplog)
        assert len(lines) == 1
        assert lines[0].startswith("Event trace: merge request event, MR !5: ")
        assert "; rules: none; steps: find MR " in lines[0]
        assert f"; calls: GitLab {len(server.calls) - calls_before} (" in lines[0]
        slowest = lines[0].partition("; slowest: ")[2]
        assert "GitLab GET /projects/:id/merge_requests/:id " in slowest

    def test_a_failed_event_names_its_failed_call(self, traced_robocat, make_bot, caplog):
        """GitLab does not answer: the line names the failed call and the failed event."""
        bot = make_bot(GitLabServer(answers(), failure=TIMEOUT))
        caplog.clear()

        bot.process_event(mr_event())

        line = summary_lines(caplog)[0]
        assert "failed: GitLab GET /projects/:id/merge_requests/:id" in line
        assert "; the event failed; trace " in line

    def test_a_rule_names_its_result(self, traced_robocat, essential_rule, mr_manager, caplog):
        """A real rule in an event: the line gives the rule's result next to its time."""
        with tracing.tracer().start_as_current_span("event merge_request"):
            result = essential_rule.execute(mr_manager)

        assert re.search(rf"; rules: essential \d+\.\d s \({result.name}\); ",
                         summary_lines(caplog)[0])

