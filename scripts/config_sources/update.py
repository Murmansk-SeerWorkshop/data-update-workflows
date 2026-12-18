import asyncio
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
import hashlib
import io
from importlib.metadata import distribution
import json
from pathlib import Path, PurePosixPath
import random
import re
import shutil
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any, TypeVar
import zlib

from typing_extensions import override

import httpx
import anyio
import xmltodict
from albi0.plugins.newseer import NewseerManifestParser
from seerapi_models.somua import SOMUA_RESOURCES
from solaris.parse.base import BaseParser
from solaris.parse.snapshot import (
    parse_unity_snapshot,
    publish_unity_snapshot,
)
from solaris.utils import change_workdir

from scripts.config_sources._download_github_directory import (
    DownloadTask,
)
from scripts.config_sources._swf_handle import (
    AMF3Reader,
    extract_binary_data,
    extract_swf_data,
)
from scripts.seer_unity_assets.partner_contracts import (
    PARTNER_CONTRACTS_SCHEMA_VERSION,
)
from scripts._common import (
    DataRepoManager,
    get_current_time_str,
    retry_call,
    write_to_github_output,
)


UNITY_VERSION_CHECK_URL = "https://raw.githubusercontent.com/Murmansk-SeerWorkshop/seer-unity-assets/main/package-manifests/ConfigPackage.json"
OFFICIAL_CONFIG_BASE = (
    "https://newseer.61.com/Assets/StandaloneWindows64/ConfigPackage/"
)
OFFICIAL_VERSION_URL = OFFICIAL_CONFIG_BASE + "PackageManifest_ConfigPackage.version"
UNITY_PARTNER_CONTRACTS_URL = (
    "https://raw.githubusercontent.com/Murmansk-SeerWorkshop/seer-unity-assets/main/"
    "newseer/derived/partner_contracts.json"
)
CLOTH_POS_RAW_URL = (
    "https://raw.githubusercontent.com/Murmansk-SeerWorkshop/seer-unity-assets/main/"
    "newseer/assets/art/ui/assets/item/cloth/prev/config.json"
)
CLOTH_POS_DEST_FILENAME = "clothPos.json"
VERSION_REQUEST_TIMEOUT_SECONDS = 30.0
VERSION_REQUEST_MAX_ATTEMPTS = 3
UNITY_PARSE_STATUS_FILE_NAME = ".parse-status.json"


UNITY_PARSER_REVISION_FILE_NAME = ".parser-revision"
SOMUA_VERSION_FILE_NAME = ".somua-version"


def get_installed_parser_revision() -> str:
    """Require both production packages to identify the same immutable source."""
    revisions: list[str] = []
    for package in ("seerapi-solaris", "seerapi-models"):
        receipt = distribution(package).read_text("direct_url.json")
        if receipt is None:
            raise RuntimeError(f"{package} has no immutable Git source receipt")
        try:
            value = json.loads(receipt)
            vcs = value["vcs_info"]
            revision = vcs["commit_id"]
        except (ValueError, KeyError, TypeError) as error:
            raise RuntimeError(
                f"{package} has an invalid Git source receipt"
            ) from error
        if (
            vcs.get("vcs") != "git"
            or not isinstance(revision, str)
            or not re.fullmatch(r"[0-9a-f]{40}", revision)
        ):
            raise RuntimeError(f"{package} requires a complete Git commit SHA")
        revisions.append(revision)
    if revisions[0] != revisions[1]:
        raise RuntimeError("Solaris and models must use the same Git commit SHA")
    return revisions[0]


@dataclass(frozen=True)
class UnityParserResult:
    source_filename: str
    output_filename: str
    status: str
    error: str | None = None


def _parser_error(parser_cls: type[BaseParser], error: Exception) -> str:
    return f"{parser_cls.__name__}: {type(error).__name__}: {error}"


