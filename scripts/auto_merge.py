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
        candidates = []
        for run in runs["workflow_runs"]:
            if run["path"] != path:
                continue
            links = run["pull_requests"]
            if links and all(p["number"] != number for p in links):
                continue
            suite = read(f"check-suites/{run['check_suite_id']}")
            if suite["app"]["id"] != ACTIONS or suite["head_sha"] != head:
                return False
            links = links or suite["pull_requests"]
            if not links:
                return False
            for pr in links:
                if pr["number"] == number:
                    if pr["head"]["sha"] != head:
                        return False
                    candidates.append((run, pr["base"]))
                    break
        if not candidates or any(r["status"] != "completed" for r, _ in candidates):
            return False
        # 과거 실행을 재시도해도 원래 실행 번호를 유지한다.
        run, target = max(candidates, key=lambda pair: (pair[0]["updated_at"], pair[0]["id"]))
        if target["ref"] != "main" or target["sha"] != base:
            return False
        if run["event"] != "pull_request" or not passed(run, head):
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
        try:
            pr = read(f"pulls/{number}")
            head = pr["head"]["sha"]
            if not ready(pr, base) or not verified(number, head, base, now, read):
                continue
            current = read(f"pulls/{number}")
            if not ready(current, base) or current["head"]["sha"] != head:
                continue
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError) as error:
            print(f"PR #{number} 조회 실패 · {type(error).__name__}")
            continue
        if merge(number, head):
            return
        print(f"PR #{number} 병합 거절")


def api(path, *args):
    output = subprocess.check_output(["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *args])
    return json.loads(output)


def squash(number, head):
    try:
        result = api(f"pulls/{number}/merge", "-X", "PUT", "-f", f"sha={head}", "-f", "merge_method=squash")
    except subprocess.CalledProcessError as error:
        if json.loads(error.output).get("status") in {"405", "409", "422"}:
            return False
        raise
    if result["merged"] is False:
        return False
    if result["merged"] is not True:
        raise RuntimeError(f"PR #{number} 병합 결과 미확인")
    print(f"PR #{number} 병합 완료 · {result['sha']}")
    # GITHUB_TOKEN으로 병합하면 push 이벤트가 후속 워크플로를 시작하지 않는다.
    failures = []
    for workflow in ("ci.yml", "coverage.yml"):
        try:
            subprocess.run(["gh", "workflow", "run", workflow, "--ref", "main"], check=True)
        except subprocess.CalledProcessError:
            failures.append(workflow)
    if failures:
        raise RuntimeError(f"main 후속 실행 실패 · {failures}")
    return True


if __name__ == "__main__":
    pages = api("pulls?state=open&base=main&per_page=100", "--paginate", "--slurp")
    numbers = [pr["number"] for page in pages for pr in page if not pr["draft"]]
    if numbers:
        merge_one(numbers, os.environ["GITHUB_SHA"], datetime.now(timezone.utc), api, squash)
