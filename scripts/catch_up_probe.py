"""Inspect frozen GitHub provenance and choose the first lagging stage."""

from __future__ import annotations

import argparse
import base64
from functools import lru_cache
from hashlib import sha256
import json
import re
import subprocess
import time

from scripts.catch_up_policy import (
    ApiPublication,
    RuntimePublication,
    Snapshot,
    first_lagging,
)

ORG = "Murmansk-SeerWorkshop"
CONFIG = "config-sources"
API = "api-data"
RUNTIME = "seerapi"
DB = "seerapi-data.sqlite"
RETRYABLE = re.compile(
    r"HTTP (?:408|429|5\d\d)|timeout|timed out|unexpected EOF|: EOF", re.I
)


@lru_cache(maxsize=128)
def gh(repository: str, route: str, *, optional: bool = False):
    endpoint = f"repos/{ORG}/{repository}/{route}"
    for attempt in range(3):
        try:
            result = subprocess.run(
                ["gh", "api", endpoint],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
                timeout=30,
            )
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise
        else:
            if not result.returncode:
                return json.loads(result.stdout)
            if optional and "HTTP 404" in result.stderr:
                return None
            if attempt == 2 or not RETRYABLE.search(result.stderr):
                raise RuntimeError(f"{repository}/{route}: {result.stderr.strip()}")
        time.sleep(2**attempt)
    raise AssertionError("unreachable")


def ref(repo: str, branch: str = "main") -> str:
    revision = gh(repo, f"git/ref/heads/{branch}")["object"]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError(f"Invalid {repo} revision")
    return revision


def content(repo: str, revision: str, path: str, *, optional: bool = False) -> str:
    obj = gh(repo, f"contents/{path}?ref={revision}", optional=optional)
    if obj is None:
        return ""
    return base64.b64decode(obj["content"]).decode("utf-8")


def tree(repo: str, revision: str, *, recursive: bool = False) -> list[dict]:
    query = "?recursive=1" if recursive else ""
    response = gh(repo, f"git/trees/{revision}{query}")
    if response.get("truncated"):
        raise ValueError(f"Cannot verify truncated {repo} tree {revision}")
    return response["tree"]


def child(entries: list[dict], name: str) -> dict:
    return next(entry for entry in entries if entry["path"] == name)


def workflow_blob(repo: str, root: list[dict], workflow: str) -> dict:
    github = tree(repo, child(root, ".github")["sha"])
    workflows = tree(repo, child(github, "workflows")["sha"])
    return child(workflows, workflow)


def api_contract(revision: str) -> str:
    root = tree(API, revision)
    scripts = tree(API, child(root, "scripts")["sha"])
    blobs = [
        (row["path"], row["sha"])
        for row in scripts
        if row["type"] == "blob" and row["path"].endswith(".py")
    ]
    blobs.append(
        (".github/workflows/main.yml", workflow_blob(API, root, "main.yml")["sha"])
    )
    return sha256(json.dumps(sorted(blobs)).encode()).hexdigest()


def generator_fingerprint(revision: str) -> str:
    # Rebuild precisely the producer's git ls-tree stream for its tracked inputs.
    root = tree(RUNTIME, revision)
    github = tree(RUNTIME, child(root, ".github")["sha"])
    workflows = tree(RUNTIME, child(github, "workflows")["sha"])
    rows = [
        (f".github/workflows/{name}", child(workflows, name))
        for name in ("build-seerapi-data-db.yml", "portrait-subset.sh")
    ]
    rows.extend((name, child(root, name)) for name in ("pyproject.toml", "uv.lock"))
    patches = tree(RUNTIME, child(root, "patches")["sha"])
    for folder, entry in (
        ("scripts", child(root, "scripts")),
        ("packages", child(root, "packages")),
        ("patches/portrait-corrections", child(patches, "portrait-corrections")),
        ("patches/portrait-mappings", child(patches, "portrait-mappings")),
    ):
        rows.extend(
            (f"{folder}/{row['path']}", row)
            for row in tree(RUNTIME, entry["sha"], recursive=True)
            if row["type"] != "tree"
        )
    stream = bytearray()
    for path, row in sorted(rows):
        if not re.fullmatch(r"[ -!#-\[\]-~]+", path):
            raise ValueError(
                "Generator path requires git quoting; cannot calculate fingerprint"
            )
        stream.extend(
            f"{row['mode']} {row['type']} {row['sha']}\t{path}\n".encode("ascii")
        )
    return sha256(stream).hexdigest()