def parse_unity_configs_incrementally(
    parser_classes: list[type[BaseParser]],
    *,
    source_dir: Path,
    output_dir: Path,
    candidate_dir: Path,
) -> list[UnityParserResult]:
    """Stage all required outputs; failures never promote stale parser results."""

    source_dir = source_dir.resolve()
    output_dir = output_dir.resolve()
    candidate_dir = candidate_dir.resolve()
    results: list[UnityParserResult] = []
    fatal_errors: list[str] = []
    candidate_dir.mkdir(parents=True, exist_ok=True)

    with change_workdir(source_dir):
        for parser_cls in parser_classes:
            parser = parser_cls()
            source_filename = parser.source_config_filename()
            output_filename = parser.parsed_config_filename()
            try:
                parsed = parser.parse(parser.load_source_config())
                with change_workdir(candidate_dir):
                    parser.save_parsed_config(parsed)
            except Exception as error:  # noqa: BLE001
                formatted_error = _parser_error(parser_cls, error)
                fatal_errors.append(
                    f"{formatted_error}; refusing to publish stale {output_filename}"
                )
                continue

            candidate_output = candidate_dir / output_filename
            if not candidate_output.is_file():
                fatal_errors.append(
                    f"{parser_cls.__name__} did not write {output_filename}"
                )
                continue
            results.append(
                UnityParserResult(
                    source_filename=source_filename,
                    output_filename=output_filename,
                    status="updated",
                )
            )

    if fatal_errors:
        raise RuntimeError(
            "Unity required parser outputs are unavailable: " + "; ".join(fatal_errors)
        )
    return results


def publish_incremental_unity_outputs(
    results: list[UnityParserResult],
    *,
    candidate_dir: Path,
    output_dir: Path,
) -> None:
    """Promote only validated staged parser outputs after the full pass succeeds."""

    candidate_dir = candidate_dir.resolve()
    output_dir = output_dir.resolve()
    for result in results:
        if result.status != "updated":
            continue
        source = candidate_dir / result.output_filename
        destination = output_dir / result.output_filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)

    retained = [
        asdict(result) for result in results if result.status == "retained_previous"
    ]
    status_path = output_dir / UNITY_PARSE_STATUS_FILE_NAME
    if not retained:
        status_path.unlink(missing_ok=True)
        return
    status_path.write_text(
        json.dumps(
            {"schema_version": 1, "retained_previous_outputs": retained},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def get_json_with_retry(url: str) -> dict[str, Any]:
    response = retry_call(
        httpx.get,
        url=url,
        follow_redirects=True,
        timeout=VERSION_REQUEST_TIMEOUT_SECONDS,
        max_attempts=VERSION_REQUEST_MAX_ATTEMPTS,
        base_delay=2.0,
        max_delay=20.0,
    )
    response.raise_for_status()
    return response.json()


def get_file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def download_official_bytes(url: str) -> bytes:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(180, connect=15), follow_redirects=True
    ) as client:

        async def request() -> bytes:
            with anyio.fail_after(180):
                # The CDN can serve last week's mutable pointer for days.
                target = (
                    f"{url}?t={time.time_ns()}"
                    if url == OFFICIAL_VERSION_URL
                    else url
                )
                response = await client.get(target)
                response.raise_for_status()
                return response.content

        return await retry_call(
            request,
            max_attempts=VERSION_REQUEST_MAX_ATTEMPTS,
            base_delay=2.0,
            max_delay=20.0,
            exceptions=(httpx.HTTPError, TimeoutError),
        )


def validate_official_manifest(raw: bytes, version: str) -> tuple[str, int, set[str]]:
    if not re.fullmatch(r"[0-9]{14}", version):
        raise ValueError("Invalid official ConfigPackage version")
    manifest = NewseerManifestParser()(raw)
    if (
        manifest["PackageName"] != "ConfigPackage"
        or manifest["PackageVersion"] != version
    ):
        raise ValueError("Official ConfigPackage manifest identity mismatch")
    for count, key in (
        ("PackageBundleCount", "BundleList"),
        ("PackageAssetCount", "PackageAssetInfos"),
    ):
        if (
            type(manifest[count]) is not int
            or manifest[count] < 0
            or manifest[count] != len(manifest[key])
        ):
            raise ValueError("Invalid official ConfigPackage manifest structure")
    bundles = manifest["BundleList"]
    names = [item["BundleName"] for item in bundles]
    if len(set(names)) != len(names) or names.count("pgame_configs_bytes") != 1:
        raise ValueError("Ambiguous official ConfigPackage bundle")
    bundle_index = names.index("pgame_configs_bytes")
    bundle = bundles[bundle_index]
    digest, size = bundle["FileHash"], bundle["FileSize"]
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{32}", digest)
        or type(size) is not int
        or size <= 0
    ):
        raise ValueError("Invalid official ConfigPackage bundle metadata")
    expected: set[str] = set()
    folded: set[str] = set()
    for item in manifest["PackageAssetInfos"]:
        if item["BundleID"] != bundle_index:
            continue
        asset_path = item["AssetPath"]
        if not isinstance(asset_path, str) or "\\" in asset_path:
            raise ValueError("Invalid official asset path")
        path = PurePosixPath(asset_path)
        if path.is_absolute() or ".." in path.parts or not path.name.endswith(".bytes"):
            raise ValueError("Unsafe official asset path")
        name = path.name
        if not re.fullmatch(r"[A-Za-z0-9_]+\.bytes", name) or name.casefold() in folded:
            raise ValueError("Unsafe or duplicate official asset name")
        expected.add(name)
        folded.add(name.casefold())
    if not expected:
        raise ValueError("Official ConfigPackage contains no config assets")
    return digest, size, expected


