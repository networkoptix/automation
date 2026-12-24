## Copyright 2018-present Network Optix, Inc. Licensed under MPL 2.0: www.mozilla.org/MPL/2.0/


from pydantic import BaseModel, Field

# Refer to the Pydantic documentation for information about how to extend and modify the
# configuration schema: https://docs.pydantic.dev/2.4/.
# Note that certain fields may not exist in all repo configurations, so use "| None" where
# appropriate.


class JiraConfig(BaseModel):
    url: str = Field(description="URL to the JIRA instance.")
    login: str = Field(description="Username for API requests.")
    password: str = Field(description="Password or token for API requests.")
    timeout: int = Field(
        description="Timeout (in seconds) for API requests.", default=10)
    retries: int = Field(description="Number of retries for API requests.", default=3)
    project_keys: list[str] = Field(
        description=(
            "List of JIRA project keys to work with. Deprecated - use project_mapping instead."),
        default=[])
    project_mapping: dict[str, str] = Field(
        description="Default GitLab Projects for supported Jira Projects.", default={})


class RepoConfig(BaseModel):
    path: str = Field(description="Path where the repository should be cloned to.")
    url: str = Field(description="Git URL to the repository.")
    need_code_owner_approval: bool = Field(
        description="If code owner approval is needed for merging.", default=False)
    unassign_after_days: int = Field(
        description="Robocat unassigns itself from an MR created this many days ago or more, and "
                    "does not assign itself to it.",
        default=90, ge=1)
    auto_assign: bool = Field(
        description="Robocat assigns itself to each MR that opens ready or leaves Draft, unless "
                    "it was an assignee before, the MR needs no approval, or its target branch "
                    "belongs to another open MR.",
        default=False)
    auto_assign_skip_authors: list[str] = Field(
        description="GitLab usernames whose MRs Robocat leaves alone, unless it is an assignee.",
        default=[])


class ApprovalRuleConfig(BaseModel):
    patterns: list[str] = Field(
        description="List of path patterns where this rule applies.")
    approvers: list[str] = Field(
        description="List of gitlab usernames that are allowed to approve.")


class ApproveRulesetConfig(BaseModel):
    relevance_checker: str = Field(
        description="Name of a function that decides if the rule is relevant.")
    rules: list[ApprovalRuleConfig] = Field(description="List of approval rules.")


class ApproveRulesetEntryConfig(BaseModel):
    approve_ruleset: ApproveRulesetConfig = Field(description="The approval ruleset.")


class CommonRuleConfig(BaseModel):
    excluded_issue_title_patterns: list[str] | None = Field(
        description="List of regular expressions that are checked against the MR title. When "
        "at least one expression is matching, the rule is skipped.",
        default=None)


class JobStatusCheckRuleConfig(CommonRuleConfig):
    open_source: ApproveRulesetEntryConfig = Field(
        description="The approval ruleset for open source.")
    apidoc: ApproveRulesetEntryConfig | None = Field(
        description="The approval ruleset for apidoc changes.", default=None)
    code_owner_approval: ApproveRulesetEntryConfig | None = Field(
        description="The approval ruleset for checking changes by code owners.", default=None)


class RelatedMergeRequestRuleConfig(CommonRuleConfig):
    trigger_title_pattern: str = Field(
        description="Regex for detecting issues in the base project to trigger this rule.")
    issue_keys_pattern: str = Field(
        description="Regex for finding related issues in the issue text.")
    related_projects: list[str] = Field(
        description="List of related JIRA projects.")
    action: str


class ProcessRelatedMergeRequestRuleConfig(BaseModel):
    rules: list[RelatedMergeRequestRuleConfig] = Field(
        description="List of rules for processing related Merge Requests.")


class NxSubmoduleCheckRuleConfig(CommonRuleConfig):
    nx_submodule_dirs: list[str] = Field(
        description="List of directories that are considered Nx Submodules.")


class PipelineConfig(BaseModel):
    autorun_stage: str | None = Field(
        description="Name of the stage that should trigger the pipeline to run automatically.",
        default=None)


class FollowUpRuleConfig(CommonRuleConfig):
    pass


class EssentialRuleConfig(CommonRuleConfig):
    pass


class WorkflowCheckRuleConfig(CommonRuleConfig):
    pass


class CommitMessageRuleConfig(CommonRuleConfig):
    pass


class InfoLinkConfig(BaseModel):
    title: str = Field(description="Text of the link.", min_length=1)
    url: str = Field(description="HTTPS address of the link.", pattern=r"^https://\S+$")


class InfoCommandConfig(BaseModel):
    links: list[InfoLinkConfig] = Field(
        description="Links that Robocat posts as the answer to the \"info\" command.",
        min_length=1)


class Config(BaseModel):
    jira: JiraConfig
    repo: RepoConfig
    pipeline: PipelineConfig | None = None
    enabled_rules: list[str] | None = None
    job_status_check_rule: JobStatusCheckRuleConfig | None = None
    nx_submodule_check_rule: NxSubmoduleCheckRuleConfig | None = None
    follow_up_rule: FollowUpRuleConfig | None = None
    essential_check_rule: EssentialRuleConfig | None = None
    workflow_check_rule: WorkflowCheckRuleConfig | None = None
    commit_message_check_rule: CommitMessageRuleConfig | None = None
    info_command: InfoCommandConfig | None = None
