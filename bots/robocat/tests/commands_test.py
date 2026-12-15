## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

from typing import Any, cast

import pytest
import robocat.commands.parser
from automation_tools.git import Repo
from automation_tools.tests.fixtures import jira, repo_accessor, repo_versions
from automation_tools.tests.gitlab_constants import (
    BOT_USERNAME,
    DEFAULT_COMMIT,
    DEFAULT_JIRA_ISSUE_KEY,
    FILE_COMMITS_SHA,
    FORK_PROJECT_ID,
    GOOD_README_COMMIT_NEW_FILE,
    MERGED_TO_MASTER_MERGE_REQUESTS,
)
from automation_tools.tests.mocks.merge_request import MergeRequestMock
from automation_tools.tests.mocks.project import ProjectMock
from robocat.award_emoji_manager import AwardEmojiManager
from robocat.bot import Bot, GitlabCommentEventData, GitlabEventData, GitlabEventType
from robocat.commands.commands import (
    BaseCommand,
    FollowUpCommand,
    HelpCommand,
    InfoCommand,
    ProcessCommand,
    RunPipelineCommand,
    UnknownCommand,
)
from robocat.comments import Comment, Emoji
from robocat.config import InfoCommandConfig, InfoLinkConfig
from robocat.merge_request_manager import MergeRequestManager

