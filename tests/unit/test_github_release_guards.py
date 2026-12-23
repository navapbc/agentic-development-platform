"""Checking and applying the GitHub settings that guard release provenance signing."""

from __future__ import annotations

import json
import subprocess

import pytest
from scripts import github_release_guards as guards

REPO = "example-org/agentic-development-platform"
ADMIN = {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}
SUBJECT_TEMPLATE = {
    "use_default": False,
    "include_claim_keys": ["repo", "context", "job_workflow_ref", "runner_environment"],
}


def _ruleset(
    ruleset_id: int,
    *,
    rules=("creation", "update", "deletion"),
    enforcement: str = "active",
    source_type: str = "Repository",
    bypass_actors=(ADMIN,),
) -> dict:
    return {
        "id": ruleset_id,
        "name": f"ruleset-{ruleset_id}",
        "target": "tag",
        "source_type": source_type,
        "enforcement": enforcement,
        "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
        "rules": [{"type": rule} for rule in rules],
        "bypass_actors": list(bypass_actors),
    }


class _GitHub:
    """Answer `gh api` commands from rulesets and a subject template, recording each call."""

    def __init__(
        self,
        rulesets: list[dict],
        template: dict | None = None,
        *,
        variables: dict[str, str] | None = None,
        environments: dict[str, dict] | None = None,
    ) -> None:
        self.rulesets = rulesets
        self.template = template or {"use_default": True}
        self.variables = variables or {}
        self.environments = environments or {}
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, command, **options) -> subprocess.CompletedProcess:
        assert command[:2] == ["gh", "api"]
        method = command[command.index("--method") + 1] if "--method" in command else "GET"
        endpoint = next(
            part for part in command[2:] if part.startswith(("repos/", "orgs/", "users/"))
        )
        body = json.loads(options["input"]) if options.get("input") else None
        self.calls.append((method, endpoint, body))
        path, _, query = endpoint.partition("?")
        listed = [
            {
                key: value
                for key, value in ruleset.items()
                if key in {"id", "name", "target", "source_type", "enforcement"}
            }
            for ruleset in self.rulesets
            if "includes_parents=true" in query or ruleset["source_type"] == "Repository"
        ]
        if method == "GET" and path == f"repos/{REPO}/rulesets":
            return self._answer(command, [listed] if "--slurp" in command else listed)
        if method == "GET" and path.startswith(f"repos/{REPO}/rulesets/"):
            ruleset_id = int(path.rsplit("/", 1)[1])
            return self._answer(command, next(r for r in self.rulesets if r["id"] == ruleset_id))
        if method == "GET" and path == f"repos/{REPO}/actions/oidc/customization/sub":
            return self._answer(command, self.template)
        if method == "GET" and path.startswith(f"repos/{REPO}/actions/variables/"):
            name = path.rsplit("/", 1)[1]
            if name not in self.variables:
                return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
            return self._answer(command, {"name": name, "value": self.variables[name]})
        if method == "GET" and path.startswith(f"repos/{REPO}/environments/"):
            name, _, rest = path.removeprefix(f"repos/{REPO}/environments/").partition("/")
            if name not in self.environments:
                return subprocess.CompletedProcess(command, 1, "", "gh: Not Found (HTTP 404)")
            environment = self.environments[name]
            if rest == "deployment-branch-policies":
                return self._answer(command, {"branch_policies": environment["policies"]})
            return self._answer(command, environment["environment"])
        if method == "GET" and path.startswith("users/"):
            return self._answer(command, {"id": 4242})
        if method in ("PUT", "POST", "PATCH", "DELETE"):
            return self._answer(command, body or {})
        raise AssertionError(f"unexpected gh call {command}")

    @staticmethod
    def _answer(command, value) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(command, 0, json.dumps(value), "")

    @property
    def writes(self) -> list[tuple[str, str, dict | None]]:
        return [call for call in self.calls if call[0] != "GET"]


@pytest.fixture
def github(monkeypatch):
    def install(rulesets: list[dict], template: dict | None = None, **settings) -> _GitHub:
        fake = _GitHub(rulesets, template, **settings)
        monkeypatch.setattr(guards.process, "run", fake)
        return fake

    return install


def test_an_active_ruleset_restricting_the_release_tags_passes(github) -> None:
    github([_ruleset(1)])

    assert guards.ruleset_problems(REPO) == []


def test_a_ruleset_without_the_deletion_rule_fails_naming_it(github) -> None:
    github([_ruleset(1, rules=("creation", "update"))])

    assert guards.ruleset_problems(REPO) == [
        "no active ruleset targeting refs/tags/v* restricts deletion of those tags"
    ]


def test_a_disabled_ruleset_counts_as_missing(github) -> None:
    github([_ruleset(1, enforcement="disabled")])

    assert guards.ruleset_problems(REPO) == ["no active ruleset targets refs/tags/v*"]


