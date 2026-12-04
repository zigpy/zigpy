from __future__ import annotations

import hashlib
import json
import pathlib
from unittest.mock import Mock

import aiohttp
from aioresponses import aioresponses
import attrs
import pytest

from tests.conftest import make_node_desc
import zigpy.device
from zigpy.ota import OtaImageWithMetadata, providers
import zigpy.types as t

from .conftest import FILES_DIR


def make_device(
    model: str | None = None,
    manufacturer: str | None = None,
    manufacturer_id: int | None = None,
) -> zigpy.device.Device:
    dev = zigpy.device.Device(
        application=Mock(),
        ieee=t.EUI64.convert("00:11:22:33:44:55:66:77"),
        nwk=0x1234,
    )

    dev.node_desc = make_node_desc()

    if manufacturer_id is not None:
        dev.node_desc.manufacturer_code = manufacturer_id

    if model is not None:
        dev.model = model

    if manufacturer is not None:
        dev.manufacturer = manufacturer

    return dev


@attrs.define(frozen=True, kw_only=True)
class SelfContainedOtaImageMetadata(providers.BaseOtaImageMetadata):
    test_data: bytes

    async def _fetch(self) -> bytes:
        return self.test_data


def _test_z2m_index_entry(obj: dict, meta: providers.BaseOtaImageMetadata) -> bool:
    assert meta.checksum == "sha512:" + obj.pop("sha512")
    assert meta.image_type == obj.pop("imageType")
    # `fileSize` is the total image size from the OTA header, so it is not used
    assert meta.file_size is None
    obj.pop("fileSize")
    assert meta.file_version == obj.pop("fileVersion")
    assert meta.manufacturer_id == obj.pop("manufacturerCode")
    assert meta.min_current_file_version == obj.pop("minFileVersion", None)
    assert meta.max_current_file_version == obj.pop("maxFileVersion", None)
    assert meta.min_hardware_version == obj.pop("hardwareVersionMin", None)
    assert meta.max_hardware_version == obj.pop("hardwareVersionMax", None)
    assert meta.changelog == obj.pop("releaseNotes", None)

    if "modelId" in obj:
        assert meta.model_names == (obj.pop("modelId"),)
    else:
        assert meta.model_names == ()

    if "manufacturerName" in obj:
        assert meta.manufacturer_names == tuple(obj.pop("manufacturerName"))
    else:
        assert meta.manufacturer_names == ()

    return True


async def test_local_z2m_provider():
    index_json = (FILES_DIR / "z2m_index.json").read_text()
    index_obj = json.loads(index_json)

    provider = providers.LocalZ2MProvider(FILES_DIR / "z2m_index.json")

    # Test equality
    assert provider == providers.LocalZ2MProvider(FILES_DIR / "z2m_index.json")
    assert provider != providers.LocalZ2MProvider(FILES_DIR / "z2m_index2.json")
    assert provider != providers.LocalZigpyProvider(FILES_DIR / "z2m_index.json")

    # Compatible with all devices
    assert provider.compatible_with_device(make_device(manufacturer_id=1234))
    assert provider.compatible_with_device(make_device(manufacturer_id=5678))

    index = await provider.load_index()

    assert len(index) == len(index_obj)

    for obj, meta in zip(index_obj, index, strict=True):
        assert _test_z2m_index_entry(obj, meta)

        if isinstance(meta, providers.RemoteOtaImageMetadata):
            assert meta.url == obj.pop("url")
        elif isinstance(meta, providers.LocalOtaImageMetadata):
            assert meta.path == FILES_DIR / obj.pop("path")
            obj.pop("url")
        else:
            pytest.fail(f"Unexpected metadata type: {meta!r}")

        obj.pop("fileName", None)
        obj.pop("otaHeaderString", None)
        obj.pop("originalUrl", None)

        assert not obj


