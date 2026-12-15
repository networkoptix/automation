## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/

import logging
from collections.abc import Iterable

import robocat.comments
import robocat.merge_request_actions.follow_up_actions
from automation_tools.jira import JiraAccessor
from robocat.comments import Comment
from robocat.config import Config
from robocat.merge_request_manager import MergeRequestManager
from robocat.project_manager import ProjectManager

logger = logging.getLogger(__name__)


class BaseCommand:
    # Set by the `robocat_command` class decorator.
    verb: str
    verb_aliases: set[str]
    should_handle_mr_after_run: bool
    _confirmation_message_id: Comment

    def __init__(self, *args):
        self.command = args[0]
        logger.debug(f'Preparing command "{self.verb}" with parameters {args!r}')

    def __str__(self):
        return self.verb

    @classmethod
    def description(cls):
        return f"`{cls.verb}`: {cls.__doc__}"

    def run(self, mr_manager: MergeRequestManager, **_):
        logger.info(f'Executing "{self}" for {mr_manager}')
        mr_manager.add_comment(robocat.comments.Message(id=self._confirmation_message_id))


def robocat_command(
        verb: str,
        confirmation_message_id: Comment,
        aliases: Iterable[str] | None = None,
        process_mr: bool = False):
    def command_class_decorator(cls: type[BaseCommand]) -> type[BaseCommand]:
        cls.verb = verb
        cls.verb_aliases = {verb}
        if aliases:
            cls.verb_aliases.update(aliases)
        cls.should_handle_mr_after_run = process_mr
        cls._confirmation_message_id = confirmation_message_id
        return cls

    return command_class_decorator


@robocat_command(verb='process', confirmation_message_id=Comment.CommandProcess, process_mr=True)
class ProcessCommand(BaseCommand):
    """Manually initiate processing of the related Merge Request."""


@robocat_command(
    verb='run-pipeline',
    confirmation_message_id=Comment.CommandRunPipeline,
    aliases=['run_pipeline'])
class RunPipelineCommand(BaseCommand):
    """Manually run the pipeline for the related Merge Request."""

    def run(self, mr_manager: MergeRequestManager, **kwargs):
        super().run(mr_manager, **kwargs)
        mr_manager.run_user_requested_pipeline()


@robocat_command(
    verb='follow-up',
    confirmation_message_id=Comment.CommandFollowUp,
    aliases=['follow_up'])
class FollowUpCommand(BaseCommand):
    """Execute follow-up actions for the related Merge Request."""

    def run(
            self,
            mr_manager: MergeRequestManager,
            config: Config,
            project_manager: ProjectManager,
            jira: JiraAccessor):
        super().run(mr_manager)
        if mr_manager.data.is_merged:
            robocat.merge_request_actions.follow_up_actions.create_follow_up_merge_requests(
                jira=jira,
                project_manager=project_manager,
                mr_manager=mr_manager,
                set_draft_flag=False,
                approve_by_robocat=config.repo.need_code_owner_approval,
                default_branch_project_mapping=config.jira.project_mapping)
        else:
            mr_manager.add_comment(robocat.comments.Message(
                id=Comment.CommandNotExecuted,
                params={
                    'command': self.command,
                    'explanation': (
                        'Refusing to execute follow-up actions upon unmerged Merge Request'),
                }))


@robocat_command(
    verb='draft-follow-up',
    confirmation_message_id=Comment.CommandSetDraftFollowUpMode,
    aliases=['draft_follow_up'])
class DraftFollowUpCommand(BaseCommand):
    '''Set the follow-up creation mode to "Draft".'''

    def run(
            self,
            mr_manager: MergeRequestManager,
            config: Config,
            project_manager: ProjectManager,
            jira: JiraAccessor):
        super().run(mr_manager)

        # Do nothing if the Merge Request is not merged. The follow-up creation mode is changed
        # by the fact of the presence of the confirming bot comment (the one with
        # 'CommandSetDraftFollowUpMode' id).
        if not mr_manager.data.is_merged:
            return

        # If the Merge Request is already merged, create the follow-up Merge Requests.
        mr_manager.add_comment(robocat.comments.Message(id=Comment.CommandFollowUp))
        robocat.merge_request_actions.follow_up_actions.create_follow_up_merge_requests(
            jira=jira,
            project_manager=project_manager,
            mr_manager=mr_manager,
            set_draft_flag=True,
            approve_by_robocat=config.repo.need_code_owner_approval,
            default_branch_project_mapping=config.jira.project_mapping)


@robocat_command(verb='info', confirmation_message_id=Comment.CommandInfo)
class InfoCommand(BaseCommand):
    """Show the links to the Robocat documentation and where to ask for help."""

    def run(self, mr_manager: MergeRequestManager, config: Config, **_):
        logger.info(f'Executing "{self}" for {mr_manager}')
        if not config.info_command:
            mr_manager.add_comment(robocat.comments.Message(
                id=Comment.CommandNotExecuted,
                params={
                    'command': self.command,
                    'explanation': 'no links are set in the Robocat configuration',
                }))
            return
        mr_manager.add_comment(robocat.comments.Message(
            id=self._confirmation_message_id,
            params={'links': "\n".join(
                f"- [{link.title}]({link.url})" for link in config.info_command.links)}))


@robocat_command(verb='help', confirmation_message_id=Comment.CommandHelp)
class HelpCommand(BaseCommand):
    """Show the list of Robocat commands."""

    def run(self, mr_manager: MergeRequestManager, **_):
        from robocat.commands import parser

        logger.info(f'Executing "{self}" for {mr_manager}')
        mr_manager.add_comment(robocat.comments.Message(
            id=self._confirmation_message_id,
            params={'command_list': "\n- ".join(
                cls.description() for cls in parser.command_classes())}))


@robocat_command(verb='__unknown__', confirmation_message_id=Comment.CommandUnknown)
class UnknownCommand(BaseCommand):
    '''Inform the user that the command is not recognized'''

    def run(self, mr_manager: MergeRequestManager, **_):
        logger.info(f'Executing "{self}" for {mr_manager}')
        mr_manager.add_comment(robocat.comments.Message(
            id=self._confirmation_message_id,
            params={'command': self.command}))