def release(repo: str, tag: str, *, verified_marker: bool = False) -> tuple[str, str]:
    data = gh(repo, f"releases/tags/{tag}", optional=True)
    if data is None or data["draft"]:
        return "", ""
    assets = {
        a["name"]: a["digest"] or "" for a in data["assets"] if a["state"] == "uploaded"
    }
    asset = assets.get(DB, "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", asset):
        return "", ""
    digest = asset.removeprefix("sha256:")
    expected = "sha256:" + sha256(f"{digest}  {DB}\n".encode()).hexdigest()
    if assets.get(DB + ".sha256") != expected:
        return "", ""
    if verified_marker and assets.get("seerapi-data-verified.sha256") != expected:
        return "", ""
    return digest, data["body"]


def read_snapshot(revision: str) -> Snapshot:
    values = [
        content(CONFIG, revision, f"unity/{filename}", optional=True).strip()
        for filename in (".version", ".somua-version", ".parser-revision")
    ]
    official, somua, tooling = values
    return Snapshot(revision, official, tooling, bool(official and official == somua))


def read_api(revision: str) -> ApiPublication | None:
    raw = content(API, revision, ".build-state/publication.json", optional=True)
    if not raw:
        return None
    value = json.loads(raw)
    digest, _ = release(API, "latest")
    return ApiPublication(
        value["config"],
        value["patch"],
        value["official_config_version"],
        value["tooling_revision"],
        api_contract(value["source_commit"]),
        value["sha256"],
        digest,
    )


def read_runtime(revision: str) -> RuntimePublication | None:
    folder = ".build-state/current"
    version = content(
        RUNTIME, revision, f"{folder}/config-package-version", optional=True
    ).strip()
    if not version:
        return None
    upstream = content(RUNTIME, revision, f"{folder}/api-data-sha256").strip()
    generator = content(RUNTIME, revision, f"{folder}/generator-fingerprint").strip()
    digest, body = release(RUNTIME, "seerapi-data-latest", verified_marker=True)
    matches = {
        f"Source ConfigPackage version: {version}",
        f"Source api-data sha256: {upstream}",
    } <= set(body.splitlines())
    return RuntimePublication(version, upstream, generator, bool(digest and matches))


def inspect(official: str, tooling: str):
    snapshot = read_snapshot(ref(CONFIG))
    # No downstream evidence is needed until the upstream snapshot has caught up.
    source_pending = first_lagging(
        official=official,
        snapshot=snapshot,
        api=None,
        runtime=None,
        tooling=tooling,
        patch="",
        api_contract="",
        generator="",
    )
    if source_pending.stage.value == "config":
        return source_pending
    patch = ref("patch-sources")
    api = read_api(ref(API, "pipeline-state"))
    contract = api_contract(ref(API))
    api_pending = first_lagging(
        official=official,
        snapshot=snapshot,
        api=api,
        runtime=None,
        tooling=tooling,
        patch=patch,
        api_contract=contract,
        generator="",
    )
    if api_pending.stage.value == "api":
        return api_pending
    return first_lagging(
        official=official,
        snapshot=snapshot,
        api=api,
        runtime=read_runtime(ref(RUNTIME, "pipeline-state")),
        tooling=tooling,
        patch=patch,
        api_contract=contract,
        generator=generator_fingerprint(ref(RUNTIME)),
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--official", required=True)
    parser.add_argument("--tooling", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.tooling):
        parser.error("expected the reviewed full tooling revision")
    pending = inspect(args.official, args.tooling)
    print(
        json.dumps(
            {"stage": pending.stage.value, "key": pending.key}
            if pending
            else {"stage": "current"}
        )
    )


if __name__ == "__main__":
    main()