def extract_official_text_assets(bundle: bytes, expected: set[str]) -> dict[str, bytes]:
    import UnityPy

    assets: dict[str, bytes] = {}
    seen: set[str] = set()
    for obj in UnityPy.load(io.BytesIO(bundle)).objects:
        if obj.type.name != "TextAsset":
            continue
        asset = obj.read()
        name = asset.m_Name
        if not isinstance(name, str):
            raise ValueError("Invalid official TextAsset name")
        name = name if name.endswith(".bytes") else f"{name}.bytes"
        stem = name.removesuffix(".bytes")
        if (
            not re.fullmatch(r"[A-Za-z0-9_]+", stem)
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", stem, re.I)
            or name.casefold() in seen
        ):
            raise ValueError(f"Unsafe or duplicate official TextAsset: {name}")
        seen.add(name.casefold())
        content = asset.m_Script
        assets[name] = (
            content
            if isinstance(content, bytes)
            else content.encode("utf-8", "surrogateescape")
        )
    if set(assets) != expected:
        raise ValueError(
            f"Official ConfigPackage extraction differs from manifest: missing={sorted(expected - assets.keys())}, unexpected={sorted(assets.keys() - expected)}"
        )
    return assets


async def fetch_official_config(version: str) -> tuple[bytes, dict[str, bytes]]:
    if not re.fullmatch(r"[0-9]{14}", version):
        raise ValueError("Invalid official ConfigPackage version")
    official_version = (
        (await download_official_bytes(OFFICIAL_VERSION_URL)).decode("ascii").strip()
    )
    if official_version != version:
        raise ValueError(
            "Official and mirror ConfigPackage versions do not match: "
            f"official={official_version!r}, mirror={version!r}"
        )
    raw = await download_official_bytes(
        OFFICIAL_CONFIG_BASE + f"PackageManifest_ConfigPackage_{version}.bytes"
    )
    digest, size, expected = validate_official_manifest(raw, version)
    bundle = await download_official_bytes(OFFICIAL_CONFIG_BASE + digest)
    if len(bundle) != size or hashlib.md5(bundle).hexdigest() != digest:
        raise ValueError("Official ConfigPackage bundle size or MD5 mismatch")
    assets = extract_official_text_assets(bundle, expected)
    actual_version = (
        (await download_official_bytes(OFFICIAL_VERSION_URL)).decode("ascii").strip()
    )
    if actual_version != version:
        raise ValueError("Official ConfigPackage version changed during extraction")
    return bundle, assets


def handle_item_xml_info(data: list[dict]) -> dict:
    result = {}
    for obj in data:
        cat_obj = obj["catObj"]
        cat_id = cat_obj["ID"]
        if cat_id not in result:
            cat_obj["item"] = []
            result[cat_id] = cat_obj

        item: Any = obj["itemObj"]
        item["CatID"] = cat_id
        cat_obj["item"].append(item)

    return {"root": add_at_prefix_to_keys({"items": list(result.values())})}


def handle_gold_product_xml_info(data: list[dict]) -> dict:
    def _delete_class(obj: dict) -> dict:
        obj.pop("__class__")
        return obj

    return {
        "root": add_at_prefix_to_keys({"item": [_delete_class(obj) for obj in data]})
    }


def handle_skill_xml_info(data: list[dict]) -> dict:
    return {"root": add_at_prefix_to_keys({"item": data})}


