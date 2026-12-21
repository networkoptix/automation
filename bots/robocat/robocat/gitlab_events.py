## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import enum
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import NotRequired, TypedDict, cast


class GitlabEventType(enum.Enum):
    merge_request = enum.auto()
    pipeline = enum.auto()
    job = enum.auto()
    comment = enum.auto()


class MrPreviousData(TypedDict):
    state: str | None
    draft: NotRequired[bool | None]


class GitlabMrRelatedEventData(TypedDict):
    mr_id: int
    mr_state: str


class GitlabMrEventData(GitlabMrRelatedEventData):
    # Omitted by the synthetic events the startup scan enqueues.
    mr_previous_data: NotRequired[MrPreviousData | None]
    code_changed: NotRequired[bool | None]
    action: NotRequired[str | None]


class GitlabPipelineEventData(GitlabMrRelatedEventData):
    raw_pipeline_status: str
    pipeline_id: str


class GitlabCommentEventData(GitlabMrRelatedEventData):
    added_comment: str


class GitlabJobEventData(TypedDict):
    job_id: str
    pipeline_id: str
    project_id: str
    name: str
    status: str
    stage: str
    allow_failure: bool
    failure_reason: NotRequired[str | None]



def gitlab_time(text: object) -> float | None:
    """A time from a GitLab webhook as Unix time; None when it is missing or unreadable."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


@dataclass(order=True)
class GitlabEventData:
    payload: GitlabMrRelatedEventData | GitlabJobEventData = field(compare=False)
    event_type: GitlabEventType = field(compare=False)
    # Remember the time when the event was received - used for profiling.
    receive_time: float = field(compare=False, default_factory=time.time)
    # Lower value means higher priority, hence older events are processed first.
    priority: int = field(default_factory=time.time_ns)
    network_retries: int = field(compare=False, default=0)  # Tries again after network errors.
    jira_retries: int = field(compare=False, default=0)
    event_time: float | None = field(compare=False, default=None)

    def label(self) -> str:
        """A short name of the event for logs and traces: "job 'Unit tests', pipeline 512639"."""
        if self.event_type == GitlabEventType.job:
            job = cast(GitlabJobEventData, self.payload)
            return f"job {job.get('name')!r}, pipeline {job.get('pipeline_id')}"
        merge_request = cast(GitlabMrRelatedEventData, self.payload)
        return f"{self.event_type.name.replace('_', ' ')} event, MR !{merge_request.get('mr_id')}"

    def as_string_dict(self) -> dict[str, str]:
        return {k: str(v) for k, v in asdict(self).items()}
