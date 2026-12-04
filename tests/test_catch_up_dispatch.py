import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import catch_up_dispatch as dispatch
from scripts.catch_up_policy import PendingInput, Stage


class CatchUpDispatchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.receipt = root / "receipt.json"
        self.stop = root / "stop.json"
        self.output = root / "output"
        self.pending = PendingInput(Stage.V5, "a" * 64)
        self.official = "20261203214700"
        self.receipt.write_text(
            json.dumps(
                {
                    "official": self.official,
                    "stage": "v5",
                    "key": self.pending.key,
                    "attempt": 1,
                }
            )
        )
        for name, value in (
            ("RECEIPT", self.receipt),
            ("STOP", self.stop),
            ("current_official", lambda: self.official),
            ("inspect", lambda *args: self.pending),
            ("live_runs", lambda *args: []),
            ("artifacts", lambda *args: [{"created_at": "2026-12-04T09:00:00Z"}]),
        ):
            p = patch.object(dispatch, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(
            dispatch, "os", SimpleNamespace(environ={"GITHUB_OUTPUT": str(self.output)})
        )
        p.start()
        self.addCleanup(p.stop)

    def test_changed_stage_does_not_launch_any_workflow(self):
        with (
            patch.object(dispatch, "inspect", return_value=None),
            patch.object(dispatch.subprocess, "run") as run,
        ):
            dispatch.dispatch("tooling")
            run.assert_not_called()

    def test_missing_receipt_refuses_dispatch(self):
        with (
            patch.object(dispatch, "artifacts", return_value=[]),
            patch.object(dispatch.subprocess, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "receipt is missing"):
                dispatch.dispatch("tooling")
            run.assert_not_called()

    def test_accepted_without_run_is_not_publication_success(self):
        with patch.object(
            dispatch.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ):
            with self.assertRaisesRegex(RuntimeError, "no observable workflow run"):
                dispatch.dispatch("tooling")

    def test_permission_error_records_permanent_stop(self):
        response = subprocess.CompletedProcess([], 1, "", "HTTP 403: forbidden")
        with patch.object(dispatch.subprocess, "run", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "403"):
                dispatch.dispatch("tooling")
        self.assertTrue(self.stop.exists())
        self.assertIn(
            "stop_receipt=" + dispatch.receipt_name(self.pending, "stopped"),
            self.output.read_text(),
        )

    def test_only_v5_workflow_runs_for_a_v5_lag(self):
        url = "https://github.com/Murmansk-SeerWorkshop/seerapi/actions/runs/12345"
        response = subprocess.CompletedProcess([], 0, url, "")
        with (
            patch.object(dispatch.subprocess, "run", return_value=response) as run,
            patch.object(
                dispatch,
                "gh",
                return_value={
                    "head_branch": "main",
                    "event": "workflow_dispatch",
                    "html_url": url,
                },
            ) as gh,
        ):
            dispatch.dispatch("tooling")
        self.assertIn("build-seerapi-data-db.yml", run.call_args.args[0])
        gh.assert_called_once_with("seerapi", "actions/runs/12345")

    def test_workflow_allows_unchanged_assets_but_requires_verified_config_job(self):
        workflow = (
            Path(__file__).parents[1] / ".github/workflows/update.yml"
        ).read_text(encoding="utf-8")
        job = workflow.split("  reconcile-publication:", 1)[1].split("    steps:", 1)[0]
        self.assertIn("!cancelled()", job)
        self.assertIn("needs.check-unity-assets.result == 'success'", job)
        self.assertIn("needs.update-config-sources.result == 'success'", job)
        self.assertNotIn("needs.update-main-assets.result == 'success'", job)