async def test_z2m_provider_wrapped_image(
    tmp_path: pathlib.Path, image_with_metadata: OtaImageWithMetadata
) -> None:
    """The index's `fileSize` is the wrapped image's size, not the file's size."""
    assert image_with_metadata.firmware is not None
    image_data = image_with_metadata.firmware.serialize()

    # IKEA signed container: header, the OTA image, then a trailer
    container = bytearray(100)
    container[0:4] = b"NGIS"
    container[16:20] = len(container).to_bytes(4, "little")
    container[20:24] = len(image_data).to_bytes(4, "little")
    file_data = bytes(container) + image_data + b"F" * 512

    (tmp_path / "image.ota.signed").write_bytes(file_data)
    index = [
        {
            "fileName": "image.ota.signed",
            "fileVersion": image_with_metadata.firmware.header.file_version,
            "fileSize": len(image_data),
            "url": "https://example.com/image.ota.signed",
            "path": "image.ota.signed",
            "imageType": image_with_metadata.firmware.header.image_type,
            "manufacturerCode": image_with_metadata.firmware.header.manufacturer_id,
            "sha512": hashlib.sha512(file_data).hexdigest(),
            "otaHeaderString": "",
        }
    ]
    (tmp_path / "index.json").write_text(json.dumps(index))

    provider = providers.LocalZ2MProvider(tmp_path / "index.json")
    [meta] = await provider.load_index()

    assert await meta.fetch() == image_with_metadata.firmware
    assert meta.file_size is None


async def test_remote_z2m_provider():
    index_json = (FILES_DIR / "z2m_index.json").read_text()
    index_obj = json.loads(index_json)

    index_url = "https://raw.githubusercontent.com/Koenkk/zigbee-OTA/master/index.json"
    provider = providers.RemoteZ2MProvider(index_url)

    # Compatible with all devices
    assert provider.compatible_with_device(make_device(manufacturer_id=1234))
    assert provider.compatible_with_device(make_device(manufacturer_id=5678))

    with aioresponses() as mock_http:
        mock_http.get(
            index_url,
            body=index_json,
            content_type="text/plain; charset=utf-8",
        )

        index = await provider.load_index()

    assert len(index) == len(index_obj)

    for obj, meta in zip(index_obj, index, strict=True):
        assert _test_z2m_index_entry(obj, meta)
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.url == obj.pop("url")
        obj.pop("path", None)
        obj.pop("fileName", None)
        obj.pop("otaHeaderString", None)
        obj.pop("originalUrl", None)

        assert not obj


async def test_tradfri_provider_dirigera():
    index_json = (FILES_DIR / "ikea_version_info_dirigera.json").read_text()
    index_obj = json.loads(index_json)

    provider = providers.Tradfri()

    # Compatible only with IKEA devices
    assert provider.compatible_with_device(make_device(manufacturer_id=4476))
    assert not provider.compatible_with_device(make_device(manufacturer_id=4477))

    with aioresponses() as mock_http:
        mock_http.get(
            "https://fw.ota.homesmart.ikea.com/DIRIGERA/version_info.json",
            headers={"Location": "https://fw.ota.homesmart.ikea.com/check/update/prod"},
            status=302,
        )

        mock_http.get(
            "https://fw.ota.homesmart.ikea.com/check/update/prod",
            body=index_json,
            content_type="application/json",
        )

        index = await provider.load_index()

    # The provider will not allow itself to be loaded a second time this quickly
    with aioresponses() as mock_http:
        assert (await provider.load_index()) is None
        mock_http.assert_not_called()

    # Skip the gateway firmware
    filtered_version_info_obj = [
        obj
        for obj in index_obj
        if obj["fw_type"] == 2 and obj["fw_image_type"] not in (8710, 8704)
    ]
    assert len(index) == len(index_obj) - 3 == len(filtered_version_info_obj)

    for obj, meta in zip(filtered_version_info_obj, index, strict=True):
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.file_version == int(
            obj["fw_binary_url"].split("_v", 1)[1].split("_", 1)[0]
        )
        assert meta.image_type == obj.pop("fw_image_type")
        assert meta.checksum == "sha3-256:" + obj.pop("fw_sha3_256")
        assert meta.url == obj.pop("fw_binary_url")
        assert meta.manufacturer_id == providers.Tradfri.MANUFACTURER_IDS[0] == 4476

        obj.pop("fw_type")
        assert not obj

    meta = index[0]
    assert meta.image_type == 10242

    ota_contents = (
        FILES_DIR
        / "external/dl/ikea/mgm210l-light-cws-cv-rgbw_release_prod_v268572245_3ae78af7-14fd-44df-bca2-6d366f2e9d02.ota"
    ).read_bytes()

    with aioresponses() as mock_http:
        mock_http.get(
            meta.url,
            body=ota_contents,
            content_type="binary/octet-stream",
        )

        img = await meta.fetch()

    assert img.serialize() == ota_contents


