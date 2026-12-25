## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import queue
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Set, cast

import automation_tools.checkers.config
import pytest
import robocat.gitlab
from automation_tools.checkers.config import AllowedVersionSet
from automation_tools.jira import JiraAccessor
from automation_tools.tests.fixtures import jira, repo_accessor
from automation_tools.tests.gitlab_constants import (
    BOT_USERID,
    BOT_USERNAME,
    DEFAULT_APIDOC_APPROVE_RULESET,
    DEFAULT_APPROVE_RULESET,
    DEFAULT_CODEOWNER_APPROVE_RULESET,
)
from automation_tools.tests.mocks.merge_request import MergeRequestMock
from automation_tools.tests.mocks.pipeline import PipelineMock
from automation_tools.tests.mocks.project import ProjectMock
from automation_tools.utils import parse_config_file
from robocat.app import Bot
from robocat.config import ApproveRulesetConfig, Config
from robocat.merge_request import MergeRequest
from robocat.merge_request_manager import MergeRequestManager
from robocat.project_manager import ProjectManager
from robocat.rule.commit_message_check_rule import CommitMessageCheckRule
from robocat.rule.essential_rule import EssentialRule
from robocat.rule.follow_up_rule import FollowUpRule
from robocat.rule.jira_status_rule import JiraStatusRule
from robocat.rule.job_status_check_rule import JobStatusCheckRule
from robocat.rule.nx_submodule_check_rule import NxSubmoduleCheckRule
from robocat.rule.post_processing_rule import PostProcessingRule
from robocat.rule.workflow_check_rule import WorkflowCheckRule


@pytest.fixture
def mr_state():
    return {}


@pytest.fixture
def open_source_approve_ruleset():
    return DEFAULT_APPROVE_RULESET


@pytest.fixture
def apidoc_approve_ruleset():
    return DEFAULT_APIDOC_APPROVE_RULESET


@pytest.fixture
def code_owner_approve_ruleset():
    return DEFAULT_CODEOWNER_APPROVE_RULESET


@pytest.fixture
def project(mr_state, monkeypatch):
    project = ProjectMock()
    # create merge request mock object bonded to "project".
    mr = MergeRequestMock(project=project, **mr_state)

    def create_pipeline(_, *__, **___):
        new_pipeline_id = len(project.pipelines.list())
        pipeline = PipelineMock(
            project=project, id=new_pipeline_id, sha=cast(str, mr.sha), status="manual")
        project.pipelines.add_mock_pipeline(pipeline)

    monkeypatch.setattr(robocat.gitlab.Gitlab, "create_detached_pipeline", create_pipeline)
    return project


@pytest.fixture
def mr(project):
    first_mr_id = list(project.mergerequests.list())[0].iid
    return project.mergerequests.get(first_mr_id)


@pytest.fixture
def bot_config():
    return Config(
        **parse_config_file(
            Path(__file__).parents[4].resolve() / "bots/robocat/config_template.yaml"))


@pytest.fixture
def mr_manager(project):
    first_mr_id = list(project.mergerequests.list())[0].iid
    mr = project.mergerequests.get(first_mr_id)
    return MergeRequestManager(MergeRequest(mr, BOT_USERNAME))


@pytest.fixture
def project_manager(project, repo_accessor):
    return ProjectManager(project, BOT_USERNAME, repo=repo_accessor)


@pytest.fixture
def essential_rule(bot_config, project_manager):
    return EssentialRule(bot_config, project_manager, cast(JiraAccessor, None))


@pytest.fixture
def nx_submodule_check_rule(bot_config, project_manager):
    return NxSubmoduleCheckRule(bot_config, project_manager, cast(JiraAccessor, None))


@pytest.fixture
def job_status_rule(
    bot_config: Config,
    project_manager,
    open_source_approve_ruleset,
    apidoc_approve_ruleset,
    code_owner_approve_ruleset
):
    rule = bot_config.job_status_check_rule
    assert rule is not None and rule.apidoc is not None
    assert rule.code_owner_approval is not None
    rule.open_source.approve_ruleset = ApproveRulesetConfig(**open_source_approve_ruleset)
    rule.apidoc.approve_ruleset = ApproveRulesetConfig(**apidoc_approve_ruleset)
    rule.code_owner_approval.approve_ruleset = ApproveRulesetConfig(**code_owner_approve_ruleset)
    return JobStatusCheckRule(bot_config, project_manager, cast(JiraAccessor, None))


