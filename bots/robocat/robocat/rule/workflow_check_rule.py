## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import logging
import re
from dataclasses import dataclass
from enum import Enum

import automation_tools.checkers.config as automation_config
from automation_tools.jira import GitlabBranchDescriptor, JiraAccessor, JiraIssue
from automation_tools.jira_helpers import JIRA_STATUS_PROGRESS, JIRA_STATUS_REVIEW

from robocat.comments import Comment, Message
from robocat.config import Config
from robocat.merge_request_manager import MergeRequestManager
from robocat.project_manager import ProjectManager
from robocat.rule.base_rule import BaseRule, RuleExecutionResultClass
from robocat.rule.helpers.stateful_checker_helpers import (
    StoredCheckResults,
    open_problem_lines,
)

logger = logging.getLogger(__name__)

MAX_DESCRIPTION_LENGTH = 10000  # Characters of the MR description (AUT-282).


@dataclass
class IssueBranchInfo:
    key: str
    branches: set[GitlabBranchDescriptor]
    fixVersions: list[str]


ProjectIssueBranchInfo = dict[str, IssueBranchInfo]


class WorkflowStoredCheckResults(StoredCheckResults):
    MESSAGE_IDS = {
        Comment.WorkflowOk,
        Comment.WorkflowBadFixVersions,
        Comment.WorkflowBadTargetBranch,
        Comment.WorkflowDifferentCommitMessage,
        Comment.WorkflowDifferentJiraIssueSets,
        Comment.WorkflowInconsistentFixVersions,
        Comment.WorkflowNoJiraIssueInCommitMessage,
        Comment.WorkflowNoJiraIssueInMr,
        Comment.WorkflowParenthesesNotAllowed,
        Comment.WorkflowDescriptionTooLong,
        Comment.InconsistentAssigneesInJiraAndGitlab,
        Comment.UnassignedJiraIssue,
        Comment.SuspiciousJiraIssueStatus,
        Comment.FailedCheckForNoSupportedProject,
    }
    OK_MESSAGE_IDS = {Comment.WorkflowOk}


class WorkflowCheckRuleExecutionResultClass(RuleExecutionResultClass, Enum):
    # Members are created by `create()`.
    bad_project_list: "WorkflowCheckRuleExecutionResultClass"
    rule_execution_successful: "WorkflowCheckRuleExecutionResultClass"
    jira_issue_problems: "WorkflowCheckRuleExecutionResultClass"
    heuristic_warnings: "WorkflowCheckRuleExecutionResultClass"
    inconsistent_descriptions: "WorkflowCheckRuleExecutionResultClass"
    not_applicable: "WorkflowCheckRuleExecutionResultClass"

    def __bool__(self):
        return self in [
            self.rule_execution_successful,
            self.heuristic_warnings,
            self.merged,
            self.not_applicable,
            self.filtered_out,
        ]


