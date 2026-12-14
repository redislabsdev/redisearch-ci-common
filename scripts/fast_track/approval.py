# Copyright (c) 2006-Present, Redis Ltd.
# All rights reserved.
#
# Licensed under your choice of the Redis Source Available License 2.0
# (RSALv2); or (b) the Server Side Public License v1 (SSPLv1); or (c) the
# GNU Affero General Public License v3 (AGPLv3).

"""Jira eligibility and GitHub approval, independent of the request trigger."""

import argparse
import base64
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid


LABEL = "ai-fast-track"
JIRA_URL = "https://redislabs.atlassian.net"
MARKER = "<!-- redisearch-ai-fast-track-v1 -->"
# The review-tier workflow labels the PR and edits one marked comment, both with the
# job token. The comment names the tier and the head it was computed for, so a label
# a person set, or a tier for an older head, does not count.
TIER_BOT = "github-actions[bot]"
TIER_MARKER = "<!-- review-tier -->"
TIER_HEADER = re.compile(r"\*\*Review tier: `risk:(T[0-3])`\*\*(?: \+ `experimental`)?")
TIER_LABEL = re.compile(r"risk:(T[0-3])")


class Rejected(Exception):
    """An eligibility failure or an unavailable source of authority."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never forward service credentials to a redirected endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Rejected("API redirect refused")


class API:
    """Small JSON client with bounded requests and secret-free errors."""

    def __init__(self, base, authorization):
        self.base = base
        self.authorization = authorization

    def request(self, path, method="GET", body=None):
        request = urllib.request.Request(
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={
                "Authorization": self.authorization,
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "redisearch-fast-track",
            },
        )
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise Rejected(f"API request failed (HTTP {error.code})") from None
        except (urllib.error.URLError, TimeoutError, ValueError):
            raise Rejected("API unavailable or returned invalid JSON") from None


@dataclass(frozen=True)
class Decision:
    eligible: bool
    reason: str
    repository: str
    pr_number: int
    requester: str
    ticket: str = ""
    tier: str = ""
    head_sha: str = ""
    base_ref: str = ""
    title: str = ""


def ticket_from_title(title):
    """Only the canonical title prefix establishes the ticket association."""
    match = re.match(r"^\[(MOD-[1-9][0-9]*)\]\s+\S", title)
    keys = set(re.findall(r"\b[A-Z][A-Z0-9]*-[0-9]+\b", title))
    if not match or keys != {match[1]}:
        raise Rejected("Title must start with [MOD-123] and reference exactly one ticket")
    return match[1]


def paginated(github, path):
    """Iterate every entry of a list endpoint, including entries outside the first page."""
    page = 1
    while True:
        entries = github.request(f"{path}?per_page=100&page={page}")
        yield from entries
        if len(entries) < 100:
            return
        page += 1


def review_tier(github, repository, pr, allowed_tiers):
    """The PR's tier label, if the review-tier workflow set that tier for the current head."""
    tiers = [m[1] for label in pr["labels"] if (m := TIER_LABEL.fullmatch(label["name"]))]
    if len(tiers) != 1:
        raise Rejected("PR must carry exactly one risk: label")
    tier = tiers[0]
    if tier not in allowed_tiers:
        raise Rejected(f"Review tier {tier} is not eligible")
    # The workflow edits the first marked comment, so that one holds the current tier.
    issue = f"/repos/{repository}/issues/{pr['number']}"
    comment = next((c for c in paginated(github, f"{issue}/comments")
                    if c["user"]["login"] == TIER_BOT and TIER_MARKER in (c["body"] or "")), None)
    if comment is None:
        raise Rejected("PR has no review-tier comment; add the review-tier label")
    # Only the first and last lines are the workflow's own: the text between them includes
    # an AI summary of the PR, which may quote anything the PR contains.
    lines = comment["body"].strip().splitlines()
    header = TIER_HEADER.fullmatch(lines[1]) if len(lines) > 2 and lines[0] == TIER_MARKER else None
    if header is None or lines[-1] != f"*Tiered at `{pr['head']['sha'][:10]}`.*":
        raise Rejected("Review tier was not computed for the PR head; add the review-tier label again")
    if header[1] != tier:
        raise Rejected(f"risk:{tier} differs from the review-tier workflow's {header[1]}")
    return tier


def pr_snapshot(pr):
    """Fields whose mutation invalidates an eligibility decision."""
    return (
        pr["head"]["sha"], pr["base"]["ref"], pr["base"]["repo"]["full_name"],
        pr["title"], pr["user"]["login"], pr["state"], pr["draft"],
    )


