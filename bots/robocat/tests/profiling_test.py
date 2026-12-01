## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

"""Profiling: a slow, stuck or memory-heavy event writes what it did to the log."""

import logging
import resource
import subprocess
import sys

import robocat.telemetry.profiling as profiling
import robocat.telemetry.prometheus_metrics as metrics

from tests.fixtures import bot_config
from tests.network_error_test import (
    MERGE_REQUEST,
    TIMEOUT,
    GitLabServer,
    answers,
    make_bot,
    mr_event,
)
from tests.tracing_test import metric_values, summary_lines, trace_ids_on_logs, traced_robocat


def stuck_messages(caplog) -> list[str]:
    """The watchdog's log lines."""
    return [record.getMessage() for record in caplog.records
            if "the event still runs" in record.getMessage()]


def flight_recorder_messages(caplog) -> list[str]:
    """The flight recorder's log lines."""
    return [record.getMessage() for record in caplog.records
            if " DEBUG lines:\n" in record.getMessage()]


def test_a_slow_event_logs_its_stacks_with_its_trace_id(
        traced_robocat, trace_ids_on_logs, make_bot, monkeypatch, caplog):
    """GitLab answers slowly: Prometheus shows the event while it runs longer than the long
    event time, and after the watchdog time the stacks of the event go to the log with the
    event's trace id; a quick event logs and shows nothing."""
    monkeypatch.setattr(profiling, "WATCHDOG_S", 0.05)
    monkeypatch.setattr(metrics, "LONG_EVENT_S", 0.1)
    server = GitLabServer(answers({**MERGE_REQUEST, "assignees": []}), failure=TIMEOUT,
                          delay_s=0.2)
    answer = server.send
    long_event = [("robocat_long_event_seconds", {"event": "merge request event, MR !5"})]
    scraped: list[float] = []

    def send_and_scrape(request, **kwargs):
        """Read the long event number as a Prometheus scrape does, then answer like GitLab."""
        scraped.extend(metric_values(long_event))
        return answer(request, **kwargs)

    bot = make_bot(server)
    monkeypatch.setattr(server, "send", send_and_scrape)
    caplog.clear()

    bot.process_event(mr_event())

    stuck = [record for record in caplog.records
             if "the event still runs" in record.getMessage()]
    assert stuck
    message = stuck[0].getMessage()
    assert message.startswith("merge request event, MR !5: the event still runs after ")
    assert " in process_event" in message
    assert any(" in send" in record.getMessage() for record in stuck)  # A wait for GitLab.
    assert stuck[0].otelTraceID == summary_lines(caplog)[0].rsplit("trace ", 1)[1]
    assert max(scraped) > 0.1
    assert metric_values(long_event) == [0.0]

    server.delay_s = 0
    caplog.clear()
    scraped.clear()
    bot.process_event(mr_event())

    assert stuck_messages(caplog) == []
    assert scraped
    assert max(scraped) == 0.0


def test_a_slow_event_logs_its_profile_with_its_trace_id(
        traced_robocat, trace_ids_on_logs, make_bot, monkeypatch, caplog):
    """GitLab answers slowly: the event's call tree goes to the log with the event's trace id,
    with the wait in the GitLab call, and the wait counts as time.sleep; a quick event logs no
    profile."""
    monkeypatch.setattr(profiling, "SLOW_EVENT_S", 0.1)
    server = GitLabServer(answers({**MERGE_REQUEST, "assignees": []}), failure=TIMEOUT,
                          delay_s=0.2)
    bot = make_bot(server)
    caplog.clear()
    sleep_number = [("robocat_function_seconds_total", {"function": "time.sleep"})]
    [sleep_before] = metric_values(sleep_number)

    bot.process_event(mr_event())

    profiles = [record for record in caplog.records
                if "its profile:" in record.getMessage()]
    assert len(profiles) == 1
    message = profiles[0].getMessage()
    assert message.startswith("merge request event, MR !5: the event took ")
    assert "process_event" in message
    assert "sleep" in message  # The slow fake GitLab's wait shows in the tree.
    assert profiles[0].otelTraceID == summary_lines(caplog)[0].rsplit("trace ", 1)[1]
    [sleep_after] = metric_values(sleep_number)
    assert sleep_after - sleep_before >= 0.15

    server.delay_s = 0
    monkeypatch.setattr(profiling, "SLOW_EVENT_S", 30.0)
    caplog.clear()
    bot.process_event(mr_event())

    assert [record for record in caplog.records if "its profile:" in record.getMessage()] == []