class WorkflowCheckRule(BaseRule):
    identifier = "workflow"

    ExecutionResult = WorkflowCheckRuleExecutionResultClass.create(
        "WorkflowCheckRuleExecutionResult", {
            "bad_project_list": "Merge Request does not belong to any supported Jira Project",
            "rule_execution_successful": (
                "The Jira Issues (fix versions, target branch) and the MR title, description "
                "and commits follow the workflow rules"),
            "jira_issue_problems": (
                'The Jira Issues have problems: see the "Jira workflow check failed" thread'),
            "heuristic_warnings": "Possible workflow problems",
            "inconsistent_descriptions": (
                'The MR title, description or commits do not comply with the rules: see the '
                '"Merge request title/description does not comply with the rules" thread'),
            "not_applicable": "Only Issues concerning other Projects are mentioned in the MR",
        })

    def __init__(self, config: Config, project_manager: ProjectManager, jira: JiraAccessor):
        super().__init__(config, project_manager, jira)
        self._jira_issue_cache: dict[str, JiraIssue] = {}
        self._project_keys: list[str] = (
            list(self.config.jira.project_mapping.keys())
            if self.config.jira.project_mapping
            else (self.config.jira.project_keys or []))

    def explain_failure(self, mr_manager: MergeRequestManager) -> list[str]:
        """The unresolved problem threads of the check, with links."""
        return open_problem_lines(mr_manager, WorkflowStoredCheckResults)

    def _execute(self, mr_manager: MergeRequestManager) -> RuleExecutionResultClass:
        logger.debug(f"Executing Jira Issue check rule with {mr_manager}...")

        def _project_from_key(issue_key: str):
            project_name, *_ = issue_key.partition("-")
            return project_name

        self._jira_issue_cache = {}

        mr_data = mr_manager.data
        preliminary_check_result = self.preliminary_check_result(mr_data)
        if preliminary_check_result != self.ExecutionResult.preliminary_check_passed:
            return preliminary_check_result

        belongs_to_supported_projects = any([
            True for k in mr_manager.data.issue_keys
            if _project_from_key(k) in self._project_keys])
        if not belongs_to_supported_projects:
            related_project_problems = [
                Message(
                    id=Comment.FailedCheckForNoSupportedProject,
                    params={"jira_projects_list": '"{}"'.format('", "'.join(self._project_keys))}),
            ]
            self._update_workflow_problems_info(
                mr_manager=mr_manager, problems=related_project_problems, is_blocker=True)
            return self.ExecutionResult.bad_project_list

        if mr_manager.data.issue_keys and self._foreign_issues_only(mr_manager):
            return self.ExecutionResult.not_applicable

        previous_check_state = WorkflowStoredCheckResults(mr_manager)

        if jira_issue_errors := self._get_jira_issue_errors(mr_manager):
            self._update_workflow_problems_info(
                mr_manager=mr_manager, problems=jira_issue_errors, is_blocker=True)
            return self.ExecutionResult.jira_issue_problems

        if error := self._get_mr_description_error(mr_manager):
            self._update_workflow_problems_info(
                mr_manager=mr_manager, problems=[error], is_blocker=True)
            return self.ExecutionResult.inconsistent_descriptions

        if heuristic_warnings := self._get_heuristic_warnings(mr_manager):
            self._update_workflow_problems_info(
                mr_manager=mr_manager, problems=heuristic_warnings, is_blocker=False)
            return self.ExecutionResult.heuristic_warnings

        if previous_check_state.was_never_checked() or previous_check_state.has_errors():
            # This is the first check or we detected errors during the previous checks but not now.
            # Create "good to go" comment.
            error_notes = WorkflowStoredCheckResults(mr_manager).get_error_notes(
                unresolved_only=True)
            mr_manager.ensure_no_workflow_errors(error_notes)

        return self.ExecutionResult.rule_execution_successful

    def _foreign_issues_only(self, mr_manager: MergeRequestManager) -> bool:
        jira_projects = {
            self._get_jira_issue_using_cache(k).project
            for k in self._exclude_ignored_issues(mr_manager.data.issue_keys)}
        project_mapping = self.config.jira.project_mapping or {}

        return all(
            False
            for project in jira_projects
            if project_mapping.get(project) == self.project_manager.data.path)

    def _update_workflow_problems_info(
            self, mr_manager: MergeRequestManager, problems: list[Message], is_blocker: bool):
        stored_info = WorkflowStoredCheckResults(mr_manager)
        stored_errors_by_id = stored_info.get_errors(unresolved_only=True)
        for problem in problems:
            # Re-create discussions for the problems that still present but marked as resolved,
            # except for the ones with the "suspicious" status, which are not blockers.
            if problem.id in stored_errors_by_id:
                continue  # Error is already reported and the discussion is not resolved.
            has_reported_suspicious_jira_status = (
                problem.id == Comment.SuspiciousJiraIssueStatus
                and stored_info.has_reported_problem(Comment.SuspiciousJiraIssueStatus))
            has_reported_inconsistent_assignees = (
                problem.id == Comment.InconsistentAssigneesInJiraAndGitlab
                and stored_info.has_reported_problem(
                    Comment.InconsistentAssigneesInJiraAndGitlab))
            has_reported_unassigned_jira_issue = (
                problem.id == Comment.UnassignedJiraIssue
                and stored_info.has_reported_problem(Comment.UnassignedJiraIssue))
            if (has_reported_suspicious_jira_status
                    or has_reported_inconsistent_assignees
                    or has_reported_unassigned_jira_issue):
                continue  # Do not re-create discussion for the non-blockers.
            mr_manager.add_workflow_problem_info(problem=problem, is_blocker=is_blocker)

    def _get_jira_issue_errors(self, mr_manager: MergeRequestManager) -> list[Message]:
        jira_issue_errors = []

        if not mr_manager.data.issue_keys:
            logger.warning(
                f"{mr_manager}: Can't detect attached Jira Issue for the Merge Request.")
            jira_issue_errors = [Message(id=Comment.WorkflowNoJiraIssueInMr)]

        # Iterate over all the Issues mentioned in the MR, except for the ones marked by
        # "hide_from_police" label. Note that Issues can belong to different Projects.
        jira_issue_branches_by_projects = {}
        for issue_key in self._exclude_ignored_issues(mr_manager.data.issue_keys):
            issue = self._get_jira_issue_using_cache(str(issue_key))
            jira_issue_errors += self._check_jira_issue_for_errors(
                issue=issue,
                mr_manager=mr_manager,
                jira_issue_branches_by_projects=jira_issue_branches_by_projects)

        return jira_issue_errors

    def _check_jira_issue_for_errors(
            self,
            issue: JiraIssue,
            mr_manager: MergeRequestManager,
            jira_issue_branches_by_projects: ProjectIssueBranchInfo) -> list[Message]:
        result = []

        result += self._check_jira_issue_for_bad_version_set(issue)
        result += self._check_jira_issue_for_inconsistent_branches(
            issue=issue, jira_issue_branches_by_projects=jira_issue_branches_by_projects)
        result += self._check_jira_issue_for_bad_target_branch(
            issue=issue,
            mr_manager=mr_manager,
            jira_issue_branches_by_projects=jira_issue_branches_by_projects)

        return result

    def _check_jira_issue_for_bad_version_set(self, issue: JiraIssue) -> list[Message]:
        result = []

        if issue.has_label(automation_config.VERSION_SPECIFIC_LABEL):
            logger.debug("Issue has version_specific label, ignore it")
            return result

        if issue.project not in automation_config.ALLOWED_VERSIONS_SETS:
            logger.debug(
                f"Issue project {issue.project} is not in the allowed version sets "
                f"{automation_config.ALLOWED_VERSIONS_SETS}, ignore it.")
            return result

        allowed_version_sets = [set(x.versions)
                                for x in automation_config.ALLOWED_VERSIONS_SETS[issue.project]]
        version_set = set(issue.versions_to_branches_map.keys())
        if version_set in allowed_version_sets:
            logger.debug(
                f"Issue version set {sorted(version_set)!r} is in the allowed version sets "
                f"{allowed_version_sets}, ignore it.")
            return result

        version_error_string = (
            f"Version set {sorted(version_set)!r} is not allowed for the project {issue.project}. "
            + "Allowed versions sets are:"
            + '\n'
            + '\n'.join(["- " + str(x)
                         for x in automation_config.ALLOWED_VERSIONS_SETS[issue.project]]))

        result.append(Message(
            id=Comment.WorkflowBadFixVersions,
            params={"issue_key": str(issue), "version_error_string": version_error_string}))

        return result

    def _check_jira_issue_for_inconsistent_branches(
            self, issue: JiraIssue,
            jira_issue_branches_by_projects: ProjectIssueBranchInfo) -> list[Message]:
        result = []

        current_project_path = self.project_manager.data.path
        branches = {
            GitlabBranchDescriptor(branch_name=b.branch_name, project_path=current_project_path)
            for b in issue.branches()
            if b.project_path in (None, current_project_path)}

        first_found_issue_data = jira_issue_branches_by_projects.setdefault(
            issue.project,
            IssueBranchInfo(key=str(issue), branches=branches, fixVersions=issue.fixVersions))

        # Check that all the Issues belonging to one project have the same "fixVersions".
        if first_found_issue_data.branches != branches:
            parameters = {
                "current_issue_key": str(issue),
                "first_found_issue_key": first_found_issue_data.key,
                "current_issue_versions": issue.fixVersions,
                "first_found_issue_versions": first_found_issue_data.fixVersions,
            }
            result.append(
                Message(id=Comment.WorkflowInconsistentFixVersions, params=parameters))

        return result

    def _check_jira_issue_for_bad_target_branch(
            self,
            issue: JiraIssue,
            mr_manager: MergeRequestManager,
            jira_issue_branches_by_projects: ProjectIssueBranchInfo) -> list[Message]:
        result = []

        first_found_issue_data = jira_issue_branches_by_projects[issue.project]

        # Check that the target branch corresponds to one of the versions from "fixVersions" field
        # once for every Project. If no "fixVersions" are set, the check is skipped.
        target_branch_description = GitlabBranchDescriptor(
            branch_name=mr_manager.data.target_branch, project_path=self.project_manager.data.path)
        if (bool(issue.fixVersions)
                and first_found_issue_data.key == str(issue)
                and target_branch_description not in first_found_issue_data.branches):
            logger.debug(
                f"Target branch is {mr_manager.data.target_branch!r}, branches extracted from "
                f"fixVerions are {first_found_issue_data.branches!r}, fixVersions are "
                f"{first_found_issue_data.fixVersions!r}")
            parameters = {"issue_key": str(issue), "target_branch": mr_manager.data.target_branch}
            result.append(
                Message(id=Comment.WorkflowBadTargetBranch, params=parameters))

        return result

    def _get_jira_issue_using_cache(self, key: str) -> JiraIssue:
        if key not in self._jira_issue_cache:
            self._jira_issue_cache[key] = self.jira.get_issue(key)
        return self._jira_issue_cache[key]

    def _get_mr_description_error(self, mr_manager: MergeRequestManager) -> Message | None:
        mr_data = mr_manager.data
        if len(mr_data.description) > MAX_DESCRIPTION_LENGTH:
            return Message(id=Comment.WorkflowDescriptionTooLong, params={
                "description_length": len(mr_data.description),
                "max_description_length": MAX_DESCRIPTION_LENGTH})

        commits_data = mr_manager.get_commits_data()

        if not mr_data.squash:
            actual_commit_issue_keys = self._exclude_ignored_issues(
                list({k for keys in commits_data.issue_keys for k in keys}))
            actual_issue_keys = self._exclude_ignored_issues(mr_data.issue_keys)
            if not set(actual_issue_keys).issubset(set(actual_commit_issue_keys)):
                parameters = {
                    "actual_issue_keys": actual_issue_keys,
                    "actual_commit_issue_keys": actual_commit_issue_keys,
                }
                return Message(id=Comment.WorkflowDifferentJiraIssueSets, params=parameters)

        if not (mr_manager.is_follow_up() or mr_data.squash or len(commits_data.messages) > 1):
            expected_commit_message = f"{mr_data.title}\n\n{mr_data.description}".strip()
            if commits_data.messages[0].strip() != expected_commit_message:
                parameters = {
                    "expected_commit_message": expected_commit_message,
                    "first_commit_message": commits_data.messages[0].strip(),
                }
                return Message(id=Comment.WorkflowDifferentCommitMessage, params=parameters)

        if mr_manager.is_follow_up() and mr_data.squash:
            if re.match(r'^(?:.+?\:)?\s*\(.+\)', mr_data.title):
                return Message(id=Comment.WorkflowParenthesesNotAllowed)

        if not mr_data.squash:
            if any([True for keys in commits_data.issue_keys if not keys]):
                return Message(id=Comment.WorkflowNoJiraIssueInCommitMessage)

        return None

    def _exclude_ignored_issues(self, issue_keys: list[str]) -> list[str]:
        result = []
        for key in issue_keys:
            issue = self._get_jira_issue_using_cache(key)
            if issue.has_label(automation_config.IGNORE_LABEL):
                continue

            result.append(key)

        return result

    def _get_heuristic_warnings(self, mr_manager: MergeRequestManager) -> list[Message]:
        result = []

        mr_data = mr_manager.data
        # Here we check all the MR Issues, including the ones labeld as ignored.
        for issue_key in mr_data.issue_keys:
            issue = self._get_jira_issue_using_cache(issue_key)
            if issue.assignee is None:
                parameters = {"issue_key": issue_key}
                result.append(Message(
                    id=Comment.UnassignedJiraIssue, params=parameters))
            elif issue.assignee.name != mr_data.author.name:
                parameters = {
                    "issue_key": issue_key,
                    "jira_assignee": issue.assignee.name,
                    "mr_assignee": mr_data.author.name,
                }
                result.append(Message(
                    id=Comment.InconsistentAssigneesInJiraAndGitlab, params=parameters))

            if issue.status not in [JIRA_STATUS_PROGRESS, JIRA_STATUS_REVIEW]:
                parameters = {"issue_key": issue_key, "issue_status": issue.raw_status}
                result.append(Message(
                    id=Comment.SuspiciousJiraIssueStatus, params=parameters))

        return result