def jira_ticket(jira, title):
    ticket = ticket_from_title(title)
    issue = jira.request(f"/rest/api/3/issue/{ticket}?fields=labels")
    if issue["key"] != ticket:
        raise Rejected("Jira resolved the title to a different ticket")
    labels = issue["fields"]["labels"]
    if not isinstance(labels, list) or LABEL not in labels:
        raise Rejected(f"Jira ticket does not carry {LABEL}")
    return ticket


def validate(github, jira, repository, pr_number, requester, allowed_tiers=frozenset()):
    """Fail closed; a trigger cannot assert ticket eligibility, a tier or a head SHA.

    A PR is eligible through its Jira ticket or, when `allowed_tiers` is not empty,
    through a review tier in it.
    """
    decision = dict(repository=repository, pr_number=pr_number, requester=requester)
    try:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise Rejected("Invalid repository")
        if isinstance(pr_number, bool) or pr_number <= 0:
            raise Rejected("PR number must be positive")
        path = f"/repos/{repository}"
        pr = github.request(f"{path}/pulls/{pr_number}")
        if pr["state"] != "open" or pr["draft"]:
            raise Rejected("PR must be open and ready for review")
        if pr["base"]["repo"]["full_name"] != repository:
            raise Rejected("PR must target this repository")
        if not isinstance(pr["base"]["ref"], str) or not pr["base"]["ref"].strip():
            raise Rejected("Missing target branch")
        if requester.casefold() != pr["user"]["login"].casefold():
            raise Rejected("Only the PR author may request fast-track approval")
        permission = github.request(
            f"{path}/collaborators/{urllib.parse.quote(requester, safe='')}/permission"
        )
        if permission["permission"] not in {"write", "maintain", "admin"}:
            raise Rejected("Requester must have repository write access")
        decision.update(head_sha=pr["head"]["sha"], base_ref=pr["base"]["ref"], title=pr["title"])
        if not re.fullmatch(r"[0-9a-f]{40}", decision["head_sha"]):
            raise Rejected("Invalid PR head SHA")
        try:
            decision.update(ticket=jira_ticket(jira, pr["title"]))
            reason = f"Jira ticket carries {LABEL}"
        except Rejected as jira_error:
            if not allowed_tiers:
                raise
            try:
                decision.update(tier=review_tier(github, repository, pr, allowed_tiers))
            except Rejected as tier_error:
                raise Rejected(f"{jira_error}; {tier_error}") from None
            reason = f"Review tier {decision['tier']} set for the PR head"
        if pr_snapshot(github.request(f"{path}/pulls/{pr_number}")) != pr_snapshot(pr):
            raise Rejected("PR changed during validation; request approval again")
        return Decision(True, reason, **decision)
    except Rejected as error:
        return Decision(False, str(error), **decision)
    except (KeyError, TypeError, ValueError):
        return Decision(False, "Malformed API response or input", **decision)


def reviews_for_pr(github, path):
    """Iterate every review, including entries outside the first API page."""
    return paginated(github, f"{path}/reviews")


def authority(decision):
    """The approval body's line naming what made the PR eligible."""
    return f"Ticket: {decision.ticket}\n" if decision.ticket else f"Review tier: {decision.tier}\n"


def reconcile_submission(github, path, bot_login, head_sha, submission_marker):
    """Best-effort revocation when the POST response cannot establish its outcome."""
    found = False
    try:
        for review in reviews_for_pr(github, path):
            if (review["user"]["login"] == bot_login
                    and review["commit_id"] == head_sha
                    and submission_marker in (review["body"] or "")):
                found = True
                if review["state"] == "APPROVED":
                    github.request(f"{path}/reviews/{review['id']}/dismissals", "PUT", {
                        "message": "Fast-track submission outcome was ambiguous; revoking this attempt."
                    })
    except Exception:
        raise Rejected("Approval submission and reconciliation failed; inspect PR reviews manually") from None
    if not found:
        raise Rejected("Approval submission uncertain; no matching review visible yet; inspect PR reviews manually")
    raise Rejected("Approval submission failed; matching review reconciled; request approval again")


