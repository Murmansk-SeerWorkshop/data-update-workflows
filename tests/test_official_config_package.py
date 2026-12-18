from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from scripts.config_sources import update

VERSION = "20261211145553"
BUNDLE = b"fixture-bundle"
DIGEST = hashlib.md5(BUNDLE).hexdigest()


class VersionPointerTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_mutable_pointer_bypasses_cdn_cache(self):
        pointer = update.OFFICIAL_VERSION_URL
        bundle = update.OFFICIAL_CONFIG_BASE + DIGEST
        with (
            patch.object(update.httpx, "AsyncClient") as factory,
            patch.object(update.time, "time_ns", side_effect=[11, 12]),
        ):
            get = factory.return_value.__aenter__.return_value.get
            get.return_value = Mock(content=b"ok")
            for url in (pointer, pointer, bundle):
                self.assertEqual(await update.download_official_bytes(url), b"ok")
            self.assertEqual(
                [call.args[0] for call in get.await_args_list],
                [pointer + "?t=11", pointer + "?t=12", bundle],
            )


def manifest():
    return {
        "PackageName": "ConfigPackage",
        "PackageVersion": VERSION,
        "PackageBundleCount": 1,
        "BundleList": [
            {
                "BundleName": "pgame_configs_bytes",
                "FileHash": DIGEST,
                "FileSize": len(BUNDLE),
            }
        ],
        "PackageAssetCount": 1,
        "PackageAssetInfos": [
            {"AssetPath": "Assets/Game/Configs/bytes/example.bytes", "BundleID": 0}
        ],
    }


def fake_asset(name, content="value", fail=False):
    def read():
        if fail:
            raise ValueError("bad asset")
        return SimpleNamespace(m_Name=name, m_Script=content)

    return SimpleNamespace(type=SimpleNamespace(name="TextAsset"), read=read)