@pytest.fixture
def commit_message_rule(bot_config: Config, project_manager):
    config = ApproveRulesetConfig(**DEFAULT_APPROVE_RULESET)
    assert bot_config.job_status_check_rule is not None
    bot_config.job_status_check_rule.open_source.approve_ruleset = config
    return CommitMessageCheckRule(bot_config, project_manager, cast(JiraAccessor, None))


@pytest.fixture
def workflow_rule(bot_config, project, project_manager, jira, monkeypatch):
    monkeypatch.setattr(
        automation_tools.checkers.config,
        "ALLOWED_VERSIONS_SETS",
        {
            "VMS": [
                AllowedVersionSet(
                    {'5.0', '5.0_patch', '5.1', '5.1_patch', 'master'},
                    "Technical issue"
                ),
                AllowedVersionSet(
                    {'5.0_patch', '5.1', '5.1_patch', 'master'},
                    "Old patch support"
                ),
                AllowedVersionSet(
                    {'5.1', '5.1_patch', 'master'},
                    "Current release support"
                ),
                AllowedVersionSet(
                    {'5.1_patch', 'master'},
                    "Current patch support"
                ),
                AllowedVersionSet(
                    {'master'},
                    "Next release development"
                ),
                AllowedVersionSet(
                    {'Future'},
                    "Postponed for the future releases"
                )
            ],
            "MOBILE": [
                AllowedVersionSet(
                    {'23.1', '22.5', 'master'},
                    "Technical issue"
                ),
                AllowedVersionSet(
                    {'23.1', 'master'},
                    "Current release support"
                ),
                AllowedVersionSet(
                    {'master'},
                    "Next release development"
                ),
                AllowedVersionSet(
                    {'Future'},
                    "Postponed for the future releases"
                )
            ],
        })
    return WorkflowCheckRule(bot_config, project_manager, jira)


@pytest.fixture
def follow_up_rule(bot_config, project, project_manager, jira, monkeypatch):
    rule = FollowUpRule(bot_config, project_manager, jira)

    def return_gitlab_object(*_, private_token):
        gitlab = project.manager.gitlab
        gitlab.set_private_token(private_token)
        return gitlab

    monkeypatch.setattr(robocat.gitlab.gitlab, "Gitlab", return_gitlab_object)
    monkeypatch.setenv("BOT_NAME", "Robocat")

    return rule


@pytest.fixture
def post_processing_rule(bot_config, project_manager, jira, monkeypatch):
    monkeypatch.setenv("BOT_NAME", "Robocat")
    return PostProcessingRule(bot_config, project_manager, jira)


@pytest.fixture
def jira_status_rule(bot_config, project_manager, jira):
    return JiraStatusRule(bot_config, project_manager, jira)


@pytest.fixture
def bot(
        commit_message_rule,
        essential_rule,
        nx_submodule_check_rule,
        job_status_rule,
        follow_up_rule,
        workflow_rule,
        post_processing_rule,
        repo_accessor,
        project,
        jira,
        bot_config,
        monkeypatch):
    def bot_init(bot):
        bot._rules = {
            "commit_message": commit_message_rule,
            "essential": essential_rule,
            "nx_submodule": nx_submodule_check_rule,
            "job_status": job_status_rule,
            "follow_up": follow_up_rule,
            "workflow": workflow_rule,
            "post_processing": post_processing_rule,
        }
        bot._username = BOT_USERNAME
        bot._user_id = BOT_USERID
        bot._repo = repo_accessor
        bot._project_manager = ProjectManager(project, bot._username, repo=bot._repo)
        bot._jira = jira
        bot._polling = False
        bot._mr_queue = queue.PriorityQueue()
        bot._merge_requests_waiting_for_jira = set()
        bot._auto_assign_since = None
        bot.config = bot_config

    monkeypatch.setattr(Bot, "__init__", bot_init)
    monkeypatch.setenv("BOT_NAME", "Robocat")

    return cast(Any, Bot)()
