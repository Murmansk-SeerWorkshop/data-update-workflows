from hashlib import sha256
import subprocess
import unittest
from unittest.mock import patch

from scripts import catch_up_probe as probe


class CatchUpProbeTests(unittest.TestCase):
    def test_release_requires_matching_checksum_and_verified_marker(self):
        db_digest = "a" * 64
        checksum_digest = sha256(
            f"{db_digest}  seerapi-data.sqlite\n".encode()
        ).hexdigest()
        assets = [
            {"name": name, "digest": "sha256:" + digest, "state": "uploaded"}
            for name, digest in (
                ("seerapi-data.sqlite", db_digest),
                ("seerapi-data.sqlite.sha256", checksum_digest),
                ("seerapi-data-verified.sha256", checksum_digest),
            )
        ]
        with patch.object(
            probe, "gh", return_value={"draft": False, "assets": assets, "body": "body"}
        ):
            self.assertEqual(
                probe.release("seerapi", "tag", verified_marker=True),
                (db_digest, "body"),
            )
            assets[-1]["digest"] = "sha256:" + "b" * 64
            self.assertEqual(
                probe.release("seerapi", "tag", verified_marker=True), ("", "")
            )

    def test_transport_errors_retry_but_auth_errors_do_not(self):
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 503")
        denied = subprocess.CompletedProcess([], 1, "", "HTTP 403")
        success = subprocess.CompletedProcess([], 0, '{"ok":true}', "")
        probe.gh.cache_clear()
        with (
            patch.object(
                probe.subprocess, "run", side_effect=[failed, success, denied]
            ) as run,
            patch.object(probe.time, "sleep") as sleep,
        ):
            self.assertEqual(probe.gh("config-sources", "test"), {"ok": True})
            self.assertEqual(run.call_count, 2)
            sleep.assert_called_once_with(1)
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                probe.gh("config-sources", "other")
            self.assertEqual(run.call_count, 3)
        probe.gh.cache_clear()

    def test_runtime_release_provenance_must_match_the_same_checkpoint(self):
        version = "20261203214700"
        upstream = "a" * 64
        body = f"Source ConfigPackage version: {version}\nSource api-data sha256: {upstream}\n"
        with (
            patch.object(
                probe, "content", side_effect=[version, upstream, "gen"]
            ) as content,
            patch.object(probe, "release", return_value=("b" * 64, body)) as release,
        ):
            self.assertTrue(probe.read_runtime("revision").release_verified)
            release.assert_called_once_with(
                "seerapi", "seerapi-data-latest", verified_marker=True
            )
            self.assertEqual(
                [call.args[2] for call in content.call_args_list],
                [
                    ".build-state/current/" + name
                    for name in (
                        "config-package-version",
                        "api-data-sha256",
                        "generator-fingerprint",
                    )
                ],
            )
        with (
            patch.object(probe, "content", side_effect=[version, "c" * 64, "gen"]),
            patch.object(probe, "release", return_value=("b" * 64, body)),
        ):
            self.assertFalse(probe.read_runtime("revision").release_verified)
