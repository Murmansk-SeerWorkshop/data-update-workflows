import asyncio
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import sys
from tempfile import TemporaryDirectory
from typing import Any, TypeVar
import zlib

from typing_extensions import override

import httpx
import xmltodict
from solaris import parse
from solaris.parse.base import BaseParser
from solaris.utils import change_workdir

from scripts.config_sources._download_github_directory import (
    DownloadTask,
    build_client,
    collect_directory_tasks,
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
VERSION_REQUEST_MAX_RETRIES = 4
UNITY_PARSE_STATUS_FILE_NAME = ".parse-status.json"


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
    """Stage each parser independently and retain the last valid failed output."""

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
                previous_output = output_dir / output_filename
                if previous_output.is_file():
                    print(
                        "::warning title=Unity parser retained previous output::"
                        f"{formatted_error}; keeping {previous_output}"
                    )
                    results.append(
                        UnityParserResult(
                            source_filename=source_filename,
                            output_filename=output_filename,
                            status="retained_previous",
                            error=formatted_error,
                        )
                    )
                    continue
                fatal_errors.append(
                    f"{formatted_error}; no previous {output_filename} is available"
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
        raise RuntimeError("Unity required parser outputs are unavailable: " + "; ".join(fatal_errors))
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

    retained = [asdict(result) for result in results if result.status == "retained_previous"]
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
        max_retries=VERSION_REQUEST_MAX_RETRIES,
        base_delay=2.0,
        max_delay=20.0,
    )
    response.raise_for_status()
    return response.json()


def get_file_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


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
            max_retries=3,
        )
        response.raise_for_status()
        return response.content

    def _get_prexml_swf(self) -> bytes:
        response = retry_call(
            httpx.get,
            url="https://seer.61.com/resource/xml/prexml.swf",
            params={"t": random.uniform(0.01, 0.09)},
            max_retries=3,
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
    max_retries: int = 2,
    **client_kwargs: Any,
) -> None:
    async with (
        asyncio.Semaphore(max_concurrency),
        httpx.AsyncClient(**client_kwargs) as client,
    ):
        for url, filename in tasks:
            file_path = output_dir / filename
            file_path.parent.mkdir(parents=True, exist_ok=True)
            attempt = 0
            backoff_seconds = 0.5
            while True:
                try:
                    response = await client.get(url)
                    response.raise_for_status()
                    file_path.write_bytes(response.content)
                    break
                except httpx.HTTPStatusError as e:
                    print(f"{url} 下载失败，状态码：{e.response.status_code}")
                    break
                except httpx.HTTPError as e:
                    attempt += 1
                    if attempt > max_retries:
                        raise e
                    await asyncio.sleep(backoff_seconds)
                    backoff_seconds *= 2

    print(f"下载完成：{output_dir}, 共下载 {len(tasks)} 个文件")


class Unity(Platform):
    @override
    def get_remote_version(self) -> str:
        return str(get_json_with_retry(UNITY_VERSION_CHECK_URL)["version"])

    @override
    async def get_configs(self) -> None:
        parsers = parse.import_parser_classes()
        with TemporaryDirectory(prefix="config-sources-unity-") as temporary_directory:
            temp_dir = Path(temporary_directory)
            token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
            with build_client(token) as client:
                tasks = collect_directory_tasks(
                    client=client,
                    owner="Murmansk-SeerWorkshop",
                    repo="seer-unity-assets",
                    path="newseer/assets/game/configs/bytes",
                    root_path="newseer/assets/game/configs/bytes",
                    ref="main",
                )
            await download_data_async(tasks, output_dir=temp_dir)
            candidate_dir = temp_dir / "parsed"
            print(f"开始增量解析 {temp_dir} 中的文件")
            parser_results = parse_unity_configs_incrementally(
                parsers,
                source_dir=temp_dir,
                output_dir=self.work_dir,
                candidate_dir=candidate_dir,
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
                raise RuntimeError("Official Unity partner contracts are invalid") from error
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
                contract_source.get("config_package_version")
                != self.get_remote_version()
            ):
                raise RuntimeError(
                    "Official Unity partner contracts do not match the current "
                    "ConfigPackage version"
                )

            publish_incremental_unity_outputs(
                parser_results,
                candidate_dir=candidate_dir,
                output_dir=self.work_dir,
            )
            (self.work_dir / "partner_contracts.json").write_bytes(
                contract_source_path.read_bytes()
            )
            self._import_cloth_pos()

    def _import_cloth_pos(self) -> None:
        """Copy the published Unity equipment-position configuration unchanged."""

        response = retry_call(
            httpx.get,
            url=CLOTH_POS_RAW_URL,
            follow_redirects=True,
            timeout=VERSION_REQUEST_TIMEOUT_SECONDS,
            max_retries=VERSION_REQUEST_MAX_RETRIES,
            base_delay=2.0,
            max_delay=20.0,
        )
        response.raise_for_status()
        destination = self.work_dir / CLOTH_POS_DEST_FILENAME
        destination.write_bytes(response.content)
        print(f"✅ 已导入装备位置配置: {destination}")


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
            if local_version == remote_version and not force:
                print(f"{platform.work_dir} 已是最新版本")
                continue

            print(f"{platform.work_dir} 更新中...")
            await platform.get_configs()
            platform.save_remote_version(remote_version)
            if manager.commit(
                f"{name}: Update to {remote_version} | Time: {get_current_time_str()}",
                files=[str(platform.work_dir)],
            ):
                has_update = True
        except Exception as exc:  # noqa: BLE001
            error = f"{name}: {type(exc).__name__}: {exc}"
            errors.append(error)
            print(f"❌ {platform.work_dir} 更新失败：{error}")

    if has_update and not manager.push():
        raise RuntimeError("config-sources 更新已提交，但推送远端失败")
    write_to_github_output("has_update", str(has_update).lower())

    if errors:
        raise RuntimeError("部分配置源更新失败：" + "; ".join(errors))


def main() -> None:
    force = "--force" in sys.argv
    asyncio.run(run(force=force))
