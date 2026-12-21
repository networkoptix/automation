## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import argparse
import logging
import queue
import signal
import sys
import threading
import traceback
from typing import Any, Callable, Coroutine, cast
from urllib.parse import urlparse

import automation_tools.utils
import graypy
from gidgetlab.aiohttp import GitLabBot

from robocat.bot import Bot
from robocat.gitlab_events import (
    GitlabCommentEventData,
    GitlabEventData,
    GitlabEventType,
    GitlabJobEventData,
    GitlabMrEventData,
    GitlabPipelineEventData,
    MrPreviousData,
    gitlab_time,
)
from robocat.telemetry.opentelemetry_tracing import start_tracing
from robocat.telemetry.prometheus_metrics import start_metrics

logger = logging.getLogger(__name__)

robocat = GitLabBot('Robocat')
mr_queue = queue.PriorityQueue()


AsyncCallback = Callable[..., Coroutine[Any, Any, None]]


MR_STATE_ID_TO_STATE_NAME = {
    1: "opened",
    2: "closed",
    3: "merged",
    4: "locked",
}


def add_event_hook(
        event_type: str,
        object_key: str | None = None) -> Callable[[AsyncCallback], AsyncCallback]:
    def decorator(func: AsyncCallback) -> AsyncCallback:
        async def event_processor(event, *_):
            try:
                if object_key is None:
                    await func(event)
                    return

                event_object = event.data.get(object_key)
                if event_object:
                    await func(event, event_object)
                else:
                    logger.debug(
                        f"Got {event_type} event without the Merge Request object. Raw data: "
                        f"{event.data!r}")
            except Exception as e:
                logger.error(f"Crashed while processing {event_type} event: {e!r}")

        return cast(
            AsyncCallback, robocat.router.register(f"{event_type} Hook")(event_processor))

    return decorator


@add_event_hook("Merge Request", "object_attributes")
async def merge_request_event(event, mr_object):
    mr_id = mr_object['iid']
    mr_state = mr_object['state']
    is_code_changed = ('oldrev' in mr_object)
    logger.debug(
        f"Got Merge Request event. MR id: {mr_id} (state {mr_state}, code is "
        f'{"" if is_code_changed else "not "}changed )')
    mr_changes = event.data["changes"]

    # Convert state ids to state names.
    if "state_id" in mr_changes:
        mr_changes["state"] = {
            k: MR_STATE_ID_TO_STATE_NAME[v] for k, v in mr_changes["state_id"].items()}
        del mr_changes["state_id"]

    mr_previous_data = MrPreviousData(**{
        k: mr_changes.get(k, {}).get("previous") for k in MrPreviousData.__annotations__})
    payload = GitlabMrEventData(
        mr_id=mr_id,
        mr_state=mr_state,
        mr_previous_data=mr_previous_data,
        # From GitLab Webhook events documentation: "The field object_attributes.oldrev is only
        # available when there are actual code changes".
        code_changed=is_code_changed,
        action=mr_object.get("action"))
    mr_queue.put(GitlabEventData(
        event_type=GitlabEventType.merge_request, payload=payload,
        event_time=gitlab_time(mr_object.get("actioned_at"))))


@add_event_hook("Pipeline", "merge_request")
async def pipeline_event(event, mr_object):
    mr_id = mr_object['iid']
    pipeline_id = event.data["object_attributes"]["id"]
    mr_state = mr_object['state']
    logger.debug(f'Got Pipeline event for pipeline {pipeline_id!r}. MR id: {mr_id} ({mr_state})')
    raw_pipeline_status = event.data["object_attributes"]["status"]
    payload = GitlabPipelineEventData(
        mr_id=mr_id, mr_state=mr_state,
        raw_pipeline_status=raw_pipeline_status,
        pipeline_id=pipeline_id)
    mr_queue.put(GitlabEventData(
        event_type=GitlabEventType.pipeline, payload=payload,
        event_time=gitlab_time(event.data["object_attributes"].get("finished_at"))))


@add_event_hook("Note", "merge_request")
async def note_event(event, mr_object):
    mr_id = mr_object['iid']
    mr_state = mr_object['state']
    logger.debug(f'Got Note event. MR id: {mr_id} ({mr_state})')
    comment = event.data["object_attributes"]["note"]
    payload = GitlabCommentEventData(mr_id=mr_id, mr_state=mr_state, added_comment=comment)
    # Add the event to the queue with the highest priority.
    mr_queue.put(GitlabEventData(
        priority=0, event_type=GitlabEventType.comment, payload=payload,
        event_time=gitlab_time(event.data["object_attributes"].get("created_at"))))


