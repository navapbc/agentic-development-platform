"""Apply and check the GitHub settings that guard release provenance signing.

The provenance signing role trusts only an OIDC subject customized to carry the `repo`,
`context`, `job_workflow_ref`, and `runner_environment` claims, and the sign-provenance workflow
signs only when an active ruleset restricts creating, updating, and deleting `refs/tags/v*`.

`--check-ruleset` runs inside the workflow with its own token and checks the rulesets that apply
to the repository, including the organization rulesets it inherits. Without it, the operator mode
applies the subject template and a `release-tags` ruleset through `gh api`, and `--check`
reports drift without writing. `--environment` with `--reviewer` also creates a protected
environment that approves each signing job, limits it to `v*` tags, and names it in the
`PROVENANCE_ENVIRONMENT` repository variable the publish workflow reads. `--check` checks that
environment whenever the variable names one. Only `--check` checks the bypass actors, because
GitHub returns them only to callers with write access to a ruleset.
"""

from __future__ import annotations

import argparse
import json
import os
from typing import Any

from services import process
from services.integration.image_policy import RELEASE_REFS

LOG = "[github-release-guards]"
TAG_PATTERN = RELEASE_REFS
REQUIRED_RULES = ("creation", "update", "deletion")
RULESET_NAME = "release-tags"
REPOSITORY_ADMIN_ROLE = 5
ENVIRONMENT_VARIABLE = "PROVENANCE_ENVIRONMENT"
ENVIRONMENT_TAG_POLICY = "v*"
SUBJECT_TEMPLATE = {
    "use_default": False,
    "include_claim_keys": ["repo", "context", "job_workflow_ref", "runner_environment"],
}


class GuardError(Exception):
    """A GitHub API call failed."""