@pytest.mark.parametrize(
    ("index_url", "index_file"),
    [
        (
            "http://fw.ota.homesmart.ikea.net/feed/version_info.json",
            "ikea_version_info_old.json",
        ),
        (
            "http://fw.test.ota.homesmart.ikea.net/feed/version_info.json",
            "ikea_version_info_old_test.json",
        ),
    ],
)
async def test_tradfri_provider_old(index_url: str, index_file: str) -> None:
    index_json = (FILES_DIR / index_file).read_text()
    index_obj = json.loads(index_json)

    provider = providers.Tradfri(index_url)

    # Compatible only with IKEA devices
    assert provider.compatible_with_device(make_device(manufacturer_id=4476))
    assert not provider.compatible_with_device(make_device(manufacturer_id=4477))

    with aioresponses() as mock_http:
        mock_http.get(index_url, body=index_json, content_type="application/json")

        index = await provider.load_index()

    # The provider will not allow itself to be loaded a second time this quickly
    with aioresponses() as mock_http:
        assert (await provider.load_index()) is None
        mock_http.assert_not_called()

    # Skip the gateway firmware
    filtered_version_info_obj = [
        obj
        for obj in index_obj
        if obj["fw_type"] == 2 and obj["fw_image_type"] not in (8710, 8704)
    ]
    assert index
    assert len(index) == len(filtered_version_info_obj)

    for obj, meta in zip(filtered_version_info_obj, index, strict=True):
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.file_version == (
            (obj.pop("fw_file_version_MSB") << 16)
            | (obj.pop("fw_file_version_LSB") << 0)
        )
        assert meta.manufacturer_id == obj.pop("fw_manufacturer_id")
        assert meta.image_type == obj.pop("fw_image_type")
        assert meta.file_size == obj.pop("fw_filesize")
        assert meta.url == obj.pop("fw_binary_url").replace("http://", "https://", 1)

        obj.pop("fw_type")
        assert not obj

    # Pick one of the images common to both feeds
    meta = next(m for m in index if "TRADFRI-motion-sensor-2-" in m.url)
    assert meta.image_type == 4552

    ota_contents = (
        FILES_DIR
        / "external/dl/ikea/10039874-1.0-TRADFRI-motion-sensor-2-2.0.022.ota.ota.signed"
    ).read_bytes()

    with aioresponses() as mock_http:
        mock_http.get(
            meta.url,
            body=ota_contents,
            content_type="binary/octet-stream",
        )

        img = await meta.fetch()

    assert img.serialize() in ota_contents


