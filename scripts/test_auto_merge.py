import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from auto_merge import CHECKS, merge_one, squash


class AutoMergeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
        base = dict(ref="main", sha="base")
        head = dict(sha="head")
        self.pr = dict(number=11, draft=False, state="open", mergeable=True,
                       mergeable_state="clean", base=base, head=head)
        self.runs = []
        self.checks = []
        self.rules = dict(strict_required_status_checks_policy=True, required_status_checks=[])
        self.data = {
            "pulls/11": self.pr,
            "rules/branches/main": [dict(type="required_status_checks", parameters=self.rules)],
            "actions/runs?event=pull_request&head_sha=head&per_page=100":
                dict(total_count=2, workflow_runs=self.runs),
        }
        for index, (path, names) in enumerate(CHECKS.items(), 1):
            self.runs.append(dict(id=index, path=path, event="pull_request", status="completed",
                                  conclusion="success", head_sha="head", check_suite_id=index,
                                  pull_requests=[dict(number=11, base=base, head=head)]))
            self.data[f"check-suites/{index}"] = dict(app=dict(id=15368), head_sha="head",
                                                      pull_requests=[])
            jobs = [dict(name=name, status="completed", conclusion="success", head_sha="head",
                         completed_at="2026-12-27T00:00:00Z") for name in names]
            self.checks.extend(jobs)
            self.data[f"actions/runs/{index}/jobs?filter=latest&per_page=100"] = dict(
                total_count=len(jobs), jobs=jobs)
            self.rules["required_status_checks"].extend(
                dict(context=name, integration_id=15368) for name in names)
        self.merge = Mock()

    def attempt(self):
        merge_one([11, 12], "base", self.now, self.data.__getitem__, self.merge)

    def test_one_squash_after_full_hour(self):
        self.assertEqual(len(self.checks), 8)
        self.attempt()
        self.merge.assert_called_once_with(11, "head")

    def test_hold(self):
        for target, key, value in [
            (self.pr, "draft", True), (self.pr, "state", "closed"),
            (self.pr, "mergeable", None), (self.pr, "mergeable_state", "behind"),
            (self.pr, "mergeable_state", "dirty"), (self.pr, "base", dict(ref="main", sha="new")),
            (self.runs[0]["pull_requests"][0], "number", 99),
            (self.runs[0]["pull_requests"][0], "base", dict(ref="main", sha="previous")),
            (self.runs[0], "event", "push"), (self.runs[0], "head_sha", "previous"),
            (self.runs[0], "path", "other"), (self.runs[0], "status", "in_progress"),
            (self.runs[0], "pull_requests", []), (self.data["check-suites/1"], "app", dict(id=1)),
            (self.checks[-1], "conclusion", "skipped"), (self.checks[-1], "conclusion", "failure"),
            (self.checks[-1], "name", "other"), (self.checks[-1], "head_sha", "old"),
            (self.checks[-1], "completed_at", "2026-12-27T00:00:01Z"),
        ]:
            with self.subTest(key=key, value=value):
                original = target[key]
                target[key] = value
                merge_one([11], "base", self.now, self.data.__getitem__, self.merge)
                self.merge.assert_not_called()
                target[key] = original

    def test_new_commit_during_check(self):
        def read(path):
            if path.startswith("actions/runs/"):
                self.data["pulls/11"] = dict(self.pr, head=dict(sha="new"))
            return self.data[path]
        merge_one([11], "base", self.now, read, self.merge)
        self.merge.assert_not_called()

    def test_policy_mismatch(self):
        for key, value in [("strict_required_status_checks_policy", False),
                           ("required_status_checks", [])]:
            with patch.dict(self.rules, {key: value}), self.assertRaises(RuntimeError):
                self.attempt()
        self.merge.assert_not_called()

    def test_newer_run_queued(self):
        self.runs.append(dict(self.runs[0], status="queued", id=3))
        self.data["actions/runs?event=pull_request&head_sha=head&per_page=100"]["total_count"] = 3
        merge_one([11], "base", self.now, self.data.__getitem__, self.merge)
        self.merge.assert_not_called()

    def test_rerun_waits_for_last_of_three_retried_jobs(self):
        for job in self.checks[:5]:
            job["completed_at"] = "2026-12-26T23:00:00Z"
        self.checks[-1]["completed_at"] = "2026-12-27T00:00:01Z"
        merge_one([11], "base", self.now, self.data.__getitem__, self.merge)
        self.merge.assert_not_called()
        self.checks[-1]["completed_at"] = "2026-12-27T00:00:00Z"
        self.attempt()
        self.merge.assert_called_once_with(11, "head")

    def test_suite_link_when_run_has_none(self):
        self.data["check-suites/1"]["pull_requests"] = self.runs[0]["pull_requests"]
        self.runs[0]["pull_requests"] = []
        self.attempt()
        self.merge.assert_called_once_with(11, "head")

    @patch("auto_merge.api", return_value={"merged": False})
    def test_squash_pins_head_and_rejects_unsuccessful_response(self, api):
        with self.assertRaises(RuntimeError):
            squash(11, "head")
        api.assert_called_once_with("pulls/11/merge", "-X", "PUT", "-f", "sha=head",
                                    "-f", "merge_method=squash")

    def test_api_error(self):
        del self.data["check-suites/1"]
        with self.assertRaises(KeyError):
            self.attempt()
        self.merge.assert_not_called()
