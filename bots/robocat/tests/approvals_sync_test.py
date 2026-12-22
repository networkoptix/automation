## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import urllib.parse
from typing import Any, cast

import pytest
import requests
from automation_tools.jira import JiraAccessor
from automation_tools.tests.gitlab_constants import BOT_USERNAME
from robocat.comments import Comment, Emoji
from robocat.project_manager import ProjectManager
from robocat.rule.essential_rule import EssentialRule

from tests import runner_failure_test
from tests.fixtures import bot_config
from tests.merge_request_test import (
    MERGE_REQUEST_PATH,
    FakeGitLabServer,
    merge_request_manager,
    posted_comments,
)

SYNCING = {"approved": False, "approvals_left": 0, "approvals_required": 1}  # GitLab 19.4: ~15 s.
NOT_APPROVED = {"approved": False, "approvals_left": 1, "approvals_required": 1}
REVIEWER = "reviewer"
APPROVED_HEAD = "a" * 40
VERSIONS = [
    {"id": 2, "created_at": "2026-10-28T11:30:00.000Z", "base_commit_sha": "c" * 40,
     "head_commit_sha": "d" * 40, "start_commit_sha": "c" * 40},
    {"id": 1, "created_at": "2026-10-28T10:00:00.000Z", "base_commit_sha": "b" * 40,
     "head_commit_sha": APPROVED_HEAD, "start_commit_sha": "b" * 40},
]
FILE_DIFF = {
    "old_path": "src/example.cpp", "new_path": "src/example.cpp", "a_mode": "100644",
    "b_mode": "100644", "new_file": False, "renamed_file": False, "deleted_file": False,
    "collapsed": False, "too_large": False,
    "diff": "@@ -10,3 +10,3 @@\n context\n-old line\n+new line\n",
}


def system_note(note_id: int, author: str, body: str, time: str) -> dict[str, Any]:
    """A GitLab system note of 2026-10-28 at the given time."""
    return {"id": note_id, "body": body, "author": {"username": author},
            "created_at": f"2026-10-28T{time}.000Z", "system": True}


APPROVAL = system_note(1, REVIEWER, "approved this merge request", "10:30:00")
ROBOCAT_PUSH = system_note(2, BOT_USERNAME, "added 3 commits", "11:30:00")
RESET = system_note(3, BOT_USERNAME, f"reset approvals from @{REVIEWER} by pushing to the branch",
                    "11:30:15")
MERGE_REQUEST = {  # The open MR of the AUT-289 tests, with a passed pipeline.
    **runner_failure_test.MERGE_REQUEST,
    "detailed_merge_status": "approvals_syncing",
}
PIPELINE = {**runner_failure_test.PIPELINE, "status": "success"}


def gitlab_with_approvals(approvals: dict[str, Any]) -> FakeGitLabServer:
    """GitLab with the MR that Robocat watches; its approvals answer as given."""
    server = FakeGitLabServer({
        ("GET", f"{MERGE_REQUEST_PATH}/pipelines"): (200, [PIPELINE]),
        ("GET", runner_failure_test.PIPELINE_PATH): (200, PIPELINE),
        ("GET", f"{MERGE_REQUEST_PATH}/approvals"): (200, approvals),
    })
    server.award_emoji = [{"id": 7, "name": Emoji.WATCHING, "user": {"username": BOT_USERNAME}}]
    return server


@pytest.fixture
def essential_rule(bot_config) -> EssentialRule:
    """The real essential rule; it uses neither the project manager nor Jira."""
    return EssentialRule(bot_config, cast(ProjectManager, None), cast(JiraAccessor, None))


class TestApprovalsWhileGitLabSyncs:
    """After a push or a rebase GitLab answers approved: False with 0 left (dev/automation!573)."""

    def test_no_comment_while_gitlab_syncs(self, essential_rule):
        """No "unknown number more required" comment and no wait emoji: the next event checks."""
        server = gitlab_with_approvals(SYNCING)

        result = essential_rule.execute(merge_request_manager(server, MERGE_REQUEST))

        assert result == EssentialRule.ExecutionResult.not_approved
        assert posted_comments(server) == []
        assert [emoji["name"] for emoji in server.award_emoji] == [Emoji.WATCHING]

    def test_missing_approval_is_reported(self, essential_rule):
        """When GitLab has synced, a missing approval gets its number and the wait emoji."""
        server = gitlab_with_approvals(NOT_APPROVED)

        result = essential_rule.execute(merge_request_manager(server, MERGE_REQUEST))

        assert result == EssentialRule.ExecutionResult.not_approved
        assert posted_comments(server) == [Comment.WaitingForApproval]
        assert "**1 more**" in server.notes[0]["body"]
        assert Emoji.WAIT in [emoji["name"] for emoji in server.award_emoji]


