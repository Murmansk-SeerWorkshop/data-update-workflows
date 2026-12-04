"""Reconcile verified game-data stages without treating dispatch as publication."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from hashlib import sha256
import json
import re


class Stage(str, Enum):
    CONFIG = "config"
    API = "api"
    V5 = "v5"


@dataclass(frozen=True)
class Snapshot:
    revision: str
    official_version: str
    tooling: str
    complete: bool


@dataclass(frozen=True)
class ApiPublication:
    config: str
    patch: str
    official_version: str
    tooling: str
    contract: str
    checksum: str
    release_digest: str


@dataclass(frozen=True)
class RuntimePublication:
    official_version: str
    api_checksum: str
    generator: str
    release_verified: bool


@dataclass(frozen=True)
class PendingInput:
    stage: Stage
    key: str


@dataclass(frozen=True)
class Attempt:
    key: str | None
    created: datetime
    status: str
    conclusion: str | None = None


def _key(stage: Stage, *parts: str) -> PendingInput:
    payload = json.dumps([stage.value, *parts], separators=(",", ":"))
    return PendingInput(stage, sha256(payload.encode()).hexdigest())


def first_lagging(
    *,
    official: str,
    snapshot: Snapshot,
    api: ApiPublication | None,
    runtime: RuntimePublication | None,
    tooling: str,
    patch: str,
    api_contract: str,
    generator: str,
) -> PendingInput | None:
    if not re.fullmatch(r"[0-9]{14}", official):
        raise ValueError("invalid official ConfigPackage version")
    if snapshot.official_version > official:
        raise ValueError("official version observation is older than the snapshot")
    if (
        not snapshot.complete
        or snapshot.official_version != official
        or snapshot.tooling != tooling
    ):
        return _key(Stage.CONFIG, official, tooling)
    if (
        api is None
        or api.config != snapshot.revision
        or api.patch != patch
        or api.official_version != official
        or api.tooling != tooling
        or api.contract != api_contract
    ):
        return _key(
            Stage.API, official, snapshot.revision, patch, tooling, api_contract
        )
    if (
        not re.fullmatch(r"[0-9a-f]{64}", api.checksum)
        or api.release_digest != api.checksum
    ):
        raise ValueError(
            "Current API publication does not match its verified release digest"
        )
    if (
        runtime is None
        or runtime.official_version != official
        or runtime.api_checksum != api.checksum
        or runtime.generator != generator
    ):
        return _key(Stage.V5, official, api.checksum, generator)
    if not runtime.release_verified:
        raise ValueError(
            "Current v5 publication does not match its verified release marker"
        )
    return None


def next_attempt(
    key: str, runs: list[Attempt], *, now: datetime, limit: int = 3
) -> tuple[str, int]:
    """Return a dispatcher decision for one workflow, not a success verdict."""
    matching = [run for run in runs if run.key == key]
    count = len(matching)
    if any(run.status != "completed" for run in runs):
        return "in_flight", count
    if count >= limit:
        return "exhausted", count
    if matching:
        latest = max(run.created for run in matching)
        if now - latest < timedelta(minutes=5 * 2 ** (count - 1)):
            return "backoff", count
    return "dispatch", count + 1