async def test_tradfri_provider_bad_image() -> None:
    index_json = (FILES_DIR / "ikea_version_info_old.json").read_text()
    provider = providers.Tradfri(
        "http://fw.ota.homesmart.ikea.net/feed/version_info.json"
    )

    with aioresponses() as mock_http:
        mock_http.get(
            "http://fw.ota.homesmart.ikea.net/feed/version_info.json",
            body=index_json,
            content_type="application/json",
        )

        index = await provider.load_index()

    assert index is not None
    meta = next(m for m in index if "TRADFRI-motion-sensor-2-" in m.url)
    assert meta.image_type == 4552

    ota_contents = (
        FILES_DIR
        / "external/dl/ikea/10039874-1.0-TRADFRI-motion-sensor-2-2.0.022.ota.ota.signed"
    ).read_bytes()

    # Flip a bit
    with aioresponses() as mock_http:
        flipped_contents = bytearray(ota_contents)
        flipped_contents[50000] ^= 0b00010000

        mock_http.get(
            meta.url,
            body=bytes(flipped_contents),
            content_type="binary/octet-stream",
        )

        with pytest.raises(ValueError, match="Block 3 has invalid checksum"):
            await meta.fetch()

    # Mess with the header
    with aioresponses() as mock_http:
        bad_contents = bytearray(ota_contents)
        bad_contents[0:4] = b"<htm"

        mock_http.get(
            meta.url,
            body=bytes(bad_contents),
            content_type="binary/octet-stream",
        )

        with pytest.raises(ValueError, match="Invalid signed container"):
            await meta.fetch()


async def test_tradfri_provider_invalid_json():
    index_json = (FILES_DIR / "ikea_version_info_dirigera.json").read_text()
    index_obj = [
        *json.loads(index_json),
        {
            "fw_image_type": 10242,
            "fw_type": 2,
            "fw_sha3_256": "e68e61bd57291e0b6358242e72ee2dfe098cb8b769f572b5b8f8e7a34dbcfaca",
            # We extract the version from the URL. Here, it is invalid.
            "fw_binary_url": "https://fw.ota.homesmart.ikea.com/files/bad.ota",
        },
    ]

    provider = providers.Tradfri()

    with aioresponses() as mock_http:
        mock_http.get(
            "https://fw.ota.homesmart.ikea.com/DIRIGERA/version_info.json",
            body=json.dumps(index_obj),
            content_type="application/json",
        )

        index = await provider.load_index()

    assert len(index) == len(index_obj) - 4


async def test_ledvance_provider():
    index_json = (FILES_DIR / "ledvance_firmwares.json").read_text()
    index_obj = json.loads(index_json)

    provider = providers.Ledvance()

    with aioresponses() as mock_http:
        mock_http.get(
            "https://api.update.ledvance.com/v1/zigbee/firmwares",
            body=index_json,
            content_type="application/json; charset=utf-8",
        )

        index = await provider.load_index()

    assert len(index) == len(index_obj["firmwares"])

    for obj, meta in zip(index_obj["firmwares"], index, strict=True):
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.image_type == obj["identity"]["product"]
        assert meta.checksum == "sha256:" + obj.pop("shA256")
        assert meta.release_notes == obj.pop("releaseNotes")
        assert meta.file_size == obj.pop("length")
        assert meta.manufacturer_id == obj["identity"]["company"]
        assert meta.model_names == (obj.pop("productName"),)
        assert meta.url == (
            f"https://api.update.ledvance.com/v1/zigbee/firmwares/download"
            f"?Company={obj['identity'].pop('company')}"
            f"&Product={obj['identity'].pop('product')}"
            f"&Version={obj['identity']['version'].pop('major')}"
            f".{obj['identity']['version'].pop('minor')}"
            f".{obj['identity']['version'].pop('build')}"
            f".{obj['identity']['version'].pop('revision')}"
        )

        assert not obj["identity"].pop("version")
        assert not obj.pop("identity")

        obj.pop("blob")
        obj.pop("extension")
        obj.pop("fullName")
        obj.pop("name")
        obj.pop("released")
        obj.pop("salesRegion")

        assert not obj


