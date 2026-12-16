## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import pytest
from automation_tools.tests.fixtures import repo_accessor
from automation_tools.tests.gitlab_constants import BOT_USERNAME, DEFAULT_COMMIT
from robocat.award_emoji_manager import AwardEmojiManager
from robocat.comments import Emoji
from robocat.merge_request import MergeRequest
from robocat.merge_request_manager import MergeRequestManager
from robocat.rule.essential_rule import EssentialRule

from tests.fixtures import (
    bot_config,
    essential_rule,
    mr,
    mr_manager,
    mr_state,
    project,
    project_manager,
)


class TestEssentialRule:
    def test_initial_comment(self, essential_rule, mr, mr_manager):
        for _ in range(2):  # State must not change after any number of rule executions.
            assert not essential_rule.execute(mr_manager)

            emojis = mr.awardemojis.list()
            assert any(e for e in emojis if e.name == Emoji.WATCHING), (
                "Has watch emoji.")

            comments = mr.mock_comments()
            assert len(comments) == 2, f"Got comments: {comments}"
            assert any(c for c in comments if f":{Emoji.INITIAL}:" in c), (
                f"Last comment: {mr.mock_comments()[0]}.")

    @pytest.mark.parametrize("mr_state", [
        {"commits_list": []}
    ])
    def test_wait_commits(self, essential_rule, mr, mr_manager):
        for _ in range(2):  # State must not change after any number of rule executions.
            assert not essential_rule.execute(mr_manager)

            emojis = mr.awardemojis.list()
            assert any(e for e in emojis if e.name == Emoji.WAIT), (
                "Has wait emoji.")

            comments = mr.mock_comments()
            assert len(comments) == 1, f"Got comments: {comments}"
            assert "Waiting for commits" in comments[-1], (f"Last comment: {comments[-1]}.")

    @pytest.mark.parametrize("mr_state", [
        {
            "needed_approvers_number": 1,
            "pipelines_list": [
                (DEFAULT_COMMIT["sha"], "running")]
        }
    ])
    def test_wait_approvals(self, essential_rule, mr, mr_manager):
        for _ in range(2):  # State must not change after any number of rule executions.
            assert not essential_rule.execute(mr_manager)

            emojis = mr.awardemojis.list()
            assert any(e for e in emojis if e.name == Emoji.WAIT), (
                "Has wait emoji.")

            comments = mr.mock_comments()
            assert len(comments) == 2, f"Got comments: {comments}"
            assert "Waiting for approvals" in comments[-1], (f"Last comment: {comments[-1]}.")

    @pytest.mark.parametrize("mr_state", [
        {
            "needed_approvers_number": 0,
            "pipelines_list": [
                (DEFAULT_COMMIT["sha"], "running")]
        }
    ])
    def test_wait_pipelines(self, essential_rule, mr, mr_manager):
        for _ in range(2):  # State must not change after any number of rule executions.
            assert not essential_rule.execute(mr_manager)

            emojis = mr.awardemojis.list()
            assert any(e for e in emojis if e.name == Emoji.WAIT), (
                "Has wait emoji.")

            comments = mr.mock_comments()
            assert len(comments) == 2, f"Got comments: {comments}"
            assert "Waiting for pipeline" in comments[-1], (f"Last comment: {comments[-1]}.")

    @pytest.mark.parametrize("mr_state", [
        # Pipeline started ignoring insufficient approvers number because there were no pipeline
        # runs at all.
        {},
        # First pipeline started even if there are non-resolved discussions
        {"blocking_discussions_resolved": False},
        # Pipeline started if fail was in previous commit, in new commit nothing has changed
        # (rebase) and otherwise MR is ready to merge (no unresolved discussions and enough
        # approvals)
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {"sha": "22", "message": DEFAULT_COMMIT["message"]},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("22", "failed"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Pipeline started if fail was in previous commit, in new commit commit message changed
        # (amend) and otherwise MR is ready to merge (no unresolved discussions and enough
        # approvals)
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {"sha": "23", "message": "old_message"},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("23", "failed"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Pipeline started if fail was in previous commit, in new commit commit changes were
        # introduced and otherwise MR is ready to merge (no unresolved discussions and enough
        # approvals)
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {
                    "sha": "24",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "old diff"}],
                },
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("24", "failed"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Pipeline started if success was in previous commit, in new commit commit changes were
        # introduced and otherwise MR is ready to merge (no unresolved discussions and enough
        # approvals)
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {
                    "sha": "26",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "old diff"}],
                },
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("26", "success"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Pipeline started if previous commit pipeline is still running, in new commit changes were
        # introduced and otherwise MR is ready to merge (no unresolved discussions and enough
        # approvals)
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {
                    "sha": "28",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "old diff"}],
                },
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("28", "running"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Diff changed.
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {
                    "sha": f"{DEFAULT_COMMIT['sha']}0",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "@@ -1,1 +1,1 @@\n- Old string\n+ Newer string"}],
                },
                {
                    "sha": f"{DEFAULT_COMMIT['sha']}1",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "@@ -4,1 +4,1 @@\n- Old string\n+ New string"}],
                },
            ],
            "pipelines_list": [
                (f"{DEFAULT_COMMIT['sha']}0", "success"),
                (f"{DEFAULT_COMMIT['sha']}1", "manual"),
            ],
        },
    ])
    def test_run_pipeline(self, essential_rule, mr, mr_manager):
        if current_sha_pipelines := [p for p in mr.mock_pipelines() if p["sha"] == mr.sha]:
            last_pipeline_status = current_sha_pipelines[0]["status"]
        else:
            last_pipeline_status = None
        is_pipeline_creation_requested = any(
            e for e in mr.emojis_list if e == Emoji.PIPELINE)
        initial_pipelines_number = len(mr.mock_pipelines())
        expected_comments_count = 2 if mr.blocking_discussions_resolved else 3

        for _ in range(2):  # State must not change after any number of rule executions.
            assert not essential_rule.execute(mr_manager)

            assert not mr.work_in_progress

            comments = mr.mock_comments()
            assert len(comments) == expected_comments_count, f"Got comments: {comments}"
            assert f":{Emoji.PIPELINE}:" in comments[-1], (
                f"Last comment: {comments[-1]}.")

            pipelines = mr.mock_pipelines()
            if is_pipeline_creation_requested:
                if last_pipeline_status == "manual":
                    assert len(pipelines) == initial_pipelines_number, (
                        "Don't create new pipeline if merge request has one ready to start.")
                else:
                    assert len(pipelines) == initial_pipelines_number + 1, (
                        "Create new pipeline if requested.")
            assert pipelines[0]["status"] == "running", f"Got pipelines: {pipelines}"

            emojis = mr.awardemojis.list()
            assert not any(e for e in emojis if e.name == Emoji.PIPELINE), (
                "No pipeline start emoji.")

    @pytest.mark.parametrize("mr_state", [
        # Don't run pipeline if there are no commits
        {
            "needed_approvers_number": 0,
            "commits_list": []
        },
        # Don't run pipeline if work in progress
        {
            "needed_approvers_number": 0,
            "work_in_progress": True,
        },
        # Don't run pipeline if has conflicts
        {
            "needed_approvers_number": 0,
            "has_conflicts": True
        },
        # Don't run pipeline if there are not enough approvers and pipeline ran at lease once
        {
            "needed_approvers_number": 1,
            "commits_list": [
                {"sha": "22", "message": DEFAULT_COMMIT["message"]},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("22", "failed"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Don't run pipeline if pipeline is already running and nothing has changed
        {
            "needed_approvers_number": 0,
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "running")]
        },
        # Don't run pipeline if previous pipeline failed and nothing has changed
        {
            "needed_approvers_number": 0,
            "pipelines_list": [
                (DEFAULT_COMMIT["sha"], "failed"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Don't run pipeline if previous pipeline succeeded and nothing has changed
        {
            "needed_approvers_number": 0,
            "pipelines_list": [
                (DEFAULT_COMMIT["sha"], "success"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Don't run pipeline if pipeline is already running and MR was rebased
        # threads
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {"sha": "22", "message": DEFAULT_COMMIT["message"]},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("22", "running"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Don't run pipeline if previous pipeline failed, MR was rebased and there are unresolved
        # threads
        {
            "needed_approvers_number": 0,
            "blocking_discussions_resolved": False,
            "commits_list": [
                {"sha": "22", "message": DEFAULT_COMMIT["message"]},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("22", "failed"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # Don't run pipeline if previous pipeline succeeded and MR was rebased
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {"sha": "22", "message": DEFAULT_COMMIT["message"]},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("22", "success"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
        # User-requested pipeline not started if previous pipeline ran for the same sha
        {
            "emojis_list": [Emoji.PIPELINE],
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "failed")]
        },
        # Only line numbers changed in the diff.
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {
                    "sha": f"{DEFAULT_COMMIT['sha']}2",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "@@ -1,1 +1,1 @@\n- Old string\n+ New string"}],
                },
                {
                    "sha": f"{DEFAULT_COMMIT['sha']}3",
                    "message": DEFAULT_COMMIT["message"],
                    "diffs": [{"diff": "@@ -4,1 +4,1 @@\n- Old string\n+ New string"}],
                },
            ],
            "pipelines_list": [
                (f"{DEFAULT_COMMIT['sha']}2", "success"),
                (f"{DEFAULT_COMMIT['sha']}3", "manual"),
            ],
        },
        # Pipeline does not start if success was in the previous commit, and only the commit
        # message was changed in the new commit.
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {"sha": "25", "message": "old_message"},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("25", "success"),
                (DEFAULT_COMMIT["sha"], "manual")]
        },
    ])
    def test_norun_pipeline(self, essential_rule, mr, mr_manager):
        initial_pipelines_number = len(mr.mock_pipelines())
        if mr.sha:
            last_pipeline_status = next(
                p for p in mr.mock_pipelines() if p["sha"] == mr.sha)["status"]

        for _ in range(2):  # State must not change after any number of rule executions.
            essential_rule.execute(mr_manager)

            pipelines = mr.mock_pipelines()
            assert len(pipelines) == initial_pipelines_number
            if mr.sha and last_pipeline_status != "running":
                assert pipelines[0]["status"] != "running", f"Got pipelines: {pipelines}"

            comments = mr.mock_comments()
            assert not any(
                c for c in comments if f"# :{Emoji.PIPELINE}:" in c), (
                f"Got comments: {comments}")

    @pytest.mark.parametrize(("mr_state", "expected_result", "expected_comment"), [
        # Has conflicts.
        ({
            "needed_approvers_number": 0,
            "has_conflicts": True
        }, EssentialRule.ExecutionResult.has_conflicts, "Do a manual rebase"),
        # Has unresolved threads, and the pipeline has succeeded.
        ({
            "needed_approvers_number": 0,
            "blocking_discussions_resolved": False,
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "success")]
        }, EssentialRule.ExecutionResult.unresolved_threads, "Resolve all the discussions"),
        # Has unresolved threads, and the pipeline has failed.
        ({
            "needed_approvers_number": 0,
            "blocking_discussions_resolved": False,
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "failed")]
        }, EssentialRule.ExecutionResult.unresolved_threads, "Resolve all the discussions"),
        # No unresolved threads, pipeline has failed, and no new commits.
        ({
            "needed_approvers_number": 0,
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "failed")]
        }, EssentialRule.ExecutionResult.pipeline_failed, "You may rebase or run a new pipeline")
    ])
    def test_comment_check_failure(
            self, essential_rule, mr, mr_manager, expected_result, expected_comment):

        assert essential_rule.execute(mr_manager) == expected_result

        assert not mr.work_in_progress

        comments = mr.mock_comments()
        assert comments[-1].startswith(
            f"### :{Emoji.CHECK_FAIL_EXPLANATION}:"), f"Got comments: {comments}"
        assert expected_comment in comments[-1], f"Got comment: {comments[-1]}"

        assert essential_rule.execute(mr_manager) in [
            EssentialRule.ExecutionResult.work_in_progress, expected_result]

    @pytest.mark.parametrize("mr_state", [
        # INFRA-636: Old successful pipeline exists, but a newer "created" pipeline is pending.
        # The essential rule should see the "created" pipeline as running and wait.
        {
            "needed_approvers_number": 0,
            "commits_list": [
                {"sha": "old_sha", "message": DEFAULT_COMMIT["message"]},
                DEFAULT_COMMIT],
            "pipelines_list": [
                ("old_sha", "success"),
                (DEFAULT_COMMIT["sha"], "created")]
        },
    ])
    def test_created_pipeline_blocks_then_allows_after_success(
            self, essential_rule, mr, mr_manager, project):
        """A 'created' pipeline blocks merge; once it succeeds, merge proceeds (INFRA-636)."""
        # Phase 1: pipeline is "created" → essential rule blocks
        assert not essential_rule.execute(mr_manager)

        emojis = mr.awardemojis.list()
        assert any(e for e in emojis if e.name == Emoji.WAIT)

        comments = mr.mock_comments()
        assert any("Waiting for pipeline" in c for c in comments)

        # Phase 2: pipeline transitions to "success"
        pipeline_mock = project.pipelines.get(1)  # ID 1 = the "created" pipeline
        assert pipeline_mock.sha == DEFAULT_COMMIT["sha"]
        pipeline_mock.status = "success"

        # Create a fresh MergeRequestManager (resets LRU cache, simulates next event handling)
        fresh_mr_manager = MergeRequestManager(MergeRequest(mr, BOT_USERNAME))

        # Now essential rule should pass
        assert essential_rule.execute(fresh_mr_manager)

    @pytest.mark.parametrize("mr_state", [{
        "needed_approvers_number": 0,
        "pipelines_list": [(DEFAULT_COMMIT["sha"], "running")],
    }])
    @pytest.mark.parametrize("new_status", ["manual", "canceled"])
    def test_pipeline_status_changed_after_the_list_read(
            self, essential_rule, mr_manager, project, monkeypatch, new_status):
        """A running pipeline that becomes manual or canceled between two reads is not an error."""
        read_pipeline = project.pipelines.get

        def read_pipeline_after_status_change(pipeline_id, **kwargs):
            pipeline = read_pipeline(pipeline_id, **kwargs)
            pipeline.status = new_status
            return pipeline

        monkeypatch.setattr(project.pipelines, "get", read_pipeline_after_status_change)

        assert essential_rule.execute(mr_manager) == (
            EssentialRule.ExecutionResult.pipeline_status_changed)

    @pytest.mark.parametrize("mr_state", [
        # Good MR linked to a good Jira Project.
        {
            "emojis_list": [Emoji.WATCHING],
            "needed_approvers_number": 2,
            "approvers_list": ["user1", "user2"],
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "success")],
        },
        # Good MR linked to one good and one bad Jira Project.
        {
            "title": "NXLIB-666, UNKNOWN-666: Test mr",
            "emojis_list": [Emoji.WATCHING],
            "needed_approvers_number": 2,
            "approvers_list": ["user1", "user2"],
            "pipelines_list": [(DEFAULT_COMMIT["sha"], "success")],
            "commits_list": [
                {
                    "sha": DEFAULT_COMMIT["sha"],
                    "message": "NXLIB-666, UNKNOWN-666: Commit for test mr",
                },
            ],
        },
    ])
    def test_merge_allowed(self, essential_rule, mr, mr_manager):
        for _ in range(2):
            assert essential_rule.execute(mr_manager)
