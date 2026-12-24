## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import queue
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import gitlab
import pytest
import requests
import robocat.bot
from automation_tools.jira_comments import JiraComment, JiraCommentDataKey, JiraMessageId
from automation_tools.tests.fixtures import jira, repo_accessor, repo_versions
from automation_tools.tests.gitlab_constants import (
    BAD_OPENSOURCE_COMMIT,
    BOT_EMAIL,
    BOT_NAME,
    BOT_USERNAME,
    DEFAULT_COMMIT,
    DEFAULT_JIRA_ISSUE_KEY,
    DEFAULT_MR_ID,
    FILE_COMMITS_SHA,
    FORK_PROJECT_ID,
    GOOD_README_COMMIT_NEW_FILE,
    MERGED_TO_MASTER_MERGE_REQUESTS,
    OPEN_SOURCE_APPROVER_COMMON,
    USERS,
)
from automation_tools.tests.mocks.git_mocks import BranchMock, CommitMock
from automation_tools.tests.mocks.merge_request import VersionsManagerMock
from automation_tools.tests.mocks.project import ProjectMock
from automation_tools.utils import merge_dicts, parse_config_file
from jira.exceptions import JIRAError
from robocat.award_emoji_manager import AwardEmojiManager
from robocat.bot import (
    Bot,
    GitlabEventData,
    GitlabEventType,
    GitlabJobEventData,
    GitlabMrEventData,
    GitlabPipelineEventData,
)
from robocat.comments import Comment, Emoji
from robocat.config import Config

from tests.fixtures import (
    apidoc_approve_ruleset,
    bot,
    bot_config,
    code_owner_approve_ruleset,
    commit_message_rule,
    essential_rule,
    follow_up_rule,
    jira_status_rule,
    job_status_rule,
    mr,
    mr_manager,
    mr_state,
    nx_submodule_check_rule,
    open_source_approve_ruleset,
    post_processing_rule,
    project,
    project_manager,
    workflow_rule,
)

_CONFIG_TEMPLATE = (
    Path(__file__).parents[4].resolve() / "bots/robocat/config_template.yaml")

_OTHER_PROJECT_BRANCH = "dev/other_project:master"
_OTHER_PROJECT_MERGED_COMMENT = str(JiraComment(
    message_id=JiraMessageId.MrMergedToBranch,
    params={
        "mr_name": "Other MR",
        "mr_url": f"https://gitlab.example.com/dev/other_project/-/merge_requests/{DEFAULT_MR_ID}",
        "mr_branch": _OTHER_PROJECT_BRANCH,
    },
    data={
        JiraCommentDataKey.MrId.name: DEFAULT_MR_ID,
        JiraCommentDataKey.OriginalMrId.name: DEFAULT_MR_ID,
        JiraCommentDataKey.MrBranch.name: _OTHER_PROJECT_BRANCH,
    }))


_TWO_COMMITS_NEED_REBASE = [  # Two commits, squashing is required, the MR needs a rebase.
    ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
        "blocking_discussions_resolved": True,
        "needed_approvers_number": 0,
        "commits_list": [{
            "sha": DEFAULT_COMMIT["sha"],
            "message": "msg",
            "files": {},
        }, GOOD_README_COMMIT_NEW_FILE],
        "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
        "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
        "mock_base_commit_sha": "0123457789AB",
        "detailed_merge_status": "need_rebase",
    }),
]


def jira_service_unavailable(key: str):
    """Jira's answer to every Issue request during an outage."""
    raise JIRAError(status_code=503, text="Service Unavailable")


class TestBotInit:
    @pytest.fixture
    def global_config(self):
        return parse_config_file(_CONFIG_TEMPLATE)

    @pytest.fixture
    def mock_gl(self):
        gl = MagicMock()
        gl.user.id = 1
        mock_user = MagicMock()
        mock_user.username = "bot"
        mock_user.email = "bot@test.com"
        mock_user.name = "Bot"
        gl.users.get.return_value = mock_user
        return gl

    def test_known_project_id_merges_repo_config(self, monkeypatch, global_config, mock_gl):
        """Known project id loads its REPO_CONFIGS entry and merges it over the global config."""
        repo_config = {"jira": {"project_mapping": {"TEST": "test-repo"}}}
        monkeypatch.setattr(robocat.bot, "PROJECT_ID_TO_REPO", {7: "test/repo"})
        monkeypatch.setattr(robocat.bot, "REPO_CONFIGS", {"test/repo": repo_config})

        monkeypatch.setattr("automation_tools.git.Repo", MagicMock())
        monkeypatch.setattr(robocat.bot, "JiraAccessor", MagicMock())

        bot = Bot(global_config, 7, queue.PriorityQueue(), raw_gitlab=mock_gl)

        assert bot.config == Config(**dict(merge_dicts(global_config, repo_config)))
        # The repo-specific mapping was merged over the global one.
        assert bot.config.jira.project_mapping["TEST"] == "test-repo"

    def test_unknown_project_id_uses_global_config(self, monkeypatch, global_config, mock_gl):
        """Unknown project id falls back to global config unchanged."""
        monkeypatch.setattr(robocat.bot, "PROJECT_ID_TO_REPO", {7: "test/repo"})
        monkeypatch.setattr(robocat.bot, "REPO_CONFIGS", {"test/repo": {"jira": {}}})

        monkeypatch.setattr("automation_tools.git.Repo", MagicMock())
        monkeypatch.setattr(robocat.bot, "JiraAccessor", MagicMock())

        bot = Bot(global_config, 99999, queue.PriorityQueue(), raw_gitlab=mock_gl)

        assert bot.config == Config(**global_config)