async def test_sonoff_provider():
    index_json = (FILES_DIR / "sonoff_upgrade.json").read_text()
    index_obj = json.loads(index_json)

    provider = providers.Sonoff()

    with aioresponses() as mock_http:
        mock_http.get(
            "https://zigbee-ota.sonoff.tech/releases/upgrade.json",
            body=index_json,
        )

        index = await provider.load_index()

    assert len(index) == len(index_obj)

    for obj, meta in zip(index_obj, index, strict=True):
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.url == obj.pop("fw_binary_url")
        assert meta.file_version == obj.pop("fw_file_version")
        assert meta.file_size == obj.pop("fw_filesize")
        assert meta.image_type == obj.pop("fw_image_type")
        assert meta.manufacturer_id == obj.pop("fw_manufacturer_id")
        assert meta.model_names == (obj.pop("model_id"),)
        assert not obj


async def test_remote_zigpy_provider():
    index_json = (FILES_DIR / "remote_index.json").read_text()
    index_obj = json.loads(index_json)

    # A provider with no manufacturer IDs is compatible with all images
    assert providers.RemoteZigpyProvider("foo").compatible_with_device(
        make_device(manufacturer_id=4476)
    )

    # Ours will have a predefined list, however
    provider = providers.RemoteZigpyProvider(
        "https://example.org/fw/index.json", manufacturer_ids=[1, 2, 3]
    )

    with aioresponses() as mock_http:
        mock_http.get(
            "https://example.org/fw/index.json",
            body=index_json,
            content_type="application/json",
        )

        index = await provider.load_index()

    assert len(index) == len(index_obj["firmwares"])

    for obj, meta in zip(index_obj["firmwares"], index, strict=True):
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.url == obj.pop("binary_url")
        assert meta.file_version == obj.pop("file_version")
        assert meta.file_size == obj.pop("file_size")
        assert meta.image_type == obj.pop("image_type")
        assert meta.manufacturer_names == tuple(obj.pop("manufacturer_names"))
        assert meta.model_names == tuple(obj.pop("model_names"))
        assert meta.manufacturer_id == obj.pop("manufacturer_id")
        assert meta.changelog == obj.pop("changelog")
        assert meta.release_notes == obj.pop("release_notes")
        assert meta.release_url == obj.pop("release_url")
        assert meta.checksum == obj.pop("checksum")
        assert meta.min_hardware_version == obj.pop("min_hardware_version")
        assert meta.max_hardware_version == obj.pop("max_hardware_version")
        assert meta.min_current_file_version == obj.pop("min_current_file_version")
        assert meta.max_current_file_version == obj.pop("max_current_file_version")
        assert meta.specificity == obj.pop("specificity")
        assert not obj

    assert provider.manufacturer_ids == (1, 2, 3)


async def test_local_zigpy_provider():
    index_obj = json.loads((FILES_DIR / "local_index.json").read_text())
    provider = providers.LocalZigpyProvider(FILES_DIR / "local_index.json")
    assert str(provider)

    # Test equality
    assert provider == providers.LocalZigpyProvider(FILES_DIR / "local_index.json")
    assert provider != providers.LocalZigpyProvider(FILES_DIR / "local_index2.json")
    assert provider != providers.LocalZ2MProvider(FILES_DIR / "local_index.json")

    index = await provider.load_index()

    assert len(index) == len(index_obj["firmwares"])

    for obj, meta in zip(index_obj["firmwares"], index, strict=True):
        assert isinstance(meta, providers.LocalOtaImageMetadata)
        assert meta.path == pathlib.Path(FILES_DIR / obj.pop("path"))
        assert meta.file_version == obj.pop("file_version")
        assert meta.file_size == obj.pop("file_size")
        assert meta.image_type == obj.pop("image_type")
        assert meta.manufacturer_names == tuple(obj.pop("manufacturer_names"))
        assert meta.model_names == tuple(obj.pop("model_names"))
        assert meta.manufacturer_id == obj.pop("manufacturer_id")
        assert meta.changelog == obj.pop("changelog")
        assert meta.release_notes == obj.pop("release_notes")
        assert meta.release_url == obj.pop("release_url")
        assert meta.checksum == obj.pop("checksum")
        assert meta.min_hardware_version == obj.pop("min_hardware_version")
        assert meta.max_hardware_version == obj.pop("max_hardware_version")
        assert meta.min_current_file_version == obj.pop("min_current_file_version")
        assert meta.max_current_file_version == obj.pop("max_current_file_version")
        assert meta.specificity == obj.pop("specificity")
        assert not obj


