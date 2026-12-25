import asyncio
import hashlib
import json
import logging
import pathlib

import aiohttp
from filelock import FileLock
import pytest

from zigpy.ota import OtaImageWithMetadata
import zigpy.ota.image
from zigpy.ota.providers import BaseOtaImageMetadata

_LOGGER = logging.getLogger(__name__)
FILES_DIR = pathlib.Path(__file__).parent / "files"


def checksum_matches(data: bytes, checksum: str) -> bool:
    algorithm, digest = checksum.split(":")
    return hashlib.new(algorithm, data).hexdigest() == digest


async def download(
    session: aiohttp.ClientSession, path: pathlib.Path, urls: list[str], checksum: str
) -> None:
    """Download a file from the first URL that works."""
    for url in urls:
        try:
            async with session.get(url, ssl=False, raise_for_status=True) as resp:
                data = await resp.read()
        except (TimeoutError, aiohttp.ClientError) as e:
            _LOGGER.error("Failed to download %s: %r", url, e)
            continue

        if checksum_matches(data, checksum):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return

        _LOGGER.error("Checksum of %s does not match", url)


async def download_all(files: dict[str, dict]) -> None:
    """Download files at the same time, to stay within the timeout of a test."""
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session:
        await asyncio.gather(
            *(
                download(session, FILES_DIR / "external" / path, **obj)
                for path, obj in files.items()
            )
        )


@pytest.fixture(scope="session", autouse=True)
def download_external_files(tmp_path_factory) -> None:
    root_tmp_dir = tmp_path_factory.getbasetemp().parent
    lock_file = root_tmp_dir / "download.lock"

    with FileLock(lock_file):
        files = json.loads((FILES_DIR / "external/urls.json").read_text())
        missing = {
            path: obj
            for path, obj in files.items()
            if not (FILES_DIR / "external" / path).is_file()
            or not checksum_matches(
                (FILES_DIR / "external" / path).read_bytes(), obj["checksum"]
            )
        }

        # If the download fails, tests must not use a file with a wrong checksum
        for path in missing:
            (FILES_DIR / "external" / path).unlink(missing_ok=True)

        asyncio.run(download_all(missing))


@pytest.fixture
def image_with_metadata() -> OtaImageWithMetadata:
    firmware = zigpy.ota.image.OTAImage(
        header=zigpy.ota.image.OTAImageHeader(
            upgrade_file_id=zigpy.ota.image.OTAImageHeader.MAGIC_VALUE,
            file_version=0x12345678,
            image_type=0x5678,
            manufacturer_id=0x1234,
            header_version=256,
            header_length=60,
            field_control=zigpy.ota.image.FieldControl.HARDWARE_VERSIONS_PRESENT,
            minimum_hardware_version=1,
            maximum_hardware_version=5,
            stack_version=2,
            header_string="This is a test header!",
            image_size=60 + 2 + 4 + 8,
        ),
        subelements=[zigpy.ota.image.SubElement(tag_id=0x0000, data=b"fw_image")],
    )
    firmware_bytes = firmware.serialize()

    metadata = BaseOtaImageMetadata(
        file_version=0x12345678,
        manufacturer_id=0x1234,
        image_type=0x5678,
        checksum="sha256:" + hashlib.sha256(firmware_bytes).hexdigest(),
        file_size=len(firmware_bytes),
        manufacturer_names=("manufacturer1", "manufacturer2"),
        model_names=("model1", "model2"),
        changelog="Some simple changelog",
        min_hardware_version=1,
        max_hardware_version=5,
        min_current_file_version=0x12345678 - 10,
        max_current_file_version=0x12345678 - 2,
        specificity=0,
    )

    return OtaImageWithMetadata(metadata=metadata, firmware=firmware)