class TestBot:
    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {}),  # One commit.
    ])
    def test_new_mr_waits_until_gitlab_has_its_diff(self, bot, mr, monkeypatch):
        """GitLab makes the diff of a new MR later (AUT-281): no comment; the next event works."""
        event = GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
            event_type=GitlabEventType.merge_request)
        with monkeypatch.context() as no_diff_yet:  # As GitLab answers in these seconds.
            no_diff_yet.setattr(mr, "prepared_at", None, raising=False)
            no_diff_yet.setattr(VersionsManagerMock, "list", lambda _self, **_: [])
            bot.process_event(event)

        assert mr.mock_comments() == []
        assert Emoji.WATCHING not in [e.name for e in mr.awardemojis.list()]

        mr.prepared_at = "2026-10-28T15:42:30.293+03:00"  # GitLab has made the diff.
        bot.process_event(event)
        assert Emoji.WATCHING in [e.name for e in mr.awardemojis.list()]

    @pytest.mark.parametrize("jira_issues", [
        [{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "Open"}]])
    @pytest.mark.parametrize(("mr_state", "event_type", "enabled_rules", "jira_status"), [
        ({"assignees": [], "work_in_progress": True}, GitlabEventType.merge_request,
         ["jira_status"], "In progress"),
        ({"assignees": []}, GitlabEventType.merge_request, ["jira_status"], "In Review"),
        ({"assignees": []}, GitlabEventType.pipeline, ["jira_status"], "Open"),
        ({"assignees": []}, GitlabEventType.merge_request, None, "Open"),  # Not named.
    ])
    def test_mr_without_robocat_only_moves_its_jira_issue(
            self, bot, mr, jira, jira_status_rule, event_type, enabled_rules, jira_status):
        """Only an MR event moves the Issue, only if the config names the rule; no comment."""
        bot._rules[jira_status_rule.identifier] = jira_status_rule
        bot.config.enabled_rules = enabled_rules

        bot.process_event(GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"), event_type=event_type))

        assert jira.get_issue(DEFAULT_JIRA_ISSUE_KEY).raw_status == jira_status
        assert mr.mock_comments() == []
        assert not mr.awardemojis.list()

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "Open"}],
         {"assignees": []}),
    ])
    @pytest.mark.parametrize(("was_unassigned", "is_skipped_author"), [
        (True, False), (False, True)])
    def test_opted_out_mr_keeps_its_jira_issue(
            self, bot, mr, jira, jira_status_rule, monkeypatch, was_unassigned: bool,
            is_skipped_author: bool):
        """No Issue moves after Robocat was unassigned, or if the author is a skipped one."""
        bot._rules[jira_status_rule.identifier] = jira_status_rule
        bot.config.enabled_rules = ["jira_status"]
        if was_unassigned:
            mr.notes.create({"body": f"unassigned @{BOT_USERNAME}", "system": True})
        if is_skipped_author:
            monkeypatch.setattr(
                bot.config.repo, "auto_assign_skip_authors", [mr.author["username"]])

        bot.process_event(GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
            event_type=GitlabEventType.merge_request))

        assert jira.get_issue(DEFAULT_JIRA_ISSUE_KEY).raw_status == "Open"

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {}),
    ])
    @pytest.mark.parametrize(("auto_assign", "event_type", "assigned"), [
        (True, GitlabEventType.merge_request, True),
        (True, GitlabEventType.pipeline, False),
        (False, GitlabEventType.merge_request, False),
    ])
    def test_robocat_assigns_itself_to_a_new_mr_in_an_auto_assign_repo(
            self, bot, mr, monkeypatch, tmp_path, auto_assign: bool, event_type: GitlabEventType,
            assigned: bool):
        """Only an MR event with auto_assign brings Robocat to an unassigned MR."""
        monkeypatch.setattr(bot.config.repo, "path", str(tmp_path / "repo"))
        monkeypatch.setattr(bot.config.repo, "auto_assign", auto_assign)
        monkeypatch.setattr(mr, "assignees", [dict(USERS[0])])
        bot._auto_assign_since = bot._load_auto_assign_since()
        mr.created_at = datetime.now(timezone.utc).isoformat()

        bot.process_event(GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"), event_type=event_type))

        assert (BOT_USERNAME in {a["username"] for a in mr.assignees}) is assigned
        assert (mr.mock_comments() != []) is assigned

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {}),
    ])
    @pytest.mark.parametrize(("saved_time", "assigned"), [
        ((datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(), True),
        (None, False),
        ("", False),
    ], ids=["restart", "first start", "damaged file"])
    def test_started_robocat_assigns_itself_to_a_missed_mr(
            self, bot, mr, monkeypatch, tmp_path, saved_time: str | None, assigned: bool):
        """After a restart Robocat takes an MR it missed; its first start takes no older MR."""
        state_file = tmp_path / "repo.auto_assign_since"
        if saved_time is not None:
            state_file.write_text(saved_time)
        monkeypatch.setattr(bot.config.repo, "path", str(tmp_path / "repo"))
        monkeypatch.setattr(bot.config.repo, "auto_assign", True)
        monkeypatch.setattr(mr, "assignees", [dict(USERS[0])])
        created_at = datetime.now(timezone.utc) - timedelta(hours=1)
        monkeypatch.setattr(mr, "created_at", created_at.isoformat())

        bot._auto_assign_since = bot._load_auto_assign_since()
        bot._enqueue_initial_open_mrs()
        while not bot._mr_queue.empty():
            bot.process_event(bot._mr_queue.get())

        assert (BOT_USERNAME in {a["username"] for a in mr.assignees}) is assigned
        assert datetime.fromisoformat(state_file.read_text()) == bot._auto_assign_since

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {}),
    ])
    def test_jira_outage_gives_one_comment_and_retries_until_jira_answers(
            self, bot, mr, jira, monkeypatch):
        """Jira answers 503 (AUT-321): one comment, one waiting retry, no stack trace."""
        monkeypatch.setattr(Bot, "NETWORK_ERROR_RETRY_S", 0)
        event = GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
            event_type=GitlabEventType.merge_request)

        with monkeypatch.context() as outage:
            outage.setattr(jira._jira, "issue", jira_service_unavailable)
            bot.process_event(event)
            bot.process_event(event)
            first_retry = bot._mr_queue.get(timeout=5)
            with pytest.raises(queue.Empty):
                bot._mr_queue.get(timeout=0.5)
            bot.process_event(first_retry)
            second_retry = bot._mr_queue.get(timeout=5)

        bot.process_event(second_retry)

        with pytest.raises(queue.Empty):
            bot._mr_queue.get(timeout=0.5)
        assert second_retry.jira_retries == 2
        comments = mr.mock_comments()
        assert len([c for c in comments if Comment.JiraNotAvailable.value.title in c]) == 1
        assert not [c for c in comments if Comment.ExceptionOccurred.value.title in c]

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {}),
    ])
    def test_long_jira_outage_stops_the_retries_and_keeps_one_comment(
            self, bot, mr, jira, monkeypatch):
        """Jira is down longer than the retries: they stop; the next event adds no comment."""
        monkeypatch.setattr(Bot, "NETWORK_ERROR_RETRY_S", 0)
        monkeypatch.setattr(Bot, "JIRA_OUTAGE_RETRIES", 1)
        monkeypatch.setattr(jira._jira, "issue", jira_service_unavailable)
        event = GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
            event_type=GitlabEventType.merge_request)

        bot.process_event(event)
        bot.process_event(bot._mr_queue.get(timeout=5))
        with pytest.raises(queue.Empty):
            bot._mr_queue.get(timeout=0.5)

        bot.process_event(event)

        assert bot._mr_queue.get(timeout=5).jira_retries == 1
        comments = mr.mock_comments()
        assert len([c for c in comments if Comment.JiraNotAvailable.value.title in c]) == 1
        assert not [c for c in comments if Comment.ExceptionOccurred.value.title in c]

    @pytest.mark.parametrize("jira_call", ["issue", "comments", "add_comment"])
    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [{
                "sha": DEFAULT_COMMIT["sha"],
                "message": "msg",
                "files": {},
            }, GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
        }),
    ])
    def test_jira_outage_after_the_merge_finishes_the_jira_actions_later(
            self, bot, mr, jira, monkeypatch, jira_call):
        """Jira answers 503 after the merge (AUT-322): one comment; the retry adds the merge."""
        monkeypatch.setattr(Bot, "NETWORK_ERROR_RETRY_S", 0)
        jira_answer = getattr(jira._jira, jira_call)
        requests_after_the_merge: list[str] = []

        def jira_down_after_the_merge(*args):
            """Jira answers until Robocat merges the MR, then it answers 503."""
            if mr.state == "merged":
                requests_after_the_merge.append(jira_call)
                raise JIRAError(status_code=503, text="Service Unavailable")
            return jira_answer(*args)

        with monkeypatch.context() as outage:
            outage.setattr(jira._jira, jira_call, jira_down_after_the_merge)
            bot.process_event(GitlabEventData(
                payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
                event_type=GitlabEventType.merge_request))
            assert mr.state == "merged"
            assert Emoji.UNFINISHED_POST_MERGING in [e.name for e in mr.awardemojis.list()]
            requests_before_the_merge_event = len(requests_after_the_merge)
            bot.process_event(GitlabEventData(
                payload=GitlabMrEventData(
                    mr_id=mr.iid, mr_state="merged", mr_previous_data={"state": "opened"}),
                event_type=GitlabEventType.merge_request))
            assert len(requests_after_the_merge) == requests_before_the_merge_event
            retry = bot._mr_queue.get(timeout=5)
            with pytest.raises(queue.Empty):
                bot._mr_queue.get(timeout=0.5)

        bot.process_event(retry)

        jira_comments = jira._jira.issue(DEFAULT_JIRA_ISSUE_KEY).fields.comment.comments
        assert len([c for c in jira_comments if "MrMergedToBranch" in c.body]) == 1
        assert Emoji.UNFINISHED_POST_MERGING not in [e.name for e in mr.awardemojis.list()]
        comments = mr.mock_comments()
        assert len([c for c in comments if Comment.JiraNotAvailableAfterMerge.name in c]) == 1
        assert not [c for c in comments if Comment.FailedMrMergedJiraComment.name in c]
        assert not [c for c in comments if Comment.ExceptionOccurred.name in c]

    @pytest.mark.parametrize("jira_issues", [
        [{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}],
        [{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress",
          "comments_list": [_OTHER_PROJECT_MERGED_COMMENT]}],
    ], ids=["no earlier comment", "same MR number in another project"])
    @pytest.mark.parametrize("mr_state", [{
        "iid": DEFAULT_MR_ID,
        "blocking_discussions_resolved": True,
        "needed_approvers_number": 0,
        "commits_list": [{
            "sha": DEFAULT_COMMIT["sha"],
            "message": "msg",
            "files": {},
        }, GOOD_README_COMMIT_NEW_FILE],
        "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
        "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
    }])
    def test_the_merged_comment_is_added_once_per_merge_request(
            self, bot, mr, jira, jira_issues):
        """A stale event adds no second merged comment; another project's MR does not count."""
        opened_event = GitlabEventData(
            payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
            event_type=GitlabEventType.merge_request)
        bot.process_event(opened_event)
        assert mr.state == "merged"

        bot.process_event(opened_event)

        jira_comments = jira._jira.issue(DEFAULT_JIRA_ISSUE_KEY).fields.comment.comments
        earlier_comments = len(jira_issues[0].get("comments_list", []))
        assert len([c for c in jira_comments if "MrMergedToBranch" in c.body]) == (
            earlier_comments + 1)

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [{
                "sha": DEFAULT_COMMIT["sha"],
                "message": "msg",
                "files": {},
            }, GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
        }),
    ])
    def test_jira_timeouts_after_the_merge_keep_the_merged_comment(
            self, bot, mr, jira, monkeypatch):
        """Jira times out at the merge and at the merged webhook: a retry adds the comment."""
        monkeypatch.setattr(Bot, "NETWORK_ERROR_RETRY_S", 0)
        jira_issue = jira._jira.issue

        def jira_times_out_after_the_merge(key: str):
            """Jira answers until Robocat merges the MR, then it does not answer."""
            if mr.state == "merged":
                raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=20)")
            return jira_issue(key)

        with monkeypatch.context() as outage:
            outage.setattr(jira._jira, "issue", jira_times_out_after_the_merge)
            bot.process_event(GitlabEventData(
                payload=GitlabMrEventData(mr_id=mr.iid, mr_state="opened"),
                event_type=GitlabEventType.merge_request))
            assert mr.state == "merged"
            bot.process_event(GitlabEventData(
                payload=GitlabMrEventData(
                    mr_id=mr.iid, mr_state="merged", mr_previous_data={"state": "opened"}),
                event_type=GitlabEventType.merge_request))
            retries = [bot._mr_queue.get(timeout=5), bot._mr_queue.get(timeout=5)]

        assert [cast(GitlabMrEventData, r.payload)["mr_state"] for r in retries] == [
            "opened", "merged"]
        for retry in retries:
            bot.process_event(retry)

        jira_comments = jira_issue(DEFAULT_JIRA_ISSUE_KEY).fields.comment.comments
        assert len([c for c in jira_comments if "MrMergedToBranch" in c.body]) == 1
        assert Emoji.UNFINISHED_POST_MERGING not in [e.name for e in mr.awardemojis.list()]

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        # Return to development on the second handle iteration if essential rule is ok but
        # open source rule check is failed and merge request is not approved by an eligible user.
        ([{
            "key": DEFAULT_JIRA_ISSUE_KEY,
            "state": "In progress",
            "branches": ["master", "vms_5.1_patch"]
        }], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [BAD_OPENSOURCE_COMMIT],
            "pipelines_list": [(
                BAD_OPENSOURCE_COMMIT["sha"],
                "success",
                [("open-source:check", "failed"), ("new-open-source-files:check", "failed")],
            )],
        }),
        ([{
            "key": DEFAULT_JIRA_ISSUE_KEY,
            "state": "In progress",
            "branches": ["master", "vms_5.1_patch"]
        }], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(
                GOOD_README_COMMIT_NEW_FILE["sha"],
                "success",
                [("open-source:check", "success"), ("new-open-source-files:check", "failed")],
            )],
        }),
    ])
    def test_no_merge_on_check_fail(self, bot, mr, mr_manager):
        bot.handle(mr_manager)
        assert not mr.state == "merged"

        bot.handle(mr_manager)
        assert not mr.state == "merged"
        assert not mr.work_in_progress

        mr_manager._mr.load_discussions()  # Update notes in the Merge Request object.

        # Nothing changes after the third handler run.
        comments_before = mr.mock_comments()
        pipelines_before = mr.mock_pipelines()
        emojis_before = [e.name for e in mr.awardemojis.list()]

        bot.handle(mr_manager)
        assert not mr.state == "merged"
        assert not mr.work_in_progress
        assert mr.blocking_discussions_resolved

        comments_after = mr.mock_comments()
        pipelines_after = mr.mock_pipelines()
        emojis_after = [e.name for e in mr.awardemojis.list()]
        assert comments_before == comments_after
        assert pipelines_before == pipelines_after
        assert emojis_before == emojis_after

    @pytest.mark.parametrize(("jira_issues", "mr_state", "expected_status"), [
        # One commit, no changes in open-source.
        ([{
            "key": DEFAULT_JIRA_ISSUE_KEY,
            "branches": ["master"],
            "state": "In Review",
            "type": "Task",
        }], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False
        }, "Waiting for QA"),
        # One commit, good changes in open-source.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In Review"}], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(
                GOOD_README_COMMIT_NEW_FILE["sha"],
                "success",
                [("open-source:check", "success"), ("new-open-source-files:check", "success")],
            )],
            "squash": False
        }, "Closed"),
        # One commit, "Closes <issue_key>" auto-added.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In Review"}], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": (
                GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1] +
                f"\nCloses {DEFAULT_JIRA_ISSUE_KEY}"),
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [{
                "sha": FILE_COMMITS_SHA["good_dontreadme"],
                "message": f"{DEFAULT_JIRA_ISSUE_KEY}: some title\nsome msg",
                "diffs": [],
                "files": {},
            }],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False
        }, "Closed"),
        # Two commits, no squashing.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In Review"}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [{
                "sha": DEFAULT_COMMIT["sha"],
                "message": f"{DEFAULT_JIRA_ISSUE_KEY}: msg",
                "files": {},
            }, GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False,
        }, "Closed"),
    ])
    def test_merge_no_local_squash(
            self, bot, mr, mr_manager, repo_accessor, jira, jira_issues, expected_status):
        repo_accessor.repo.mock_reset_commands_log()

        bot._polling = True  # To execute post-merge rules immediately after merge.
        bot.handle(mr_manager)
        assert mr.state == "merged"
        assert not mr.mock_rebased

        local_git_actions = repo_accessor.repo.mock_read_commands_log()
        assert not local_git_actions, f"Local git actions: {local_git_actions}"

        emojis = mr.awardemojis.list()
        assert not any(
            e for e in emojis if e.name == Emoji.UNFINISHED_POST_MERGING), (
            "Hasn't unfinished processing flag.")

        issue = jira._jira.issue(jira_issues[0]["key"])
        assert issue.fields.status.name == expected_status
        assert len(issue.fields.comment.comments) == 2

        assert "has been merged to branch\n*nx:master*" in issue.fields.comment.comments[0].body

        if expected_status in ["Closed", "DONE"]:
            expected_transition = "closed"
        else:
            expected_transition = "moved to QA"
        assert issue.fields.comment.comments[1].body.startswith(f"Issue {expected_transition}")

    @pytest.mark.parametrize(("jira_issues", "mr_state"), _TWO_COMMITS_NEED_REBASE)
    def test_rebase_with_local_squash(self, bot, mr, mr_manager, project, repo_accessor):
        """Robocat squashes an MR that needs a rebase: the rebase runs a new pipeline anyway."""
        repo_accessor.repo.mock_reset_commands_log()
        base_commit_mock = CommitMock(
            repo_accessor.repo, sha="0123457789AB", message="base commit")
        remote_branch_name = f"{project.namespace['full_path']}/{mr.source_branch}"
        repo_accessor.repo.branches[remote_branch_name] = BranchMock(
            repo_accessor.repo, name=mr.source_branch, commits=[base_commit_mock])

        bot.handle(mr_manager)
        assert mr.state != "merged"
        assert mr.mock_rebased

        local_git_actions = repo_accessor.repo.mock_read_commands_log()
        assert len(local_git_actions) == 7, f"Local git actions: {local_git_actions}"
        assert local_git_actions[0].startswith(f"add remote '{project.namespace['full_path']}'"), (
            f"Local git action 1: {local_git_actions[0]}")
        fetch_test_string = f"fetch '{project.namespace['full_path']}' --no-tags"
        assert local_git_actions[2].startswith(fetch_test_string), (
            f"Local git actions: {local_git_actions[2]}")
        hard_reset_test_string = (
            f"hard reset '{mr.source_branch}' to "
            f"'{project.namespace['full_path']}/{mr.source_branch}'")
        assert local_git_actions[3].startswith(hard_reset_test_string), (
            f"Local git actions: {local_git_actions[3]}")
        soft_reset_test_string = (
            f"soft reset '{mr.source_branch}' to '{mr.mock_base_commit_sha}'")
        assert local_git_actions[4].startswith(soft_reset_test_string), (
            f"Local git actions: {local_git_actions[4]}")
        commit_author_test_string = (
            f"author: '{USERS[0]['name']} <{USERS[0]['email']}>'")
        commit_committer_test_string = (
            f"committer: '{BOT_NAME} <{BOT_EMAIL}>'")
        assert commit_author_test_string in local_git_actions[5], (
            f"Wrong commit author: {local_git_actions[5]}")
        assert commit_committer_test_string in local_git_actions[5], (
            f"Wrong commit committer: {local_git_actions[5]}")
        assert local_git_actions[5].startswith(f"commit to branch '{mr.source_branch}'"), (
            f"Local git actions: {local_git_actions[5]}")
        push_test_string = (
            f"forced push '{mr.source_branch}' to '{project.namespace['full_path']}'")
        assert local_git_actions[6].startswith(push_test_string), (
            f"Local git actions: {local_git_actions[6]}")

        emojis = mr.awardemojis.list()
        assert not any(
            e for e in emojis if e.name == Emoji.UNFINISHED_POST_MERGING), (
            "The Unfinished Processing flag should not be set.")

    @pytest.mark.parametrize(("jira_issues", "mr_state"), _TWO_COMMITS_NEED_REBASE)
    def test_rebase_without_local_squash_for_inactive_author(
            self, bot, mr, mr_manager, project, repo_accessor):
        """Robocat cannot squash in the name of an author who is not an active GitLab user: it
        explains this and rebases without the local squash."""
        username = USERS[0]["username"]
        author = next(user for user in project.users.users if user.username == username)
        author.state = "blocked"
        repo_accessor.repo.mock_reset_commands_log()

        bot.handle(mr_manager)

        assert mr.mock_rebased
        assert not repo_accessor.repo.mock_read_commands_log()
        title = Comment.CannotSquashForInactiveAuthor.value.title
        assert [comment for comment in mr.mock_comments()
                if title in comment and f"@{username}" in comment]

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        # Two commits, squashing is required, the MR does not need a rebase.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [{
                "sha": DEFAULT_COMMIT["sha"],
                "message": "msg",
                "files": {},
            }, GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
        }),
    ])
    def test_merge_without_local_squash(self, bot, mr, mr_manager, repo_accessor):
        """Without a rebase, GitLab squashes in the merge: no push, so no new pipeline."""
        repo_accessor.repo.mock_reset_commands_log()

        bot.handle(mr_manager)
        assert mr.state == "merged"
        assert not mr.mock_rebased

        local_git_actions = repo_accessor.repo.mock_read_commands_log()
        assert not local_git_actions, f"Local git actions: {local_git_actions}"

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "detailed_merge_status": "need_rebase",
        }),
    ])
    def test_rebase(self, bot, mr, mr_manager):
        bot.handle(mr_manager)
        assert not mr.state == "merged"
        assert mr.mock_rebased

        emojis = mr.awardemojis.list()
        assert not any(
            e for e in emojis if e.name == Emoji.UNFINISHED_POST_MERGING), (
            'Hasn\'t unfinished processing flag.')

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        # INFRA-636: MR initially appears mergeable, but after refresh it needs rebase.
        # prepare_to_merge should re-fetch MR data and detect the change.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "Waiting for QA"}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "detailed_merge_status": "mergeable",
        }),
    ])
    def test_prepare_to_merge_refreshes_mr_data(self, bot, mr, mr_manager):
        """prepare_to_merge re-fetches MR data before the final merge decision (INFRA-636).

        Simulates a race condition where the MR appears mergeable initially but
        needs a rebase after refresh (e.g., target branch moved).
        """
        import robocat.merge_request as mr_module
        original_refresh = mr_module.MergeRequest.refresh

        def mock_refresh(mr_self):
            mr_self._gitlab_mr.detailed_merge_status = "need_rebase"

        setattr(mr_module.MergeRequest, "refresh", mock_refresh)
        try:
            bot.handle(mr_manager)
            assert mr.state != "merged", \
                "MR should NOT be merged after refresh detects need_rebase"
            assert mr.mock_rebased, "Rebase should have been triggered after refresh"
        finally:
            mr_module.MergeRequest.refresh = original_refresh

    @pytest.mark.parametrize(("jira_issues", "mr_state", "should_trigger_processing"), [
        # "Check" stage is finished
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(
                FILE_COMMITS_SHA["good_dontreadme"],
                "success",
                [
                    ("open-source:check", "success", "check"),
                    ("new-open-source-files:check", "failed", "check"),
                    ("windows-x64:build", "success", "build"),
                    ("unit:test", "success", "test"),
                ])],
        }, True),
        # "Check" stage is finished, but the job triggered the event is from another stage.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(
                FILE_COMMITS_SHA["good_dontreadme"],
                "success",
                [
                    ("open-source:check", "success", "PRE"),
                    ("new-open-source-files:check", "failed", "check"),
                    ("windows-x64:build", "success", "build"),
                    ("unit:test", "success", "test"),
                ])],
        }, False),
        # The job, triggered the event is finished, but some other job from the "check" stage is
        # not.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(
                FILE_COMMITS_SHA["good_dontreadme"],
                "success",
                [
                    ("open-source:check", "success", "check"),
                    ("new-open-source-files:check", "running", "check"),
                    ("windows-x64:build", "success", "build"),
                    ("unit:test", "success", "test"),
                ])],
        }, False),
        # The job, triggered the event is not finished, although other jobs from the "check" stage
        # are.
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(
                FILE_COMMITS_SHA["good_dontreadme"],
                "success",
                [
                    ("open-source:check", "success", "running"),
                    ("new-open-source-files:check", "success", "check"),
                    ("windows-x64:build", "success", "build"),
                    ("unit:test", "success", "test"),
                ])],
        }, False),
    ])
    def test_process_job_event(self, bot, mr, mr_manager, should_trigger_processing):
        first_job = mr.project.pipelines.list()[0].jobs.list()[1]
        payload = GitlabJobEventData(
            job_id=first_job.id,
            pipeline_id=first_job.pipeline_ref.id,
            project_id=first_job.project_id,
            name=first_job.name,
            status=first_job.status,
            stage=first_job.stage,
            allow_failure=True)
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.job)
        bot.process_event(event_data)

        emojis = mr.awardemojis.list()
        has_emoji_set_by_bot = any(e for e in emojis if e.name == Emoji.WATCHING)
        assert should_trigger_processing == has_emoji_set_by_bot, (
            'MR was not processed.')

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "approvers_list": [OPEN_SOURCE_APPROVER_COMMON],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "manual")],
            "detailed_merge_status": "ci_must_pass",
        }),
    ])
    def test_run_latest_pipeline_before_merge(self, bot, mr, mr_manager):
        bot.handle(mr_manager)

        assert mr.project.pipelines.pipelines[0].status == "running"
        assert not mr.state == "merged"

        emojis = mr.awardemojis.list()
        assert not any(
            e for e in emojis if e.name == Emoji.UNFINISHED_POST_MERGING), (
            "The Unfinished Processing flag should not be set.")

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"]}], {}),
    ])
    def test_run_skips_initial_scan_on_gitlab_error(self, bot, monkeypatch):
        def raise_list_error():
            raise gitlab.GitlabListError("500")

        monkeypatch.setattr(
            bot._project_manager, "get_next_open_merge_request", raise_list_error)

        bot._enqueue_initial_open_mrs()

        assert bot._mr_queue.empty()

    @staticmethod
    def _setup_follow_up_git_state(project, repo_accessor, mr, target_branch="vms_5.1"):
        source_project = ProjectMock(id=mr.source_project_id, manager=project.manager)
        for c in mr.commits_list:
            source_project.add_mock_commit("master", c["sha"], c["message"])
        project_remote = project.namespace["full_path"]
        repo_accessor.create_branch(
            target_remote=project_remote, new_branch=target_branch, source_branch="master")
        for c in mr.commits_list:
            repo_accessor.repo.add_mock_commit(c["sha"], c["message"])
        repo_accessor.repo.remotes[project_remote].mock_attach_gitlab_project(project)
        repo_accessor.repo.mock_add_gitlab_project(source_project)
        return source_project

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{
            "key": DEFAULT_JIRA_ISSUE_KEY,
            "branches": ["master", "vms_5.1"],
            "merge_requests": [MERGED_TO_MASTER_MERGE_REQUESTS["merged"]["iid"]],
            "state": "In Review",
        }], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "source_project_id": FORK_PROJECT_ID,
            "state": "merged",
        }),
    ])
    def test_post_merge_rules_not_triggered_without_state_transition(
            self, project, repo_accessor, bot, mr):
        # Set up git repo so that follow-up would be created if POST_MERGE_RULES ran.
        self._setup_follow_up_git_state(project, repo_accessor, mr)

        # Pipeline event: previous_mr_state="" because GitlabPipelineEventData has no
        # mr_previous_data field.
        pipeline_event = GitlabEventData(
            payload=GitlabPipelineEventData(
                mr_id=mr.iid, mr_state="merged",
                raw_pipeline_status="success", pipeline_id="0"),
            event_type=GitlabEventType.pipeline)

        # MR event without state change: simulates a real GitLab webhook payload, where the
        # "state" key is present but set to None when the state did not change.
        mr_event = GitlabEventData(
            payload=GitlabMrEventData(
                mr_id=mr.iid, mr_state="merged",
                mr_previous_data={"state": None}, code_changed=False),
            event_type=GitlabEventType.merge_request)

        for event in [pipeline_event, mr_event]:
            bot.process_event(event)
            assert len(mr.mock_comments()) == 0, (
                f"Event {event.event_type} triggered POST_MERGE_RULES unexpectedly: "
                f"{mr.mock_comments()}")

    @pytest.mark.parametrize(("jira_issues", "mr_state"), [
        ([{
            "key": DEFAULT_JIRA_ISSUE_KEY,
            "branches": ["master", "vms_5.1"],
            "merge_requests": [MERGED_TO_MASTER_MERGE_REQUESTS["merged"]["iid"]],
            "state": "In Review",
        }], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "source_project_id": FORK_PROJECT_ID,
            "state": "merged",
        }),
    ])
    @pytest.mark.parametrize(
        "waits_for_jira", [False, True],
        ids=["merged", "merged by hand while a Jira retry waits"])
    def test_post_merge_rules_run_exactly_once_per_merge(
            self, project, repo_accessor, bot, mr, waits_for_jira):
        # Set up git repo so that a follow-up would be created by POST_MERGE_RULES.
        self._setup_follow_up_git_state(project, repo_accessor, mr)
        if waits_for_jira:
            bot._merge_requests_waiting_for_jira.add(mr.iid)

        mrs_before = len(project.mergerequests.list())

        # The real "opened" -> "merged" transition. This is the only event in the sequence
        # below that is expected to trigger POST_MERGE_RULES.
        merge_event = GitlabEventData(
            payload=GitlabMrEventData(
                mr_id=mr.iid, mr_state="merged",
                mr_previous_data={"state": "opened"}, code_changed=True),
            event_type=GitlabEventType.merge_request)
        bot.process_event(merge_event)

        # GitLab typically fires more than one Pipeline event for the branch pipeline that runs
        # after the merge (retries, several stages, etc). None of them carry mr_previous_data,
        # so none of them should re-run POST_MERGE_RULES.
        pipeline_event = GitlabEventData(
            payload=GitlabPipelineEventData(
                mr_id=mr.iid, mr_state="merged",
                raw_pipeline_status="success", pipeline_id="0"),
            event_type=GitlabEventType.pipeline)
        bot.process_event(pipeline_event)
        bot.process_event(pipeline_event)

        mrs = project.mergerequests.list()
        assert len(mrs) == mrs_before + 1, (
            f"Expected exactly one follow-up Merge Request to be created, got: {mrs}")
