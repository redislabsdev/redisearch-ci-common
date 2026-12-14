# Copyright (c) 2006-Present, Redis Ltd.
# All rights reserved.
#
# Licensed under your choice of the Redis Source Available License 2.0
# (RSALv2); or (b) the Server Side Public License v1 (SSPLv1); or (c) the
# GNU Affero General Public License v3 (AGPLv3).

"""Exercise authorization and review side effects without live credentials."""

import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from scripts.fast_track.approval import (
    API, LABEL, MARKER, NoRedirect, Rejected, approve, main, validate,
)


REPO = "RediSearch/RediSearch"
PATH = f"/repos/{REPO}/pulls/42"
SHA = "a" * 40
BOT = "fast-track[bot]"
PR = {
    "number": 42, "labels": [],
    "state": "open", "draft": False, "title": "[MOD-123] Fix query results",
    "user": {"login": "alice"}, "head": {"sha": SHA},
    "base": {"ref": "master", "repo": {"full_name": REPO}},
}


class FakeAPI:
    def __init__(self, repository=REPO, base_ref="master"):
        self.path = f"/repos/{repository}/pulls/42"
        self.pr = copy.deepcopy(PR)
        self.pr["base"] = {"ref": base_ref, "repo": {"full_name": repository}}
        self.permission = "write"
        self.issue = {"key": "MOD-123", "fields": {"labels": [LABEL]}}
        self.reviews = []
        self.calls = []
        self.reads = 0
        self.change_at = None
        self.change = lambda pr: pr["head"].update(sha="b" * 40)
        self.error = None
        self.on_review_page = lambda page: None
        self.events = []
        self.comments = []

    def request(self, path, method="GET", body=None):
        self.calls.append((path, method, body))
        if self.error:
            raise self.error
        if method == "POST":
            return {"id": 999}
        if method == "PUT":
            return {}
        if path == self.path:
            self.reads += 1
            if self.reads == self.change_at:
                self.change(self.pr)
            return copy.deepcopy(self.pr)
        if "/collaborators/" in path:
            return {"permission": self.permission}
        if path.startswith("/rest/api/3/issue/"):
            return copy.deepcopy(self.issue)
        issue = f"/repos/{self.pr['base']['repo']['full_name']}/issues/42/"
        for name in ("events", "comments"):
            if path.startswith(f"{issue}{name}?"):
                page = int(path.rsplit("=", 1)[1])
                return copy.deepcopy(getattr(self, name)[(page - 1) * 100:page * 100])
        if "/reviews?" in path:
            page = int(path.rsplit("=", 1)[1])
            self.on_review_page(page)
            return copy.deepcopy(self.reviews[(page - 1) * 100:page * 100])
        if path.startswith(self.path + "/reviews/"):
            return copy.deepcopy(next(r for r in self.reviews if r["id"] == int(path.rsplit("/", 1)[1])))
        raise AssertionError(path)


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeAPI()
        self.jira = FakeAPI()

    def decision(self, requester="alice"):
        return validate(self.github, self.jira, REPO, 42, requester)

    def writes(self):
        return [(path, method, body) for path, method, body in self.github.calls
                if method != "GET"]

    def run_approval(self, decision=None):
        return approve(self.github, self.jira, decision or self.decision(), BOT,
                       "https://github.com/RediSearch/RediSearch/actions/runs/1")

    def test_eligible(self):
        decision = self.decision()
        self.assertTrue(decision.eligible)
        self.assertEqual((decision.ticket, decision.head_sha), ("MOD-123", SHA))
        self.assertEqual(self.writes(), [])

    def test_approves_same_repository_targets(self):
        enterprise = "redislabsdev/RediSearchEnterprise"
        for repository, branch in [(REPO, "stack/parent"), (REPO, "8.8"),
                                   (enterprise, "main"), (enterprise, "feature")]:
            with self.subTest(repository=repository, branch=branch):
                github = FakeAPI(repository, branch)
                decision = validate(github, self.jira, repository, 42, "alice")
                self.assertTrue(decision.eligible, decision.reason)
                self.assertEqual(decision.base_ref, branch)
                approve(github, self.jira, decision, BOT, "https://github.com/run/1")
                writes = [(path, body) for path, method, body in github.calls if method == "POST"]
                self.assertEqual(writes[0][0], github.path + "/reviews")
                self.assertEqual(writes[0][1]["commit_id"], SHA)

    def test_ineligible_prs(self):
        cases = [
            ("closed", lambda p: p.update(state="closed")),
            ("draft", lambda p: p.update(draft=True)),
            ("empty_target", lambda p: p["base"].update(ref="")),
            ("invalid_target", lambda p: p["base"].update(ref=None)),
            ("other_repo", lambda p: p["base"]["repo"].update(full_name="other/repo")),
            ("no_ticket", lambda p: p.update(title="Fix query")),
            ("wrong_prefix", lambda p: p.update(title="Fix MOD-123")),
            ("multiple", lambda p: p.update(title="[MOD-123] Fix MOD-456")),
            ("other_project", lambda p: p.update(title="[MOD-123] Fix RED-456")),
        ]
        for name, mutate in cases:
            with self.subTest(name=name):
                self.github.pr = copy.deepcopy(PR)
                mutate(self.github.pr)
                self.assertFalse(self.decision().eligible)
        self.assertEqual(self.jira.calls, [])
        self.assertEqual(self.writes(), [])

    def test_author_and_write_permission_required(self):
        self.assertFalse(self.decision("bob").eligible)
        for permission in ["read", "triage", "none"]:
            with self.subTest(permission=permission):
                self.github.permission = permission
                self.assertFalse(self.decision().eligible)
        self.assertEqual(self.jira.calls, [])

    def test_author_case_insensitive(self):
        self.assertTrue(self.decision("ALICE").eligible)
        self.run_approval(self.decision("ALICE"))
        self.assertEqual(len(self.writes()), 1)

    def test_exact_jira_label_and_key(self):
        for labels in [[], ["AI-fast-track"], ["ai-fast-track-extra"], LABEL, None]:
            with self.subTest(labels=labels):
                self.jira.issue["fields"]["labels"] = labels
                self.assertFalse(self.decision().eligible)
        self.jira.issue = {"key": "MOD-999", "fields": {"labels": [LABEL]}}
        self.assertFalse(self.decision().eligible)

    def test_github_label_cannot_grant_eligibility(self):
        self.github.pr["labels"] = [{"name": LABEL}]
        self.jira.issue["fields"]["labels"] = []
        self.assertFalse(self.decision().eligible)

    def test_api_failure_and_malformed_responses_fail_closed(self):
        for api in [self.github, self.jira]:
            api.error = Rejected("API unavailable")
            self.assertFalse(self.decision().eligible)
            api.error = None
        self.jira.issue = {}
        self.assertFalse(self.decision().eligible)
        self.github.pr = {}
        self.assertFalse(self.decision().eligible)
        self.assertEqual(self.writes(), [])

    def test_change_during_validation(self):
        self.github.change_at = 2
        self.assertFalse(self.decision().eligible)

    def test_approval_revalidates_jira_and_permissions(self):
        decision = self.decision()
        self.jira.issue["fields"]["labels"] = []
        with self.assertRaises(Rejected):
            self.run_approval(decision)
        self.jira.issue["fields"]["labels"] = [LABEL]
        self.github.permission = "read"
        with self.assertRaises(Rejected):
            self.run_approval(decision)
        self.assertEqual(self.writes(), [])

    def test_external_authority_revoked_during_pagination(self):
        for revoke in ("label", "permission"):
            with self.subTest(revoke=revoke):
                self.setUp()
                decision = self.decision()
                self.github.reviews = [
                    {"id": i, "user": {"login": "someone"}, "state": "COMMENTED"}
                    for i in range(100)
                ]
                pages = []

                def change_authority(page):
                    pages.append(page)
                    if page == 2:
                        if revoke == "label":
                            self.jira.issue["fields"]["labels"] = []
                        else:
                            self.github.permission = "read"

                self.github.on_review_page = change_authority
                with self.assertRaises(Rejected):
                    self.run_approval(decision)
                self.assertEqual(pages, [1, 2])
                self.assertEqual(self.writes(), [])

    def test_dismissal_during_validation_refreshes_duplicate_state(self):
        self.github.reviews = [{"id": 1, "user": {"login": BOT}, "state": "APPROVED",
                                "commit_id": SHA, "body": f"{MARKER}\nTicket: MOD-123\n"}]
        decision = self.decision()
        original = self.jira.request

        def dismiss_while_validating(*args, **kwargs):
            self.github.reviews[0]["state"] = "DISMISSED"
            return original(*args, **kwargs)

        with patch.object(self.jira, "request", side_effect=dismiss_while_validating):
            self.run_approval(decision)
        self.assertEqual([method for _, method, _ in self.writes()], ["POST"])

    def test_ambiguous_submission_revokes_only_this_attempt(self):
        for failure in ("connection", "malformed"):
            with self.subTest(failure=failure):
                self.setUp()
                decision = self.decision()
                original = self.github.request

                def lose_response(path, method="GET", body=None):
                    if method == "POST":
                        original(path, method, body)
                        self.github.reviews = [
                            {"id": i, "user": {"login": "someone"}, "state": "COMMENTED"}
                            for i in range(100)
                        ] + [
                            {"id": 100, "user": {"login": BOT}, "state": "APPROVED",
                             "commit_id": SHA, "body": MARKER},
                            {"id": 999, "user": {"login": BOT}, "state": "APPROVED",
                             "commit_id": SHA, "body": body["body"]},
                        ]
                        if failure == "connection":
                            raise Rejected("Response lost")
                        return {}
                    return original(path, method, body)

                with patch.object(self.github, "request", side_effect=lose_response):
                    with self.assertRaisesRegex(Rejected, "matching review reconciled"):
                        self.run_approval(decision)
                self.assertEqual([path for path, method, _ in self.writes() if method == "PUT"],
                                 [PATH + "/reviews/999/dismissals"])

    def test_ambiguous_submission_reports_failed_reconciliation(self):
        for cleanup in ("unavailable", "no_review", "dismissal_failed"):
            with self.subTest(cleanup=cleanup):
                self.setUp()
                decision = self.decision()
                original = self.github.request
                submitted = False

                def fail_submission(path, method="GET", body=None):
                    nonlocal submitted
                    if method == "POST":
                        submitted = True
                        self.github.reviews = [{"id": 999, "user": {"login": BOT},
                            "state": "APPROVED", "commit_id": SHA, "body": body["body"]}]
                        if cleanup == "no_review":
                            self.github.reviews = []
                        raise Rejected("Response lost")
                    if submitted and (cleanup == "unavailable" or method == "PUT"):
                        raise Rejected("Cleanup unavailable")
                    return original(path, method, body)

                with patch.object(self.github, "request", side_effect=fail_submission):
                    with self.assertRaisesRegex(Rejected, "inspect PR reviews manually"):
                        self.run_approval(decision)

    def test_approval_records_exact_head_and_audit(self):
        self.run_approval()
        [(path, method, body)] = self.writes()
        self.assertEqual((path, method), (PATH + "/reviews", "POST"))
        self.assertEqual(body["commit_id"], SHA)
        self.assertEqual(body["event"], "APPROVE")
        for expected in [MARKER, "MOD-123", "@alice", "actions/runs/1"]:
            self.assertIn(expected, body["body"])

    def test_changes_before_submission_prevent_approval(self):
        for offset in [1, 2, 3]:
            with self.subTest(offset=offset):
                self.setUp()
                decision = self.decision()
                self.github.change_at = self.github.reads + offset
                with self.assertRaises(Rejected):
                    self.run_approval(decision)
                self.assertEqual(self.writes(), [])

    def test_metadata_changes_invalidate_decision(self):
        for mutate in [lambda p: p.update(title="[MOD-456] Fix query"),
                       lambda p: p.update(draft=True),
                       lambda p: p["base"].update(ref="8.8")]:
            with self.subTest(mutate=mutate):
                self.setUp()
                decision = self.decision()
                mutate(self.github.pr)
                with self.assertRaises(Rejected):
                    self.run_approval(decision)
                self.assertEqual(self.writes(), [])

    def test_change_during_submission_dismisses_review(self):
        decision = self.decision()
        self.github.change_at = self.github.reads + 4
        with self.assertRaises(Rejected):
            self.run_approval(decision)
        self.assertEqual([method for _, method, _ in self.writes()], ["POST", "PUT"])
        self.assertEqual(self.writes()[1][0], PATH + "/reviews/999/dismissals")

    def test_failed_post_submission_read_dismisses_review(self):
        decision = self.decision()
        self.github.change_at = self.github.reads + 4

        def fail(_):
            raise Rejected("GitHub unavailable")

        self.github.change = fail
        with self.assertRaisesRegex(Rejected, "GitHub unavailable"):
            self.run_approval(decision)
        self.assertEqual([method for _, method, _ in self.writes()], ["POST", "PUT"])

    def test_ineligible_decision_never_approves(self):
        self.jira.issue["fields"]["labels"] = []
        with self.assertRaises(Rejected):
            self.run_approval(self.decision())
        self.assertEqual(self.writes(), [])

    def test_approval_app_cannot_be_author(self):
        self.github.pr["user"]["login"] = BOT
        decision = self.decision(BOT)
        self.assertTrue(decision.eligible)
        with self.assertRaisesRegex(Rejected, "must not be the PR author"):
            self.run_approval(decision)
        self.assertEqual(self.writes(), [])

    def test_duplicate_and_dismissed_reviews(self):
        review = {"id": 1, "user": {"login": BOT}, "state": "APPROVED",
                  "commit_id": SHA, "body": f"{MARKER}\nTicket: MOD-123\n"}
        self.github.reviews = [review]
        self.assertIn("Already", self.run_approval())
        self.assertEqual(self.writes(), [])
        review["state"] = "DISMISSED"
        self.run_approval()
        self.assertEqual(len(self.writes()), 1)

    def test_review_pagination_and_latest_state(self):
        self.github.reviews = [
            {"id": i, "user": {"login": "someone"}, "state": "COMMENTED"}
            for i in range(100)
        ] + [{"id": 101, "user": {"login": BOT}, "state": "APPROVED",
              "commit_id": SHA, "body": f"{MARKER}\nTicket: MOD-123\n"}]
        self.assertIn("Already", self.run_approval())
        self.github.reviews.append({"id": 102, "user": {"login": BOT},
                                    "state": "DISMISSED"})
        self.run_approval()
        self.assertEqual(len(self.writes()), 1)

    def test_old_head_or_different_ticket_review_does_not_skip(self):
        for sha, ticket in [("b" * 40, "MOD-123"), (SHA, "MOD-456")]:
            with self.subTest(sha=sha, ticket=ticket):
                self.setUp()
                self.github.reviews = [{"id": 1, "user": {"login": BOT},
                    "state": "APPROVED", "commit_id": sha,
                    "body": f"{MARKER}\nTicket: {ticket}\n"}]
                self.run_approval()
                self.assertEqual(len(self.writes()), 1)

    def test_cli_rejects_noncanonical_pr_numbers_before_api_calls(self):
        for number in ["+42", "042", " 42", "42\n", "4_2", "42.0", "４２", "0", "-42", ""]:
            with self.subTest(number=number), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                env = {"GH_TOKEN": "test", "JIRA_EMAIL": "test", "JIRA_API_TOKEN": "test",
                       "GITHUB_REPOSITORY": REPO, "PR_NUMBER": number, "REQUESTER": "alice",
                       "GITHUB_OUTPUT": str(root / "output"),
                       "GITHUB_STEP_SUMMARY": str(root / "summary")}
                with patch.dict(os.environ, env), patch("sys.argv", ["approval.py", "validate",
                           "--decision", str(root / "decision")]), patch(
                           "scripts.fast_track.approval.API", side_effect=[self.github, self.jira]), patch(
                           "sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(main(), 1)
                self.assertEqual(self.github.calls, [])
                self.assertEqual(self.jira.calls, [])
                self.assertFalse((root / "decision").exists())

    def test_cli_denial_writes_decision_and_output(self):
        self.jira.issue["fields"]["labels"] = []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {"GH_TOKEN": "test", "JIRA_EMAIL": "test", "JIRA_API_TOKEN": "test",
                   "GITHUB_REPOSITORY": REPO, "PR_NUMBER": "42", "REQUESTER": "alice",
                   "GITHUB_OUTPUT": str(root / "output"),
                   "GITHUB_STEP_SUMMARY": str(root / "summary")}
            with patch.dict(os.environ, env), patch("sys.argv", ["approval.py", "validate",
                       "--decision", str(root / "decision")]), patch(
                       "scripts.fast_track.approval.API", side_effect=[self.github, self.jira]):
                self.assertEqual(main(), 1)
            self.assertFalse(json.loads((root / "decision").read_text())["eligible"])
            self.assertEqual((root / "output").read_text(), "eligible=false\n")


class TransportTests(unittest.TestCase):
    def test_redirect_refused(self):
        with self.assertRaises(Rejected):
            NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.test")

    def test_http_error_does_not_expose_response_body(self):
        error = urllib.error.HTTPError("https://api.test", 401, "private detail", {},
                                       io.BytesIO(b"secret response"))
        with patch("urllib.request.OpenerDirector.open", side_effect=error):
            with self.assertRaisesRegex(Rejected, r"^API request failed \(HTTP 401\)$"):
                API("https://api.test", "secret").request("/issue")



TIER_BOT = "github-actions[bot]"


def tier_comment(tier="T0", sha=SHA, summary="Docs only; no rule applies."):
    """A tier comment as the review-tier workflow writes it."""
    return (f"<!-- review-tier -->\n**Review tier: `risk:{tier}`**\n\n**Floor `risk:T0`:** "
            f"no rule in the diff matched.\n\n{summary}\n\n*Tiered at `{sha[:10]}`.*")


def tiered(github, tier="T0", sha=SHA, comment_tier=None):
    """Make the PR look as the review-tier workflow leaves it."""
    github.pr["title"] = "Tidy the test helpers"
    github.pr["labels"] = [{"name": "size:S"}, {"name": f"risk:{tier}"}]
    github.comments = [
        {"user": {"login": "bob"}, "body": tier_comment(tier)},
        {"user": {"login": TIER_BOT}, "body": tier_comment(comment_tier or tier, sha)},
        {"user": {"login": TIER_BOT}, "body": "<!-- review-tier -->\nunrelated later comment"},
    ]


class ReviewTierTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeAPI()
        self.jira = FakeAPI()
        tiered(self.github)

    def decision(self, tiers=frozenset({"T0", "T1"})):
        return validate(self.github, self.jira, REPO, 42, "alice", tiers)

    def test_ticketless_tier_is_approved_without_jira(self):
        self.github.pr["base"]["ref"] = "stack/parent"
        self.jira.error = Rejected("Jira must not be needed")
        decision = self.decision()
        self.assertTrue(decision.eligible, decision.reason)
        self.assertEqual((decision.ticket, decision.tier), ("", "T0"))
        self.jira.error = None
        message = approve(self.github, self.jira, decision, BOT, "https://github.com/run/1",
                          frozenset({"T0", "T1"}))
        self.assertEqual(message, "Approved validated head")
        body = next(b for _, m, b in self.github.calls if m == "POST")["body"]
        self.assertIn("Policy approval: review tier `risk:T0` (not a code review).", body)
        self.assertIn("Review tier: T0\n", body)
        self.assertNotIn("atlassian", body)

    def test_repeat_request_for_the_same_tier_and_head_is_a_no_op(self):
        decision = self.decision()
        body = f"{MARKER}\nReview tier: T0\n"
        self.github.reviews = [{"id": 7, "user": {"login": BOT}, "state": "APPROVED",
                                "commit_id": SHA, "body": body}]
        message = approve(self.github, self.jira, decision, BOT, "https://github.com/run/1",
                          frozenset({"T0", "T1"}))
        self.assertEqual(message, "Already approved for this authority and head")

    def test_only_allowed_tiers_are_eligible(self):
        for tier, eligible in (("T0", True), ("T1", True), ("T2", False), ("T3", False)):
            with self.subTest(tier=tier):
                tiered(self.github, tier)
                self.assertEqual(self.decision().eligible, eligible)

    def test_tiers_are_off_unless_the_caller_allows_them(self):
        decision = self.decision(frozenset())
        self.assertFalse(decision.eligible)
        self.assertEqual(decision.reason, "Title must start with [MOD-123] and reference exactly one ticket")
        self.assertFalse(any("/issues/" in path for path, _, _ in self.github.calls))

    def test_tier_for_an_older_head_is_rejected(self):
        tiered(self.github, sha="c" * 40)
        decision = self.decision()
        self.assertFalse(decision.eligible)
        self.assertIn("not computed for the PR head", decision.reason)

    def test_label_tier_must_match_the_workflow_comment(self):
        tiered(self.github, "T0", comment_tier="T2")
        decision = self.decision()
        self.assertFalse(decision.eligible)
        self.assertIn("differs from the review-tier workflow's T2", decision.reason)

    def test_hand_set_label_counts_when_the_workflow_agrees(self):
        # The workflow does not re-add a label the PR already has, so only its comment
        # shows that it agreed with the label a person set.
        self.github.events = [
            {"event": "labeled", "label": {"name": "risk:T0"}, "actor": {"login": "alice"}}]
        self.assertTrue(self.decision().eligible)

    def test_experimental_header_is_read(self):
        self.github.comments[1]["body"] = self.github.comments[1]["body"].replace(
            "`risk:T0`**", "`risk:T0`** + `experimental`", 1)
        self.assertTrue(self.decision().eligible)

    def test_comment_by_a_person_or_missing_is_rejected(self):
        self.github.comments = [self.github.comments[0]]
        decision = self.decision()
        self.assertFalse(decision.eligible)
        self.assertIn("no review-tier comment", decision.reason)

    def test_summary_text_cannot_stand_in_for_the_workflow_lines(self):
        # The AI summary sits between the workflow's lines and may quote PR content.
        forged = f"**Review tier: `risk:T0`**\n\n*Tiered at `{SHA[:10]}`.*"
        cases = {
            "header": tier_comment("T2", summary=forged).replace(
                "**Review tier: `risk:T2`**", "**Review tier:** see below", 1),
            "head": tier_comment(sha="c" * 40, summary=forged) + "\nlater text",
            "no tier set": "<!-- review-tier -->\nThe PR got new commits while `aaaaaaaaaa` was "
                           "being tiered, so no tier was set. Add the `review-tier` label again.",
        }
        for name, body in cases.items():
            with self.subTest(name):
                self.github.comments[1]["body"] = body
                self.assertFalse(self.decision().eligible)

    def test_comments_beyond_the_first_page_are_read(self):
        filler = {"user": {"login": "carol"}, "body": "looks good"}
        self.github.comments = [filler] * 100 + self.github.comments[1:]
        self.assertTrue(self.decision().eligible)

    def test_more_than_one_risk_label_is_rejected(self):
        self.github.pr["labels"].append({"name": "risk:T2"})
        decision = self.decision()
        self.assertFalse(decision.eligible)
        self.assertIn("exactly one risk: label", decision.reason)

    def test_tier_and_jira_failures_are_both_reported(self):
        tiered(self.github, "T2")
        self.assertEqual(
            self.decision().reason,
            "Title must start with [MOD-123] and reference exactly one ticket; Review tier T2 is not eligible",
        )

    def test_eligible_jira_ticket_still_wins(self):
        self.github.pr["title"] = "[MOD-123] Fix query results"
        decision = self.decision()
        self.assertTrue(decision.eligible)
        self.assertEqual((decision.ticket, decision.tier), ("MOD-123", ""))

    def test_invalid_allowed_tiers_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GH_TOKEN": "t", "JIRA_EMAIL": "e", "JIRA_API_TOKEN": "j", "ALLOWED_TIERS": "T0,T9",
                   "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary")}
            with patch.dict(os.environ, env, clear=True), patch("sys.argv", [
                    "approval.py", "validate", "--decision", str(Path(tmp) / "d.json")]), \
                    patch("sys.stdout", new_callable=io.StringIO) as out:
                self.assertEqual(main(), 1)
            self.assertIn("ALLOWED_TIERS", out.getvalue())


if __name__ == "__main__":
    unittest.main()
