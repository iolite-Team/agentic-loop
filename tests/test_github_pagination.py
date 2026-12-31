"""Offline pagination tests for agentic_loop.github.

The GitHub list helpers must consume every page of the paginated REST
endpoints (org repos, issues, PRs, issue/PR comments, reviews and
milestones) instead of stopping at the first ``per_page=100`` page.

Two seams are exercised:

* a fake :meth:`GitHub._api_list` that serves scripted pages (fast, no
  subprocess) to verify aggregation, mapping, filtering and sorting;
* a mocked ``subprocess.run`` so the real :meth:`GitHub._api_list` JSON
  parsing and ``gh api`` command construction are covered too.

Run: python3 -m unittest tests.test_github_pagination -v
"""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agentic_loop.github as gh_mod
from agentic_loop.github import GitHub, _with_page


# ---------------------------------------------------------------------------
# Fixtures / fakes
# ---------------------------------------------------------------------------

_BASE_TS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ts(offset_minutes: int) -> str:
    return (_BASE_TS + timedelta(minutes=offset_minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def query_of(path: str) -> dict[str, str]:
    return dict(parse_qsl(urlsplit(path).query))


class FakePagedApi:
    """Page-aware stand-in for :meth:`GitHub._api_list`.

    ``routes`` is an ordered list of ``(path_substring, full_dataset)``.
    The first substring contained in the requested path wins; the dataset
    is sliced using the request's own ``page`` / ``per_page`` parameters,
    exactly like a paginated REST endpoint. Requested paths are recorded
    in ``calls``.
    """

    def __init__(self, routes, calls=None):
        self.routes = list(routes)
        self.calls = calls if calls is not None else []

    def __call__(self, path: str):
        self.calls.append(path)
        q = query_of(path)
        page = int(q.get("page", "1"))
        per_page = int(q.get("per_page", "100"))
        start = (page - 1) * per_page
        for needle, dataset in self.routes:
            if needle in path:
                return list(dataset[start:start + per_page])
        raise AssertionError(f"unexpected _api_list path: {path}")


def install_fake_api(g: GitHub, routes):
    calls: list[str] = []
    g._api_list = FakePagedApi(routes, calls)  # type: ignore[method-assign]
    return calls


def raw_issue(n: int, created_at: str | None = None, pull_request: bool = False) -> dict:
    item = {
        "number": n,
        "title": f"Issue {n}",
        "body": f"body {n}",
        "user": {"login": f"user{n}"},
        "labels": [{"name": "bug"}, {"name": "area/ui"}],
        "assignees": [{"login": "alice"}],
        "milestone": {"title": "v0.1.0"} if n % 2 == 0 else None,
        "created_at": created_at or ts(n),
        "updated_at": ts(n + 1000),
        "html_url": f"https://github.test/o/r/issues/{n}",
    }
    if pull_request:
        # The /issues endpoint also returns PRs; they carry this key.
        item["pull_request"] = {"url": f"https://api.test/repos/o/r/pulls/{n}"}
    return item


def raw_pr(n: int, merged_at: str | None = None, draft: bool = False) -> dict:
    return {
        "number": n,
        "title": f"PR {n}",
        "body": f"Closes #{n - 1}",
        "user": {"login": f"dev{n}"},
        "head": {"ref": f"feat/{n}"},
        "base": {"ref": "development"},
        "html_url": f"https://github.test/o/r/pull/{n}",
        "draft": draft,
        "merged_at": merged_at,
    }


def raw_comment(cid: int) -> dict:
    return {"id": cid, "user": {"login": f"user{cid}"},
            "body": f"comment {cid}", "created_at": ts(cid)}


def raw_review(rid: int, state: str = "APPROVED") -> dict:
    return {"id": rid, "user": {"login": f"reviewer{rid}"},
            "state": state, "body": f"review {rid}"}


def raw_milestone(n: int) -> dict:
    return {"number": n, "title": f"Milestone {n}", "due_on": ts(n)}


def raw_repo(name: str) -> dict:
    return {"id": 1, "name": name}


def page_numbers(calls: list[str]) -> list[int]:
    return [int(query_of(p).get("page", "1")) for p in calls]


# ---------------------------------------------------------------------------
# Pagination mechanics
# ---------------------------------------------------------------------------

class TestPagePathHelper(unittest.TestCase):
    def test_adds_page_to_path_without_query(self):
        out = _with_page("orgs/o/repos", 1)
        self.assertEqual(urlsplit(out).path, "orgs/o/repos")
        self.assertEqual(query_of(out)["page"], "1")

    def test_preserves_existing_params_and_replaces_page(self):
        path = "repos/o/r/issues?state=open&per_page=100&page=2"
        out = _with_page(path, 5)
        q = query_of(out)
        self.assertEqual(q["page"], "5")
        self.assertEqual(q["state"], "open")
        self.assertEqual(q["per_page"], "100")
        keys = [k for k, _ in parse_qsl(urlsplit(out).query)]
        self.assertEqual(keys.count("page"), 1)  # old page value removed


class TestApiListAllPagination(unittest.TestCase):
    def setUp(self):
        self.g = GitHub("o")

    def test_empty_result_fetches_first_page_only(self):
        calls = install_fake_api(self.g, [("widgets", [])])
        out = self.g._api_list_all("widgets?per_page=3")
        self.assertEqual(out, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(page_numbers(calls), [1])

    def test_single_partial_page_stops(self):
        data = [{"id": i} for i in range(2)]  # 2 < per_page=3
        calls = install_fake_api(self.g, [("widgets", data)])
        out = self.g._api_list_all("widgets?per_page=3")
        self.assertEqual([x["id"] for x in out], [0, 1])
        self.assertEqual(len(calls), 1)

    def test_multiple_pages_are_concatenated_in_order(self):
        data = [{"id": i} for i in range(7)]  # 3, 3, 1
        calls = install_fake_api(self.g, [("widgets", data)])
        out = self.g._api_list_all("widgets?per_page=3")
        self.assertEqual([x["id"] for x in out], list(range(7)))
        self.assertEqual(page_numbers(calls), [1, 2, 3])

    def test_exact_page_multiple_fetches_trailing_empty_page(self):
        data = [{"id": i} for i in range(6)]  # exactly 3 + 3, then empty
        calls = install_fake_api(self.g, [("widgets", data)])
        out = self.g._api_list_all("widgets?per_page=3")
        self.assertEqual([x["id"] for x in out], list(range(6)))
        self.assertEqual(page_numbers(calls), [1, 2, 3])
        self.assertEqual(len(calls), 3)

    def test_page_walk_is_bounded_by_max_pages(self):
        data = [{"id": i} for i in range(1000)]  # always-full pages
        calls = install_fake_api(self.g, [("widgets", data)])
        with mock.patch.object(gh_mod, "MAX_LIST_PAGES", 2):
            out = self.g._api_list_all("widgets?per_page=3")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(out), 6)
        self.assertEqual(page_numbers(calls), [1, 2])

    def test_missing_per_page_defaults_to_100(self):
        data = [{"id": i} for i in range(2)]  # 2 < default page size 100
        calls = install_fake_api(self.g, [("widgets", data)])
        out = self.g._api_list_all("widgets")  # no query string at all
        self.assertEqual([x["id"] for x in out], [0, 1])
        self.assertEqual(len(calls), 1)
        self.assertEqual(query_of(calls[0])["page"], "1")


# ---------------------------------------------------------------------------
# REST helper coverage through a fake _api_list (aggregation + mapping)
# ---------------------------------------------------------------------------

class TestIssuePagination(unittest.TestCase):
    def setUp(self):
        self.g = GitHub("o")

    def test_list_open_issues_consumes_all_pages_filters_prs_and_sorts(self):
        total = 205  # 100, 100, 5
        issues = []
        for i in range(total):
            n = i + 1
            # Dates decrease with list position so page order is NOT sorted.
            issues.append(raw_issue(n, created_at=ts(total - i),
                                    pull_request=(n in (1, 101))))
        calls = install_fake_api(self.g, [("issues", issues)])

        out = self.g.list_open_issues("o/r")

        self.assertEqual(page_numbers(calls), [1, 2, 3])
        self.assertIn("state=open", calls[0])
        self.assertIn("per_page=100", calls[0])
        # Two /issues entries were pull requests and must be filtered out.
        self.assertEqual(len(out), total - 2)
        numbers = {i["number"] for i in out}
        self.assertNotIn(1, numbers)
        self.assertNotIn(101, numbers)
        self.assertEqual(numbers, set(range(1, total + 1)) - {1, 101})
        # Existing created_at ascending sort is preserved across pages.
        dates = [i["created_at"] for i in out]
        self.assertEqual(dates, sorted(dates))
        # Field mapping is unchanged.
        two = next(i for i in out if i["number"] == 2)
        self.assertEqual(two["author"], "user2")
        self.assertEqual(two["labels"], ["bug", "area/ui"])
        self.assertEqual(two["assignees"], ["alice"])
        self.assertEqual(two["milestone"], "v0.1.0")
        self.assertEqual(two["html_url"], "https://github.test/o/r/issues/2")
        three = next(i for i in out if i["number"] == 3)
        self.assertIsNone(three["milestone"])


class TestPullRequestPagination(unittest.TestCase):
    def setUp(self):
        self.g = GitHub("o")

    def test_list_open_prs_consumes_all_pages_and_maps(self):
        prs = [raw_pr(n, draft=(n == 5)) for n in range(1, 131)]  # 100 + 30
        calls = install_fake_api(self.g, [("pulls", prs)])

        out = self.g.list_open_prs("o/r")

        self.assertEqual(page_numbers(calls), [1, 2])
        self.assertIn("state=open", calls[0])
        self.assertEqual(len(out), 130)
        five = next(p for p in out if p["number"] == 5)
        self.assertTrue(five["draft"])
        self.assertEqual(five["head_ref"], "feat/5")
        self.assertEqual(five["base_ref"], "development")
        self.assertEqual(five["issue_number"], 5)
        self.assertEqual(out[0]["number"], 1)

    def test_list_merged_prs_consumes_all_pages_and_filters(self):
        prs = [raw_pr(n, merged_at=ts(n) if n % 2 == 0 else None)
               for n in range(1, 121)]  # per_page=50 -> 50, 50, 20
        calls = install_fake_api(self.g, [("pulls", prs)])

        out = self.g.list_merged_prs("o/r")

        self.assertEqual(page_numbers(calls), [1, 2, 3])
        self.assertIn("state=closed", calls[0])
        self.assertIn("per_page=50", calls[0])
        self.assertEqual(len(out), 60)  # only the even-numbered PRs merged
        self.assertTrue(all(p["number"] % 2 == 0 for p in out))

    def test_list_merged_prs_honors_explicit_per_page(self):
        prs = [raw_pr(n, merged_at=ts(n)) for n in range(1, 31)]  # 25 + 5
        calls = install_fake_api(self.g, [("pulls", prs)])

        out = self.g.list_merged_prs("o/r", per_page=25)

        self.assertEqual(page_numbers(calls), [1, 2])
        self.assertIn("per_page=25", calls[0])
        self.assertEqual(len(out), 30)


class TestCommentAndReviewPagination(unittest.TestCase):
    def setUp(self):
        self.g = GitHub("o")

    def test_issue_comments_consume_all_pages(self):
        comments = [raw_comment(c) for c in range(1, 106)]  # 100 + 5
        calls = install_fake_api(self.g, [("issues/9/comments", comments)])

        out = self.g.issue_comments("o/r", 9)

        self.assertEqual(page_numbers(calls), [1, 2])
        self.assertEqual(len(out), 105)
        self.assertEqual(out[0]["id"], "1")
        self.assertEqual(out[0]["author"], "user1")
        self.assertEqual(out[0]["body"], "comment 1")
        self.assertEqual(out[-1]["id"], "105")

    def test_pr_reviews_consume_all_pages(self):
        reviews = [raw_review(r) for r in range(1, 102)]  # 100 + 1
        calls = install_fake_api(self.g, [("pulls/7/reviews", reviews)])

        out = self.g.pr_reviews("o/r", 7)

        self.assertEqual(page_numbers(calls), [1, 2])
        self.assertEqual(len(out), 101)
        self.assertEqual(out[0]["id"], "1")
        self.assertEqual(out[0]["state"], "APPROVED")
        self.assertEqual(out[-1]["author"], "reviewer101")

    def test_pr_comments_consume_both_conversation_and_inline_pages(self):
        convo = [raw_comment(c) for c in range(1, 102)]       # 100 + 1
        inline = [raw_comment(1000 + c) for c in range(1, 103)]  # 100 + 2
        calls = install_fake_api(self.g, [
            ("issues/7/comments", convo),
            ("pulls/7/comments", inline),
        ])

        out = self.g.pr_comments("o/r", 7)

        issue_pages = page_numbers([p for p in calls if "issues/7/comments" in p])
        review_pages = page_numbers([p for p in calls if "pulls/7/comments" in p])
        self.assertEqual(issue_pages, [1, 2])
        self.assertEqual(review_pages, [1, 2])
        self.assertEqual(len(out), 101 + 102)
        issue_ids = [c["id"] for c in out if c["id"].startswith("issue-")]
        review_ids = [c["id"] for c in out if c["id"].startswith("review-")]
        self.assertEqual(len(issue_ids), 101)
        self.assertEqual(len(review_ids), 102)
        self.assertIn("issue-1", issue_ids)
        self.assertIn("review-1001", review_ids)
        # Author/body mapping is preserved for both threads.
        first_issue = next(c for c in out if c["id"] == "issue-1")
        self.assertEqual(first_issue["author"], "user1")
        self.assertEqual(first_issue["body"], "comment 1")


class TestMilestonePagination(unittest.TestCase):
    def setUp(self):
        self.g = GitHub("o")

    def test_milestones_consume_all_pages(self):
        milestones = [raw_milestone(n) for n in range(1, 104)]  # 100 + 3
        calls = install_fake_api(self.g, [("milestones", milestones)])

        out = self.g.list_open_milestones("o/r")

        self.assertEqual(page_numbers(calls), [1, 2])
        self.assertIn("state=open", calls[0])
        self.assertEqual(len(out), 103)
        self.assertEqual(out[0], {"number": 1, "title": "Milestone 1",
                                  "due_on": ts(1)})
        self.assertEqual(out[-1]["number"], 103)

    def test_milestones_empty(self):
        install_fake_api(self.g, [("milestones", [])])
        self.assertEqual(self.g.list_open_milestones("o/r"), [])


# ---------------------------------------------------------------------------
# Organization repository discovery: bounded + de-duplicated
# ---------------------------------------------------------------------------

class TestOrgReposPagination(unittest.TestCase):
    def setUp(self):
        self.g = GitHub("o")

    def test_consumes_all_pages_and_deduplicates_names(self):
        names = [f"repo-{i}" for i in range(120)]  # 100 + 20
        names[10] = "repo-0"     # duplicate within the first page
        names[110] = "repo-5"    # duplicate across pages (repo-5 on page 1)
        names[115] = "repo-114"  # duplicate within the second page
        repos = [raw_repo(n) for n in names]
        calls = install_fake_api(self.g, [("orgs/o/repos", repos)])

        out = self.g.org_repos()

        self.assertEqual(page_numbers(calls), [1, 2])
        self.assertIn("per_page=100", calls[0])
        # De-duplicated, first-seen order preserved.
        self.assertEqual(out, list(dict.fromkeys(names)))
        self.assertEqual(len(out), len(set(names)))
        self.assertEqual(out[0], "repo-0")
        self.assertEqual(out.count("repo-0"), 1)
        self.assertEqual(out.count("repo-5"), 1)
        self.assertEqual(out.count("repo-114"), 1)

    def test_empty_org_returns_empty(self):
        install_fake_api(self.g, [("orgs/o/repos", [])])
        self.assertEqual(self.g.org_repos(), [])

    def test_skips_entries_without_name(self):
        repos = [raw_repo("a"), {"id": 2}, raw_repo("b"), {"name": ""}]
        install_fake_api(self.g, [("orgs/o/repos", repos)])
        self.assertEqual(self.g.org_repos(), ["a", "b"])


# ---------------------------------------------------------------------------
# REST seam: real _api_list JSON parsing + gh api command construction
# ---------------------------------------------------------------------------

class TestRestPagination(unittest.TestCase):
    def test_real_api_list_paginates_via_subprocess(self):
        data = [{"id": i} for i in range(5)]  # per_page=2 -> 2, 2, 1

        def fake_run(args, **kwargs):
            path = args[2]
            q = query_of(path)
            page = int(q.get("page", "1"))
            size = int(q.get("per_page", "2"))
            chunk = data[(page - 1) * size:(page - 1) * size + size]
            return SimpleNamespace(returncode=0, stdout=json.dumps(chunk), stderr="")

        g = GitHub("o")
        with mock.patch.object(gh_mod.subprocess, "run", side_effect=fake_run) as run:
            out = g._api_list_all("repos/o/r/widgets?per_page=2")

        self.assertEqual([x["id"] for x in out], list(range(5)))
        self.assertEqual(run.call_count, 3)
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[:2], ["gh", "api"])
            # Pagination is done in Python via ?page=, not gh's --paginate.
            self.assertNotIn("--paginate", argv)
        requested_pages = [int(query_of(c.args[0][2]).get("page", "1"))
                           for c in run.call_args_list]
        self.assertEqual(requested_pages, [1, 2, 3])

    def test_real_api_list_parses_empty_body_as_empty_list(self):
        g = GitHub("o")
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(gh_mod.subprocess, "run", return_value=ok):
            self.assertEqual(g._api_list("repos/o/r/widgets"), [])

    def test_org_repos_paginate_and_dedupe_via_rest(self):
        # A full 100-item first page (one in-page duplicate name) followed
        # by a short second page carrying a cross-page duplicate.
        page1 = [{"name": f"r{i}"} for i in range(100)]
        page1[50]["name"] = "r0"
        page2 = [{"name": "r1"}, {"name": "r100"}, {"name": "r101"}]
        pages = {1: page1, 2: page2}

        def fake_run(args, **kwargs):
            page = int(query_of(args[2]).get("page", "1"))
            return SimpleNamespace(returncode=0,
                                   stdout=json.dumps(pages.get(page, [])),
                                   stderr="")

        g = GitHub("o")
        with mock.patch.object(gh_mod.subprocess, "run", side_effect=fake_run) as run:
            names = g.org_repos()

        self.assertEqual(page_numbers([c.args[0][2] for c in run.call_args_list]),
                         [1, 2])
        self.assertEqual(run.call_count, 2)  # full page 1, partial page 2 stops
        for call in run.call_args_list:
            self.assertNotIn("--paginate", call.args[0])
        self.assertEqual(len(names), 101)          # 99 unique page-1 + r100/r101
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(names[0], "r0")
        self.assertEqual(names.count("r0"), 1)     # in-page duplicate removed
        self.assertEqual(names.count("r1"), 1)     # cross-page duplicate removed
        self.assertIn("r100", names)
        self.assertIn("r101", names)


if __name__ == "__main__":
    unittest.main()
