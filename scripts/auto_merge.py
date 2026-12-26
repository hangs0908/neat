"""main에서 실행해 필수 검사 통과 후 한 시간이 지난 PR 하나를 병합한다."""

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

CHECKS = {
    ".github/workflows/ci.yml": {"빌드 및 테스트"},
    ".github/workflows/coverage.yml": {
        "coverage", "패키지 테스트 (MenuBarModel)", "패키지 테스트 (ThawConcurrency)",
        "패키지 테스트 (ThawLayout)", "패키지 테스트 (ThawAX)",
        "패키지 테스트 (ThawCapture)", "패키지 테스트 (ThawUI)",
    },
}
ACTIONS = 15368


def protected(read):
    expected = {(name, ACTIONS) for names in CHECKS.values() for name in names}
    rules = [r["parameters"] for r in read("rules/branches/main")
             if r["type"] == "required_status_checks"]
    return len(rules) == 1 and rules[0]["strict_required_status_checks_policy"] and {
        (check["context"], check["integration_id"]) for check in rules[0]["required_status_checks"]
    } == expected


def passed(result, head):
    return (result["head_sha"] == head and result["status"] == "completed"
            and result["conclusion"] == "success")


def verified(number, head, base, now, read):
    runs = read(f"actions/runs?event=pull_request&head_sha={head}&per_page=100")
    if runs["total_count"] != len(runs["workflow_runs"]):
        return False
    for path, names in CHECKS.items():
        run = max((r for r in runs["workflow_runs"] if r["path"] == path),
                  key=lambda r: r["id"], default=None)
        if not run or run["event"] != "pull_request" or not passed(run, head):
            return False
        suite = read(f"check-suites/{run['check_suite_id']}")
        if suite["app"]["id"] != ACTIONS or suite["head_sha"] != head:
            return False
        links = run["pull_requests"] or suite["pull_requests"]
        if not any(p["number"] == number and p["head"]["sha"] == head
                   and p["base"]["ref"] == "main" and p["base"]["sha"] == base for p in links):
            return False
        result = read(f"actions/runs/{run['id']}/jobs?filter=latest&per_page=100")
        jobs = result["jobs"]
        if not result["total_count"] == len(jobs) == len(names) or {j["name"] for j in jobs} != names:
            return False
        for job in jobs:
            if not passed(job, head):
                return False
            finished = datetime.fromisoformat(job["completed_at"].replace("Z", "+00:00"))
            if now - finished < timedelta(hours=1):
                return False
    return True


def ready(pr, base):
    return (pr["state"] == "open" and pr["draft"] is False and pr["mergeable"] is True
            and pr["mergeable_state"] == "clean" and pr["base"]["ref"] == "main"
            and pr["base"]["sha"] == base)


def merge_one(numbers, base, now, read, merge):
    if not protected(read):
        raise RuntimeError("main의 필수 검사 설정을 확인하세요.")
    for number in numbers:
        pr = read(f"pulls/{number}")
        head = pr["head"]["sha"]
        if ready(pr, base) and verified(number, head, base, now, read):
            current = read(f"pulls/{number}")
            if ready(current, base) and current["head"]["sha"] == head:
                merge(number, head)
                return


def api(path, *args):
    output = subprocess.check_output(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *args])
    return json.loads(output)


def squash(number, head):
    result = api(f"pulls/{number}/merge", "-X", "PUT", "-f", f"sha={head}", "-f", "merge_method=squash")
    if not result["merged"]:
        raise RuntimeError(f"PR #{number} 병합 실패")
    print(f"PR #{number} 병합 완료 · {result['sha']}")


if __name__ == "__main__":
    pages = api("pulls?state=open&base=main&per_page=100", "--paginate", "--slurp")
    numbers = [pr["number"] for page in pages for pr in page if not pr["draft"]]
    if numbers:
        merge_one(numbers, os.environ["GITHUB_SHA"], datetime.now(timezone.utc), api, squash)
