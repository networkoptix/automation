## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import logging
from enum import Enum

from automation_tools.mr_data_structures import ApprovalRequirements

from robocat.action_reasons import CheckFailureReason, WaitReason
from robocat.comments import Emoji
from robocat.merge_request_manager import MergeRequestManager
from robocat.pipeline import PipelineStatus
from robocat.rule.base_rule import BaseRule, RuleExecutionResultClass

logger = logging.getLogger(__name__)


class EssentialRuleExecutionResultClass(RuleExecutionResultClass, Enum):
    # Members are created by `create()`.
    essential_rule_ok: "EssentialRuleExecutionResultClass"
    has_conflicts: "EssentialRuleExecutionResultClass"
    not_approved: "EssentialRuleExecutionResultClass"
    pipeline_started: "EssentialRuleExecutionResultClass"
    pipeline_running: "EssentialRuleExecutionResultClass"
    pipeline_failed: "EssentialRuleExecutionResultClass"
    no_suitable_pipeline: "EssentialRuleExecutionResultClass"
    pipeline_status_changed: "EssentialRuleExecutionResultClass"
    rebase_in_progress: "EssentialRuleExecutionResultClass"
    unresolved_threads: "EssentialRuleExecutionResultClass"

    def __bool__(self):
        return self in [self.essential_rule_ok, self.merged, self.filtered_out]


class EssentialRule(BaseRule):
    identifier = "essential"

    ExecutionResult = EssentialRuleExecutionResultClass.create(
        "EssentialRuleExecutionResult", {
            "essential_rule_ok": "Approvals, conflicts, pipeline and threads are OK",
            "has_conflicts": "The MR has conflicts with the target branch",
            "not_approved": "Not enough approvals",
            "pipeline_started": "Robocat started a new pipeline",
            "pipeline_running": "Pipeline is running",
            "pipeline_failed": "The last pipeline failed",
            "no_suitable_pipeline": "The MR has no pipeline yet",
            "pipeline_status_changed": (
                "The pipeline status changed during the check. Robocat checks again on the next "
                "event"),
            "rebase_in_progress": "GitLab is rebasing the MR",
            "unresolved_threads": "The MR has unresolved threads",
        })

    def explain_failure(self, mr_manager: MergeRequestManager) -> list[str]:
        """Each step of the rule now, with its pass or fail mark and what to do."""
        mr_data = mr_manager.data
        target = mr_data.target_branch
        steps: list[tuple[bool, str]] = []
        if not mr_data.has_commits:
            steps.append((False, "Commits: the MR has no commits. Push the changes."))
        steps.append((not mr_data.work_in_progress, "Draft: the MR is ready" if not
                      mr_data.work_in_progress else "Draft: the MR is a draft. Mark it as ready."))
        steps.append((not mr_data.has_conflicts, f"Conflicts: none with `{target}`" if not
                      mr_data.has_conflicts else
                      f"Conflicts: the MR conflicts with `{target}`. Rebase it and fix them."))
        approvals_left, approvals_required = mr_manager.approval_counts()
        if approvals_left is None:
            steps.append((False, "Approvals: GitLab gives no approval count now. Robocat checks "
                                 "again on the next event."))
        else:
            given = max(approvals_required - approvals_left, 0)
            steps.append((approvals_left == 0, f"Approvals: {given} of {approvals_required}" + (
                f". {approvals_left} more needed." if approvals_left else "")))
        pipeline = mr_manager.last_pipeline()
        if pipeline is None:
            steps.append((False, "Pipeline: the MR has no pipeline yet."))
        else:
            link = (f"[the last pipeline]({pipeline.web_url})" if pipeline.web_url
                    else "the last pipeline")
            steps.append({
                PipelineStatus.succeeded: (True, f"Pipeline: {link} passed"),
                PipelineStatus.running: (
                    False, f"Pipeline: {link} is running. Wait until it ends."),
                PipelineStatus.failed: (
                    False, f"Pipeline: {link} failed. Fix the failed jobs or run it again."),
            }.get(pipeline.status, (False, f"Pipeline: {link} is {pipeline.status.name}")))
        steps.append((mr_data.blocking_discussions_resolved, "Threads: all threads are resolved"
                      if mr_data.blocking_discussions_resolved
                      else "Threads: some threads are not resolved. Resolve them."))
        if mr_manager.rebase_in_progress:
            steps.append((False, "Rebase: GitLab is rebasing the MR. Wait until it ends."))
        return [f":{Emoji.CHECK_PASSED if passed else Emoji.CHECK_FAILED}: {text}"
                for passed, text in steps]

    def _execute(self, mr_manager: MergeRequestManager) -> RuleExecutionResultClass:
        logger.debug(f"Executing essential rule with {mr_manager}...")

        mr_data = mr_manager.data
        preliminary_check_result = self.preliminary_check_result(mr_data)

        if preliminary_check_result == self.ExecutionResult.merged:
            return preliminary_check_result

        if preliminary_check_result == self.ExecutionResult.no_commits:
            mr_manager.ensure_wait_state(WaitReason.no_commits)
            return preliminary_check_result

        if preliminary_check_result == self.ExecutionResult.work_in_progress:
            mr_manager.unset_wait_state()
            return preliminary_check_result

        mr_manager.ensure_watching()

        if mr_data.has_conflicts:
            mr_manager.explain_check_failure(CheckFailureReason.conflicts)
            return self.ExecutionResult.has_conflicts

        first_pipeline_started = mr_manager.ensure_first_pipeline_run()

        approval_requirements = ApprovalRequirements(approvals_left=0)
        if not mr_manager.satisfies_approval_requirements(approval_requirements):
            mr_manager.explain_approval_reset()
            mr_manager.ensure_wait_state(WaitReason.not_approved)
            return self.ExecutionResult.not_approved

        if first_pipeline_started or mr_manager.ensure_pipeline_rerun():
            return self.ExecutionResult.pipeline_started

        if mr_manager.rebase_in_progress:
            return self.ExecutionResult.rebase_in_progress

        last_pipeline_status = mr_manager.get_last_pipeline_status()
        if not last_pipeline_status:
            return self.ExecutionResult.no_suitable_pipeline

        if last_pipeline_status == PipelineStatus.running:
            mr_manager.ensure_wait_state(WaitReason.pipeline_running)
            return self.ExecutionResult.pipeline_running

        if last_pipeline_status == PipelineStatus.skipped:
            logger.info(
                f"{mr_manager}: The last pipeline status changed to skipped after the pipeline "
                "list was read")
            return self.ExecutionResult.pipeline_status_changed

        if not mr_data.blocking_discussions_resolved:
            mr_manager.explain_check_failure(CheckFailureReason.unresolved_threads)
            return self.ExecutionResult.unresolved_threads

        if last_pipeline_status == PipelineStatus.failed:
            mr_manager.explain_check_failure(CheckFailureReason.failed_pipeline)
            return self.ExecutionResult.pipeline_failed

        assert last_pipeline_status == PipelineStatus.succeeded, "Unexpected pipeline status"

        return self.ExecutionResult.essential_rule_ok
