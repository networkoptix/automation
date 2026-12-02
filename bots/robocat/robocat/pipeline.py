## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import contextvars
import enum
import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import singledispatchmethod
from typing import cast

from gitlab import GitlabError, GitlabJobPlayError
from gitlab.v4.objects import ProjectPipelineJob

if "pytest" in sys.modules:
    from automation_tools.tests.mocks.pipeline import JobMock

IGNORED_JOB_SUFFIX = 'no-bot-start'
SCRIPT_FAILURE = "script_failure"
SCRIPT_START = re.compile(rb"section_start:\d+:step_script")
PARALLEL_JOB_STARTS = 8  # Fewer than the 10 connections that requests keeps for one host.

logger = logging.getLogger(__name__)


class PipelineStatus(enum.Enum):
    skipped = enum.auto()
    running = enum.auto()
    succeeded = enum.auto()
    failed = enum.auto()


@dataclass
class PipelineLocation:
    pipeline_id: int
    project_id: int


class RunPipelineReason(enum.Enum):
    """Reasons why pipeline run requested. The value is a description message"""
    no_pipelines_before = "making initial CI check"
    mr_rebased = "checking if rebase fixed previous fails"
    mr_updated = "checking new MR state"
    requested_by_user = "CI check requested by the user"
    needed_by_project_settings = "Pipeline must pass before merge"


class JobStatus(enum.Enum):
    running = enum.auto()
    succeeded = enum.auto()
    failed = enum.auto()
    manual = enum.auto()
    other = enum.auto()


class ScriptStart(enum.Enum):
    """What the log of a job shows about the start of its script."""
    started = enum.auto()
    not_started = enum.auto()
    unknown = enum.auto()


class Job:
    @singledispatchmethod
    def __init__(self, *args):
        raise AssertionError(
            f"Unsupported constructor signature: Job({', '.join(str(type(a)) for a in args)})")

    # @__init__.register decorator is unable to handle Union type hint, so we use two identical
    # constructors with different parameter types, delegating actual job to another method, instead
    # of the single constructor with the parameter of type Union[<type1>, <type2>].
    @__init__.register
    def _from_job_object(self, source: ProjectPipelineJob):
        return self._from_job_like_object(source)

    if "pytest" in sys.modules:
        @__init__.register
        def _from_job_mock_object(self, source: "JobMock"):
            return self._from_job_like_object(source)

    def _from_job_like_object(self, source):
        self._status = source.status
        self._name = source.name
        self._id = source.id
        self._stage = source.stage
        self._allow_failure = source.allow_failure
        self._pipeline_id = source.pipeline["id"]
        self._project_id = source.project_id
        self._failure_reason = getattr(source, "failure_reason", None)  # Only failed jobs have it.

    @__init__.register
    def _from_job_event(self, source: dict):
        self._status = source["status"]
        self._name = source["name"]
        self._id = source["job_id"]
        self._allow_failure = source["allow_failure"]
        self._stage = source["stage"]
        self._pipeline_id = source["pipeline_id"]
        self._project_id = source["project_id"]
        self._failure_reason = source.get("failure_reason")  # From build_failure_reason.

    @property
    def name(self) -> str:
        return self._name

    @property
    def id(self) -> int:
        return int(self._id)

    @property
    def allow_failure(self) -> bool:
        return self._allow_failure

    @property
    def pipeline_id(self) -> int:
        return self._pipeline_id

    @property
    def stage(self) -> str:
        return self._stage

    @property
    def status(self) -> JobStatus:
        raw_status = self._status
        if raw_status == "success":
            return JobStatus.succeeded
        if raw_status == "running":
            return JobStatus.running
        if raw_status == "failed":
            return JobStatus.failed
        if raw_status == "manual":
            return JobStatus.manual
        return JobStatus.other

    @property
    def failure_reason(self) -> str | None:
        """Return GitLab's reason why the job failed; None if not failed or not known."""
        return self._failure_reason

    @property
    def failed_without_result(self) -> bool:
        """Return True if the job failed before its commands gave a result (e.g. broken runner)."""
        known = self._failure_reason not in (None, SCRIPT_FAILURE)  # None: an older GitLab answer.
        return self.status == JobStatus.failed and known

    @property
    def pipeline_location(self) -> PipelineLocation:
        return PipelineLocation(pipeline_id=self.pipeline_id, project_id=self._project_id)

    def is_playable(self) -> bool:
        return self.status == JobStatus.manual and not self.name.endswith(f':{IGNORED_JOB_SUFFIX}')


class PlayPipelineError(RuntimeError):
    pass