def approve(github, jira, decision, bot_login, run_url, allowed_tiers=frozenset()):
    """Revalidate authority and approve only the recorded revision."""
    if not decision.eligible:
        raise Rejected(decision.reason)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\[bot\]", bot_login):
        raise Rejected("Expected a dedicated GitHub App bot identity")
    if bot_login.casefold() == decision.requester.casefold():
        raise Rejected("Approval App must not be the PR author")
    path = f"/repos/{decision.repository}/pulls/{decision.pr_number}"
    latest = None
    for review in reviews_for_pr(github, path):
        if review["user"]["login"] == bot_login and review["state"] != "COMMENTED":
            if latest is None or review["id"] > latest["id"]:
                latest = review
    # Pagination may take time; refresh external authority after it completes.
    fresh = validate(github, jira, decision.repository, decision.pr_number, decision.requester,
                     allowed_tiers)
    if not fresh.eligible:
        raise Rejected(fresh.reason)
    if fresh != decision:
        raise Rejected("Validated PR changed; request approval again")
    if latest:
        latest = github.request(f"{path}/reviews/{latest['id']}")
    if (latest and latest["state"] == "APPROVED"
            and latest["commit_id"] == decision.head_sha
            and MARKER in (latest["body"] or "")
            and authority(decision) in latest["body"]):
        return "Already approved for this authority and head"

    pr = github.request(path)
    expected = (decision.head_sha, decision.base_ref, decision.repository,
                decision.title, decision.requester.casefold(), "open", False)
    snapshot = pr_snapshot(pr)
    snapshot = snapshot[:4] + (snapshot[4].casefold(),) + snapshot[5:]
    if snapshot != expected:
        raise Rejected("PR changed before approval; request approval again")
    submission_marker = f"<!-- fast-track-submission:{uuid.uuid4()} -->"
    if decision.ticket:
        policy = f"Policy approval: Jira `{LABEL}` (not a code review)."
        link = f"{JIRA_URL}/browse/{decision.ticket}\n"
    else:
        policy = f"Policy approval: review tier `risk:{decision.tier}` (not a code review)."
        link = ""
    payload = {
        "event": "APPROVE",
        "commit_id": decision.head_sha,
        "body": (
            f"{MARKER}\n{submission_marker}\n{policy}\n\n"
            f"{authority(decision)}{link}\n"
            f"Requested by: @{decision.requester}\n"
            f"Head: `{decision.head_sha}`\n"
            f"Workflow: {run_url}\n\n"
            "CI and merge-queue requirements remain in force."
        ),
    }
    try:
        review = github.request(path + "/reviews", "POST", payload)
        if not isinstance(review.get("id"), int):
            raise Rejected("Malformed approval response")
    except Exception:
        reconcile_submission(github, path, bot_login, decision.head_sha, submission_marker)
    # The reviews API has no compare-and-swap. Compensate if the PR changes
    # during submission; branch rules also require approval of the latest push.
    try:
        if pr_snapshot(github.request(path)) != pr_snapshot(pr):
            raise Rejected("PR changed during approval; request approval again")
    except Exception:
        github.request(f"{path}/reviews/{review['id']}/dismissals", "PUT", {
            "message": "Fast-track approval invalidated: PR changed or could not be rechecked."
        })
        raise
    return "Approved validated head"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["validate", "approve"])
    parser.add_argument("--decision", type=Path, required=True)
    args = parser.parse_args()
    github = API("https://api.github.com", f"Bearer {os.environ['GH_TOKEN']}")
    credentials = base64.b64encode(
        f"{os.environ['JIRA_EMAIL']}:{os.environ['JIRA_API_TOKEN']}".encode()
    ).decode()
    jira = API(JIRA_URL, f"Basic {credentials}")
    try:
        # Off unless the caller opts in, for repositories without the review-tier workflow.
        allowed_tiers = frozenset(t for t in os.environ.get("ALLOWED_TIERS", "").split(",") if t)
        if not allowed_tiers <= {"T0", "T1", "T2", "T3"}:
            raise Rejected("ALLOWED_TIERS must be a comma-separated list of T0 to T3")
        if args.phase == "validate":
            # The workflow concurrency key uses this spelling, before int conversion.
            pr_number = os.environ["PR_NUMBER"]
            if not re.fullmatch(r"[1-9][0-9]*", pr_number):
                raise Rejected("PR number must be positive decimal digits without leading zeros")
            decision = validate(github, jira, os.environ["GITHUB_REPOSITORY"],
                                int(pr_number), os.environ["REQUESTER"],
                                allowed_tiers)
            args.decision.write_text(json.dumps(asdict(decision)), encoding="utf-8")
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(f"eligible={str(decision.eligible).lower()}\n")
            message = decision.reason
        else:
            decision = Decision(**json.loads(args.decision.read_text(encoding="utf-8")))
            message = approve(github, jira, decision, os.environ["APP_BOT_LOGIN"],
                              os.environ["RUN_URL"], allowed_tiers)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"Fast-track: {message}\n")
        print(message)
        return 0 if decision.eligible else 1
    except (Rejected, KeyError, TypeError, ValueError) as error:
        # API error bodies and malformed remote data must not enter logs.
        print(str(error) if isinstance(error, Rejected) else "Invalid configuration or API response")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
