import json
import subprocess
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, call, patch

from auto_merge import CHECKS, merge_one, squash


class WorkflowTests(unittest.TestCase):
    def test_ci_delay_and_independent_schedule(self):
        path = Path(__file__).resolve().parents[1] / ".github/workflows/auto-merge.yml"
        workflow = json.loads(subprocess.check_output([
            "ruby", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load(File.read(ARGV[0])))", str(path)
        ]))
        events = workflow.get("on") or workflow["true"]
        self.assertTrue(events["schedule"][0]["cron"])
        self.assertEqual(events["workflow_run"], {
            "workflows": ["Neat CI", "테스트 커버리지"], "types": ["completed"]})
        delay = workflow["jobs"]["delay"]
        self.assertEqual(delay["environment"], {"name": "auto-merge-delay", "deployment": False})
        self.assertEqual(delay["if"], "github.event_name == 'workflow_run' && "
                         "github.event.workflow_run.event == 'pull_request' && "
                         "github.event.workflow_run.conclusion == 'success'")
        self.assertNotIn("concurrency", workflow)
        merge = workflow["jobs"]["merge"]
        self.assertEqual(merge["needs"], "delay")
        self.assertEqual(merge["concurrency"], "main-auto-merge")
        self.assertEqual(merge["if"], "github.ref == 'refs/heads/main' && !cancelled() && "
                         "(github.event_name == 'schedule' || needs.delay.result == 'success')")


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
            self.runs.append(dict(id=index, updated_at="2026-12-27T00:00:00Z", path=path, event="pull_request", status="completed",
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

    def test_same_head_other_pr_retry_does_not_block_but_unknown_link_does(self):
        other = dict(self.runs[0], id=3, status="queued", check_suite_id=3,
                     pull_requests=[dict(self.pr, number=12)])
        self.runs.append(other)
        self.data["actions/runs?event=pull_request&head_sha=head&per_page=100"]["total_count"] = 3
        self.attempt()
        self.merge.assert_called_once_with(11, "head")
        self.merge.reset_mock()
        self.data["check-suites/3"] = dict(self.data["check-suites/1"], pull_requests=[])
        other["pull_requests"] = []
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
        self.assertFalse(squash(11, "head"))
        api.assert_called_once_with("pulls/11/merge", "-X", "PUT", "-f", "sha=head",
                                    "-f", "merge_method=squash")

    def test_old_run_retried_on_same_commit(self):
        self.runs.append(dict(self.runs[0], id=0, updated_at="2026-12-27T00:45:00Z"))
        self.data["actions/runs?event=pull_request&head_sha=head&per_page=100"]["total_count"] = 3
        self.data["actions/runs/0/jobs?filter=latest&per_page=100"] = dict(
            total_count=1, jobs=[dict(self.checks[0], completed_at="2026-12-27T00:45:00Z")])
        for status in ["queued", "in_progress", "completed"]:
            self.runs[-1]["status"] = status
            merge_one([11], "base", self.now, self.data.__getitem__, self.merge)
            self.merge.assert_not_called()

    def test_api_error_only_skips_affected_pr(self):
        merge_one([42, 11], "base", self.now, self.data.__getitem__, self.merge)
        self.merge.assert_called_once_with(11, "head")

    def test_confirmed_rejection_continues_but_ambiguous_merge_stops(self):
        self.data["pulls/12"] = dict(self.pr, number=12)
        for run in self.runs:
            run["pull_requests"].append(self.data["pulls/12"])
        self.merge.side_effect = [False, True]
        self.attempt()
        self.assertEqual(self.merge.call_args_list, [call(11, "head"), call(12, "head")])
        self.merge.reset_mock()
        self.merge.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.attempt()
        self.merge.assert_called_once()

    @patch("auto_merge.api", return_value={"merged": True, "sha": "new"})
    @patch("auto_merge.subprocess.run")
    def test_both_workflows_dispatched_after_merge(self, run, api):
        self.assertTrue(squash(11, "head"))
        self.assertEqual(run.call_args_list, [
            call(["gh", "workflow", "run", name, "--ref", "main"], check=True)
            for name in ("ci.yml", "coverage.yml")])

    @patch("auto_merge.api")
    def test_conflict_vs_unknown_error(self, api):
        api.side_effect = subprocess.CalledProcessError(1, "gh", output=b'{"status":"409"}')
        self.assertFalse(squash(11, "head"))
        api.side_effect = subprocess.CalledProcessError(1, "gh", output=b'{"status":"500"}')
        with self.assertRaises(subprocess.CalledProcessError):
            squash(11, "head")

    @patch("auto_merge.api", return_value={"merged": True, "sha": "new"})
    @patch("auto_merge.subprocess.run")
    def test_dispatch_failure_still_attempts_second_workflow(self, run, api):
        run.side_effect = [subprocess.CalledProcessError(1, "gh"), None]
        with self.assertRaises(RuntimeError):
            squash(11, "head")
        self.assertEqual(run.call_count, 2)

    def test_only_latest_run_must_match_base(self):
        previous = dict(self.runs[0], id=0, pull_requests=[self.pr.copy()])
        self.runs.append(previous)
        self.data["actions/runs?event=pull_request&head_sha=head&per_page=100"]["total_count"] = 3
        self.data["actions/runs/0/jobs?filter=latest&per_page=100"] = self.data[
            "actions/runs/1/jobs?filter=latest&per_page=100"]
        for old_base in [dict(ref="main", sha="old"), dict(ref="dev", sha="base")]:
            with self.subTest(base=old_base):
                previous["pull_requests"][0]["base"] = old_base
                previous["updated_at"] = "2026-12-26T20:00:00Z"
                self.attempt()
                self.merge.assert_called_once_with(11, "head")
                self.merge.reset_mock()
                previous["updated_at"] = "2026-12-27T00:01:00Z"
                merge_one([11], "base", self.now, self.data.__getitem__, self.merge)
                self.merge.assert_not_called()