async def test_advanced_file_provider(tmp_path: pathlib.Path) -> None:
    files = list((FILES_DIR / "external/dl/local_provider").glob("[!.]*"))
    files.sort(key=lambda f: f.name)

    if len(files) < 2:
        pytest.skip("Not enough files for testing, assuming a provider failed to load")
        return

    (tmp_path / "foo/bar").mkdir(parents=True)
    (tmp_path / "foo/bar" / files[0].name).write_bytes(files[0].read_bytes())
    (tmp_path / "foo" / files[1].name).write_bytes(files[1].read_bytes())
    (tmp_path / "empty").mkdir(parents=True)
    (tmp_path / "bad.ota").write_bytes(b"This is not an OTA file")

    provider = providers.AdvancedFileProvider(tmp_path)

    # Test equality
    assert provider == providers.AdvancedFileProvider(tmp_path)
    assert provider != providers.AdvancedFileProvider(tmp_path / "foo")
    assert provider != providers.LocalZigpyProvider(tmp_path)

    # The provider is compatible with all devices
    assert provider.compatible_with_device(make_device(manufacturer_id=4476))
    assert provider.compatible_with_device(make_device(manufacturer_id=4454))

    index = await provider.load_index()

    assert index is not None
    index.sort(key=lambda m: m.path.name)

    assert len(index) == len(files)

    for path, meta in zip(files, index, strict=True):
        data = path.read_bytes()

        assert isinstance(meta, providers.LocalOtaImageMetadata)
        assert meta.path.name == path.name
        assert meta.checksum == "sha1:" + hashlib.sha1(data).hexdigest()
        assert meta.file_size == len(data)

        fw = await meta.fetch()
        assert fw.serialize() == data


async def test_ota_fetch_size_and_checksum_validation(
    image_with_metadata: OtaImageWithMetadata,
) -> None:
    assert image_with_metadata.firmware is not None

    meta = SelfContainedOtaImageMetadata(
        file_version=image_with_metadata.metadata.file_version,
        checksum=image_with_metadata.metadata.checksum,
        file_size=image_with_metadata.metadata.file_size,
        test_data=image_with_metadata.firmware.serialize(),
    )

    fw = await meta.fetch()
    assert fw == image_with_metadata.firmware
    assert meta.file_size is not None

    with pytest.raises(ValueError):
        await meta.replace(file_size=meta.file_size + 1).fetch()

    assert meta.checksum is not None
    assert not meta.checksum.endswith("c")

    with pytest.raises(ValueError):
        await meta.replace(checksum=meta.checksum[:-1] + "c").fetch()


