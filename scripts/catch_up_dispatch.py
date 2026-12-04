"""Plan and request one catch-up run using GitHub workflow artifacts as receipts."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from scripts.catch_up_policy import Attempt, PendingInput, Stage, next_attempt
from scripts.catch_up_probe import API, CONFIG, ORG, RUNTIME, gh, inspect

REPO = "data-update-workflows"
DESTINATIONS = {
    Stage.CONFIG: (CONFIG, "sync-upstream.yml"),
    Stage.API: (API, "main.yml"),
    Stage.V5: (RUNTIME, "build-seerapi-data-db.yml"),
}
VERSION_URL = (
    "https://newseer.61.com/Assets/StandaloneWindows64/ConfigPackage/"
    "PackageManifest_ConfigPackage.version"
)
RECEIPT = Path("catch-up-request.json")
STOP = Path("catch-up-stop.json")
MAX_ATTEMPTS = 3
PERMANENT = re.compile(r"HTTP (?:401|403|404|422)\b")
RUN_URL = re.compile(r"https://github\.com/[^/]+/[^/]+/actions/runs/(\d+)")


def now() -> datetime:
    return datetime.now(timezone.utc)


def current_official() -> str:
    for attempt in range(3):
        try:
            with urlopen(f"{VERSION_URL}?t={time.time_ns()}", timeout=20) as response:
                version = response.read(32).decode("ascii").strip()
        except HTTPError as error:
            if attempt == 2 or not (
                error.code in (408, 429) or 500 <= error.code < 600
            ):
                raise
        except URLError as error:
            if attempt == 2 or not isinstance(
                error.reason, (TimeoutError, ConnectionError)
            ):
                raise
        except (TimeoutError, ConnectionError):
            if attempt == 2:
                raise
        else:
            if not re.fullmatch(r"[0-9]{14}", version):
                raise ValueError("Official version response is invalid")
            return version
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def receipt_name(pending: PendingInput, attempt: int | str) -> str:
    return f"catch-up-{pending.stage.value}-{pending.key}-{attempt}"


def artifacts(name: str) -> list[dict]:
    result = gh(REPO, f"actions/artifacts?name={name}&per_page=20")
    if result["total_count"] > len(result["artifacts"]):
        raise RuntimeError(f"Incomplete attempt history: {name}")
    return [item for item in result["artifacts"] if not item["expired"]]


def attempts(pending: PendingInput) -> list[Attempt]:
    result = []
    for number in range(1, MAX_ATTEMPTS + 1):
        for item in artifacts(receipt_name(pending, number)):
            result.append(
                Attempt(
                    pending.key,
                    datetime.fromisoformat(item["created_at"].replace("Z", "+00:00")),
                    "completed",
                )
            )
    return result


def live_runs(pending: PendingInput) -> list[Attempt]:
    repo, workflow = DESTINATIONS[pending.stage]
    endpoint = f"actions/workflows/{workflow}/runs?branch=main&per_page=50"
    return [
        Attempt(
            None,
            datetime.fromisoformat(item["created_at"].replace("Z", "+00:00")),
            item["status"],
        )
        for item in gh(repo, endpoint)["workflow_runs"]
        if item["status"] != "completed"
    ]


def plan(official: str, tooling: str) -> None:
    pending = inspect(official, tooling)
    if pending is None:
        print("All verified publications are current")
        return
    if artifacts(receipt_name(pending, "stopped")):
        raise RuntimeError(
            f"{pending.stage.value}: dispatch stopped by a permanent error"
        )
    action, count = next_attempt(
        pending.key,
        live_runs(pending) + attempts(pending),
        now=now(),
        limit=MAX_ATTEMPTS,
    )
    print(f"First lagging stage: {pending.stage.value}; {action}; attempts={count}")
    if action == "exhausted":
        raise RuntimeError(f"{pending.stage.value}: catch-up attempt budget exhausted")
    if action != "dispatch":
        return
    RECEIPT.write_text(
        json.dumps(
            {
                "official": official,
                "stage": pending.stage.value,
                "key": pending.key,
                "attempt": count,
            }
        ),
        encoding="utf-8",
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"requested=true\nreceipt={receipt_name(pending, count)}\n")


def dispatch(tooling: str) -> None:
    decision = json.loads(RECEIPT.read_text(encoding="utf-8"))
    pending = PendingInput(Stage(decision["stage"]), decision["key"])
    official = current_official()
    if (
        official != decision["official"]
        or inspect(official, tooling) != pending
        or live_runs(pending)
    ):
        print(
            "Inputs changed or a build is already running; leaving the next check to reconcile"
        )
        return
    if not artifacts(receipt_name(pending, decision["attempt"])):
        raise RuntimeError("Dispatch refused: durable attempt receipt is missing")
    repo, workflow = DESTINATIONS[pending.stage]
    command = [
        "gh",
        "workflow",
        "run",
        workflow,
        "-R",
        f"{ORG}/{repo}",
        "--ref",
        "main",
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=45,
    )
    if result.returncode:
        if PERMANENT.search(result.stderr):
            STOP.write_text("Permanent dispatch failure\n", encoding="utf-8")
            with Path(os.environ["GITHUB_OUTPUT"]).open(
                "a", encoding="utf-8"
            ) as output:
                output.write(f"stop_receipt={receipt_name(pending, 'stopped')}\n")
        raise RuntimeError(
            f"{pending.stage.value} dispatch failed: {result.stderr.strip()}"
        )
    match = RUN_URL.search(result.stdout)
    if not match:
        raise RuntimeError("Dispatch produced no observable workflow run")
    run = gh(repo, f"actions/runs/{match[1]}")
    if run["head_branch"] != "main" or run["event"] != "workflow_dispatch":
        raise RuntimeError("Dispatch response does not identify the expected main run")
    print(
        f"Requested {run['html_url']}; waiting for a verified artifact on the next check"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("plan", "dispatch"))
    parser.add_argument("--tooling", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.tooling):
        parser.error("expected the reviewed full tooling revision")
    if args.operation == "plan":
        plan(current_official(), args.tooling)
    else:
        dispatch(args.tooling)


if __name__ == "__main__":
    main()
