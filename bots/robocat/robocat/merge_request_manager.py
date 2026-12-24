## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import dataclasses
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from functools import cache, lru_cache
from typing import Any

import automation_tools.bot_info
import automation_tools.git
import automation_tools.utils
import git
from automation_tools.mr_data_structures import ApprovalRequirements
from gitlab.exceptions import (
    GitlabError,
    GitlabGetError,
    GitlabHttpError,
    GitlabMRClosedError,
    GitlabMRRebaseError,
)
from gitlab.v4.objects import ProjectMergeRequestDiff

import robocat.comments
from robocat.action_reasons import CheckFailureReason, WaitReason
from robocat.comments import Comment, Emoji
from robocat.gitlab import Gitlab
from robocat.merge_request import MergeRequest, MergeResult
from robocat.note import Note, NoteDetails, find_first_comment, find_last_comment
from robocat.pipeline import (
    JobStatus,
    Pipeline,
    PipelineLocation,
    PipelineStatus,
    RunPipelineReason,
    ScriptStart,
)
from robocat.project import MergeRequestDiffData
from robocat.telemetry.opentelemetry_tracing import step_span, traced_step

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class MergeRequestChanges:
    not_changed: bool = False
    mr_diff_changed: bool = False
    is_rebased: bool = False
    is_message_changed: bool = False
    text: str = ""

    def __str__(self):
        return self.text


@dataclasses.dataclass
class MergeRequestChangesSameSha(MergeRequestChanges):
    text: str = "nothing changed"
    not_changed: bool = True


@dataclasses.dataclass
class MergeRequestChangesRebased(MergeRequestChanges):
    is_message_changed: bool = False
    text: str = "last commit sha changed"
    is_rebased: bool = True


@dataclasses.dataclass
class MergeRequestChangesDiffHashChanged(MergeRequestChanges):
    is_message_changed: bool = False
    text: str = "last commit diff changed"
    mr_diff_changed: bool = True


@dataclasses.dataclass
class MergeRequestData:
    id: int
    title: str
    description: str
    author: automation_tools.utils.User
    sha: str
    url: str
    is_merged: bool
    is_closed: bool
    has_commits: bool
    is_prepared: bool
    has_conflicts: bool
    work_in_progress: bool
    blocking_discussions_resolved: bool
    source_branch: str
    target_branch: str
    source_branch_project_id: int
    target_branch_project_id: int
    issue_keys: list[str]
    squash: bool


@dataclasses.dataclass
class MergeRequestCommitsData:
    issue_keys: list[set[str]]
    messages: list[str]


def _time(text: str) -> datetime:
    """A GitLab time as a datetime."""
    return datetime.fromisoformat(text)