async def test_zigpy_ota_provider():
    version_json = (FILES_DIR / "zigpy_ota_version_stable.json").read_text()
    version_obj = json.loads(version_json)  # {"schemas": {"zigpy_v2": {...}}} format
    index_json = (FILES_DIR / "zigpy_ota_index.json").read_text()
    index_obj = json.loads(index_json)  # {"firmwares": [...]} format

    # Test with default stable channel
    provider = providers.ZigpyOtaProvider()
    assert provider.channel == "stable"

    # Compatible with all devices
    assert provider.compatible_with_device(make_device(manufacturer_id=4107))
    assert provider.compatible_with_device(make_device(manufacturer_id=9999))

    version_url = (
        "https://raw.githubusercontent.com/zigpy/zigpy-ota/release/version/stable.json"
    )
    index_url = version_obj["schemas"]["zigpy_v2"]["url"]

    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, body=index_json, content_type="application/json")

        index = await provider.load_index()

    assert len(index) == len(index_obj["firmwares"])

    for obj, meta in zip(index_obj["firmwares"], index, strict=True):
        assert isinstance(meta, providers.RemoteOtaImageMetadata)
        assert meta.url == obj.pop("binary_url")
        assert meta.file_version == obj.pop("file_version")
        assert meta.file_size == obj.pop("file_size")
        assert meta.image_type == obj.pop("image_type")
        assert meta.manufacturer_id == obj.pop("manufacturer_id")
        assert meta.checksum == obj.pop("checksum")
        assert meta.manufacturer_names == tuple(obj.pop("manufacturer_names", []))
        assert meta.model_names == tuple(obj.pop("model_names", []))
        assert meta.release_notes == obj.pop("release_notes", None)
        assert meta.min_hardware_version == obj.pop("min_hardware_version", None)
        assert meta.max_hardware_version == obj.pop("max_hardware_version", None)
        assert meta.min_current_file_version == obj.pop(
            "min_current_file_version", None
        )
        assert meta.max_current_file_version == obj.pop(
            "max_current_file_version", None
        )
        assert meta.specificity == obj.pop("specificity", None)
        assert meta.release_url == obj.pop("release_url", None)

        # Pop any remaining fields that are in the JSON but not in metadata
        obj.pop("source_url", None)

        assert not obj
        assert "zigpy-ota provider (stable channel)" in meta.source

    # The provider should not reload immediately due to caching
    with aioresponses() as mock_http:
        cached_index = await provider.load_index()
        assert cached_index is None
        mock_http.assert_not_called()


async def test_zigpy_ota_provider_skips_unchanged_index():
    version_json = (FILES_DIR / "zigpy_ota_version_stable.json").read_text()
    version_obj = json.loads(version_json)
    index_json = (FILES_DIR / "zigpy_ota_index.json").read_text()

    provider = providers.ZigpyOtaProvider()
    version_url = (
        "https://raw.githubusercontent.com/zigpy/zigpy-ota/release/version/stable.json"
    )
    index_url = version_obj["schemas"]["zigpy_v2"]["url"]

    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, body=index_json, content_type="application/json")

        index = await provider.load_index()

    assert index is not None

    # On a forced early refresh with an unchanged version file, only the version
    # file is downloaded: the index request would fail, as it is not mocked
    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")

        provider._index_last_updated -= 2 * provider.INDEX_EXPIRATION_TIME
        unchanged = await provider.load_index()

    # The cached images are kept, as if the index had not expired
    assert unchanged is None

    # A change to an unrelated schema entry does not trigger an index download
    unrelated_version_obj = json.loads(version_json)
    unrelated_version_obj["schemas"]["z2m_v1"]["version"] = "9999.99.99"

    with aioresponses() as mock_http:
        mock_http.get(
            version_url,
            body=json.dumps(unrelated_version_obj),
            content_type="application/json",
        )

        provider._index_last_updated -= 2 * provider.INDEX_EXPIRATION_TIME
        unchanged = await provider.load_index()

    assert unchanged is None

    # Once the `zigpy_v2` version file entry changes, the index is downloaded
    new_version_obj = json.loads(version_json)
    new_version_obj["schemas"]["zigpy_v2"]["version"] = "9999.99.99"

    with aioresponses() as mock_http:
        mock_http.get(
            version_url,
            body=json.dumps(new_version_obj),
            content_type="application/json",
        )
        mock_http.get(index_url, body=index_json, content_type="application/json")

        provider._index_last_updated -= 2 * provider.INDEX_EXPIRATION_TIME
        new_index = await provider.load_index()

    assert new_index is not None
    assert len(new_index) == len(index)