from tests.fixtures import (
    apidoc_approve_ruleset,
    bot,
    bot_config,
    code_owner_approve_ruleset,
    commit_message_rule,
    essential_rule,
    follow_up_rule,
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


class TestRobocatCommands:
    @pytest.mark.parametrize(("comment", "command_class"), [
        (f"@{BOT_USERNAME} process", ProcessCommand),
        (f"@{BOT_USERNAME}   process", ProcessCommand),
        (f"  @{BOT_USERNAME}   process", ProcessCommand),
        (f"@{BOT_USERNAME}\n process", None),
        (f"sometext @{BOT_USERNAME} process", None),
        (f"@{BOT_USERNAME} serves", UnknownCommand),
        (f"{BOT_USERNAME} process", None),
        (f"@{BOT_USERNAME} run_pipeline", RunPipelineCommand),
        (f"@{BOT_USERNAME} run-pipeline", RunPipelineCommand),
        (f"@{BOT_USERNAME} follow-up", FollowUpCommand),
        (f"@{BOT_USERNAME} follow_up", FollowUpCommand),
        (f"@{BOT_USERNAME} info", InfoCommand),
        (f"@{BOT_USERNAME} help", HelpCommand),
    ])
    def test_command_parsing(
            self, comment: str, command_class: type[BaseCommand] | None):
        command = robocat.commands.parser.create_command_from_text(
            username=BOT_USERNAME,
            text=comment)
        assert command == command_class or (
            command_class is not None and isinstance(command, command_class))

    @pytest.mark.parametrize(("mr_state", "jira_issues"), [
        ({"pipelines_list": [(f"{DEFAULT_COMMIT['sha']}0", "failed")]}, [])
    ])
    def test_run_pipeline(self, bot: Bot, mr: MergeRequestMock):
        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} run_pipeline")
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.comment)
        bot.process_event(event_data)

        comments = mr.mock_comments()
        assert len(comments) == 2, f"Got comments: {comments}"
        assert f":{Emoji.PIPELINE}:" in comments[-1], (
            f"Last comment: {comments[-1]}.")

        pipelines = mr.mock_pipelines()
        assert len(pipelines) == 2, "No new pipeline created"
        assert pipelines[0]["status"] == "running", f"Got pipelines: {pipelines}"

    @pytest.mark.parametrize(("mr_state", "jira_issues"), [
        ({"pipelines_list": [(DEFAULT_COMMIT['sha'], "failed")]}, [])
    ])
    def test_refuse_run_pipeline(self, bot: Bot, mr: MergeRequestMock):
        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} run_pipeline")
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.comment)
        bot.process_event(event_data)

        comments = mr.mock_comments()
        assert len(comments) == 2, f"Got comments: {comments}"
        assert f":{Emoji.NO_PIPELINE}:" in comments[-1], (
            f"Last comment: {comments[-1]}.")

        pipelines = mr.mock_pipelines()
        assert len(pipelines) == 1, "New pipeline created"
        assert pipelines[0]["status"] == "failed", f"Got pipelines: {pipelines}"

    @pytest.mark.parametrize((
            "jira_issues", "mr_state", "expected_state", "expected_lines", "expected_summary"), [
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False
        }, "merged", [
            "- :white_check_mark: `essential`: Approvals, conflicts, pipeline and threads are OK",
            "- :white_check_mark: `nx_submodule`: No problems found in the Nx submodule changes",
            "- :white_check_mark: `commit_message`: No changes in open source files",
            "- :white_check_mark: `job_status`: MR is approved by the authorized approvers",
            "- :white_check_mark: `workflow`: The Jira Issues (fix versions, target branch) and "
            "the MR title, description and commits follow the workflow rules",
        ], "**All checks passed.** Robocat merged the MR."),
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 1,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False
        }, "opened", [
            "- :x: `essential`: Not enough approvals",
            "  - :white_check_mark: Draft: the MR is ready",
            "  - :white_check_mark: Conflicts: none with `master`",
            "  - :x: Approvals: 1 of 2. 1 more needed.",
            "  - :white_check_mark: Pipeline: the last pipeline passed",
            "  - :white_check_mark: Threads: all threads are resolved",
            "- :white_check_mark: `nx_submodule`: No problems found in the Nx submodule changes",
            "- :white_check_mark: `commit_message`: No changes in open source files",
            "- :white_check_mark: `job_status`: MR is approved by the authorized approvers",
            "- :white_check_mark: `workflow`: The Jira Issues (fix versions, target branch) and "
            "the MR title, description and commits follow the workflow rules",
        ], "**Not merged yet.** Robocat merges the MR when all checks pass. "
            "See the checks marked with :x:."),
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["vms_5.1"], "state": "In progress"}], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 1,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False
        }, "opened", [
            "- :x: `essential`: Not enough approvals",
            "  - :white_check_mark: Draft: the MR is ready",
            "  - :white_check_mark: Conflicts: none with `master`",
            "  - :x: Approvals: 1 of 2. 1 more needed.",
            "  - :white_check_mark: Pipeline: the last pipeline passed",
            "  - :x: Threads: some threads are not resolved. Resolve them.",
            "- :white_check_mark: `nx_submodule`: No problems found in the Nx submodule changes",
            "- :white_check_mark: `commit_message`: No changes in open source files",
            "- :white_check_mark: `job_status`: MR is approved by the authorized approvers",
            "- :x: `workflow`: The Jira Issues have problems: see the "
            "\"Jira workflow check failed\" thread",
            "  - :x: [Jira workflow check failed](#note_1)",
            "  - :x: [Jira workflow check failed](#note_1)",
        ], "**Not merged yet.** Robocat merges the MR when all checks pass. "
            "See the checks marked with :x:."),
        ([{"key": DEFAULT_JIRA_ISSUE_KEY, "branches": ["master"], "state": "In progress"}], {
            "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
            "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
            "blocking_discussions_resolved": True,
            "needed_approvers_number": 0,
            "commits_list": [GOOD_README_COMMIT_NEW_FILE],
            "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
            "squash": False,
            "detailed_merge_status": "need_rebase",
        }, "opened", [
            "- :white_check_mark: `essential`: Approvals, conflicts, pipeline and threads are OK",
            "- :white_check_mark: `nx_submodule`: No problems found in the Nx submodule changes",
            "- :white_check_mark: `commit_message`: No changes in open source files",
            "- :white_check_mark: `job_status`: MR is approved by the authorized approvers",
            "- :white_check_mark: `workflow`: The Jira Issues (fix versions, target branch) and "
            "the MR title, description and commits follow the workflow rules",
        ], "**All checks passed**, but the MR is not merged yet: it needs a rebase or a "
            "pipeline first, or GitLab refuses the merge now. GitLab merge status: "
            "`need_rebase`."),
    ])
    def test_process_unmerged(
            self,
            bot: Bot,
            mr: MergeRequestMock,
            expected_state: str,
            expected_lines: list[str],
            expected_summary: str):
        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} follow-up")
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.comment)
        bot.process_event(event_data)
        comments = mr.mock_comments()
        assert f":{Emoji.COMMAND_NOT_EXECUTED}:" in comments[-1], (
            f"Last comment: {comments}.")

        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} process")
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.comment)
        bot.process_event(event_data)
        assert mr.state == expected_state
        process_result = mr.mock_comments()[-1]
        assert "Process command result" in process_result
        lines = [line for line in process_result.splitlines() if line.lstrip().startswith("- ")]
        assert lines == expected_lines
        assert expected_summary in process_result.splitlines()

    @pytest.mark.parametrize(("jira_issues", "mr_state", "command"), [
        (
            [{
                "key": DEFAULT_JIRA_ISSUE_KEY,
                "branches": ["master", "vms_5.1"],
                "merge_requests": [
                    MERGED_TO_MASTER_MERGE_REQUESTS["merged"]["iid"],
                ],
                "state": "In Review",
            }],
            {
                "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
                "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
                "blocking_discussions_resolved": True,
                "needed_approvers_number": 0,
                "commits_list": [GOOD_README_COMMIT_NEW_FILE],
                "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
                "source_project_id": FORK_PROJECT_ID,
                "state": "merged",
            },
            "process",
        ), (
            [{
                "key": DEFAULT_JIRA_ISSUE_KEY,
                "branches": ["master", "vms_5.1"],
                "merge_requests": [
                    MERGED_TO_MASTER_MERGE_REQUESTS["merged"]["iid"],
                ],
                "state": "In Review",
            }],
            {
                "title": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[0],
                "description": GOOD_README_COMMIT_NEW_FILE["message"].partition("\n\n")[1],
                "blocking_discussions_resolved": True,
                "needed_approvers_number": 0,
                "commits_list": [GOOD_README_COMMIT_NEW_FILE],
                "pipelines_list": [(FILE_COMMITS_SHA["good_dontreadme"], "success")],
                "source_project_id": FORK_PROJECT_ID,
                "state": "merged",
            },
            "follow-up",
        )
    ])
    def test_execute_commands_on_merged(
            self,
            project: ProjectMock,
            repo_accessor: Repo,
            bot: Bot,
            mr: MergeRequestMock,
            command: str):
        # Init git repo state. TODO: Move git repo state to parameters.
        source_project = ProjectMock(id=mr.source_project_id, manager=project.manager)
        for c in mr.commits_list:
            source_project.add_mock_commit("master", c["sha"], c["message"])
        project_remote = project.namespace["full_path"]
        repo_accessor.create_branch(
            target_remote=project_remote, new_branch="vms_5.1", source_branch="master")
        mock_repo = cast(Any, repo_accessor.repo)
        for c in mr.commits_list:
            mock_repo.add_mock_commit(c["sha"], c["message"])
        repo_accessor.repo.remotes[project_remote].mock_attach_gitlab_project(project)
        mock_repo.mock_add_gitlab_project(source_project)

        mrs_before = len(project.mergerequests.list())

        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} {command}")
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.comment)

        bot.process_event(event_data)

        comments = mr.mock_comments()
        expected_count = 3 if command == "process" else 2
        assert len(comments) == expected_count, f"Got comments: {comments}"
        if command == "process":
            assert [line for line in comments[-1].splitlines() if line.startswith("- ")] == [
                "- :white_check_mark: `follow_up`: "
                "The follow-up MRs are created, or none is needed",
                "- :x: `post_processing`: Some Jira Issues are not moved to QA or closed yet",
            ]
            assert "**The MR is merged.** Some actions after the merge are not done." in (
                comments[-1].splitlines())
        assert f":{Emoji.NOTIFICATION}:" in comments[0], (
            f"First comment: {comments[0]}.")

        # Regardless of the command used, the missing follow-up to "vms_5.1" (e.g. a fixVersion
        # added to the Issue after the primary Merge Request was already merged) must be created.
        mrs = project.mergerequests.list()
        assert len(mrs) == mrs_before + 1, f"Follow-up Merge Request wasn't created: {mrs}"
        follow_up_mr = sorted(mrs, key=lambda mr: mr.iid)[-1]
        assert follow_up_mr.target_branch == "vms_5.1"
        assert follow_up_mr.source_branch == f"{mr.source_branch}_vms_5.1"

    @pytest.mark.parametrize(("mr_state", "jira_issues"), [({}, [])])
    def test_set_draft_follow_up_mode(
            self,
            bot: Bot,
            mr: MergeRequestMock,
            mr_manager: MergeRequestManager):
        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} draft-follow-up")
        event_data = GitlabEventData(payload=payload, event_type=GitlabEventType.comment)
        bot.process_event(event_data)

        mr_manager._mr.load_discussions()
        notes = mr_manager.notes()
        assert notes[0].message_id == Comment.CommandSetDraftFollowUpMode, (
            f"Draft follow-up mode marker is not found in notes: {[n.message_id for n in notes]}")

    @pytest.mark.parametrize(("mr_state", "jira_issues"), [({}, [])])
    @pytest.mark.parametrize(("command", "info_command", "expected_comment", "expected_text"), [
        ("help", None, Comment.CommandHelp,
            "- `info`: Show the links to the Robocat documentation and where to ask for help.\n"
            "- `help`: Show the list of Robocat commands."),
        (
            "info",
            InfoCommandConfig(links=[
                InfoLinkConfig(title="Docs", url="https://example.com/docs"),
                InfoLinkConfig(title="Help", url="https://example.com/help"),
            ]),
            Comment.CommandInfo,
            "- [Docs](https://example.com/docs)\n- [Help](https://example.com/help)",
        ),
        ("info", None, Comment.CommandNotExecuted, "no links are set in the Robocat config"),
    ])
    def test_info_and_help(
            self,
            bot: Bot,
            mr: MergeRequestMock,
            mr_manager: MergeRequestManager,
            monkeypatch: pytest.MonkeyPatch,
            command: str,
            info_command: InfoCommandConfig | None,
            expected_comment: Comment,
            expected_text: str):
        monkeypatch.setattr(bot.config, "info_command", info_command)
        payload = GitlabCommentEventData(
            mr_id=mr.iid, mr_state=mr.state, added_comment=f"@{BOT_USERNAME} {command}")
        bot.process_event(GitlabEventData(payload=payload, event_type=GitlabEventType.comment))

        mr_manager._mr.load_discussions()
        assert [n.message_id for n in mr_manager.notes()] == [expected_comment]
        assert expected_text in mr.mock_comments()[-1]
