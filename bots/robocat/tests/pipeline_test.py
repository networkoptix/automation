## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import threading
import urllib.parse

import gitlab
import pytest
import requests
import robocat.telemetry.opentelemetry_tracing as tracing
from automation_tools.tests.gitlab_constants import DEFAULT_COMMIT
from robocat.pipeline import JobStatus, Pipeline, PipelineStatus

from tests.fixtures import mr_manager, mr_state, project
from tests.merge_request_test import (
    GITLAB_URL,
    FakeGitLabServer,
    merge_request_manager,
    mock_gitlab_response,
)
from tests.runner_failure_test import (
    MERGE_REQUEST,
    NEW_OPEN_SOURCE_FILES_CHECK,
    PIPELINE,
    PIPELINE_PATH,
    PROJECT_PATH,
    CheckJobsServer,
)
from tests.tracing_test import summary_lines, traced_robocat

MANUAL_PIPELINE_JOBS = [{  # Invented jobs of a manual pipeline, as GitLab lists them.
    "id": job_id,
    "name": name,
    "stage": "build",
    "status": status,
    "allow_failure": False,
    "pipeline": {"id": PIPELINE["id"], "status": "manual"},
} for job_id, name, status in [
    (101, "build:linux", "manual"),
    (102, "build:windows", "manual"),
    (103, "build:macos", "manual"),
    (104, "deploy:no-bot-start", "manual"),
    (105, "prepare", "success"),
]]
STARTED_JOB_IDS = [101, 102, 103]


class ManualPipelineServer(FakeGitLabServer):
    """GitLab with a manual pipeline: a job starts only when all playable jobs start together."""

    def __init__(self):
        """GitLab with the manual pipeline; no job has started yet."""
        super().__init__({("GET", PIPELINE_PATH): (200, {**PIPELINE, "status": "manual"})})
        self.all_jobs_start = threading.Barrier(len(STARTED_JOB_IDS), timeout=5)
        self.job_list_scopes: list[list[str] | None] = []
        self.started_job_ids: list[int] = []

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        """Answer the job pages and the job starts; the fake of the MR tests answers the rest."""
        url = urllib.parse.urlsplit(str(request.url))
        path = url.path.removeprefix("/api/v4")
        query = urllib.parse.parse_qs(url.query)
        if (request.method, path) == ("GET", f"{PIPELINE_PATH}/jobs"):
            scope = query.get("scope[]")
            self.job_list_scopes.append(scope)
            jobs = [job for job in MANUAL_PIPELINE_JOBS if scope is None or job["status"] in scope]
            return mock_gitlab_response(request, 200, jobs if query.get("page") == ["1"] else [])
        if request.method == "POST" and path.endswith("/play"):
            job_id = int(path.removeprefix(f"{PROJECT_PATH}/jobs/").removesuffix("/play"))
            self.started_job_ids.append(job_id)
            self.all_jobs_start.wait()
            return mock_gitlab_response(request, 200, {"id": job_id, "status": "pending"})
        return super().send(request, stream, timeout, verify, cert, proxies)


def job_list_reads(server: FakeGitLabServer) -> int:
    """Return how often the job list was read: the requests for its first page."""
    urls = [urllib.parse.urlsplit(str(request.url)) for request in server.requests]
    return sum(1 for url in urls if url.path.endswith(f"{PIPELINE_PATH}/jobs")
               and urllib.parse.parse_qs(url.query).get("page") == ["1"])


class TestTranslateStatus:
    def test_created_pipeline_is_running(self):
        """A pipeline in "created" state is pending execution, not skipped.

        If "created" is treated as skipped, newly-created merge-ref pipelines
        are invisible to get_last_pipeline_status(), causing Robocat to merge
        based on a stale pipeline result. See INFRA-636.
        """
        assert Pipeline.translate_status("created") == PipelineStatus.running


class TestPipeline:
    @pytest.mark.parametrize(("mr_state", "expected_status"), [
        [{
            "pipelines_list": [(
                DEFAULT_COMMIT,
                "manual",
                [("test:no-bot-start", "manual", "")],
            )],
        }, JobStatus.manual,
        ],
        [{
            "pipelines_list": [(
                DEFAULT_COMMIT,
                "manual",
                [("test", "failed", "")],
            )],
        }, JobStatus.failed,
        ],
        [{
            "pipelines_list": [(
                DEFAULT_COMMIT,
                "manual",
                [("test", "manual", "")],
            )],
        }, JobStatus.running,
        ],
        [{
            "pipelines_list": [(
                DEFAULT_COMMIT,
                "manual",
                [("test:no-bot-start", "running", "")],
            )],
        }, JobStatus.running,
        ],
    ])
    def test_run_pipeline(self, mr_manager, expected_status):
        pipeline = Pipeline(mr_manager._get_project()._gitlab_project.pipelines.list()[0])
        pipeline.play()
        assert pipeline.jobs()[-1].status == expected_status

    def test_manual_jobs_start_together_in_the_event_trace(self, traced_robocat, caplog):
        """Only the manual jobs are read; the playable ones start together, in the event trace."""
        server = ManualPipelineServer()
        session = requests.Session()
        session.mount(GITLAB_URL, server)
        raw_gitlab = gitlab.Gitlab(GITLAB_URL, private_token="token", session=session)
        pipeline = Pipeline(raw_gitlab.projects.get(1, lazy=True).pipelines.get(PIPELINE["id"]))
        caplog.clear()

        with tracing.tracer().start_as_current_span(f"{tracing.EVENT_SPAN}pipeline"):
            pipeline.play()

        assert sorted(server.started_job_ids) == STARTED_JOB_IDS
        assert server.job_list_scopes == [["manual"]]
        assert "; calls: GitLab 4 (" in summary_lines(caplog)[0]


class TestJobList:
    """The check rules look up several jobs of the same pipeline by name."""

    def test_job_list_is_read_once_until_a_job_is_played(self):
        """One job list read serves all lookups; a played job makes Robocat read it again."""
        server = CheckJobsServer("script_failure")
        job = server.jobs[0]
        server.answers[("POST", f"{PROJECT_PATH}/jobs/{job['id']}/play")] = (200, job)
        pipeline = merge_request_manager(server, MERGE_REQUEST).last_pipeline()
        assert pipeline is not None

        assert pipeline.get_job_by_name(NEW_OPEN_SOURCE_FILES_CHECK) is not None
        played_job = pipeline.get_job_by_name(job["name"])
        assert played_job is not None
        assert job_list_reads(server) == 1

        pipeline.play_job(played_job)
        job["status"] = "pending"
        assert pipeline.jobs()[0].status == JobStatus.other
        assert job_list_reads(server) == 2