async def test_zigpy_ota_provider_version_marker_commit():
    """The version marker is only committed when `load_index` fully succeeds.

    A load that fails after the index generator has finished (e.g. the fetch
    timeout cancelling `load_index` while its HTTP session is being closed)
    must not mark the index as loaded, or the provider would skip every future
    index download while its caller never received this one.
    """
    version_json = (FILES_DIR / "zigpy_ota_version_stable.json").read_text()
    version_obj = json.loads(version_json)
    index_json = (FILES_DIR / "zigpy_ota_index.json").read_text()

    provider = providers.ZigpyOtaProvider()
    version_url = (
        "https://raw.githubusercontent.com/zigpy/zigpy-ota/release/version/stable.json"
    )
    index_url = version_obj["schemas"]["zigpy_v2"]["url"]

    # Consuming the index generator alone stages the version info but does not
    # commit it
    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, body=index_json, content_type="application/json")

        async with aiohttp.ClientSession(raise_for_status=True) as session:
            index = [meta async for meta in provider._load_index(session)]

    assert index
    assert provider._pending_version_data == version_obj["schemas"]["zigpy_v2"]
    assert provider._loaded_version_data is None

    # A successful `load_index()` call commits it
    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, body=index_json, content_type="application/json")

        index = await provider.load_index()

    assert index is not None
    assert provider._loaded_version_data == version_obj["schemas"]["zigpy_v2"]


async def test_zigpy_ota_provider_failed_index_load_is_retried():
    version_json = (FILES_DIR / "zigpy_ota_version_stable.json").read_text()
    version_obj = json.loads(version_json)
    index_json = (FILES_DIR / "zigpy_ota_index.json").read_text()

    provider = providers.ZigpyOtaProvider()
    version_url = (
        "https://raw.githubusercontent.com/zigpy/zigpy-ota/release/version/stable.json"
    )
    index_url = version_obj["schemas"]["zigpy_v2"]["url"]

    # The version file downloads but the index fails
    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, status=500)

        with pytest.raises(aiohttp.ClientResponseError):
            await provider.load_index()

    # The version file is not remembered so the next attempt downloads the index
    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, body=index_json, content_type="application/json")

        provider._index_last_updated -= 2 * provider.INDEX_EXPIRATION_TIME
        index = await provider.load_index()

    assert index is not None


@pytest.mark.parametrize(
    ("channel", "version_file", "url"),
    [
        ("dev", "zigpy_ota_version_dev.json", None),
        ("beta", "zigpy_ota_version_stable.json", None),
        (
            "custom",
            "zigpy_ota_version_stable.json",
            "https://example.org/custom/version.json",
        ),
    ],
)
async def test_zigpy_ota_provider_channel(
    channel: str, version_file: str, url: str | None
):
    version_json = (FILES_DIR / version_file).read_text()
    version_obj = json.loads(version_json)
    index_json = (FILES_DIR / "zigpy_ota_index.json").read_text()

    provider = providers.ZigpyOtaProvider(channel=channel, url=url)
    assert provider.channel == channel

    version_url = (
        url
        or f"https://raw.githubusercontent.com/zigpy/zigpy-ota/release/version/{channel}.json"
    )
    index_url = version_obj["schemas"]["zigpy_v2"]["url"]

    with aioresponses() as mock_http:
        mock_http.get(version_url, body=version_json, content_type="application/json")
        mock_http.get(index_url, body=index_json, content_type="application/json")

        index = await provider.load_index()

    assert index is not None
    assert len(index) == 2
    assert all(
        f"zigpy-ota provider ({channel} channel)" in meta.source for meta in index
    )


async def test_zigpy_ota_provider_invalid_channel():
    with pytest.raises(ValueError, match="Invalid channel 'invalid'"):
        providers.ZigpyOtaProvider(channel="invalid")


async def test_zigpy_ota_provider_equality():
    provider1 = providers.ZigpyOtaProvider(channel="stable")
    provider2 = providers.ZigpyOtaProvider(channel="stable")
    provider3 = providers.ZigpyOtaProvider(channel="dev")
    provider4 = providers.ZigpyOtaProvider(url="https://example.org/custom.json")

    assert provider1 == provider2
    assert provider1 != provider3
    assert provider1 != provider4
    assert provider1 != providers.RemoteZigpyProvider("https://example.org/custom.json")

    # Test __hash__ (required for combine_concurrent_calls in get_ota_images)
    assert len({provider1, provider2}) == 1
    assert len({provider1, provider3, provider4}) == 3