def gh(*args: str, body: dict[str, Any] | None = None) -> Any:
    """Run `gh api` with `args`, sending `body` as the JSON request body, and parse the reply."""
    command = ["gh", "api", *args]
    if body is not None:
        command += ["--input", "-"]
    result = process.run(
        command,
        timeout=process.MEDIUM_COMMAND_TIMEOUT_SECONDS,
        capture_output=True,
        text=True,
        input=json.dumps(body) if body is not None else None,
    )
    if result.returncode != 0:
        raise GuardError(f"gh api {' '.join(args)} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def _list(endpoint: str) -> list[dict[str, Any]]:
    return [item for page in gh("--paginate", "--slurp", endpoint) for item in page]


def ruleset_body(release_admin_role: int) -> dict[str, Any]:
    return {
        "name": RULESET_NAME,
        "target": "tag",
        "enforcement": "active",
        "bypass_actors": [
            {
                "actor_id": release_admin_role,
                "actor_type": "RepositoryRole",
                "bypass_mode": "always",
            }
        ],
        "conditions": {"ref_name": {"include": [TAG_PATTERN], "exclude": []}},
        "rules": [{"type": rule} for rule in REQUIRED_RULES],
    }


def _guards_release_tags(ruleset: dict[str, Any]) -> bool:
    ref_name = (ruleset.get("conditions") or {}).get("ref_name") or {}
    include = ref_name.get("include") or []
    return (
        ruleset.get("target") == "tag"
        and ruleset.get("enforcement") == "active"
        and (TAG_PATTERN in include or "~ALL" in include)
        and not ref_name.get("exclude")
    )


def release_tag_rulesets(repo: str) -> list[dict[str, Any]]:
    """Return every active ruleset that applies to `repo` and covers every v tag."""
    listed = _list(f"repos/{repo}/rulesets?includes_parents=true")
    candidates = [
        r for r in listed if r.get("target") == "tag" and r.get("enforcement") == "active"
    ]
    details = [
        gh(f"repos/{repo}/rulesets/{ruleset['id']}?includes_parents=true") for ruleset in candidates
    ]
    return [ruleset for ruleset in details if _guards_release_tags(ruleset)]


def ruleset_problems(repo: str) -> list[str]:
    """Return what keeps the rulesets of `repo` from restricting every change to the v tags."""
    return _rule_problems(release_tag_rulesets(repo))


def _rule_problems(rulesets: list[dict[str, Any]]) -> list[str]:
    if not rulesets:
        return [f"no active ruleset targets {TAG_PATTERN}"]
    rules = {rule.get("type") for ruleset in rulesets for rule in ruleset.get("rules") or []}
    return [
        f"no active ruleset targeting {TAG_PATTERN} restricts {rule} of those tags"
        for rule in REQUIRED_RULES
        if rule not in rules
    ]


def check(repo: str, release_admin_role: int) -> list[str]:
    """Return how the guards of `repo` differ from what `apply` sets, writing nothing."""
    problems = []
    template = gh(f"repos/{repo}/actions/oidc/customization/sub")
    if (
        template.get("use_default") is not False
        or template.get("include_claim_keys") != SUBJECT_TEMPLATE["include_claim_keys"]
    ):
        problems.append(
            f"the OIDC subject template is {json.dumps(template)}, "
            f"and the signing role trusts {json.dumps(SUBJECT_TEMPLATE)}"
        )
    rulesets = release_tag_rulesets(repo)
    problems += _rule_problems(rulesets)
    for ruleset in rulesets:
        if "bypass_actors" not in ruleset:
            problems.append(f"the bypass actors of the ruleset {ruleset['name']} are not visible")
            continue
        for actor in ruleset["bypass_actors"]:
            if (actor.get("actor_type"), actor.get("actor_id")) != (
                "RepositoryRole",
                release_admin_role,
            ):
                problems.append(
                    f"the ruleset {ruleset['name']} lets "
                    f"{actor.get('actor_type')} {actor.get('actor_id')} bypass it"
                )
    environment = environment_name(repo)
    if environment:
        problems += environment_problems(repo, environment)
    return problems


def environment_name(repo: str) -> str:
    """Return the environment PROVENANCE_ENVIRONMENT names for signing, or an empty string."""
    try:
        variable = gh(f"repos/{repo}/actions/variables/{ENVIRONMENT_VARIABLE}")
    except GuardError as exc:
        if "404" in str(exc) or "Not Found" in str(exc):
            return ""
        raise
    return str(variable.get("value") or "").strip()


def environment_problems(repo: str, environment: str) -> list[str]:
    """Return how the signing environment differs from a reviewed, v tag only environment."""
    try:
        found = gh(f"repos/{repo}/environments/{environment}")
    except GuardError:
        return [f"{ENVIRONMENT_VARIABLE} names the environment {environment}, which does not exist"]
    problems = []
    reviewers = [
        reviewer
        for rule in found.get("protection_rules") or []
        if rule.get("type") == "required_reviewers"
        for reviewer in rule.get("reviewers") or []
    ]
    if not reviewers:
        problems.append(f"the environment {environment} requires no reviewer")
    policy = found.get("deployment_branch_policy") or {}
    tags = []
    if policy.get("custom_branch_policies"):
        listed = gh(f"repos/{repo}/environments/{environment}/deployment-branch-policies")
        tags = [
            (entry.get("type"), entry.get("name")) for entry in listed.get("branch_policies") or []
        ]
    if tags != [("tag", ENVIRONMENT_TAG_POLICY)]:
        problems.append(
            f"the environment {environment} does not limit its deployments to "
            f"{ENVIRONMENT_TAG_POLICY} tags"
        )
    return problems


def _reviewer(entry: str) -> dict[str, Any]:
    """Return the environment reviewer a login or an org/team slug names."""
    if "/" in entry:
        org, team = entry.split("/", 1)
        return {"type": "Team", "id": gh(f"orgs/{org}/teams/{team}")["id"]}
    return {"type": "User", "id": gh(f"users/{entry}")["id"]}


def apply_environment(
    repo: str, environment: str, reviewers: list[str], *, allow_self_review: bool = False
) -> None:
    """Create the signing environment with its reviewers and v tag policy, and name it."""
    gh(
        "--method",
        "PUT",
        f"repos/{repo}/environments/{environment}",
        body={
            "reviewers": [_reviewer(entry) for entry in reviewers],
            "prevent_self_review": not allow_self_review,
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
        },
    )
    policies = gh(f"repos/{repo}/environments/{environment}/deployment-branch-policies")
    for entry in policies.get("branch_policies") or []:
        if (entry.get("type"), entry.get("name")) != ("tag", ENVIRONMENT_TAG_POLICY):
            gh(
                "--method",
                "DELETE",
                f"repos/{repo}/environments/{environment}/deployment-branch-policies/{entry['id']}",
            )
    if not any(
        (entry.get("type"), entry.get("name")) == ("tag", ENVIRONMENT_TAG_POLICY)
        for entry in policies.get("branch_policies") or []
    ):
        gh(
            "--method",
            "POST",
            f"repos/{repo}/environments/{environment}/deployment-branch-policies",
            body={"name": ENVIRONMENT_TAG_POLICY, "type": "tag"},
        )
    body = {"name": ENVIRONMENT_VARIABLE, "value": environment}
    if environment_name(repo):
        gh("--method", "PATCH", f"repos/{repo}/actions/variables/{ENVIRONMENT_VARIABLE}", body=body)
    else:
        gh("--method", "POST", f"repos/{repo}/actions/variables", body=body)


def apply(repo: str, release_admin_role: int) -> None:
    """Set the OIDC subject template of `repo` and create or update its release-tags ruleset."""
    current = gh(f"repos/{repo}/actions/oidc/customization/sub")
    # GitHub does not document what an omitted use_immutable_subject does, and the roles trust
    # whichever subject form the repository uses now, so the switch keeps that form.
    template = {
        **SUBJECT_TEMPLATE,
        "use_immutable_subject": bool(current.get("use_immutable_subject")),
    }
    gh("--method", "PUT", f"repos/{repo}/actions/oidc/customization/sub", body=template)
    body = ruleset_body(release_admin_role)
    existing = [r for r in _list(f"repos/{repo}/rulesets") if r.get("name") == RULESET_NAME]
    if existing:
        gh("--method", "PUT", f"repos/{repo}/rulesets/{existing[0]['id']}", body=body)
    else:
        gh("--method", "POST", f"repos/{repo}/rulesets", body=body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="The repository as owner/name. Defaults to GITHUB_REPOSITORY.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check-ruleset",
        action="store_true",
        help="Check only the v tag ruleset, as a workflow token can.",
    )
    mode.add_argument("--check", action="store_true", help="Report drift without writing.")
    parser.add_argument(
        "--release-admin-role",
        type=int,
        default=REPOSITORY_ADMIN_ROLE,
        help="ID of the repository role that may bypass the ruleset to push v tags (default 5, "
        "the admin role).",
    )
    parser.add_argument(
        "--environment",
        default="",
        help="Create this environment to approve each signing job, and name it in "
        f"{ENVIRONMENT_VARIABLE}.",
    )
    parser.add_argument(
        "--reviewer",
        action="append",
        default=[],
        help="A login or org/team slug that may approve a signing job. Repeat for more.",
    )
    parser.add_argument(
        "--allow-self-review",
        action="store_true",
        help="Let the user who pushed the tag approve its signing job.",
    )
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo is required when GITHUB_REPOSITORY is not set")
    if args.environment and not args.reviewer:
        parser.error("--environment needs at least one --reviewer")
    try:
        if args.check_ruleset:
            problems = ruleset_problems(args.repo)
        elif args.check:
            problems = check(args.repo, args.release_admin_role)
        else:
            apply(args.repo, args.release_admin_role)
            print(
                f"{LOG} applied the subject template and the {RULESET_NAME} ruleset to {args.repo}"
            )
            if args.environment:
                apply_environment(
                    args.repo,
                    args.environment,
                    args.reviewer,
                    allow_self_review=args.allow_self_review,
                )
                print(
                    f"{LOG} the {args.environment} environment approves each signing job of "
                    f"{args.repo}"
                )
            return 0
    except GuardError as exc:
        print(f"{LOG} {exc}")
        return 1
    for problem in problems:
        print(f"{LOG} {problem}")
    if problems:
        return 1
    print(f"{LOG} an active ruleset restricts creating, updating, and deleting {TAG_PATTERN}")
    if args.check:
        print(f"{LOG} the subject template and the bypass actors match the release guards")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