# NOTE: Hash and eq methods for this object should return different values for different object
# instances in order to lru_cache is working right.
class MergeRequestManager:
    _FOLLOWUP_DESCRIPTION_RE = re.compile(r"\(cherry picked from commit (?P<sha>[a-f0-9]{40})\)")
    _REBASE_REFUSALS = {  # GitLab's 403 reasons (RebaseService.validate); it sends one at a time.
        "Source branch does not exist": Comment.RebaseRejectedSourceBranchMissing,
        "Cannot push to source branch": Comment.RebaseRejectedCannotPush,
        "Source branch is protected from force push": Comment.RebaseRejectedForcePushProtected,
    }
    _APPROVAL_RESET_RE = re.compile(r"reset approvals from (?P<users>.+) by pushing to the branch")
    _APPROVAL_NOTE = "approved this merge request"
    _DIFF_CHANGED = (
        "- @{user}: the diff changed since the approval, in: {files}. Check these changes.")
    _DIFF_SAME = (
        "- @{user}: the diff did not change since the approval. GitLab computed a new patch ID "
        "for the same diff (for example after a GitLab upgrade).")
    _DIFF_UNKNOWN = "- @{user}: Robocat could not compare the diff with the diff at the approval."

    def __init__(self, mr: MergeRequest, current_user: str | None = None):
        logger.debug(f"Initialize MR manager for {mr.id}: '{mr.title}'")
        self._mr = mr
        self._current_user = current_user
        self._gitlab = Gitlab(self._mr.raw_gitlab_object)
        self.is_just_rebased = False

    def __str__(self):
        return f"MR Manager!{self._mr.id}"

    @property
    def data(self) -> MergeRequestData:
        return MergeRequestData(
            **{f.name: getattr(self._mr, f.name) for f in dataclasses.fields(MergeRequestData)})

    def get_commits_data(self) -> MergeRequestCommitsData:
        messages = [c.message for c in self._mr.commits()]

        issue_keys = []
        for message in messages:
            (title, _, body) = message.partition("\n\n")
            issue_keys.append(self._mr.extract_issue_keys(title, body))

        return MergeRequestCommitsData(
            messages=messages,
            issue_keys=issue_keys
        )

    def last_pipeline(self) -> Pipeline | None:
        """The newest pipeline of the MR that was not skipped."""
        return self._get_last_pipeline()

    @property
    def detailed_merge_status(self) -> str:
        """GitLab's reason why the MR can or cannot be merged now."""
        return self._mr.detailed_merge_status

    def approval_counts(self) -> tuple[int | None, int]:
        """The approvals left (None when GitLab answers inconsistently) and required."""
        return self._approvals_left(), self._mr.get_approvals_info().approvals_required

    def get_last_pipeline_status(self) -> PipelineStatus | None:
        if pipeline := self._get_last_pipeline():
            return pipeline.status
        return None

    def get_changes(self) -> MergeRequestDiffData:
        return self._get_project().get_mr_commit_changes(
            self._mr.id, self._mr.target_branch, self._mr.sha)

    def update_unfinished_post_merging_flag(self, value):
        if self.is_post_merging_unfinished():
            if not value:
                self._mr.award_emoji.delete(
                    Emoji.UNFINISHED_POST_MERGING, own=False)
        else:
            if value:
                self._mr.award_emoji.create(Emoji.UNFINISHED_POST_MERGING)

    def is_post_merging_unfinished(self) -> bool:
        return bool(
            self._mr.award_emoji.find(Emoji.UNFINISHED_POST_MERGING, own=True))

    def satisfies_approval_requirements(self, requirements: ApprovalRequirements) -> bool:
        result = True
        approvals_left = self._approvals_left()
        logger.debug(
            f"{self}: Checking approvals: "
            f"{approvals_left if approvals_left is not None else 'unknown number'} left")
        if requirements.approvals_left is not None:
            # False if approvals_left is None
            result &= approvals_left == requirements.approvals_left
        if requirements.authorized_approvers:
            approved_by = self._mr.approved_by()
            # If the Merge Request author is an authorized approver, consider this Merge Request
            # approved by authorized approver.
            if self._mr.author.username not in requirements.authorized_approvers:
                result &= bool(requirements.authorized_approvers.intersection(approved_by))

        logger.debug(f"{self}: Approval requirements check {'passed' if result else 'failed'}")
        return result

    # The cache belongs to the class rather than to the instance, so every object it has seen
    # stays alive for the lifetime of the process. Suppressed rather than restructured here:
    # changing the caching strategy is a behavioural change and needs its own change.
    # Short term cache. New data is obtained for every bot "handle" call.
    @lru_cache(maxsize=16)  # noqa: B019
    def _approvals_left(self) -> int | None:
        """Returns either the number of approvals required or None. The latter means that the data
        returned by the GitLab API is inconsistent - the value of the approvals_left field is equal
        to zero, but the value of the boolean field `approved` is False. This situation sometimes
        occurs just after a new commit is pushed to the repo."""
        mr_approvals_info = self._mr.get_approvals_info()
        if not mr_approvals_info.is_approved and mr_approvals_info.approvals_left == 0:
            return None
        return mr_approvals_info.approvals_left

    def ensure_watching(self) -> bool:
        # Imported here rather than at module scope: robocat.commands.parser reaches
        # robocat.commands.commands, which imports this module back.
        from robocat.commands import parser

        if self._mr.award_emoji.find(Emoji.WATCHING, own=True):
            return False

        logger.info(f"{self}: New merge request to take care of")
        base_sha = self._mr.latest_diff().base_commit_sha if self._mr.has_commits else ""
        self._mr.award_emoji.create(Emoji.WATCHING)
        self.add_comment(
            message=robocat.comments.Message(
                id=Comment.InitialMessage,
                params={
                    "bot_gitlab_username": self._current_user,
                    "bot_revision": automation_tools.bot_info.revision(),
                    "command_list": "\n- ".join(
                        cls.description() for cls in parser.command_classes()),
                }),
            message_data={"base_sha": base_sha})

        # Gitlab automatically appends `Closes-<issue_key>.` to Merge Request descriptions. We
        # don't need this, and, moreover, it conflicts with our sanity checks. So, if the bot
        # suspects that this phrase is auto-added (this is the last words in the Merge Request
        # description and the Issue Key mentioned is the same that in the Merge Request title), it
        # strips this phrase out.
        issue_key, *_ = self._mr.title.partition(":")
        description = self._mr.description.strip()
        search_string = f"Closes {issue_key}"
        if description.endswith(search_string):
            self._mr.description = description[:len(description) - len(search_string)].strip()

        return True

    def update_merge_base(self):
        initial_note = find_first_comment(notes=self.notes(), message_id=Comment.InitialMessage)
        if not initial_note:
            return

        current_base_sha = self._mr.latest_diff().base_commit_sha
        if initial_note.additional_data.get("base_sha") == current_base_sha:
            return

        self.is_just_rebased = True
        comment_data = initial_note.additional_data
        comment_data["base_sha"] = current_base_sha
        self.update_comment_data(note_id=initial_note.note_id, data=comment_data)

    def add_comment(
            self,
            message: robocat.comments.Message,
            message_data: dict[str, Any] | None = None):
        logger.debug(f"{self}: Adding comment with title: {message.id.value.title}")
        data_text = str(NoteDetails(
            message_id=message.id, sha=self._mr.sha, data=(message_data or {})))
        self._mr.create_note(message.format_body(data_text))

    def run_user_requested_pipeline(self) -> bool:
        last_pipeline = self._get_last_pipeline()
        if last_pipeline and last_pipeline.sha == self._mr.sha:
            logger.info(f"{self._mr}: Refusing to manually run pipeline with the same sha")
            message = robocat.comments.Message(id=Comment.RefuseRunPipelineMessage, params={
                "pipeline_id": last_pipeline.id,
                "pipeline_url": last_pipeline.web_url,
                "sha": self._mr.sha,
            })
            self.add_comment(message)
            return False

        if self.ensure_rebase():
            return False

        # Save the confirmation that the user command was executed.
        user_command_confirmation_comment = find_last_comment(
            notes=self.notes(), message_id=Comment.CommandRunPipeline, crash_if_not_found=True)
        assert user_command_confirmation_comment is not None  # crash_if_not_found=True
        comment_data = user_command_confirmation_comment.additional_data
        comment_data["CommandExecuted"] = True
        self.update_comment_data(
            note_id=user_command_confirmation_comment.note_id, data=comment_data)

        return self._run_pipeline(RunPipelineReason.requested_by_user)

    def ensure_first_pipeline_run(self) -> bool:
        logger.debug(f"{self}: Ensuring the pipeline is run at least once")
        pipeline = self._get_last_pipeline()
        if pipeline:
            logger.debug(f"{self}: Non-skipped pipelines found; do not start the pipeline")
            return False
        if self.ensure_rebase():
            logger.debug(f"{self}: Rebasing; do not start the pipeline")
            return False
        logger.debug(f"{self}: Starting the pipeline")
        return self._run_pipeline(RunPipelineReason.no_pipelines_before)

    def _get_last_pipeline(self, include_skipped=False) -> Pipeline | None:
        status_set = frozenset(
            s for s in PipelineStatus if include_skipped or s != PipelineStatus.skipped)
        return self._get_last_pipeline_by_status(status_set)

    # Short term cache. New data is obtained for every bot "handle" call.
    @lru_cache(maxsize=16)  # noqa: B019
    def _get_last_pipeline_by_status(self, status_set: set[PipelineStatus]) -> Pipeline | None:
        last_pipeline_location, last_pipeline_time = None, ''
        for p in self._mr.raw_pipelines_list():
            if Pipeline.translate_status(p["status"]) not in status_set:
                continue
            if p["created_at"] <= last_pipeline_time:
                continue
            last_pipeline_location = PipelineLocation(
                pipeline_id=p["id"], project_id=p["project_id"])
            last_pipeline_time = p["created_at"]

        if not last_pipeline_location:
            return None

        return self._gitlab.get_pipeline(last_pipeline_location)

    def ensure_pipeline_rerun(self) -> bool:
        logger.debug(f"{self}: Re-running pipeline")
        pipeline = self._get_last_pipeline()
        if not pipeline:
            logger.debug(f"{self}: No non-skipped pipeline is found")
            return False

        changes = self._difference_to_previous_state(pipeline.sha)
        if changes.not_changed:
            logger.debug(f"{self}: Current state is not different from the previous")
            return False

        if changes.mr_diff_changed:
            logger.debug(f"{self}: MR has relevant changes")
            if self.ensure_rebase():
                logger.debug(f"{self}: Rebasing; do not start the pipeline")
                return False
            logger.debug(f"{self}: Starting the pipeline")
            return self._run_pipeline(RunPipelineReason.mr_updated, changes)

        assert changes.is_rebased, f"Unexpected MR changes status: {changes}."

        # Re-run pipeline after rebase only if last pipeline failed (we assume that rebase by
        # itself can't break the build) and all threads are resolved (since if they are not,
        # probably some changes will be added and we will have to re-run pipeline after that)
        if pipeline.status == PipelineStatus.failed and self._mr.blocking_discussions_resolved:
            logger.debug(f"{self}: Running new pipeline because previous one has failed")
            if self.ensure_rebase():
                logger.debug(f"{self}: Rebasing; do not start the pipeline")
                return False
            logger.debug(f"{self}: Starting the pipeline")
            return self._run_pipeline(RunPipelineReason.mr_rebased, changes)

        logger.debug(f"{self}: No need to start the pipeline")
        return False

    def _difference_to_previous_state(self, sha: str) -> MergeRequestChanges:
        if sha == self._mr.sha:
            return MergeRequestChangesSameSha()

        commit_message_for_sha = self._get_commit_message(sha)
        is_message_changed = commit_message_for_sha != self.last_commit_message()

        diff_for_sha = self._get_commit_diff_hash(sha)
        diff_for_current_sha = self._get_commit_diff_hash(self._mr.sha)
        if diff_for_sha != diff_for_current_sha:
            return MergeRequestChangesDiffHashChanged(is_message_changed=is_message_changed)

        return MergeRequestChangesRebased(is_message_changed=is_message_changed)

    def last_commit_message(self):
        return self._get_commit_message(self._mr.sha)

    def _get_commit_message(self, sha: str):
        try:
            return self._get_project().get_commit_message(sha)
        except GitlabGetError as error:
            return self._fork_with_new_head(sha, error).get_commit_message(sha)

    def _get_commit_diff_hash(self, sha: str):
        try:
            return self._get_project().get_commit_diff_hash(sha, include_line_numbers=False)
        except GitlabGetError as error:
            return self._fork_with_new_head(sha, error).get_commit_diff_hash(
                sha, include_line_numbers=False)

    def _fork_with_new_head(self, sha: str, error: GitlabGetError):
        """The fork, if the target does not have its new head yet; else raise the error again."""
        is_fork = self._mr.source_branch_project_id != self._mr.project_id
        if error.response_code != 404 or sha != self._mr.sha or not is_fork:
            raise error
        return self._get_project(self._mr.source_branch_project_id)  # Target has it seconds later.

    def ensure_rebase(self) -> bool:
        full_mr_data = self._get_project().get_raw_mr_by_id(
            self._mr.id, include_diverged_commits_count=True)

        if full_mr_data.diverged_commits_count:
            self._rebase()
            return True

        return False

    @property
    def rebase_in_progress(self):
        return self._mr.rebase_in_progress

    def ensure_authorized_approvers(
            self,
            approvers: list[set[str]],
            message_id: Comment = Comment.AuthorizedApproversAssigned) -> bool:
        """For each approver set, if none of its members is already an assignee,
        reviewer, or the author, mark the whole set for assignment.

        If nothing needs assigning, return False (no comment posted). Otherwise
        assign, bump the required-approval count, post `message_id`, return True."""
        current_approvers = (
            self._mr.assignees | self._mr.reviewers | set([self._mr.author.username]))
        approvers_to_assign = set()

        # For every approval rule check if there is at least one approver already assigned to this
        # MR. If yes, then we don't need to assign any other approver for this rule.
        for approver_set in approvers:
            if not approver_set.intersection(current_approvers):
                approvers_to_assign |= approver_set

        if not approvers_to_assign:
            return False

        assignee_ids = []
        project = self._get_project()
        updated_assignees = self._mr.assignees | approvers_to_assign
        for assignee in updated_assignees:
            assignee_ids += project.get_user_ids(assignee)

        self._mr.set_assignees_by_ids(set(assignee_ids))

        # We've added someone to the authorized approvers list, so we should increase needed
        # approval count for the MR.
        self._mr.set_approvers_count(self._mr.get_approvers_count() + 1)

        message = robocat.comments.Message(
            id=message_id,
            params={"approvers": ", @".join(approvers_to_assign)})
        self.add_comment(message)

        return True

    def _get_project(self, project_id: int | None = None, lazy: bool = True):
        if project_id is None:
            return self._gitlab.get_project(self._mr.project_id, lazy)
        return self._gitlab.get_project(project_id, lazy)

    @traced_step("run pipeline")
    def _run_pipeline(self, reason, details=None) -> bool:
        logger.info(f"{self._mr}: Running pipeline ({reason})")

        running_pipeline = self._get_last_pipeline_by_status(frozenset([PipelineStatus.running]))
        pipeline_to_start = self._get_last_pipeline(include_skipped=True)

        # NOTE: There's no need to create pipelines in other cases because they are created by
        # Gitlab automatically.
        if reason == RunPipelineReason.requested_by_user:
            # Create new pipeline if the last one is not playable by Robocat.
            if not (pipeline_to_start and pipeline_to_start.is_manual):
                pipeline_to_start = self._create_mr_pipeline()

        if not (pipeline_to_start and pipeline_to_start.is_playable()):
            logger.info(
                "No pipeline ready to start is found. Probably, GitLab haven't created the "
                "pipeline for the new MR changes yet. Do nothing until this happen.")
            return False

        # To be on the safe side, first run new pipeline than cancel the old one.
        pipeline_to_start.play()
        if running_pipeline:
            running_pipeline.stop()

        reason_msg = reason.value + ("" if not details else f" ({details})")
        message = robocat.comments.Message(
            id=Comment.RunPipelineMessage,
            params={
                "pipeline_id": pipeline_to_start.id,
                "pipeline_url": pipeline_to_start.web_url,
                "reason": reason_msg,
            })
        self.add_comment(message)
        self.ensure_wait_state(None)

        # Must clear last pipeline info from the cache since it's state will probably change as a
        # result of this function run.
        self._get_last_pipeline_by_status.cache_clear()

        return True

    def _create_mr_pipeline(self):
        self._gitlab.create_detached_pipeline(project_id=self._mr.project_id, mr_id=self._mr.id)
        self._get_last_pipeline_by_status.cache_clear()
        return self._get_last_pipeline(include_skipped=True)

    def explain_check_failure(self, reason: CheckFailureReason, *params) -> None:
        logger.info(f"{self}: Add comment explaining check failure: {reason}")

        message_params: dict[str, str] | None = None
        if reason == CheckFailureReason.failed_pipeline:
            last_pipeline = self._get_last_pipeline()
            assert last_pipeline is not None, (
                "A failed-pipeline check failure implies a pipeline exists")
            message_id = Comment.FailedCheckForSuccessfulPipeline
            message_params = {
                "last_pipeline_id": str(last_pipeline.id),
                "last_pipeline_web_url": last_pipeline.web_url,
            }
        elif reason == CheckFailureReason.conflicts:
            message_id = Comment.FailedCheckForConflictsWithTargetBranch
        elif reason == CheckFailureReason.unresolved_threads:
            message_id = Comment.FailedCheckForUnresolvedThreads

        assert message_id is not None, f"Unknown reason: {reason}"

        existing_comment = find_last_comment(
            notes=self.notes(), message_id=message_id, condition=lambda n: n.sha == self._mr.sha)
        if not existing_comment:
            self.add_comment(robocat.comments.Message(id=message_id, params=message_params))
        self.unset_wait_state()

    def explain_approval_reset(self) -> None:
        """Explain once why GitLab removed approvals of people after the last push by Robocat."""
        if self._approvals_left() is None:
            return
        notes = self.notes(bot_only=False)
        system_notes = [note for note in notes if note.system]
        resets = [note for note in system_notes if self._APPROVAL_RESET_RE.match(note.body)]
        if not resets or resets[-1].author != self._current_user:
            return
        reset = resets[-1]
        if find_last_comment(
                notes=notes,
                message_id=Comment.ApprovalsRemovedByGitLab,
                condition=lambda note: note.additional_data.get("reset_note_id") == reset.note_id):
            return
        match = self._APPROVAL_RESET_RE.match(reset.body)
        assert match is not None
        approved_after_reset = {
            note.author for note in system_notes
            if note.body.startswith(self._APPROVAL_NOTE)
            and _time(note.created_at) > _time(reset.created_at)}
        try:
            users = sorted(
                set(re.findall(r"@([\w.\-]+)", match["users"]))
                - {self._current_user} - approved_after_reset - self._mr.approved_by())
            if not users:
                return
            versions = self._mr.diff_versions()
            if not versions or _time(versions[0].created_at) > _time(reset.created_at):
                return
            file_diffs = cache(self._get_project().get_file_diffs)
            notes_before_reset = [
                note for note in system_notes if _time(note.created_at) < _time(reset.created_at)]
            details = [
                self._diff_change_since_approval(user, notes_before_reset, versions, file_diffs)
                for user in users]
        except GitlabError as error:
            logger.warning(f"{self}: Cannot explain the approval reset now: {error}")
            return
        self.add_comment(
            robocat.comments.Message(Comment.ApprovalsRemovedByGitLab, {
                "approvers": ", @".join(users),
                "target_branch": self._mr.target_branch,
                "details": "\n".join(details)}),
            message_data={"reset_note_id": reset.note_id})

    def _diff_change_since_approval(
            self,
            user: str,
            notes_before_reset: list[Note],
            versions: list[ProjectMergeRequestDiff],
            file_diffs: Callable[[str, str], dict[tuple[str, str], tuple] | None]) -> str:
        """One comment line: how the MR diff changed since the user's last approval."""
        approvals = [
            note for note in notes_before_reset
            if note.author == user and note.body.startswith(self._APPROVAL_NOTE)]
        approved = next((
            version for version in versions
            if approvals and _time(version.created_at) < _time(approvals[-1].created_at)), None)
        if approved is None:
            return self._DIFF_UNKNOWN.format(user=user)
        before = file_diffs(approved.base_commit_sha, approved.head_commit_sha)
        after = file_diffs(versions[0].base_commit_sha, versions[0].head_commit_sha)
        if before is None or after is None:
            return self._DIFF_UNKNOWN.format(user=user)
        changed = sorted({
            new_path for old_path, new_path in before.keys() | after.keys()
            if before.get((old_path, new_path)) != after.get((old_path, new_path))})
        if not changed:
            return self._DIFF_SAME.format(user=user)
        files = ", ".join(f"`{file}`" for file in changed)
        return self._DIFF_CHANGED.format(user=user, files=files)

    def ensure_wait_state(self, reason) -> None:
        if reason == WaitReason.not_approved and self._approvals_left() is None:
            logger.info(f"{self}: GitLab still syncs the approvals; the next event checks them.")
            return  # GitLab answers so for about 15 s after a push or a rebase (GitLab 19.4).

        if self._mr.award_emoji.find(Emoji.WAIT, own=True):
            logger.debug(
                f"{self}: Setting wait reason {reason} ignored because "
                f"{Emoji.WAIT} emoji is set.")
            return

        self._mr.award_emoji.create(Emoji.WAIT)
        if reason == WaitReason.no_commits:
            message_id = Comment.WaitingForCommits
            params = None
        elif reason == WaitReason.not_approved:
            message_id = Comment.WaitingForApproval
            params = {"approvals_left": str(self._approvals_left())}
        elif reason == WaitReason.pipeline_running:
            last_pipeline = self._get_last_pipeline()
            assert last_pipeline is not None
            message_id = Comment.WaitingForPipeline
            params = {"pipeline_id": last_pipeline.id, "pipeline_url": last_pipeline.web_url}
        else:
            assert reason is None
            return

        self.add_comment(robocat.comments.Message(message_id, params))

    def unset_wait_state(self) -> None:
        self._mr.award_emoji.delete(Emoji.WAIT, own=True)

    @traced_step("merge")
    def merge(self) -> bool:
        if self._mr.is_merged:
            logger.info(f"{self}: Already merged")
            return True

        logger.info(f"{self}: Trying to merge")
        try:
            result = self._mr.merge()
        except GitlabMRClosedError as e:
            # This is a workaround for unexpected "mergeable" value in "detailed_merge_status"
            # field instead of "need_rebase". TODO: Remove this as soon as possible.
            logger.info(f"{self}: Cannot merge the MR: {e}. Probably, rebase is required")
            self._rebase()
            return False
        except GitlabHttpError as error:
            if error.response_code != 400:
                raise
            logger.info(f"{self}: GitLab rejected the merge: {error}")
            self.update_unfinished_post_merging_flag(False)  # Nothing was merged.
            self._explain_gitlab_rejection(Comment.MergeRejected, reason=str(error.error_message))
            return False

        if result == MergeResult.ADDED_TO_MERGE_TRAIN:
            logger.info(
                f"{self}: Queued in merge train; not yet merged. Skipping post-merge actions "
                f"until the train completes the merge.")
            return False

        try:
            message = robocat.comments.Message(
                id=Comment.MrMerged, params={"branch": self._mr.target_branch})
            self.add_comment(message)
        except GitlabError as e:
            logger.error(f"{self}: Failed to add \"MR merged\" comment: {e}")

        return True

    def _explain_gitlab_rejection(self, comment: Comment, **params: str) -> None:
        """Post why GitLab refused the merge or rebase, once for each commit of the MR."""
        if find_last_comment(
                notes=self.notes(),
                message_id=comment,
                condition=lambda note: note.sha == self._mr.sha):
            return
        self.add_comment(robocat.comments.Message(comment, {
            **params, "bot_gitlab_username": self._current_user}))

    @traced_step("rebase")
    def _rebase(self) -> None:
        """Ask GitLab to rebase the MR; explain a 403 refusal (e.g. a fork) instead of raising."""
        try:
            self._mr.rebase()
        except GitlabMRRebaseError as error:
            if error.response_code != 403:
                raise
            logger.info(f"{self}: GitLab rejected the rebase: {error}")
            reason = str(error.error_message)
            comment = next(
                (comment for text, comment in self._REBASE_REFUSALS.items() if text in reason),
                Comment.RebaseRejected)
            self._explain_gitlab_rejection(comment, reason=reason)

    def create_thread(
            self,
            message: robocat.comments.Message,
            message_data: dict[str, Any] | None = None,
            file: str | None = None,
            line: int | None = None,
            autoresolve: bool = False) -> bool:
        if file is not None and line is not None:
            latest_diff = self._mr.latest_diff()
            position = {
                "base_sha": latest_diff.base_commit_sha,
                "start_sha": latest_diff.start_commit_sha,
                "head_sha": latest_diff.head_commit_sha,
                "position_type": "text",
                "new_line": line,
                "new_path": file,
            }
        else:
            position = None

        body = message.format_body(str(
            NoteDetails(message_id=message.id, sha=self._mr.sha, data=(message_data or {}))))
        return self._mr.create_discussion(body=body, position=position, autoresolve=autoresolve)

    def is_follow_up(self):
        if self._mr.award_emoji.find(Emoji.FOLLOWUP_MERGE_REQUEST, own=True):
            return True

        if self._mr.description and self._FOLLOWUP_DESCRIPTION_RE.search(self._mr.description):
            return True

        if any(c for c in self._mr.commits() if self._FOLLOWUP_DESCRIPTION_RE.search(c.message)):
            return True

        return False

    def get_original_mr_id(self) -> int | None:
        """Returns the original MR ID if this MR is a follow-up MR, otherwise returns None."""
        if not self.is_follow_up():
            return None

        follow_up_initial_note = find_first_comment(
            notes=self.notes(), message_id=Comment.FollowUpInitialMessage)
        if not follow_up_initial_note:
            logger.warning(f"{self}: Cannot find initial follow-up comment")
            return None
        return (
            int(follow_up_initial_note.additional_data["original_mr_id"])
            if "original_mr_id" in follow_up_initial_note.additional_data
            else None)

    def add_follow_up_creation_comment(self, branch: str, url: str, successful: bool):
        if successful:
            message = robocat.comments.Message(
                id=Comment.FollowUpCreationSuccessful, params={"branch": branch, "url": url})
        else:
            message = robocat.comments.Message(
                id=Comment.FollowUpCreationFailed, params={"branch": branch})
        self.add_comment(message)

    def get_merged_commits(self) -> list[str]:
        if not self._mr.is_merged:
            return []

        if self._mr.squash_commit_sha is not None:
            return [self._mr.squash_commit_sha[0:12]]

        return [c.id[0:12] for c in self._mr.commits()]

    def add_workflow_problem_info(self, problem: robocat.comments.Message, is_blocker: bool):
        self.create_thread(problem)

        if is_blocker:
            self._mr.award_emoji.create(Emoji.BAD_ISSUE)

    def ensure_no_workflow_errors(self, error_notes: list[Note]):
        self._mr.award_emoji.delete(Emoji.SUSPICIOUS_ISSUE, own=True)
        if self._mr.award_emoji.delete(Emoji.BAD_ISSUE, own=True):
            self.add_comment(robocat.comments.Message(id=Comment.WorkflowOk))

        for note in error_notes:
            if not note.resolvable:
                continue
            assert note.discussion_id is not None
            self._mr.resolve_discussion(note.discussion_id)

    def squash_locally_if_needed(self, repo: automation_tools.git.Repo):
        if not self._mr.squash or len(list(self._mr.commits())) <= 1:
            return

        project = self._get_project(self._mr.source_branch_project_id, lazy=False)
        latest_diff = self._mr.latest_diff()
        commit_message = f"{self._mr.title}\n\n{self._mr.description}"
        try:
            mr_author = self._gitlab.get_git_user_info_by_username(self._mr.author.username)
        except RuntimeError as exc:
            logger.warning(f"{self}: Cannot squash commits locally: {exc}")
            self.add_comment(robocat.comments.Message(
                id=Comment.CannotSquashForInactiveAuthor,
                params={"username": self._mr.author.username}))
            return
        try:
            with step_span("squash"):
                repo.squash(
                    remote=project.namespace, url=project.ssh_url, branch=self._mr.source_branch,
                    message=commit_message, base_sha=latest_diff.base_commit_sha, author=mr_author)
        except git.BadName as exc:
            remote_url = f"{project.ssh_url}:{project.namespace}"
            logger.warning(
                f"{self}: Cannot squash commits locally: {exc}. Most likely there is no "
                f"{self._mr.source_branch!r} branch in {remote_url!r}")

            self.add_comment(robocat.comments.Message(id=Comment.CannotSquashLocally))
            return

    def add_robocat_approval(self):
        if not self._mr.ensure_approve():
            self.add_comment(robocat.comments.Message(
                id=Comment.CannotApproveAsUser, params={"username": self._current_user}))

    def remove_robocat_approval(self):
        self._mr.ensure_unapprove()

    def notes(self, bot_only: bool = True) -> list[Note]:
        all_notes = [Note(note_data) for note_data in self._mr.notes_data()]
        if bot_only and self._current_user:
            return [n for n in all_notes if n.author == self._current_user]
        return all_notes

    def add_issue_not_finalized_notification(self, issue_key: str):
        message = robocat.comments.Message(
            id=Comment.FollowUpIssueNotMovedToQA, params={"issue_key": issue_key})
        self.add_comment(message)

    def last_pipeline_check_job_status(self, job_name: str) -> JobStatus | None:
        if pipeline := self._get_last_pipeline(include_skipped=True):
            if job := pipeline.get_job_by_name(job_name):
                if job.failed_without_result:
                    return JobStatus.other  # No check result: wait for the job to run again.
                if job.status == JobStatus.failed:
                    match pipeline.job_script_start(job):
                        case ScriptStart.not_started:
                            return JobStatus.other
                        case ScriptStart.started | ScriptStart.unknown:
                            return JobStatus.failed
                return job.status
        return None

    def last_pipeline_enforce_job_run(self, job_name: str) -> bool:
        if pipeline := self._get_last_pipeline(include_skipped=True):
            job = pipeline.get_job_by_name(job_name)
            if job and job.status != JobStatus.running:
                pipeline.play_job(job)
                return True
        return False

    @property
    def is_mr_assigned_to_current_user(self) -> bool:
        return self._current_user in self._mr.assignees

    def assign_to_new_mr(
            self, user_id: int, skip_authors: list[str], ready_since: datetime,
            max_age_days: int) -> bool:
        """Assign Robocat to an MR ready since then, unless a rule of auto-assign forbids it."""
        if self._mr.is_closed or self._mr.is_merged or self._mr.work_in_progress:
            return False

        if self.is_opted_out(skip_authors):
            return False

        if self._became_ready_at() < ready_since or self._is_old(max_age_days):
            return False

        if self._mr.get_approvals_info().approvals_required == 0:
            logger.info(f"{self}: The MR needs no approval; Robocat does not assign itself.")
            return False

        if self._mr.targets_branch_of_open_mr():
            logger.info(
                f"{self}: The target branch {self._mr.target_branch!r} belongs to another open "
                "MR; Robocat does not assign itself.")
            return False

        logger.info(f"{self}: New MR; Robocat assigns itself.")
        self._mr.add_assignee(user_id)
        return True

    def is_opted_out(self, skip_authors: list[str]) -> bool:
        """Whether the author is in skip_authors, or Robocat was an assignee before."""
        author = self._mr.author.username
        if author.lower() in {skipped_author.lower() for skipped_author in skip_authors}:
            logger.info(
                f"{self}: The author {author} is in auto_assign_skip_authors; Robocat leaves "
                "this MR alone.")
            return True

        if self._was_assignee():
            logger.info(
                f"{self}: Robocat was an assignee of this MR before; it leaves this MR alone.")
            return True

        return False

    def _was_assignee(self) -> bool:
        """Whether a GitLab system note shows that Robocat was ever an assignee of the MR."""
        if not self._current_user:
            return False
        mention = re.compile(rf"@{re.escape(self._current_user)}\b")
        return any(
            note.get("system") and "assigned" in note["body"] and mention.search(note["body"])
            for note in self._mr.notes_data())

    def _became_ready_at(self) -> datetime:
        """When the MR last left Draft, or was created if it never was a draft."""
        return max((
            datetime.fromisoformat(note["created_at"]) for note in self._mr.notes_data()
            if note.get("system") and "as **ready**" in note["body"]),
            default=self._mr.created_at)

    def _is_old(self, max_age_days: int) -> bool:
        """Whether the MR was created max_age_days ago or more."""
        return datetime.now(timezone.utc) - self._mr.created_at >= timedelta(days=max_age_days)

    def unassign_from_old_mr(self, max_age_days: int) -> bool:
        """Unassign Robocat once from an MR created max_age_days ago or more; True if it did."""
        if not self._is_old(max_age_days):
            return False
        if find_last_comment(notes=self.notes(), message_id=Comment.UnassignedFromOldMr):
            return False

        logger.info(f"{self}: The MR was created {max_age_days} or more days ago; unassigning.")
        self._mr.unassign_current_user()
        self.add_comment(robocat.comments.Message(
            id=Comment.UnassignedFromOldMr, params={"days": max_age_days}))
        return True

    def update_comment_data(self, note_id: int, data: dict[str, Any]) -> bool:
        if not (note_data := self._mr.note_data(note_id)):
            return False

        note = Note(note_data)
        if note.message_id is None:
            logger.warning(
                f"{self}: Not updating the data of note {note_id}: its Robocat details are "
                "missing or could not be parsed.")
            return False

        note.update_details(NoteDetails(message_id=note.message_id, sha=note.sha, data=data))
        self._mr.update_note(note_id=note_id, body=note.body)
        return True

    def prepare_to_merge(self, repo: automation_tools.git.Repo) -> bool:
        if self._mr.is_merged:
            return True

        if self._mr.is_rebase_needed:
            self.squash_locally_if_needed(repo)  # Else GitLab squashes: no new pipeline.
            self._rebase()
            return False

        if self._mr.is_pipeline_run_needed:
            self._run_pipeline(RunPipelineReason.needed_by_project_settings)
            return False

        # Re-fetch MR data to guard against race conditions where the target
        # branch moved or a new pipeline started since we last checked.
        self._mr.refresh()

        if self._mr.is_rebase_needed:
            self._rebase()
            return False

        if self._mr.is_pipeline_run_needed:
            self._run_pipeline(RunPipelineReason.needed_by_project_settings)
            return False

        return self._mr.is_mergeable