def gitlab_after_reset(
        notes: list[dict[str, Any]],
        rebased_diff: dict[str, Any] = FILE_DIFF,
        approved_by: tuple[str, ...] = (),
        compare_status: int = 200,
        versions: list[dict[str, Any]] = VERSIONS) -> FakeGitLabServer:
    """GitLab with the MR after Robocat's rebase: these notes, approvals and compare answers."""
    def compare(request: requests.PreparedRequest) -> tuple[int, Any]:
        """The diff of the approved version or of the rebased one, by the "to" commit."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(str(request.url)).query)
        assert query["straight"] == ["true"]
        diff = FILE_DIFF if query["to"] == [APPROVED_HEAD] else rebased_diff
        return compare_status, {"compare_timeout": False, "diffs": [diff]}

    server = gitlab_with_approvals({
        **NOT_APPROVED, "approved_by": [{"user": {"username": user}} for user in approved_by]})
    server.answers[("GET", f"{MERGE_REQUEST_PATH}/versions")] = (200, versions)
    server.answers[("GET", "/projects/1/repository/compare")] = compare
    server.notes = [dict(note) for note in notes]
    return server


def robocat_comments(server: FakeGitLabServer) -> list[Comment | None]:
    """The comments that Robocat posted, without GitLab's system notes."""
    return [comment for comment in posted_comments(server) if comment is not None]


class TestApprovalResetExplained:
    """GitLab removes approvals after Robocat's push: Robocat says why, once (AUT-329)."""

    @pytest.mark.parametrize(("rebased_diff", "explanation"), [
        ({**FILE_DIFF, "diff": "@@ -10,3 +10,3 @@\n context of master\n-old line\n+new line\n"},
         "the diff changed since the approval, in: `src/example.cpp`. Check these changes."),
        ({**FILE_DIFF, "diff": "@@ -20,3 +20,3 @@\n context\n-old line\n+new line\n"},
         "the diff did not change since the approval. GitLab computed a new patch ID"),
        ({**FILE_DIFF, "collapsed": True},
         "Robocat could not compare the diff with the diff at the approval."),
        ({**FILE_DIFF, "diff": "Binary files a/src/example.cpp and b/src/example.cpp differ\n"},
         "Robocat could not compare the diff with the diff at the approval."),
    ], ids=["context changed", "only line numbers moved", "diff too large", "binary file"])
    def test_reset_after_robocat_push_is_explained_once(
            self, essential_rule, rebased_diff, explanation):
        """One comment names the reviewer and how the diff changed; the next event adds none."""
        server = gitlab_after_reset([APPROVAL, ROBOCAT_PUSH, RESET], rebased_diff)

        for _ in range(2):
            essential_rule.execute(merge_request_manager(server, MERGE_REQUEST))

        assert robocat_comments(server) == [
            Comment.ApprovalsRemovedByGitLab, Comment.WaitingForApproval]
        body = server.notes[3]["body"]
        assert f"GitLab removed the approvals of @{REVIEWER} after Robocat pushed" in body
        assert f"- @{REVIEWER}: {explanation}" in body

    @pytest.mark.parametrize(("notes", "options"), [
        ([APPROVAL, {**ROBOCAT_PUSH, "author": {"username": "developer"}},
          {**RESET, "author": {"username": "developer"}}], {}),
        ([APPROVAL, ROBOCAT_PUSH,
          {**RESET, "body": f"reset approvals from @{BOT_USERNAME} by pushing to the branch"}],
         {}),
        ([APPROVAL, ROBOCAT_PUSH, RESET], {"approved_by": (REVIEWER,)}),
        ([APPROVAL, ROBOCAT_PUSH, RESET,
          system_note(4, REVIEWER, "approved this merge request", "11:35:00"),
          system_note(5, REVIEWER, "unapproved this merge request", "11:36:00")], {}),
        ([APPROVAL, ROBOCAT_PUSH, RESET], {"versions": [
            {**VERSIONS[0], "id": 3, "created_at": "2026-10-28T11:40:00.000Z",
             "head_commit_sha": "e" * 40},
            *VERSIONS]}),
        ([APPROVAL, ROBOCAT_PUSH, RESET], {"compare_status": 500}),
    ], ids=["the author pushed", "only Robocat's approval", "approved again",
            "approved again, then unapproved", "a push after the reset", "GitLab error"])
    def test_no_explanation(self, essential_rule, notes, options):
        """No comment about the reset: Robocat only waits for the approvals as before."""
        server = gitlab_after_reset(notes, **options)

        result = essential_rule.execute(merge_request_manager(server, MERGE_REQUEST))

        assert result == EssentialRule.ExecutionResult.not_approved
        assert robocat_comments(server) == [Comment.WaitingForApproval]
