## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import itertools
import logging
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast

import automation_tools.bot_info
import automation_tools.git
import automation_tools.utils
import git
import gitlab
import gitlab.exceptions
import requests
from automation_tools.jira import GitlabBranchDescriptor, JiraAccessor, JiraError
from automation_tools.jira_comments import JiraComment, JiraCommentDataKey, JiraMessageId
from automation_tools.utils import merge_dicts

import robocat.commands.parser
import robocat.comments
from robocat.comments import Comment, Emoji
from robocat.config import Config
from robocat.gitlab import logged_in_user
from robocat.gitlab_events import (
    GitlabCommentEventData,
    GitlabEventData,
    GitlabEventType,
    GitlabJobEventData,
    GitlabMrEventData,
    GitlabMrRelatedEventData,
    GitlabPipelineEventData,
)
from robocat.merge_request_actions.notify_user_actions import add_failed_pipeline_comment_if_needed
from robocat.merge_request_manager import MergeRequestManager
from robocat.note import find_last_comment
from robocat.pipeline import Job, JobStatus, Pipeline, PipelineStatus, PlayPipelineError
from robocat.project_manager import ProjectManager
from robocat.rule import ALL_RULES
from robocat.rule.base_rule import RuleExecutionResultClass
from robocat.rule.jira_status_rule import JiraStatusRule
from robocat.telemetry.opentelemetry_tracing import (
    DELIVERY_DELAY_S,
    EVENT_LABEL,
    EVENT_SPAN,
    QUEUE_WAIT_S,
    name_merge_request,
    record_failure,
    step_span,
    traced_step,
    tracer,
)
from robocat.telemetry.profiling import (
    event_flight_recorder,
    event_memory,
    event_watchdog,
    slow_event_profile,
)

# Per-repo config and the Jira workflow names of each Jira Project live in the proprietary
# section (bots/robocat/robocat_config) and are baked into the deployment image. Open-source
# builds don't ship it, so all repos fall back to the global config and the standard names.
try:
    from robocat_config.jira_projects import JIRA_PROJECT_CONFIGS
    from robocat_config.repo_configs import PROJECT_ID_TO_REPO, REPO_CONFIGS
except ImportError:
    JIRA_PROJECT_CONFIGS = {}
    PROJECT_ID_TO_REPO = {}
    REPO_CONFIGS = {}

logger = logging.getLogger(__name__)

MR_POLL_RATE_S = 30


def explain_rule_results(results: dict[str, RuleExecutionResultClass]) -> list[str]:
    """One line for each rule: a pass or fail mark, its name and its result."""
    return [
        f":{Emoji.CHECK_PASSED if result else Emoji.CHECK_FAILED}: `{rule}`: {result.value}"
        for rule, result in results.items()]


