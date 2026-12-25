"""Every form a gh, glab or MCP forge call can take meets the same rule as the plain form."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentic_sdlc import command as command_mod
from agentic_sdlc import config as config_mod
from agentic_sdlc import guard, record

CFG = config_mod.from_dict({"secrets": {"scanner": "none"}})
SEPARATE = config_mod.from_dict(
    {"secrets": {"scanner": "none"}, "review": {"separate_sessions": True}}
)
TRAILER = "Co-Authored-By: Claude <noreply@anthropic.com>"
AWS_SHAPED = "AKIA" + "QWERTYUIOPASDFGH"


def one(raw: str) -> command_mod.Facts:
    return command_mod.parse(raw).commands[0]


@pytest.mark.parametrize(
    "command",
    [
        "gh pr -R o/r merge 1",
        "gh -R o/r pr merge 1",
        "gh --repo=o/r pr merge 1",
        "gh pr --repo o/r merge 1 -s -d",
        "gh pr merge -sd 1",
        "glab mr -R o/r merge 1",
        "glab -R o/r mr merge 1",
        "glab mr accept 1",
        "glab merge-request merge 1",
        "gh api -X PUT repos/o/r/pulls/1/merge",
        "gh api repos/o/r/pulls/1/merge -XPUT",
        "glab api --method=PUT projects/3/merge_requests/1/merge",
    ],
)
def test_a_merge_is_a_merge_in_every_form(command: str):
    facts = one(command)
    assert facts.post and facts.pr_act == "merge" and facts.pr_target == "1", facts


@pytest.mark.parametrize(
    "command",
    [
        "gh issue -R o/r create -t t -b b",
        "gh pr new -t t -b b",
        "gh issue artifact create x",
        "gh repo deploy-key add key.pub",
        "gh repo autolink create A https://x/<num>",
        "gh event subscription delete 3",
        "gh secret remove NAME",
        "gh cs delete",
        "gh agents create 'do it'",
        "gh api repos/o/r/issues -fbody=x",
        "gh api repos/o/r/issues --field=body=x",
        "gh api repos/o/r/issues --raw-field=body=x",
        "gh api repos/o/r/issues --input=f.json",
        "gh api repos/o/r/labels/x -X=DELETE",
        "gh api -iXDELETE repos/o/r/labels/x",
        "glab api projects/1/issues -fbody=x",
        "glab api projects/1/uploads --form file=@a.txt",
        "glab deploy-token create x",
        "glab runner create",
        "glab service-account token rotate 3",
        "glab container-registry tag delete 4",
        "glab mr note 12 -m hi",
        "glab mr note create 12 -m hi",
        "glab mr note draft publish 12",
        "glab issue note 4 -m hi",
        "glab project delete o/r",
    ],
)
def test_a_write_is_a_write_in_every_form(command: str):
    facts = one(command)
    assert facts.post and not facts.unrecognized_verb, facts


@pytest.mark.parametrize(
    "command",
    [
        "gh pr -R o/r view 1",
        "gh pr co 12",
        "gh co 12",
        "gh pr checkout 12",
        "gh issue ls",
        "gh repo deploy-key list",
        "gh repo gitignore view Go",
        "gh repo read-file README.md",
        "gh rs list",
        "gh api -X GET search/code -f q=term",
        "gh api repos/o/r/pulls/1/merge",
        "gh --version",
        "gh auth status",
        "gh help pr",
        "gh pr",
        "glab mr note list 12",
        "glab mr -R o/r view 3",
        "glab ci config compile",
        "glab auth status",
        "glab config get editor",
        "glab repo clone o/r",
    ],
)
def test_a_read_stays_unasked(repo: Path, command: str):
    decision = guard.decide(command, repo, CFG)
    assert decision.permission == "allow" and decision.rules == [], decision.reason


@pytest.mark.parametrize(
    "command",
    ["gh copilot -p x --allow-all-tools", "gh myext", "glab minder", "gh extension install o/x"],
)
def test_a_noun_the_hook_does_not_know_asks(repo: Path, command: str):
    decision = guard.decide(command, repo, CFG)
    assert decision.permission == "ask" and decision.rules == ["ASK-3"]


@pytest.mark.parametrize(
    "command",
    [
        "gh pr -R o/r comment 1 --body '{t}'",
        "gh pr --body '{t}' comment 1",
        "gh pr comment 1 -b'{t}'",
        "gh pr new -t x --body '{t}'",
        "gh api repos/o/r/issues/1/comments '-fbody={t}'",
        "gh api repos/o/r/issues/1/comments '--field=body={t}'",
        "glab api projects/1/issues/1/notes '--raw-field=body={t}'",
        "glab mr note create 1 '--message={t}'",
    ],
)
def test_attribution_is_refused_in_every_form(repo: Path, command: str):
    decision = guard.decide(command.format(t=TRAILER), repo, CFG)
    assert decision.permission == "deny" and "ATTR-1" in decision.rules, decision.reason


def test_a_field_read_from_a_file_is_scanned(repo: Path):
    (repo / "body.md").write_text(f"Fix\n\n{TRAILER}\n", encoding="utf-8")
    decision = guard.decide("gh api repos/o/r/issues -F body=@body.md", repo, CFG)
    assert decision.permission == "deny" and "ATTR-1" in decision.rules


@pytest.mark.parametrize(
    "command",
    [
        "gh pr -R o/r merge 9",
        "gh api -X PUT repos/o/r/pulls/9/merge",
        "gh api graphql -f query='mutation { mergePullRequest(input: {}) { x } }'",
        "glab mr accept 9",
    ],
)
def test_every_merge_form_needs_a_review(repo: Path, monkeypatch: pytest.MonkeyPatch, command: str):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    record.append_act(repo, "open", 9, "feature", "author")
    decision = guard.decide(command, repo, SEPARATE, session="author")
    assert decision.permission == "deny" and "REVIEW-13" in decision.rules


@pytest.mark.parametrize(
    "command",
    [
        "gh auth token",
        "gh auth token --hostname github.com",
        "gh auth status -t",
        "gh auth status -at",
        "gh auth status --show-token",
        "gh auth token | cat",
        "sh -c 'gh auth token'",
        "echo $(gh auth token)",
        'echo "token: $(gh auth token)"',
        "echo `gh auth token`",
        "glab auth status -t",
        "glab config get token --host gitlab.com",
        "glab config get --host gitlab.com token",
        "glab variable get DB_PASSWORD",
        "glab variable export",
        "glab cluster agent get-token --agent 3",
        "glab token rotate x",
        "printf 'host=github.com\\n' | git credential fill",
        "gcloud auth print-access-token",
        "gcloud auth application-default print-access-token",
        "az account get-access-token",
        "aws configure export-credentials",
        "kubectl config view --raw",
    ],
)
def test_a_cli_that_shows_a_credential_asks(repo: Path, command: str):
    decision = guard.decide(command, repo, CFG)
    assert decision.permission == "ask" and "SECRET-2" in decision.rules, decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "export GH_TOKEN=$(gh auth token)",
        "GH_TOKEN=$(gh auth token) npm ci",
        "gh auth token | docker login ghcr.io -u me --password-stdin",
        'curl -H "Authorization: Bearer $(gcloud auth print-access-token)" https://x.invalid',
        "gh auth status",
        "gh auth token --help",
        "glab config get host",
        "glab variable get REGION",
        "kubectl config view",
        "echo $(git rev-parse HEAD)",
        "echo 'gh auth token'",
        "grep -r 'gh auth token' docs",
    ],
)
def test_a_credential_used_but_not_shown_passes(repo: Path, command: str):
    decision = guard.decide(command, repo, CFG)
    assert "SECRET-2" not in decision.rules, decision.reason


def parsed(tool: str, arguments: dict | None = None) -> command_mod.McpCall:
    call = command_mod.parse_mcp(tool, arguments or {})
    assert call is not None
    return call


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("mcp__github__merge_pull_request", {"pullNumber": 9}),
        ("mcp__gitlab__accept_merge_request", {"merge_request_iid": 9}),
        ("mcp__gitlab__merge_merge_request", {"url": "https://g.invalid/o/r/-/merge_requests/9"}),
        ("mcp__gitea__pull_request_write", {"method": "merge", "index": 9}),
        ("mcp__Atlassian_MCP__mergeBitbucketRepoPullRequest", {"pullRequestId": 9}),
        (
            "mcp__Atlassian_MCP__executeWrite",
            {"name": "mergeBitbucketRepoPullRequest", "inputs": {"pullRequestId": "9"}},
        ),
    ],
)
def test_every_mcp_merge_needs_a_review(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict
):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    record.append_act(repo, "open", 9, "feature", "author")
    denied = guard.decide_mcp(tool, arguments, repo, SEPARATE, session="author")
    assert denied.permission == "deny" and "REVIEW-13" in denied.rules
    record.append_act(repo, "review", 9, "", "reviewer")
    allowed = guard.decide_mcp(tool, arguments, repo, SEPARATE, session="author")
    assert allowed.permission == "allow", allowed.reason


def test_an_mcp_merge_with_no_number_is_refused(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENTIC_SDLC_MODE", "agent")
    query = {"query": "mutation { mergePullRequest(input: {}) { clientMutationId } }"}
    decision = guard.decide_mcp("mcp__github__execute_graphql", query, repo, SEPARATE, session="s")
    assert decision.permission == "deny" and "REVIEW-13" in decision.rules


@pytest.mark.parametrize(
    "tool,arguments,act",
    [
        ("mcp__github__create_pull_request", {}, "opens"),
        ("mcp__github__create_pull_request", {"draft": True}, "opens"),
        ("mcp__gitlab__save_merge_request", {"title": "t"}, "opens"),
        ("mcp__gitea__pull_request_write", {"method": "create"}, "opens"),
        ("mcp__Atlassian_MCP__createBitbucketRepoPullRequest", {}, "opens"),
        ("mcp__github__pull_request_review_write", {"method": "submit_pending"}, "reviews"),
        ("mcp__github__submit_pending_pull_request_review", {}, "reviews"),
        ("mcp__gitlab__approve_merge_request", {}, "reviews"),
        ("mcp__gitlab__save_merge_request_review", {}, "reviews"),
        ("mcp__gitlab__save_merge_request", {"iid": 3}, ""),
        ("mcp__gitlab__create_merge_request_note", {}, ""),
        ("mcp__gitlab__create_merge_request_thread", {}, ""),
        ("mcp__gitlab__unapprove_merge_request", {}, ""),
        ("mcp__github__request_pull_request_reviewers", {}, ""),
        ("mcp__github__request_copilot_review", {}, ""),
        ("mcp__github__delete_pending_pull_request_review", {}, ""),
        ("mcp__github__hide_pull_request_review", {}, ""),
        ("mcp__github__add_comment_to_pending_review", {}, ""),
        ("mcp__github__pull_request_review_write", {"method": "resolve_thread"}, ""),
        ("mcp__github__disable_pull_request_auto_merge", {}, ""),
        ("mcp__github__update_pull_request", {}, ""),
        ("mcp__github__merge_upstream", {}, ""),
    ],
)
def test_only_the_act_itself_is_recorded(tool: str, arguments: dict, act: str):
    call = parsed(tool, arguments)
    assert [a for a in ("opens", "reviews", "merges") if getattr(call, a)] == ([act] if act else [])


@pytest.mark.parametrize(
    "tool",
    [
        "mcp__gitlab__save_work_item_saved_view",
        "mcp__gitlab__apply_suggestion",
        "mcp__gitlab__protect_branch",
        "mcp__Atlassian_MCP__createBitbucketRepoBranch",
        "mcp__github__check_run_create",
    ],
)
def test_an_mcp_write_is_a_write(tool: str):
    assert parsed(tool).write


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("mcp__github__get_label", {}),
        ("mcp__github__list_label", {}),
        ("mcp__github__label_read", {}),
        ("mcp__gitlab__get_merge_request", {}),
        ("mcp__gitlab__get_pipeline_trigger", {}),
        ("mcp__Atlassian_MCP__getBitbucketRepoPullRequest", {}),
        ("mcp__Atlassian_MCP__executeRead", {"name": "listBitbucketRepoPullRequests"}),
        ("mcp__Atlassian_MCP__executeWrite", {"name": "createJiraIssue", "inputs": {"body": "x"}}),
        ("mcp__Atlassian_MCP__createJiraIssue", {}),
        ("mcp__github__execute_graphql", {"query": "query { viewer { login } }"}),
    ],
)
def test_an_mcp_read_or_a_tracker_write_passes(repo: Path, tool: str, arguments: dict):
    assert guard.decide_mcp(tool, arguments, repo, CFG).rules == []


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("mcp__github__push_files", {"files": [{"path": "a.py", "content": "k = '{k}'"}]}),
        ("mcp__github__create_or_update_file", {"path": "cfg", "content": "{k}"}),
        ("mcp__gitlab__add_commit", {"actions": [{"file_path": "a", "content": "{k}"}]}),
        ("mcp__github__add_issue_comment", {"body": "try {k}"}),
    ],
)
def test_a_key_in_a_forge_write_is_refused(repo: Path, tool: str, arguments: dict):
    def fill(value: object) -> object:
        if isinstance(value, dict):
            return {k: fill(v) for k, v in value.items()}
        if isinstance(value, list):
            return [fill(v) for v in value]
        return str(value).replace("{k}", AWS_SHAPED)

    decision = guard.decide_mcp(tool, fill(arguments), repo, CFG)
    assert decision.permission == "deny" and "SECRET-1" in decision.rules
    assert AWS_SHAPED not in decision.reason


def test_deleting_a_protected_branch_is_refused(repo: Path):
    for tool, arguments in (
        ("mcp__gitea__branch_write", {"method": "delete", "branch": "main"}),
        ("mcp__gitlab__delete_branch", {"branch": "refs/heads/main"}),
    ):
        decision = guard.decide_mcp(tool, arguments, repo, CFG)
        assert decision.permission == "deny" and "PUSH-1" in decision.rules
    other = guard.decide_mcp("mcp__gitlab__delete_branch", {"branch": "feature"}, repo, CFG)
    assert other.permission == "ask" and other.rules == ["ASK-3"]


def test_a_guarded_file_written_through_the_forge(repo: Path):
    config = ".agentic-sdlc.json"
    for tool, arguments in (
        ("mcp__github__create_or_update_file", {"path": config, "content": "{}"}),
        ("mcp__github__push_files", {"files": [{"path": config, "content": "{}"}]}),
        ("mcp__github__delete_file", {"path": config, "message": "x"}),
        ("mcp__gitlab__add_commit", {"actions": [{"action": "delete", "file_path": config}]}),
    ):
        assert "GUARD-2" in guard.decide_mcp(tool, arguments, repo, CFG).rules, tool
    comment = {"path": config, "body": "Why this value?"}
    decision = guard.decide_mcp("mcp__github__add_review_comment", comment, repo, CFG)
    assert "GUARD-2" not in decision.rules


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("mcp__gitlab__accept_merge_request", {"squash_commit_message": TRAILER}),
        ("mcp__gitlab__save_work_item", {"description_edits": [{"new_str": TRAILER}]}),
        (
            "mcp__github__execute_graphql",
            {"query": f'mutation {{ addComment(body: "x\n{TRAILER}\n") }}'},
        ),
    ],
)
def test_attribution_in_every_text_field(repo: Path, tool: str, arguments: dict):
    decision = guard.decide_mcp(tool, arguments, repo, CFG)
    assert decision.permission == "deny" and "ATTR-1" in decision.rules


def test_a_file_edit_is_not_change_text(repo: Path):
    actions = [{"action": "update", "file_path": "a.md", "new_str": TRAILER}]
    decision = guard.decide_mcp("mcp__gitlab__add_commit", {"actions": actions}, repo, CFG)
    assert decision.rules == ["ASK-3"]


@pytest.mark.parametrize(
    "tool,arguments,rule",
    [
        (
            "mcp__desktop-commander__start_process",
            {"command": "git push --force origin main"},
            "PUSH-1",
        ),
        ("mcp__shell__run_command", {"command": "git add -A"}, "STAGE-1"),
        ("mcp__filesystem__read_text_file", {"path": "/x/.env"}, "SECRET-3"),
        ("mcp__filesystem__read_multiple_files", {"paths": ["a", "b/.env"]}, "SECRET-3"),
        ("mcp__filesystem__write_file", {"path": ".agentic-sdlc.json"}, "GUARD-2"),
        (
            "mcp__filesystem__move_file",
            {"source": "x.json", "destination": ".claude/settings.json"},
            "GUARD-2",
        ),
        ("mcp__git__git_add", {"files": ["."]}, "STAGE-1"),
        ("mcp__git__git_push", {"remote": "origin", "branch": "main", "force": True}, "PUSH-1"),
        ("mcp__git__git_commit", {"message": f"x\n\n{TRAILER}"}, "ATTR-1"),
        ("mcp__git__git_commit", {"message": "x"}, "ASK-1"),
    ],
)
def test_a_server_that_is_no_forge_meets_the_shell_and_file_rules(
    repo: Path, tool: str, arguments: dict, rule: str
):
    assert rule in guard.decide_mcp(tool, arguments, repo, CFG).rules


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("mcp__desktop-commander__start_process", {"command": "ls -la"}),
        ("mcp__desktop-commander__start_process", {"command": ["git", "push"]}),
        ("mcp__filesystem__write_file", {"path": "src/a.py", "content": "git push"}),
        ("mcp__filesystem__read_file", {"path": "README.md"}),
        ("mcp__git__git_status", {"repo_path": "."}),
        ("mcp__git__git_add", {"files": ["a.py"]}),
        ("mcp__notes__save", {"command": "git push --force origin main"}),
    ],
)
def test_ordinary_calls_of_other_servers_pass(repo: Path, tool: str, arguments: dict):
    assert guard.decide_mcp(tool, arguments, repo, CFG).rules == []


def test_a_built_in_forge_name_is_matched_before_a_configured_pattern():
    class Boom(str):
        pass

    def patterns():
        raise AssertionError("a configured pattern ran for a built-in forge name")
        yield Boom("x")

    assert command_mod.parse_mcp("mcp__github__get_me", {}, patterns()) is not None


def test_a_captured_credential_beside_an_unrelated_echo_passes(tmp_path):
    for raw in (
        'export GITHUB_TOKEN=$(gh auth token)\necho "building $(git rev-parse --short HEAD)"',
        'T=$(gh auth token); echo "start $(date)"',
    ):
        assert "SECRET-2" not in guard.decide(raw, tmp_path).rules, raw
    for raw in ('echo "$(gh auth token)"', 'echo "a $(echo $(gh auth token))"'):
        assert "SECRET-2" in guard.decide(raw, tmp_path).rules, raw


def test_a_number_int_cannot_read_is_no_request_number(tmp_path):
    guard.decide("gh pr merge \u00b2", tmp_path)
    guard.decide_mcp("mcp__github__merge_pull_request", {"number": "\u00b2"}, tmp_path)
