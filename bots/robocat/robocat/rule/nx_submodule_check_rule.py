## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import logging
from dataclasses import asdict
from enum import Enum
from typing import Set

from automation_tools.jira import JiraAccessor

import robocat.comments
from robocat.comments import Comment
from robocat.config import Config
from robocat.merge_request_manager import MergeRequestManager
from robocat.project_manager import ProjectManager
from robocat.rule.base_rule import BaseRule, RuleExecutionResultClass
from robocat.rule.helpers.nx_submodule_checker import NxSubmoduleChecker
from robocat.rule.helpers.stateful_checker_helpers import (
    CheckChangesMixin,
    CheckError,
    ErrorCheckResult,
    StoredCheckResults,
    open_problem_lines,
)

logger = logging.getLogger(__name__)


class NxSubmoduleRuleExecutionResultClass(RuleExecutionResultClass, Enum):
    # Members are created by `create()`.
    nx_submodule_check_rule_ok: "NxSubmoduleRuleExecutionResultClass"
    invalid_changes: "NxSubmoduleRuleExecutionResultClass"

    def __bool__(self):
        return self in [self.nx_submodule_check_rule_ok, self.filtered_out]


class NxSubmoduleStoredCheckResults(StoredCheckResults):
    MESSAGE_IDS = {
        Comment.NxSubmoduleCheckHugeDiffUncheckable,
        Comment.NxSubmoduleCheckPassed,
        Comment.InconsistentNxSubmoduleChange,
        Comment.NxSubmoduleConfigDeleted,
        Comment.NxSubmoduleConfigMalformed,
        Comment.NxSubmoduleConfigBadGitData,
        Comment.NxSubmoduleCheckUnknownError,
    }
    OK_MESSAGE_IDS = {
        Comment.NxSubmoduleCheckPassed,
        Comment.NxSubmoduleCheckHugeDiffUncheckable,
    }


class NxSubmoduleCheckRule(CheckChangesMixin, BaseRule):
    identifier = "nx_submodule"

    ExecutionResult = NxSubmoduleRuleExecutionResultClass.create(
        "NxSubmoduleRuleExecutionResult", {
            "nx_submodule_check_rule_ok": "No problems found in the Nx submodule changes",
            "invalid_changes": "The Nx submodule changes have problems: see the threads below",
        })

    def __init__(self, config: Config, project_manager: ProjectManager, jira: JiraAccessor):
        super().__init__(config, project_manager, jira)
        assert config.nx_submodule_check_rule is not None, (
            "NxSubmoduleCheckRule requires the \"nx_submodule_check_rule\" configuration section")
        self._submodule_dirs = config.nx_submodule_check_rule.nx_submodule_dirs

    def explain_failure(self, mr_manager: MergeRequestManager) -> list[str]:
        """The unresolved problem threads of the check, with links."""
        return open_problem_lines(mr_manager, NxSubmoduleStoredCheckResults)

    def _execute(self, mr_manager: MergeRequestManager) -> RuleExecutionResultClass:
        logger.debug(f"Executing Nx Submodule(s) check on {mr_manager}...")

        mr_data = mr_manager.data
        preliminary_check_result = self.preliminary_check_result(mr_data)
        if preliminary_check_result != self.ExecutionResult.preliminary_check_passed:
            return preliminary_check_result

        error_check_result = self._do_error_check(
            mr_manager=mr_manager, check_results_class=NxSubmoduleStoredCheckResults)

        if error_check_result.current_errors:
            self._ensure_problem_comments(mr_manager, error_check_result)
            return self.ExecutionResult.invalid_changes

        self._ensure_problems_not_found_comment(mr_manager, error_check_result)
        return self.ExecutionResult.nx_submodule_check_rule_ok

    def _find_errors(self, mr_manager: MergeRequestManager) -> Set[CheckError]:
        errors = set()
        mr_sha = mr_manager.data.sha
        with NxSubmoduleChecker(self._submodule_dirs, self.project_manager, mr_sha) as checker:
            for file_changes in mr_manager.get_changes().changes:
                error = checker.find_error(
                    file_name=file_changes["new_path"],
                    is_executable=file_changes["b_mode"] == "100755",  # Git executable file mode
                    is_deleted=file_changes["deleted_file"])
                if error:
                    errors.add(error)
        return errors

    def _ensure_problem_comments(
            self, mr_manager: MergeRequestManager, errors: ErrorCheckResult):
        if not errors.has_changed_since_last_check:
            return

        for error in errors.new_errors:
            self._create_invalid_changes_discussion(mr_manager, error)

    def _create_invalid_changes_discussion(
            self, mr_manager: MergeRequestManager, error: CheckError):
        if error.type == NxSubmoduleChecker.INCONSISTENT_CONTENT:
            comment = Comment.InconsistentNxSubmoduleChange
        elif error.type == NxSubmoduleChecker.CONFIG_DELETED_ERROR:
            comment = Comment.NxSubmoduleConfigDeleted
        elif error.type == NxSubmoduleChecker.CONFIG_MALFORMED_ERROR:
            comment = Comment.NxSubmoduleConfigMalformed
        elif error.type == NxSubmoduleChecker.CONFIG_BAD_GIT_DATA:
            comment = Comment.NxSubmoduleConfigBadGitData
        else:
            comment = Comment.NxSubmoduleCheckUnknownError

        logger.warning(
            f"{mr_manager}: Invalid changes found (id: {comment.name}), creating discussion")

        mr_manager.create_thread(
            robocat.comments.Message(comment, error.params), message_data=asdict(error))

    def _ensure_problems_not_found_comment(
            self, mr_manager: MergeRequestManager, error_check_result: ErrorCheckResult):
        if not error_check_result.has_changed_since_last_check:
            return

        if self._is_diff_complete(mr_manager):
            comment = Comment.NxSubmoduleCheckPassed
            autoresolve = True
        else:
            comment = Comment.NxSubmoduleCheckHugeDiffUncheckable
            autoresolve = False

        mr_manager.create_thread(robocat.comments.Message(comment), autoresolve=autoresolve)