class Bot(threading.Thread):
    LONG_EVENT_PROCESSING_THRESHOLD_S = 20
    LONG_WAIT_THRESHOLD_S = 30
    NETWORK_ERROR_RETRY_S = 30  # GitLab or Jira gets time to recover before the next try.
    NETWORK_ERROR_RETRIES = 5  # Then the next event of the MR tries again.
    JIRA_OUTAGE_RETRIES = 10

    PRE_MERGE_RULES = [
        "essential", "nx_submodule", "commit_message", "job_status", "jira_status", "workflow"]
    POST_MERGE_RULES = ["follow_up", "post_processing"]

    @property
    def event_handler(self):
        return {
            GitlabEventType.comment: self._process_comment_event,
            GitlabEventType.pipeline: self._process_pipeline_event,
            GitlabEventType.job: self._process_job_event,
            GitlabEventType.merge_request: self._process_mr_event,
        }

    def __init__(
            self,
            config,
            project_id: int,
            mr_queue: queue.PriorityQueue,
            raw_gitlab: gitlab.Gitlab | None = None):
        super().__init__()

        raw_gitlab = raw_gitlab or gitlab.Gitlab.from_config("nx_gitlab")
        raw_gitlab.auth()
        gitlab_user_info = raw_gitlab.users.get(logged_in_user(raw_gitlab).id)
        self._username = gitlab_user_info.username
        self._user_id = gitlab_user_info.id
        committer = automation_tools.utils.User(
            email=gitlab_user_info.email, name=gitlab_user_info.name,
            username=gitlab_user_info.username)

        gitlab_project = raw_gitlab.projects.get(project_id)

        repo_name = PROJECT_ID_TO_REPO.get(project_id, "")
        local_config = REPO_CONFIGS.get(repo_name, {})
        if local_config:
            self.config = Config(**dict(merge_dicts(config, local_config)))
        else:
            logger.info(
                f"No source config for project {project_id} ({repo_name}), using global config.")
            self.config = Config(**config)

        logger.debug(f"Loaded configuration: {str(self.config)}")

        self._repo = automation_tools.git.Repo(
            path=Path(self.config.repo.path),
            url=self.config.repo.url,
            committer=committer)
        self._project_manager = ProjectManager(
            gitlab_project=gitlab_project,
            current_user=self._username,
            repo=self._repo)
        project_keys = set(
            self.config.jira.project_mapping.keys()
            if self.config.jira.project_mapping
            else self.config.jira.project_keys)
        self._jira = JiraAccessor(
            url=self.config.jira.url,
            login=self.config.jira.login,
            password=self.config.jira.password,
            timeout=self.config.jira.timeout,
            retries=self.config.jira.retries,
            project_keys=project_keys,
            custom_project_configs=JIRA_PROJECT_CONFIGS)

        # If no rules are listed as enabled, fall back to enabling all rules. This is to preserve
        # the original behavior on branches without this config option.
        all_rule_identiers = [rule.identifier for rule in ALL_RULES]
        self._rules = {rule.identifier: rule(self.config, self._project_manager, self._jira)
                       for rule in ALL_RULES
                       if rule.identifier in (self.config.enabled_rules or all_rule_identiers)}
        self._mr_queue = mr_queue
        self._polling = False  # By default assume that we are in the "webhook" mode.
        self._merge_requests_waiting_for_jira: set[int] = set()
        self._auto_assign_since: datetime | None = None

    def handle(self, mr_manager: MergeRequestManager) -> tuple[list[str], str]:
        """Process the MR; return a line for each check and a summary of the result."""
        checks: list[str] = []
        summary = "**The MR is merged.** Robocat finishes the actions after the merge."
        if not mr_manager.is_post_merging_unfinished():
            if not self._do_pre_processing_actions(mr_manager):
                return [], "GitLab still makes the diff of this MR. Try again later."

            results = self._execute_rules(mr_manager, self.PRE_MERGE_RULES)
            checks = self._explain_rule_results(mr_manager, results)
            if not all(results.values()):
                return checks, (
                    "**Not merged yet.** Robocat merges the MR when all checks pass. "
                    f"See the checks marked with :{Emoji.CHECK_FAILED}:.")

            if not self._try_merge(mr_manager):
                return checks, (
                    "**All checks passed**, but the MR is not merged yet: it needs a rebase or a "
                    "pipeline first, or GitLab refuses the merge now. GitLab merge status: "
                    f"`{mr_manager.detailed_merge_status}`.")
            summary = "**All checks passed.** Robocat merged the MR."
        else:
            self._add_merged_comment_to_jira_issues_if_needed(mr_manager)

        self._execute_post_merge_rules(mr_manager)
        return checks, summary

    def _explain_rule_results(
            self, mr_manager: MergeRequestManager,
            results: dict[str, RuleExecutionResultClass]) -> list[str]:
        """A line for each rule, with the details of a failed rule below it."""
        lines = []
        for line, (rule, result) in zip(
                explain_rule_results(results), results.items(), strict=True):
            lines.append(f"- {line}")
            if not result:
                details = self._rules[rule].explain_failure(mr_manager)
                lines += [f"  - {detail}" for detail in details]
        return lines

    @traced_step("pre-processing")
    def _do_pre_processing_actions(self, mr_manager: MergeRequestManager) -> bool:
        logger.debug(f"{mr_manager}: Pre-processing")
        if mr_manager.data.has_commits and not mr_manager.data.is_prepared:  # No diff yet.
            logger.info(f"{mr_manager}: GitLab still makes the diff; the next event handles it.")
            return False

        mr_manager.update_merge_base()

        # Check if we have un-run pipeline requested by user.
        if command_run_pipeline := find_last_comment(
                notes=mr_manager.notes(), message_id=Comment.CommandRunPipeline):
            if not command_run_pipeline.additional_data.get("CommandExecuted", False):
                mr_manager.run_user_requested_pipeline()

        # Ensure comment that MR is merged to its target branch to the corresponding Jira Issues.
        if mr_manager.data.is_merged:
            self._add_merged_comment_to_jira_issues_if_needed(mr_manager)

        # TODO: Add here
        # - adding to MR initial Robocat message (move from essential rule).
        return True

    def _execute_rules(
            self,
            mr_manager: MergeRequestManager,
            rules: list[str]) -> dict[str, RuleExecutionResultClass]:
        """Execute the enabled rules on the MR; return the result of each executed rule."""
        def _execute(rule):
            result = rule.execute(mr_manager)
            logger.debug(f"[{rule.identifier}] {mr_manager}: {result}")
            return result

        if not (rules_to_execute := [rule for rule in rules if rule in self._rules]):
            logger.debug(f"{mr_manager}: No rule to execute.")
            return {}

        logger.debug(f"{mr_manager}: Executing rules: {', '.join(rules_to_execute)}.")
        return {rule: _execute(self._rules[rule]) for rule in rules_to_execute}

    def _try_merge(self, mr_manager: MergeRequestManager) -> bool:
        logger.debug(f"{mr_manager}: Prepare merge")

        if not mr_manager.prepare_to_merge(self._repo):
            logger.debug(f"{mr_manager}: Not ready to merge")
            return False

        logger.debug(f"{mr_manager}: Start merge")

        # Do it before merging because this operation can result in exception. So if it is happen
        # after successful merge, the merged MR will not have the "unfinished post-merge" flag.
        mr_manager.update_unfinished_post_merging_flag(True)

        try:
            result = mr_manager.merge()
        except Exception as e:
            mr_manager.update_unfinished_post_merging_flag(False)
            # TODO: Add to Bot event queue an event for trying to process this MR again.
            raise e

        if result:
            self._add_merged_comment_to_jira_issues_if_needed(mr_manager)
        return result

    def _add_merged_comment_to_jira_issues_if_needed(self, mr_manager: MergeRequestManager):
        for issue_key in mr_manager.data.issue_keys:
            try:
                issue = self._jira.get_issue(issue_key)
                branch_descriptor = GitlabBranchDescriptor(
                    branch_name=mr_manager.data.target_branch,
                    project_path=self._project_manager.data.path)
                if issue.has_bot_comment(
                        message_id=JiraMessageId.MrMergedToBranch,
                        params={
                            JiraCommentDataKey.MrId: str(mr_manager.data.id),
                            JiraCommentDataKey.MrBranch: str(branch_descriptor),
                        }):
                    continue

                original_mr_id = mr_manager.get_original_mr_id() or mr_manager.data.id
                issue.add_comment(JiraComment(
                    message_id=JiraMessageId.MrMergedToBranch,
                    params={
                        "mr_name": mr_manager.data.title,
                        "mr_url": mr_manager.data.url,
                        "mr_branch": str(branch_descriptor),
                    },
                    data={
                        JiraCommentDataKey.MrId.name: mr_manager.data.id,
                        JiraCommentDataKey.OriginalMrId.name: original_mr_id,
                        JiraCommentDataKey.MrBranch.name: str(branch_descriptor),
                    }))
            except JiraError as e:
                if e.is_temporary:
                    raise
                logger.error(f'{mr_manager}: Failed to add "MR merged" comment to Jira Issue: {e}')
                mr_manager.add_comment(
                    robocat.comments.Message(
                        id=Comment.FailedMrMergedJiraComment,
                        params={"error": str(e), "issue_key": issue_key}))

    def _execute_post_merge_rules(self, mr_manager: MergeRequestManager):
        logger.debug(f"{mr_manager}: Executing post-merge rules")

        if self._polling:
            # If we work in the "webhook" mode these rules will be called after the merge, as the
            # result of processing Merge request event webhook.
            self._execute_rules(mr_manager, self.POST_MERGE_RULES)

        mr_manager.update_unfinished_post_merging_flag(False)

    def _execute_post_merge_actions(
            self, mr_manager: MergeRequestManager) -> dict[str, RuleExecutionResultClass]:
        """Add the missing "MR merged" Jira comments, then execute the rules after the merge."""
        unfinished = mr_manager.is_post_merging_unfinished()
        if unfinished:
            self._add_merged_comment_to_jira_issues_if_needed(mr_manager)
        results = self._execute_rules(mr_manager, self.POST_MERGE_RULES)
        if unfinished:
            mr_manager.update_unfinished_post_merging_flag(False)
        return results

    def _load_auto_assign_since(self) -> datetime | None:
        """When auto_assign was turned on here; a file next to the clone keeps it over restarts."""
        state_file = Path(f"{self.config.repo.path}.auto_assign_since")
        if not self.config.repo.auto_assign:
            state_file.unlink(missing_ok=True)
            return None
        try:
            return datetime.fromisoformat(state_file.read_text())
        except (OSError, ValueError):
            logger.info(f"No start time of auto-assign in {state_file}; it starts now.")
        now = datetime.now(timezone.utc)
        try:
            state_file.write_text(now.isoformat())
        except OSError as error:
            logger.error(f"Cannot save the start time of auto-assign: {error}")
        return now

    def _enqueue_initial_open_mrs(self):
        try:
            merge_requests = self._project_manager.get_next_open_merge_request()
            if self._auto_assign_since:
                merge_requests = itertools.chain(
                    merge_requests,
                    self._project_manager.get_next_ready_merge_request_without_robocat(
                        self._auto_assign_since))
            for mr in merge_requests:
                self._mr_queue.put(
                    GitlabEventData(
                        payload=GitlabMrEventData(mr_id=mr.id, mr_state='opened'),
                        event_type=GitlabEventType.merge_request))
        except gitlab.GitlabError as e:
            logger.warning(
                f"Failed to fetch initial open MR list: {e}. "
                f"Skipping initial scan; bot will process incoming webhook events normally.")

    def run(self):
        logger.info(
            f"Robocat revision {automation_tools.bot_info.revision()}. Started for project "
            f"[{self._project_manager.data.name}].")
        self._polling = False
        self._auto_assign_since = self._load_auto_assign_since()
        self._enqueue_initial_open_mrs()
        while True:
            self.process_event(self._mr_queue.get())

    def process_event(self, event_data: GitlabEventData):
        mr_manager = None
        timestamp_format = "%Y-%m-%d %H:%M:%S.%f"
        start_time = time.time()

        def _log_processing_start():
            log_level = (
                logging.INFO if start_time - event_data.receive_time > self.LONG_WAIT_THRESHOLD_S
                else logging.DEBUG)
            log_message = (
                f"{event_data}: Event processing started at "
                f"{datetime.fromtimestamp(start_time).strftime(timestamp_format)}. Recieve time: "
                f"{datetime.fromtimestamp(event_data.receive_time).strftime(timestamp_format)}, "
                f"delta: {timedelta(seconds=start_time - event_data.receive_time)}.")
            logger.log(level=log_level, msg=log_message)
            logger.log(level=log_level, msg=f"Tasks left in the queue: {self._mr_queue.qsize()}")
            if self._mr_queue.qsize() > 0:
                from collections import Counter
                type_counts = Counter(
                    item.event_type.value for item in list(self._mr_queue.queue))
                logger.log(
                    level=log_level, msg=f"Queue breakdown by type: {dict(type_counts)}")

        def _log_processing_end():
            end_time = time.time()
            log_level = (
                logging.INFO if end_time - start_time > self.LONG_EVENT_PROCESSING_THRESHOLD_S
                else logging.DEBUG)
            log_message = (
                f"{event_data}: Finish event processing. Time taken: "
                f"{timedelta(seconds=end_time - start_time)}.")
            logger.log(level=log_level, msg=log_message)

        attributes = {EVENT_LABEL: event_data.label(),
                      QUEUE_WAIT_S: start_time - event_data.receive_time}
        if event_data.event_time is not None:
            attributes[DELIVERY_DELAY_S] = event_data.receive_time - event_data.event_time
        with (tracer().start_as_current_span(
                f"{EVENT_SPAN}{event_data.event_type.name}", attributes=attributes),
              event_watchdog(event_data.label()), slow_event_profile(event_data.label()),
              event_memory(event_data.label()), event_flight_recorder(event_data.label())):
            try:
                _log_processing_start()
                if event_data.jira_retries:
                    self._merge_requests_waiting_for_jira.discard(
                        cast(GitlabMrEventData, event_data.payload)["mr_id"])
                if mr_manager := self._create_mr_manager_by_event_data(event_data):
                    name_merge_request(mr_manager.data.id)
                    self.event_handler[event_data.event_type](
                        payload=event_data.payload, mr_manager=mr_manager)
                _log_processing_end()
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as error:
                record_failure(error)
                self._retry_after_network_error(event_data, error)
            except JiraError as error:
                record_failure(error)
                if error.is_temporary and mr_manager:
                    self._retry_when_jira_answers(event_data, mr_manager, error)
                else:
                    create_exception_comment(
                        event_data=event_data, exception=error, mr_manager=mr_manager)
            except Exception as e:
                record_failure(e)
                create_exception_comment(
                    event_data=event_data, exception=e, mr_manager=mr_manager)

    def _retry_after_network_error(self, event_data: GitlabEventData, error: Exception):
        """Log a GitLab or Jira network error and process the event again later; no comment."""
        retries = event_data.network_retries
        if retries >= self.NETWORK_ERROR_RETRIES:
            logger.warning(f"{event_data}: Connection error again: {error}; no more retries.")
            return

        logger.warning(
            f"{event_data}: Connection error: {error}; retry {retries + 1} of "
            f"{self.NETWORK_ERROR_RETRIES} in {self.NETWORK_ERROR_RETRY_S} s.")
        timer = threading.Timer(
            self.NETWORK_ERROR_RETRY_S,
            lambda: self._mr_queue.put(GitlabEventData(  # New priority: no queue jumping.
                payload=event_data.payload, event_type=event_data.event_type,
                network_retries=retries + 1)))
        timer.daemon = True  # Robocat can stop while it waits.
        timer.start()

    def _retry_when_jira_answers(
            self, event_data: GitlabEventData, mr_manager: MergeRequestManager,
            error: JiraError):
        """Tell the user once that Jira is not available and check the MR again for a while."""
        merge_request_id = mr_manager.data.id
        is_merged = mr_manager.data.is_merged
        if event_data.jira_retries >= self.JIRA_OUTAGE_RETRIES:
            logger.warning(
                f"{event_data}: Jira is not available (HTTP {error.status_code}); no more "
                "retries.")
            return
        if not event_data.jira_retries:
            if merge_request_id in self._merge_requests_waiting_for_jira:
                logger.info(
                    f"{event_data}: Jira is not available (HTTP {error.status_code}); the MR "
                    "already waits for its retry.")
                return
            comment = Comment.JiraNotAvailableAfterMerge if is_merged else Comment.JiraNotAvailable
            notes = mr_manager.notes()
            if not notes or notes[-1].message_id != comment:
                mr_manager.add_comment(robocat.comments.Message(
                    id=comment,
                    params={
                        "status_code": error.status_code,
                        "issue_keys": ", ".join(sorted(mr_manager.data.issue_keys)),
                        "retry_s": self.NETWORK_ERROR_RETRY_S,
                        "retry_minutes": (
                            self.NETWORK_ERROR_RETRY_S * self.JIRA_OUTAGE_RETRIES // 60),
                        "bot_gitlab_username": self._username,
                    }))

        self._merge_requests_waiting_for_jira.add(merge_request_id)
        logger.warning(
            f"{event_data}: Jira is not available (HTTP {error.status_code}); retry "
            f"{event_data.jira_retries + 1} in {self.NETWORK_ERROR_RETRY_S} s.")
        payload = (
            GitlabMrEventData(
                mr_id=merge_request_id, mr_state="merged", mr_previous_data={"state": "opened"})
            if is_merged else GitlabMrEventData(mr_id=merge_request_id, mr_state="opened"))
        timer = threading.Timer(
            self.NETWORK_ERROR_RETRY_S,
            lambda: self._mr_queue.put(GitlabEventData(
                payload=payload,
                event_type=GitlabEventType.merge_request,
                jira_retries=event_data.jira_retries + 1)))
        timer.daemon = True
        timer.start()

    @traced_step("find MR")
    def _create_mr_manager_by_event_data(
            self, event_data: GitlabEventData) -> MergeRequestManager | None:
        if event_data.event_type == GitlabEventType.job:
            job = Job(event_data.payload)
            pipeline = self._project_manager.get_pipeline(job.pipeline_location)
            mr_id = pipeline.mr_id
        else:
            mr_id = cast(GitlabMrRelatedEventData, event_data.payload)["mr_id"]

        if not mr_id:
            return None

        mr_manager = self._project_manager.get_merge_request_manager_by_id(mr_id)
        if (not mr_manager.is_mr_assigned_to_current_user
                and not self._assign_to_new_mr(event_data, mr_manager)):
            self._move_jira_issues_of_unassigned_mr(event_data, mr_manager)
            return None

        return mr_manager

    def _move_jira_issues_of_unassigned_mr(
            self, event_data: GitlabEventData, mr_manager: MergeRequestManager):
        """Run only the jira_status rule on an MR event, if configured and not opted out."""
        if (event_data.event_type == GitlabEventType.merge_request
                and JiraStatusRule.identifier in (self.config.enabled_rules or [])
                and not mr_manager.is_opted_out(self.config.repo.auto_assign_skip_authors)):
            self._execute_rules(mr_manager, [JiraStatusRule.identifier])

    def _assign_to_new_mr(
            self, event_data: GitlabEventData, mr_manager: MergeRequestManager) -> bool:
        """Assign Robocat to an MR that became ready since auto_assign is on; True if so."""
        if (not self._auto_assign_since
                or event_data.event_type != GitlabEventType.merge_request):
            return False
        return mr_manager.assign_to_new_mr(
            self._user_id, self.config.repo.auto_assign_skip_authors, self._auto_assign_since,
            self.config.repo.unassign_after_days)

    def _handle_mr_if_needed(
            self, current_mr_state: str, previous_mr_state: str, mr_manager: MergeRequestManager):

        if (current_mr_state == "merged"
                and previous_mr_state
                and previous_mr_state != current_mr_state):
            if (mr_manager.data.id in self._merge_requests_waiting_for_jira
                    and mr_manager.is_post_merging_unfinished()):
                logger.info(
                    f"{mr_manager}: Merge Request was just merged; its Jira retry executes the "
                    "rules after the merge.")
                return
            logger.info(f"{mr_manager}: Merge Request was just merged; executing necessary rules.")
            self._execute_post_merge_actions(mr_manager)
            return

        if current_mr_state == "opened":
            if mr_manager.unassign_from_old_mr(self.config.repo.unassign_after_days):
                return
            self.handle(mr_manager)

    def _process_comment_event(
            self, payload: GitlabCommentEventData, mr_manager: MergeRequestManager):
        command = robocat.commands.parser.create_command_from_text(
            username=self._username,
            text=payload["added_comment"])
        logger.debug(
            f'Comment {payload["added_comment"]} parsed as "{command}" command.')

        if command:
            with step_span(f"command {command}"):
                command.run(
                    mr_manager=mr_manager,
                    config=self.config,
                    project_manager=self._project_manager,
                    jira=self._jira)
            if command.should_handle_mr_after_run:
                if mr_manager.data.is_merged:
                    results = self._execute_post_merge_actions(mr_manager)
                    checks = self._explain_rule_results(mr_manager, results)
                    summary = "**The MR is merged.** " + (
                        "All actions after the merge are done." if all(results.values())
                        else "Some actions after the merge are not done.")
                else:
                    checks, summary = self.handle(mr_manager)
                mr_manager.add_comment(robocat.comments.Message(
                    id=Comment.CommandProcessResult,
                    params={
                        "checks": "\n".join(checks),
                        "summary": summary,
                    }))

    def _process_pipeline_event(
            self, payload: GitlabPipelineEventData, mr_manager: MergeRequestManager):
        logger.info(f"Start processing Pipeline event {payload}.")
        pipeline_status = Pipeline.translate_status(payload["raw_pipeline_status"])
        if pipeline_status == PipelineStatus.running:
            return

        self._handle_mr_if_needed(
            current_mr_state=payload["mr_state"],
            previous_mr_state=(payload.get("mr_previous_data") or {}).get("state") or "",
            mr_manager=mr_manager)

    def _process_job_event(self, payload: GitlabJobEventData, mr_manager: MergeRequestManager):
        if mr_manager.data.is_merged:
            return

        job = Job(payload)
        logger.debug(f"New {job.name} job status for MR {mr_manager.data.id} is {job.status}.")
        if job.status not in [JobStatus.failed, JobStatus.succeeded]:
            return

        if (job.status == JobStatus.failed and not job.allow_failure
                and not job.failed_without_result):
            add_failed_pipeline_comment_if_needed(mr_manager=mr_manager, job_name=job.name)

        autorun_stage = self.config.pipeline.autorun_stage if self.config.pipeline else None
        if autorun_stage is not None and job.stage == autorun_stage:
            with step_span("autorun check"):
                job_pipeline = self._project_manager.get_pipeline(job.pipeline_location)
                stage_completed = job_pipeline.is_stage_completed(autorun_stage)
            if stage_completed:
                logger.info(f"MR {mr_manager!r} processing triggered by Job event {payload}.")
                self._handle_mr_if_needed(
                    current_mr_state="opened", previous_mr_state="", mr_manager=mr_manager)

    def _process_mr_event(self, payload: GitlabMrEventData, mr_manager: MergeRequestManager):
        logger.info(f"Start processing Merge Request event {payload}.")
        if (self.config.repo.need_code_owner_approval
                and mr_manager.is_follow_up()
                and payload.get("code_changed", False)):
            mr_manager.remove_robocat_approval()

        self._handle_mr_if_needed(
            current_mr_state=payload["mr_state"],
            previous_mr_state=(payload.get("mr_previous_data") or {}).get("state") or "",
            mr_manager=mr_manager)

    def get_merge_requests_manager(self, mr_id: int | None = None):
        if mr_id:
            yield self._project_manager.get_merge_request_manager_by_id(mr_id)
            return

        while True:
            start_time = time.time()
            for mr in self._project_manager.get_next_unfinished_merge_request():
                yield MergeRequestManager(mr, self._username)
            for mr in self._project_manager.get_next_open_merge_request():
                yield MergeRequestManager(mr, self._username)

            sleep_time = max(0, start_time + MR_POLL_RATE_S - time.time())
            time.sleep(sleep_time)

    def run_poller(self, mr_id: int | None = None):
        logger.info(
            f"Robocat revision {automation_tools.bot_info.revision()}. Started for project "
            f"[{self._project_manager.data.name}] in polling mode.")

        self._polling = True

        for mr_manager in self.get_merge_requests_manager(mr_id):
            try:
                self.handle(mr_manager)
            except gitlab.exceptions.GitlabError as e:
                logger.warning(f"{mr_manager}: Gitlab error: {e}")
            except JiraError as e:
                logger.warning(f"{mr_manager}: Jira error: {e}")
            except automation_tools.utils.AutomationError as e:
                logger.warning(f"{mr_manager}: Generic bot error: {e}")
            except git.GitError as e:
                logger.warning(f"{mr_manager}: Git error: {e}")
            except PlayPipelineError as e:
                logger.warning(f"{mr_manager}: Pipeline error: {e}")
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                logger.warning(f"{mr_manager}: Connection error: {e}")  # The next poll retries.
            except Exception as exception:
                stack_trace_repr, exc_info = automation_tools.utils.get_exception_info(exception)
                logger.warning(f"{mr_manager}: Unknown error: {exc_info}; \n{stack_trace_repr}")


def create_exception_comment(
        event_data: GitlabEventData,
        mr_manager: MergeRequestManager | None,
        exception: Exception):
    stack_trace_repr, exception_info = automation_tools.utils.get_exception_info(exception)
    logger.warning(f"{exception_info}; Event: {event_data.as_string_dict()}\n{stack_trace_repr}")

    if not mr_manager:
        return

    previous_exception_comment = find_last_comment(
        notes=mr_manager.notes(),
        message_id=Comment.ExceptionOccurred,
        condition=lambda n: (
            n.message_id == Comment.ExceptionOccurred
            and n.sha == mr_manager.data.sha
            and n.additional_data.get("exception_info") == exception_info
            and n.additional_data.get("stack_trace") == stack_trace_repr))

    if previous_exception_comment:
        comment_data = previous_exception_comment.additional_data
        comment_data["last_repetition_event_info"] = event_data.as_string_dict()
        comment_data["repetitions"] = previous_exception_comment.additional_data["repetitions"] + 1
        mr_manager.update_comment_data(
            note_id=previous_exception_comment.note_id, data=comment_data)
    else:
        comment_data = {
            "last_repetition_event_info": event_data.as_string_dict(),
            "exception_info": exception_info,
            "stack_trace": stack_trace_repr,
            "repetitions": 1,
        }
        mr_manager.add_comment(
            message=robocat.comments.Message(id=Comment.ExceptionOccurred),
            message_data=comment_data)
