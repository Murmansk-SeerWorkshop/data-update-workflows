from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest

from scripts.catch_up_policy import (
    ApiPublication,
    Attempt,
    RuntimePublication,
    Snapshot,
    Stage,
    first_lagging,
    next_attempt,
)


class CatchUpPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
        self.inputs = dict(
            official="20261203214700",
            snapshot=Snapshot("source", "20261203214700", "parser", True),
            api=ApiPublication(
                "source",
                "patch",
                "20261203214700",
                "parser",
                "contract",
                "a" * 64,
                "a" * 64,
            ),
            runtime=RuntimePublication("20261203214700", "a" * 64, "generator", True),
            tooling="parser",
            patch="patch",
            api_contract="contract",
            generator="generator",
        )

    def decide(self, **changes):
        return first_lagging(**(self.inputs | changes))

    def test_verified_chain_needs_nothing_even_without_dispatch_receipts(self):
        self.assertIsNone(self.decide())

    def test_config_first_when_old_incomplete_or_wrong_parser(self):
        current = self.inputs["snapshot"]
        for snapshot in (
            replace(current, official_version="20261130151713"),
            replace(current, complete=False),
            replace(current, tooling="old"),
        ):
            with self.subTest(snapshot=snapshot):
                self.assertEqual(
                    self.decide(snapshot=snapshot, api=None).stage, Stage.CONFIG
                )

    def test_stale_official_observation_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "older"):
            self.decide(official="20261130151713")

    def test_api_stale_when_config_patch_tooling_or_contract_changes(self):
        api = self.inputs["api"]
        for change in (
            dict(api=None),
            dict(api=replace(api, config="old")),
            dict(api=replace(api, tooling="old")),
            dict(patch="new"),
            dict(api_contract="new"),
        ):
            with self.subTest(change=change):
                self.assertEqual(self.decide(runtime=None, **change).stage, Stage.API)

    def test_only_v5_lags_when_api_is_verified(self):
        runtime = self.inputs["runtime"]
        for change in (
            dict(runtime=None),
            dict(runtime=replace(runtime, api_checksum="b" * 64)),
            dict(generator="new"),
        ):
            with self.subTest(change=change):
                self.assertEqual(self.decide(**change).stage, Stage.V5)

    def test_key_changes_only_with_inputs_to_the_lagging_stage(self):
        base = self.decide(api=None)
        self.assertEqual(self.decide(api=None, generator="new"), base)
        self.assertNotEqual(self.decide(api=None, patch="new"), base)

    def test_corrupt_current_artifact_is_not_a_downstream_dispatch_signal(self):
        with self.assertRaisesRegex(ValueError, "API publication"):
            self.decide(api=replace(self.inputs["api"], release_digest="b" * 64))
        with self.assertRaisesRegex(ValueError, "v5 publication"):
            self.decide(runtime=replace(self.inputs["runtime"], release_verified=False))

    def test_active_or_queued_ordinary_run_suppresses_dispatch(self):
        for status in ("queued", "in_progress", "waiting", "pending"):
            self.assertEqual(
                next_attempt("key", [Attempt(None, self.now, status)], now=self.now)[0],
                "in_flight",
            )

    def test_missing_or_stale_notification_does_not_consume_current_budget(self):
        runs = [Attempt("old", self.now, "completed", "success")]
        self.assertEqual(next_attempt("key", runs, now=self.now), ("dispatch", 1))

    def test_success_without_verified_output_retries_after_backoff(self):
        runs = [Attempt("key", self.now, "completed", "success")]
        self.assertEqual(next_attempt("key", runs, now=self.now), ("backoff", 1))
        self.assertEqual(
            next_attempt("key", runs, now=self.now + timedelta(minutes=5)),
            ("dispatch", 2),
        )

    def test_retry_budget_does_not_reset_if_run_failed(self):
        runs = [
            Attempt("key", self.now - timedelta(hours=i), "completed", "failure")
            for i in range(3)
        ]
        self.assertEqual(next_attempt("key", runs, now=self.now), ("exhausted", 3))