AMF3_DATA_HANDLERS = {
    "com.robot.core.config.xml.ItemXMLInfo_xmlClass": handle_item_xml_info,
    "com.robot.core.config.xml.GoldProductXMLInfo_xmlClass": handle_gold_product_xml_info,
    "com.robot.core.config.xml.SkillXMLInfo_xmlClass": handle_skill_xml_info,
}

T = TypeVar("T", bound=dict[str, Any] | list[Any] | Any)


def add_at_prefix_to_keys(data: T) -> T:
    """为字典及嵌套字典中所有的 key 添加@前缀，除非值是列表（但是为列表中的字典添加@前缀）"""
    if isinstance(data, dict):
        result = {}
        for key, value in data.items():
            # 为 key 添加@前缀
            new_key = f"@{key}"

            if isinstance(value, list):
                # 如果值是列表，递归处理列表中的每个元素
                result[key] = [add_at_prefix_to_keys(item) for item in value]
            elif isinstance(value, dict):
                # 如果值是字典，递归处理
                result[new_key] = add_at_prefix_to_keys(value)
            else:
                # 其他类型直接赋值
                result[new_key] = value
        return result  # type: ignore
    elif isinstance(data, list):
        # 如果是列表，递归处理每个元素
        return [add_at_prefix_to_keys(item) for item in data]  # type: ignore
    else:
        # 其他类型直接返回
        return data


def dict_to_xml(data: dict) -> str:
    return xmltodict.unparse(data, pretty=True, full_document=False)


class Platform(ABC):
    VERSION_FILE_NAME = ".version"

    def __init__(self, work_dir: Path) -> None:
        super().__init__()
        self.work_dir = work_dir
        self.version_file_path = work_dir / self.VERSION_FILE_NAME
        self.work_dir.mkdir(parents=True, exist_ok=True)

    @abstractmethod
    def get_remote_version(self) -> str:
        pass

    @abstractmethod
    async def get_configs(self) -> None:
        pass

    def get_local_version(self) -> str:
        if not self.version_file_path.exists():
            raise FileNotFoundError(f"{self.version_file_path} 不存在")
        return self.version_file_path.read_text().strip()

    def save_remote_version(self, remote_version: str) -> None:
        self.version_file_path.write_text(remote_version)

    def requires_parser_refresh(self) -> bool:
        return False


class Flash(Platform):
    @staticmethod
    def extract_configs_from_swf(swf: bytes) -> dict[str, bytes]:
        decompressed = zlib.decompress(swf[7:])
        swf_data = extract_swf_data(decompressed)
        return extract_binary_data(swf_data)

    def _get_coredll_swf(self) -> bytes:
        response = retry_call(
            httpx.get,
            url="https://seer.61.com/dll/RobotCoreDLL.swf",
            params={"t": random.uniform(0.01, 0.09)},
            max_attempts=3,
        )
        response.raise_for_status()
        return response.content

    def _get_prexml_swf(self) -> bytes:
        response = retry_call(
            httpx.get,
            url="https://seer.61.com/resource/xml/prexml.swf",
            params={"t": random.uniform(0.01, 0.09)},
            max_attempts=3,
        )
        response.raise_for_status()
        return response.content

    @override
    def get_remote_version(self) -> str:
        coredll_swf = self._get_coredll_swf()
        prexml_swf = self._get_prexml_swf()
        file_hashs = coredll_swf + prexml_swf
        return get_file_hash(file_hashs)

    def get_coredll_configs(self) -> None:
        import re

        swf = self._get_coredll_swf()
        swf_configs = self.extract_configs_from_swf(swf)
        for key, value in swf_configs.items():
            if value[:2] == b"\x78\xda":
                print(f"识别到压缩数据 {key}，解压中...")
                value = zlib.decompress(value)
                value = AMF3Reader(value).read_object()
                if handler := AMF3_DATA_HANDLERS.get(key):
                    value = handler(value)
                value = dict_to_xml(value)
                value = value.encode("utf-8")
            filename = re.sub(
                r"(_?(xmlclass|xmlcls)|com.robot.core.)", "", key, flags=re.IGNORECASE
            )
            filename = filename.strip("_")
            Path(f"{self.work_dir}/{filename}.xml").write_bytes(value)

    def get_prexml_configs(self) -> None:
        import zipfile
        import io

        swf = self._get_prexml_swf()
        prexml_dir = Path(self.work_dir) / "prexml"
        prexml_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(swf)) as zip_file:
            for file_info in zip_file.infolist():
                xml_data = zip_file.read(file_info)
                filename = prexml_dir / file_info.filename
                filename.write_bytes(xml_data)

    @override
    async def get_configs(self) -> None:
        self.get_coredll_configs()
        self.get_prexml_configs()