def test_an_organization_ruleset_returned_with_the_parents_counts_as_present(github) -> None:
    fake = github([_ruleset(7, source_type="Organization")])

    assert guards.ruleset_problems(REPO) == []
    assert all("includes_parents=true" in endpoint for _, endpoint, _ in fake.calls)


def test_the_workflow_check_exits_nonzero_without_the_ruleset(github, capsys) -> None:
    github([])

    assert guards.main(["--check-ruleset", "--repo", REPO]) == 1
    assert "no active ruleset targets refs/tags/v*" in capsys.readouterr().out


def test_the_check_fails_on_a_bypass_actor_beyond_the_release_admin_role(github) -> None:
    team = {"actor_id": 42, "actor_type": "Team", "bypass_mode": "always"}
    fake = github([_ruleset(1, bypass_actors=(ADMIN, team))], SUBJECT_TEMPLATE)

    problems = guards.check(REPO, release_admin_role=5)

    assert problems == ["the ruleset ruleset-1 lets Team 42 bypass it"]
    assert fake.writes == []


def test_apply_sends_the_subject_template_and_the_release_tag_ruleset(github) -> None:
    fake = github([], {"use_default": True, "use_immutable_subject": True})

    guards.apply(REPO, release_admin_role=5)

    assert fake.writes == [
        (
            "PUT",
            f"repos/{REPO}/actions/oidc/customization/sub",
            {**SUBJECT_TEMPLATE, "use_immutable_subject": True},
        ),
        (
            "POST",
            f"repos/{REPO}/rulesets",
            {
                "name": "release-tags",
                "target": "tag",
                "enforcement": "active",
                "bypass_actors": [ADMIN],
                "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
                "rules": [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}],
            },
        ),
    ]


def test_apply_updates_the_release_tag_ruleset_it_created_before(github) -> None:
    existing = {**_ruleset(3, rules=("creation",)), "name": "release-tags"}
    fake = github([existing])

    guards.apply(REPO, release_admin_role=5)

    [(_, _, _), (method, endpoint, body)] = fake.writes
    assert (method, endpoint) == ("PUT", f"repos/{REPO}/rulesets/3")
    assert body["rules"] == [{"type": "creation"}, {"type": "update"}, {"type": "deletion"}]


def test_the_check_reports_drift_and_writes_nothing(github, capsys) -> None:
    fake = github([], {"use_default": True})

    assert guards.main(["--repo", REPO, "--check"]) == 1

    output = capsys.readouterr().out
    assert "the OIDC subject template" in output
    assert "no active ruleset targets refs/tags/v*" in output
    assert fake.writes == []


def test_a_custom_subject_template_without_the_workflow_claim_is_drift(github) -> None:
    claims = ["repo", "context", "runner_environment"]
    github([_ruleset(1)], {"use_default": False, "include_claim_keys": claims})

    [problem] = guards.check(REPO, 5)

    assert problem.startswith("the OIDC subject template is")
    assert json.dumps(claims) in problem


def _signing_environment(*, reviewers=({"type": "User"},), policies=(("tag", "v*"),)) -> dict:
    return {
        "environment": {
            "protection_rules": [{"type": "required_reviewers", "reviewers": list(reviewers)}],
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
        },
        "policies": [
            {"id": index, "type": kind, "name": name} for index, (kind, name) in enumerate(policies)
        ],
    }


@pytest.mark.parametrize(
    ("environment", "problem"),
    [
        (_signing_environment(), None),
        (_signing_environment(reviewers=()), "requires no reviewer"),
        (_signing_environment(policies=(("branch", "main"),)), "does not limit its deployments"),
        (None, "does not exist"),
    ],
)
def test_the_check_verifies_the_signing_environment_the_variable_names(
    github, environment, problem
) -> None:
    fake = github(
        [_ruleset(1)],
        {"use_default": False, "include_claim_keys": SUBJECT_TEMPLATE["include_claim_keys"]},
        variables={"PROVENANCE_ENVIRONMENT": "release-signing"},
        environments={} if environment is None else {"release-signing": environment},
    )

    problems = guards.check(REPO, release_admin_role=5)

    if problem is None:
        assert problems == []
    else:
        assert [p for p in problems if problem in p]
    assert fake.writes == []


def test_apply_creates_a_reviewed_v_tag_only_signing_environment_and_names_it(github) -> None:
    fake = github([], environments={"release-signing": _signing_environment(policies=())})

    guards.apply_environment(REPO, "release-signing", ["octocat"])

    assert fake.writes[0] == (
        "PUT",
        f"repos/{REPO}/environments/release-signing",
        {
            "reviewers": [{"type": "User", "id": 4242}],
            "prevent_self_review": True,
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
        },
    )
    assert fake.writes[1:] == [
        (
            "POST",
            f"repos/{REPO}/environments/release-signing/deployment-branch-policies",
            {"name": "v*", "type": "tag"},
        ),
        (
            "POST",
            f"repos/{REPO}/actions/variables",
            {"name": "PROVENANCE_ENVIRONMENT", "value": "release-signing"},
        ),
    ]