def test_an_event_with_much_memory_logs_it_with_its_trace_id(
        traced_robocat, trace_ids_on_logs, make_bot, monkeypatch, caplog):
    """A child process, like git, takes 30 MiB more than any child before: the event's memory line
    has the event's trace id and git's peak memory shows it; a normal event logs no memory
    line."""
    monkeypatch.setattr(profiling, "MUCH_MEMORY_MIB", 10.0)
    server = GitLabServer(answers({**MERGE_REQUEST, "assignees": []}), failure=TIMEOUT)
    answer = server.send
    child_bytes = int((profiling.highest_rss_mib(resource.RUSAGE_CHILDREN) + 30)
                      * profiling.BYTES_PER_MIB)

    def send_after_a_big_child(request, **kwargs):
        """Answer like GitLab after a child process used child_bytes of memory."""
        subprocess.run([sys.executable, "-c", f"data = b'1' * {child_bytes}"], check=True)
        return answer(request, **kwargs)

    bot = make_bot(server)
    monkeypatch.setattr(server, "send", send_after_a_big_child)
    caplog.clear()

    bot.process_event(mr_event())

    memory_lines = [record for record in caplog.records
                    if "the event used much memory" in record.getMessage()]
    assert len(memory_lines) == 1
    message = memory_lines[0].getMessage()
    assert message.startswith(
        "merge request event, MR !5: the event used much memory: Robocat's highest RSS ")
    assert "; git's highest RSS " in message
    assert memory_lines[0].otelTraceID == summary_lines(caplog)[0].rsplit("trace ", 1)[1]
    [git_peak_bytes] = metric_values([("robocat_peak_memory_bytes", {"process": "git"})])
    assert git_peak_bytes >= child_bytes

    monkeypatch.setattr(server, "send", answer)
    monkeypatch.setattr(profiling, "MUCH_MEMORY_MIB", 100.0)
    caplog.clear()
    bot.process_event(mr_event())

    assert [record for record in caplog.records
            if "the event used much memory" in record.getMessage()] == []


def test_a_failed_or_slow_event_logs_its_last_debug_lines_with_its_trace_id(
        traced_robocat, trace_ids_on_logs, make_bot, monkeypatch, caplog):
    """GitLab does not answer: the failed event logs its last DEBUG lines with its trace id; a good
    quick event logs none, a good slow event logs them."""
    caplog.set_level(logging.DEBUG)
    server = GitLabServer(answers(), failure=TIMEOUT)
    bot = make_bot(server)
    caplog.clear()

    bot.process_event(mr_event())

    recorded = [record for record in caplog.records
                if " DEBUG lines:\n" in record.getMessage()]
    assert len(recorded) == 1
    message = recorded[0].getMessage()
    assert message.startswith("merge request event, MR !5: the event failed; its last ")
    assert "Event processing started at" in message.split("DEBUG lines:\n")[1]
    assert recorded[0].otelTraceID == summary_lines(caplog)[0].rsplit("trace ", 1)[1]

    server.answers.update(answers({**MERGE_REQUEST, "assignees": []}))
    caplog.clear()
    bot.process_event(mr_event())

    assert flight_recorder_messages(caplog) == []

    monkeypatch.setattr(profiling, "SLOW_EVENT_S", 0.0)
    caplog.clear()
    bot.process_event(mr_event())

    assert flight_recorder_messages(caplog)[0].startswith(
        "merge request event, MR !5: the event took ")