async def download_data_async(
    tasks: list[DownloadTask],
    output_dir: Path = Path("."),
    max_concurrency: int = 20,
    max_attempts: int = 3,
    **client_kwargs: Any,
) -> None:
    from albi0.utils import resolve_attempts

    max_attempts = resolve_attempts(max_attempts)
    async with (
        asyncio.Semaphore(max_concurrency),
        httpx.AsyncClient(
            **{"timeout": httpx.Timeout(180, connect=15), **client_kwargs}
        ) as client,
    ):
        for url, filename in tasks:
            file_path = output_dir / filename
            file_path.parent.mkdir(parents=True, exist_ok=True)
            attempt = 0
            backoff_seconds = 0.5
            while True:
                try:
                    with anyio.fail_after(180):
                        response = await client.get(url)
                    response.raise_for_status()
                    file_path.write_bytes(response.content)
                    break
                except httpx.HTTPStatusError as e:
                    if (
                        e.response.status_code not in (408, 429)
                        and e.response.status_code < 500
                    ):
                        raise
                    attempt += 1
                    if attempt >= max_attempts:
                        raise
                    await asyncio.sleep(backoff_seconds)
                    backoff_seconds *= 2
                except (httpx.HTTPError, TimeoutError):
                    attempt += 1
                    if attempt >= max_attempts:
                        raise
                    await asyncio.sleep(backoff_seconds)
                    backoff_seconds *= 2

    print(f"下载完成：{output_dir}, 共下载 {len(tasks)} 个文件")