class Pipeline:
    _MERGE_REQUEST_REF_RE = re.compile(r"^refs/merge-requests/(\d+)/head$")

    def __init__(self, pipeline):
        self._gitlab_pipeline = pipeline
        self._jobs: list[Job] | None = None

    @property
    def id(self) -> str:
        return self._gitlab_pipeline.id

    @property
    def mr_id(self) -> int | None:
        ref_match = self._MERGE_REQUEST_REF_RE.match(self._gitlab_pipeline.ref)
        if ref_match:
            return int(ref_match[1])
        return None

    @property
    def web_url(self) -> str:
        return self._gitlab_pipeline.web_url

    def __str__(self):
        return f"Pipeline!{self.id}"

    @property
    def status(self) -> PipelineStatus:
        return self.translate_status(self._gitlab_pipeline.status)

    @property
    def is_manual(self) -> bool:
        return self._gitlab_pipeline.status == "manual"

    @property
    def sha(self) -> str:
        return self._gitlab_pipeline.sha

    @staticmethod
    def translate_status(status: str) -> PipelineStatus:
        if status in ["canceled", "canceling", "skipped", "manual"]:
            return PipelineStatus.skipped

        if status in [
                "waiting_for_resource", "preparing", "pending", "running", "scheduled",
                "created"]:
            return PipelineStatus.running

        if status == "success":
            return PipelineStatus.succeeded

        assert status == "failed", f"Unexpected status {status}"
        return PipelineStatus.failed

    def jobs(self) -> list[Job]:
        """Return the jobs; read them from GitLab only once, until a job is played."""
        if self._jobs is None:
            self._jobs = [Job(j) for j in self._get_all_jobs()]
        return self._jobs

    def is_playable(self) -> bool:
        return self._gitlab_pipeline.status == "manual"

    def play(self):
        """Start the manual jobs, several at a time, in the trace of the event."""
        if not self.is_playable():
            raise PlayPipelineError(
                f"Wrong pipeline status: {self._gitlab_pipeline.status!r}. Only manual pipelines "
                "could be played")

        logger.info(f"{self}: Playing...")
        manual_jobs = [Job(j) for j in self._get_all_jobs(scope="manual")]
        playable_jobs = [job for job in manual_jobs if job.is_playable()]
        logger.debug(f"{self}: Starting jobs {', '.join(repr(job.name) for job in playable_jobs)}")
        with ThreadPoolExecutor(max_workers=PARALLEL_JOB_STARTS) as executor:
            starts = [executor.submit(contextvars.copy_context().run, self.play_job, job)
                      for job in playable_jobs]
        for start in starts:
            start.result()

    def stop(self):
        logger.info(f"{self}: Stopping...")
        self._gitlab_pipeline.cancel()

    def _get_all_jobs(self, **filters: str):
        """Return all jobs of the pipeline, page by page; the filters go to GitLab."""
        result = []
        current_page = 1

        while True:
            jobs_on_current_page = list(
                self._gitlab_pipeline.jobs.list(per_page=100, page=current_page, **filters))
            result += jobs_on_current_page
            if len(jobs_on_current_page) < 100:
                break
            current_page += 1

        return result

    def get_job_by_name(self, name: str) -> Job | None:
        return next(iter(j for j in self.jobs() if j.name == name), None)

    def job_script_start(self, job: Job) -> ScriptStart:
        """Return whether the job's log shows that its script started; unknown if the log cannot
        be read."""
        project = self._gitlab_pipeline.manager.gitlab.projects.get(
            self._gitlab_pipeline.project_id, lazy=True)
        try:
            log = cast(bytes, project.jobs.get(job.id, lazy=True).trace())
        except GitlabError as error:
            logger.warning(f"{self}: Cannot read the log of job {job.name!r} ({job.id}): {error}")
            return ScriptStart.unknown
        return ScriptStart.started if SCRIPT_START.search(log) else ScriptStart.not_started

    def play_job(self, job: Job):
        """Start the job; the next jobs() call reads the changed job list from GitLab."""
        project = self._get_project()
        try:
            logger.debug(f"{self}: Starting job {job.name!r} ({job.id})")
            project.jobs.get(job.id, lazy=True).play()
        except GitlabJobPlayError:
            logger.info(f"{self}: Job {job.name!r} ({job.id}) can not be played at the moment")
        self._jobs = None

    def _get_project(self):
        """Return the project without a GitLab call: starting a job needs only its id."""
        project_id = self._gitlab_pipeline.project_id
        return self._gitlab_pipeline.manager.gitlab.projects.get(project_id, lazy=True)

    def is_stage_completed(self, stage_name: str) -> bool:
        return all(j.status in [JobStatus.failed, JobStatus.succeeded]
                   for j in self.jobs() if j.stage == stage_name)