@add_event_hook("Job")
async def job_event(event):
    build_status = event.data["build_status"]
    if build_status not in {"success", "failed"}:
        logger.debug(
            f'Ignoring Job event with non-terminal status {build_status!r}. '
            f'Pipeline id: {event.data["pipeline_id"]}, name: {event.data["build_name"]}')
        return

    pipeline_id = event.data["pipeline_id"]
    project_id = event.data["project_id"]
    build_name = event.data["build_name"]

    logger.debug(
        f'Got Job event. Pipeline id: {pipeline_id}, status {build_status}, name {build_name}')
    payload = GitlabJobEventData(
        job_id=event.data["build_id"],
        pipeline_id=pipeline_id,
        project_id=project_id,
        name=build_name,
        status=build_status,
        stage=event.data["build_stage"],
        allow_failure=event.data["build_allow_failure"],
        failure_reason=event.data.get("build_failure_reason"))
    mr_queue.put(GitlabEventData(
        event_type=GitlabEventType.job, payload=payload,
        event_time=gitlab_time(event.data.get("build_finished_at"))))
    logger.info(
        f'Queuing Job event: status={build_status!r}, name={build_name!r}, '
        f'pipeline_id={pipeline_id}, queue_size={mr_queue.qsize()}')


def service_name(repo_url: str) -> str:
    """The name of this Robocat in Graylog and in its traces: "Workflow Robocat (dev/nx)"."""
    path = urlparse(repo_url).path.lstrip("/") if "://" in repo_url else repo_url.split(":")[-1]
    return f"Workflow Robocat ({path.removesuffix('.git')})"


class ServiceNameFilter(logging.Filter):
    """Give each log record the name of this Robocat for Graylog."""

    def __init__(self, name: str):
        """Keep the name for the records."""
        super().__init__()
        self.service_name = name

    def filter(self, record: logging.LogRecord):
        """Put the name on the record."""
        record.service_name = self.service_name
        return True


class DiscardHealthCheckMessage(logging.Filter):
    """k8s pod health check performed every 2 seconds,
    discard health check requests messages from container log"""
    @staticmethod
    def filter(record: logging.LogRecord):
        return 'GET /health' not in record.getMessage()


class DiscardAiohttpAccessMessage(logging.Filter):
    """aiohttp send a lot of irrelevant messages - skip them"""
    @staticmethod
    def filter(record: logging.LogRecord):
        return not (record.name == 'aiohttp.access' and record.levelno < logging.WARNING)


def thread_exception_hook(args):
    logger.error(
        f'Unexpected exception in thread: {args.exc_value!r}\n'
        f'{"".join(traceback.format_tb(args.exc_traceback))}\n'
        'Exiting.')
    signal.raise_signal(signal.SIGTERM)


def main():
    parser = argparse.ArgumentParser(sys.argv[0])
    parser.add_argument(
        '-c', '--config',
        help="Config file with all global options",
        type=automation_tools.utils.config_from_filename,
        default={})
    parser.add_argument(
        '-p', '--project-id',
        help="Id of a project in gitlab (2 for dev/nx)",
        type=int,
        required=True)
    parser.add_argument(
        '--log-level',
        help="Logs level",
        choices=logging._nameToLevel.keys(),
        default=logging.INFO)
    parser.add_argument(
        '--mode',
        help="Working mode",
        choices=["webhook", "poll", "run_once"],
        default="webhook")
    parser.add_argument(
        '--mr-id',
        help="Merge Request id to process. Make sense only for \"run_once\" mode",
        type=int,
        required=False)
    parser.add_argument('--graylog', help="Hostname of Graylog service")
    arguments = parser.parse_args()
    if not (repo_url := arguments.config.get("repo", {}).get("url")):
        parser.error("The config has no repo.url.")
    name = service_name(repo_url)

    log_handler = None
    if arguments.graylog:
        host, port = arguments.graylog.split(":")
        log_handler = graypy.GELFTCPHandler(host, port, level_names=True)
        log_handler.addFilter(ServiceNameFilter(name))
        log_handler.addFilter(DiscardHealthCheckMessage())
        log_handler.addFilter(DiscardAiohttpAccessMessage())
    else:
        log_handler = logging.StreamHandler()
    log_handler.setLevel(arguments.log_level)

    logging.basicConfig(
        level=logging.DEBUG,  # FlightRecorder needs DEBUG lines; Graylog still uses --log-level.
        handlers=[log_handler],
        format='%(asctime)s %(levelname)s %(name)s\t%(message)s')

    if arguments.mode == "webhook":
        threading.excepthook = thread_exception_hook
        executor_thread = Bot(
            config=arguments.config,
            project_id=arguments.project_id,
            mr_queue=mr_queue)
        provider = start_tracing(name)
        start_metrics(provider, mr_queue)
        executor_thread.start()
        robocat.run()
    elif arguments.mode == "poll":
        executor = Bot(
            config=arguments.config,
            project_id=arguments.project_id,
            mr_queue=mr_queue)
        start_tracing(name)
        executor.run_poller()
    elif arguments.mode == "run_once":
        if not arguments.mr_id:
            logger.error("MR id is required for \"run_once\" mode, exiting.")
            sys.exit(64)  # Command line usage error.
        executor = Bot(
            config=arguments.config,
            project_id=arguments.project_id,
            mr_queue=mr_queue)
        start_tracing(name)
        executor.run_poller(arguments.mr_id)


if __name__ == '__main__':
    main()