class Unity(Platform):
    @override
    def requires_parser_refresh(self) -> bool:
        revision = get_installed_parser_revision()
        path = self.work_dir / UNITY_PARSER_REVISION_FILE_NAME
        somua_version = self.work_dir / SOMUA_VERSION_FILE_NAME
        try:
            return (
                path.read_text(encoding="utf-8").strip() != revision
                or somua_version.read_text(encoding="utf-8").strip()
                != self.get_local_version()
                or any(not (self.work_dir / name).is_file() for name in SOMUA_RESOURCES)
            )
        except FileNotFoundError:
            return True

    @override
    def save_remote_version(self, remote_version: str) -> None:
        revision = get_installed_parser_revision()
        pending = getattr(self, "_pending_snapshot", None)
        if pending is None:
            raise RuntimeError(
                "Unity snapshot commit gate: no validated complete candidate"
            )
        version, candidate_revision, snapshot, extras = pending
        if version != remote_version or candidate_revision != revision:
            raise RuntimeError(
                f"Unity snapshot commit gate: candidate version={version!r}, revision={candidate_revision!r}; expected version={remote_version!r}, revision={revision!r}"
            )
        publish_unity_snapshot(
            snapshot,
            self.work_dir,
            version=version,
            parser_revision=revision,
            extra_files=extras,
        )
        del self._pending_snapshot

    @override
    def get_remote_version(self) -> str:
        return str(get_json_with_retry(UNITY_VERSION_CHECK_URL)["version"])

    @override
    async def get_configs(self) -> None:
        self._pending_snapshot = None
        version = self.get_remote_version()
        revision = get_installed_parser_revision()
        with TemporaryDirectory(prefix="config-sources-unity-") as temporary_directory:
            temp_dir = Path(temporary_directory)
            bundle, assets = await fetch_official_config(version)
            print(f"完整解析当前官方 Unity 快照：{version}")
            snapshot = parse_unity_snapshot(
                assets, bundle_data=bundle, complete_inventory=True
            )
            contract_source_path = temp_dir / "_derived" / "partner_contracts.json"
            await download_data_async(
                [
                    DownloadTask(
                        httpx.URL(UNITY_PARTNER_CONTRACTS_URL),
                        contract_source_path.relative_to(temp_dir),
                    )
                ],
                output_dir=temp_dir,
            )
            if not contract_source_path.is_file():
                raise RuntimeError(
                    "Official Unity partner contracts were not published by "
                    "seer-unity-assets"
                )
            try:
                contract_document = json.loads(
                    contract_source_path.read_text(encoding="utf-8")
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
                raise RuntimeError(
                    "Official Unity partner contracts are invalid"
                ) from error
            if (
                not isinstance(contract_document, dict)
                or contract_document.get("schema_version")
                != PARTNER_CONTRACTS_SCHEMA_VERSION
            ):
                raise RuntimeError(
                    "Official Unity partner contracts use an unsupported schema"
                )
            contract_source = contract_document.get("source")
            if not isinstance(contract_source, dict) or (
                contract_source.get("config_package_version") != version
            ):
                raise RuntimeError(
                    "Official Unity partner contracts do not match the current "
                    "ConfigPackage version"
                )

            cloth = self._get_cloth_pos()
            actual_version = self.get_remote_version()
            if actual_version != version:
                raise RuntimeError(
                    f"Unity snapshot source changed during export: actual={actual_version!r}, expected={version!r}"
                )
            official_version = (
                (await download_official_bytes(OFFICIAL_VERSION_URL))
                .decode("ascii")
                .strip()
            )
            if official_version != version:
                raise RuntimeError(
                    f"Official ConfigPackage changed before promotion: actual={official_version!r}, expected={version!r}"
                )
            self._pending_snapshot = (
                version,
                revision,
                snapshot,
                {
                    "partner_contracts.json": contract_source_path.read_bytes(),
                    CLOTH_POS_DEST_FILENAME: cloth,
                },
            )

    def _import_cloth_pos(self) -> None:
        """Copy the published Unity equipment-position configuration unchanged."""
        destination = self.work_dir / CLOTH_POS_DEST_FILENAME
        destination.write_bytes(self._get_cloth_pos())
        print(f"✅ 已导入装备位置配置: {destination}")

    def _get_cloth_pos(self) -> bytes:

        response = retry_call(
            httpx.get,
            url=CLOTH_POS_RAW_URL,
            follow_redirects=True,
            timeout=VERSION_REQUEST_TIMEOUT_SECONDS,
            max_attempts=VERSION_REQUEST_MAX_ATTEMPTS,
            base_delay=2.0,
            max_delay=20.0,
        )
        response.raise_for_status()
        json.loads(response.content)
        return response.content


def build_live_platforms(root: Path = Path(".")) -> list[tuple[str, Platform]]:
    """Return only configuration sources that still receive live game updates."""

    # The H5 mirror is frozen. Keep its historical snapshot in config-sources,
    # but never make live data updates depend on an endpoint that no longer
    # receives current game data.
    return [
        ("flash", Flash(root / "flash")),
        ("unity", Unity(root / "unity")),
    ]


async def run(*, force: bool = False) -> None:
    manager = DataRepoManager.from_checkout(".")
    has_update = False
    errors: list[str] = []
    pending = []
    platforms = build_live_platforms()
    for name, platform in platforms:
        try:
            try:
                local_version = platform.get_local_version()
                print(f"{name} 当前版本：{local_version}")
            except FileNotFoundError:
                local_version = None
                print(f"{platform.work_dir} 不存在")

            remote_version = platform.get_remote_version()
            write_to_github_output(f"{name}_version", remote_version)
            parser_refresh = platform.requires_parser_refresh()
            if local_version == remote_version and not force and not parser_refresh:
                print(f"{platform.work_dir} 已是最新版本")
                continue

            print(f"{platform.work_dir} 更新中...")
            await platform.get_configs()
            pending.append((name, platform, remote_version))
        except Exception as exc:  # noqa: BLE001
            error = f"{name}: {type(exc).__name__}: {exc}"
            errors.append(error)
            print(f"❌ {platform.work_dir} 更新失败：{error}")

    if errors:
        raise RuntimeError("部分配置源更新失败：" + "; ".join(errors))
    for name, platform, remote_version in pending:
        platform.save_remote_version(remote_version)
        if manager.commit(
            f"{name}: Update to {remote_version} | Time: {get_current_time_str()}",
            files=[str(platform.work_dir)],
        ):
            has_update = True
    if has_update and not manager.push():
        raise RuntimeError("config-sources 更新已提交，但推送远端失败")
    write_to_github_output("has_update", str(has_update).lower())


def main() -> None:
    force = "--force" in sys.argv
    asyncio.run(run(force=force))
