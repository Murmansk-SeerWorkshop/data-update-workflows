from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts.config_sources import update

VERSION = "20261211145553"


@unittest.skipUnless(
    os.environ.get("UNITY_REPLAY_MANIFEST") and os.environ.get("UNITY_REPLAY_BUNDLE"),
    "set UNITY_REPLAY_MANIFEST and UNITY_REPLAY_BUNDLE for the 20261211145553 replay",
)
class RealOfficialConfigTests(unittest.TestCase):
    def test_real_bundle_full_snapshot_and_commit_gate(self):
        manifest = Path(os.environ["UNITY_REPLAY_MANIFEST"]).read_bytes()
        bundle = Path(os.environ["UNITY_REPLAY_BUNDLE"]).read_bytes()
        self.assertEqual(
            hashlib.sha256(bundle).hexdigest(),
            "862945f409470a1cbb818311a61238810e73fda947fc25963f605b7504d40fa5",
        )
        self.assertEqual(
            hashlib.sha256(manifest).hexdigest(),
            "6736f6c8a3eefb7024c9dd3713f0a33b23a31f0774820f33db4fe6a52187c980",
        )
        with TemporaryDirectory() as directory:
            platform = update.Unity(Path(directory) / "unity")
            platform.version_file_path.write_text("20260101000000")
            (platform.work_dir / "unrelated.json").write_text('{"kept": true}')
            for name in (
                "autocardCondition.json",
                "autocardEffect.json",
                "autoCardRecom.json",
                "autoCardbook.json",
            ):
                (platform.work_dir / name).write_text('{"stale": true}')
            platform.get_remote_version = Mock(return_value=VERSION)

            async def derived(tasks, *, output_dir):
                contract = output_dir / "_derived/partner_contracts.json"
                contract.parent.mkdir(parents=True)
                contract.write_text(
                    json.dumps(
                        {
                            "schema_version": update.PARTNER_CONTRACTS_SCHEMA_VERSION,
                            "source": {"config_package_version": VERSION},
                        }
                    )
                )

            responses = [
                VERSION.encode(),
                manifest,
                bundle,
                VERSION.encode(),
                VERSION.encode(),
            ]
            with (
                patch.object(
                    update,
                    "download_official_bytes",
                    new=AsyncMock(side_effect=responses),
                ),
                patch.object(update, "download_data_async", side_effect=derived),
                patch.object(
                    update, "get_installed_parser_revision", return_value="a" * 40
                ),
                patch.object(platform, "_get_cloth_pos", return_value=b"{}"),
            ):
                asyncio.run(platform.get_configs())
                self.assertEqual(
                    platform.version_file_path.read_text(), "20260101000000"
                )
                self.assertTrue((platform.work_dir / "autocardCondition.json").exists())
                version, _, snapshot, _ = platform._pending_snapshot
                self.assertEqual(version, VERSION)
                self.assertGreater(len(snapshot), 250)
                self.assertEqual(len(snapshot.retired), 4)
                platform.save_remote_version(VERSION)
            self.assertEqual(platform.version_file_path.read_text().strip(), VERSION)
            self.assertEqual(
                (platform.work_dir / ".somua-version").read_text().strip(), VERSION
            )
            self.assertEqual(
                (platform.work_dir / ".parser-revision").read_text().strip(), "a" * 40
            )
            self.assertEqual(
                json.loads((platform.work_dir / "unrelated.json").read_text()),
                {"kept": True},
            )
            self.assertTrue((platform.work_dir / "partner_contracts.json").is_file())
            self.assertEqual((platform.work_dir / "clothPos.json").read_bytes(), b"{}")
            for name in (
                "autocardCondition.json",
                "autocardEffect.json",
                "autoCardRecom.json",
                "autoCardbook.json",
            ):
                self.assertFalse((platform.work_dir / name).exists())


if __name__ == "__main__":
    unittest.main()