class OfficialPackageTests(unittest.TestCase):
    def test_manifest_identity_structure_and_metadata_fail_closed(self):
        cases = []
        bad = manifest()
        bad["PackageName"] = "DefaultPackage"
        cases.append(bad)
        bad = manifest()
        bad["PackageVersion"] = "20261211145554"
        cases.append(bad)
        bad = manifest()
        bad["PackageBundleCount"] = 2
        cases.append(bad)
        bad = manifest()
        bad["BundleList"] *= 2
        bad["PackageBundleCount"] = 2
        cases.append(bad)
        bad = manifest()
        bad["BundleList"][0]["FileHash"] = "../bad"
        cases.append(bad)
        bad = manifest()
        bad["BundleList"][0]["FileSize"] = 0
        cases.append(bad)
        bad = manifest()
        bad["PackageAssetInfos"][0]["AssetPath"] = "../example.bytes"
        cases.append(bad)
        bad = manifest()
        bad["PackageAssetInfos"] *= 2
        bad["PackageAssetCount"] = 2
        cases.append(bad)
        for value in cases:
            with (
                self.subTest(value=value),
                patch.object(
                    update,
                    "NewseerManifestParser",
                    return_value=Mock(return_value=value),
                ),
            ):
                with self.assertRaises(ValueError):
                    update.validate_official_manifest(b"manifest", VERSION)

    def test_extract_complete_and_reject_unsafe_duplicate_missing_or_failure(self):
        with patch(
            "UnityPy.load",
            return_value=SimpleNamespace(objects=[fake_asset("example")]),
        ):
            self.assertEqual(
                update.extract_official_text_assets(BUNDLE, {"example.bytes"}),
                {"example.bytes": b"value"},
            )
        for objects, expected in [
            ([fake_asset("../example")], {"example.bytes"}),
            ([fake_asset("example"), fake_asset("EXAMPLE")], {"example.bytes"}),
            ([], {"example.bytes"}),
            ([fake_asset("example", fail=True)], {"example.bytes"}),
            ([fake_asset("example"), fake_asset("extra")], {"example.bytes"}),
        ]:
            with (
                self.subTest(objects=len(objects)),
                patch("UnityPy.load", return_value=SimpleNamespace(objects=objects)),
            ):
                with self.assertRaises(ValueError):
                    update.extract_official_text_assets(BUNDLE, expected)

    def test_verified_bundle_and_version_race(self):
        with patch.object(
            update, "download_official_bytes", new=AsyncMock()
        ) as download:
            with self.assertRaisesRegex(ValueError, "Invalid official"):
                asyncio.run(update.fetch_official_config("../bad"))
            download.assert_not_awaited()
        responses = [VERSION.encode(), b"manifest", BUNDLE, VERSION.encode()]
        with (
            patch.object(
                update, "download_official_bytes", new=AsyncMock(side_effect=responses)
            ),
            patch.object(
                update,
                "NewseerManifestParser",
                return_value=Mock(return_value=manifest()),
            ),
            patch.object(
                update,
                "extract_official_text_assets",
                return_value={"example.bytes": b"value"},
            ),
        ):
            self.assertEqual(
                asyncio.run(update.fetch_official_config(VERSION)),
                (BUNDLE, {"example.bytes": b"value"}),
            )
        for responses in [
            [b"20260101000000"],
            [VERSION.encode(), b"manifest", b"bad"],
            [VERSION.encode(), b"manifest", b"x" * len(BUNDLE)],
            [VERSION.encode(), b"manifest", BUNDLE, b"20270101000000"],
        ]:
            with (
                self.subTest(responses=responses),
                patch.object(
                    update,
                    "download_official_bytes",
                    new=AsyncMock(side_effect=responses),
                ),
                patch.object(
                    update,
                    "NewseerManifestParser",
                    return_value=Mock(return_value=manifest()),
                ),
                patch.object(
                    update,
                    "extract_official_text_assets",
                    return_value={"example.bytes": b"value"},
                ),
                self.assertRaises(ValueError),
            ):
                asyncio.run(update.fetch_official_config(VERSION))

    def test_bundle_failure_never_sets_pending_or_changes_output(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            platform = update.Unity(Path(directory))
            platform.version_file_path.write_text("old")
            platform.get_remote_version = Mock(return_value=VERSION)
            with (
                patch.object(
                    update, "get_installed_parser_revision", return_value="a" * 40
                ),
                patch.object(
                    update,
                    "fetch_official_config",
                    new=AsyncMock(side_effect=ValueError("invalid bundle")),
                ),
                patch.object(update, "publish_unity_snapshot") as publish,
                self.assertRaisesRegex(ValueError, "invalid bundle"),
            ):
                asyncio.run(platform.get_configs())
            self.assertIsNone(platform._pending_snapshot)
            self.assertEqual(platform.version_file_path.read_text(), "old")
            publish.assert_not_called()

    def test_official_version_change_before_commit_does_not_stage(self):
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            platform = update.Unity(Path(directory))
            platform.version_file_path.write_text("old")
            platform.get_remote_version = Mock(return_value=VERSION)

            async def download(tasks, *, output_dir):
                target = output_dir / "_derived/partner_contracts.json"
                target.parent.mkdir(parents=True)
                target.write_text(
                    '{"schema_version":1,"source":{"config_package_version":"20261211145553"}}'
                )

            with (
                patch.object(
                    update, "get_installed_parser_revision", return_value="a" * 40
                ),
                patch.object(
                    update,
                    "fetch_official_config",
                    new=AsyncMock(return_value=(BUNDLE, {"example.bytes": b"value"})),
                ),
                patch.object(update, "parse_unity_snapshot", return_value={}),
                patch.object(update, "download_data_async", side_effect=download),
                patch.object(platform, "_get_cloth_pos", return_value=b"{}"),
                patch.object(
                    update,
                    "download_official_bytes",
                    new=AsyncMock(return_value=b"20270101000000"),
                ),
                self.assertRaisesRegex(RuntimeError, "changed before promotion"),
            ):
                asyncio.run(platform.get_configs())
            self.assertIsNone(platform._pending_snapshot)
            self.assertEqual(platform.version_file_path.read_text(), "old")


if __name__ == "__main__":
    unittest.main()
