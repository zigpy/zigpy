from unittest.mock import AsyncMock, patch

import pytest

from tests.conftest import make_app
from zigpy.ota import OtaImageWithMetadata
from zigpy.ota.providers import BaseOtaImageMetadata
from zigpy.zcl.clusters.general import Ota


def test_ota_mirrored_metadata(image_with_metadata: OtaImageWithMetadata) -> None:
    assert image_with_metadata._min_hardware_version == 1
    assert image_with_metadata._max_hardware_version == 5
    assert image_with_metadata._manufacturer_id == 0x1234
    assert image_with_metadata._image_type == 0x5678

    # Metadata info is preferred so the firmware file itself isn't necessary
    image_with_no_firmware = image_with_metadata.replace(firmware=None)
    assert image_with_no_firmware._min_hardware_version == 1
    assert image_with_no_firmware._max_hardware_version == 5
    assert image_with_no_firmware._manufacturer_id == 0x1234
    assert image_with_no_firmware._image_type == 0x5678

    # But we can use it
    image_with_no_metadata_hw_versions = image_with_metadata.replace(
        metadata=image_with_metadata.metadata.replace(
            min_hardware_version=None,
            max_hardware_version=None,
            manufacturer_id=None,
            image_type=None,
        )
    )
    assert image_with_no_metadata_hw_versions._min_hardware_version == 1
    assert image_with_no_metadata_hw_versions._max_hardware_version == 5
    assert image_with_no_metadata_hw_versions._manufacturer_id == 0x1234
    assert image_with_no_metadata_hw_versions._image_type == 0x5678

    # Only if all are missing will the properties be `None`
    image_with_no_hw_versions = image_with_metadata.replace(
        metadata=image_with_metadata.metadata.replace(
            min_hardware_version=None,
            max_hardware_version=None,
            manufacturer_id=None,
            image_type=None,
        ),
        firmware=None,
    )
    assert image_with_no_hw_versions._min_hardware_version is None
    assert image_with_no_hw_versions._max_hardware_version is None
    assert image_with_no_hw_versions._manufacturer_id is None
    assert image_with_no_hw_versions._image_type is None


def test_metadata_specificity(image_with_metadata: OtaImageWithMetadata) -> None:
    def replace_meta(**kwargs):
        return image_with_metadata.replace(
            metadata=image_with_metadata.metadata.replace(**kwargs)
        )

    # If we lose useful metadata, the specificity decreases
    assert (
        0
        < replace_meta(manufacturer_names=(), model_names=()).specificity
        < replace_meta(manufacturer_names=()).specificity
        < replace_meta(max_current_file_version=None).specificity
        < image_with_metadata.specificity
    )


@pytest.mark.parametrize(
    ("more", "less"),
    [
        # Of the same version, an image of a trusted provider beats every other match
        (
            {"trusted": True},
            {"manufacturer_names": ("a",), "model_names": ("b",), "image_type": 1},
        ),
        # The names of a device say more than its IDs, which are often reused
        ({"model_names": ("b",)}, {"manufacturer_id": 1, "image_type": 1}),
        ({"manufacturer_names": ("a",)}, {"manufacturer_id": 1, "image_type": 1}),
        # The IDs say more than the versions
        (
            {"image_type": 1},
            {"min_current_file_version": 1, "max_current_file_version": 1},
        ),
        (
            {"manufacturer_id": 1},
            {"min_current_file_version": 1, "max_current_file_version": 1},
        ),
        (
            {"min_current_file_version": 1},
            {"min_hardware_version": 1, "max_hardware_version": 1},
        ),
        (
            {"max_current_file_version": 1},
            {"min_hardware_version": 1, "max_hardware_version": 1},
        ),
        ({"min_hardware_version": 1}, {}),
        ({"max_hardware_version": 1}, {}),
    ],
)
def test_metadata_specificity_order(more: dict, less: dict) -> None:
    """Images are ranked by how well their metadata identifies the device."""

    def specificity(**kwargs) -> int:
        metadata = BaseOtaImageMetadata(file_version=1, **kwargs)
        return OtaImageWithMetadata(metadata=metadata, firmware=None).specificity

    assert specificity(**more) > specificity(**less)


async def test_metadata_compatibility(
    image_with_metadata: OtaImageWithMetadata,
    make_initialized_device,
) -> None:
    app = make_app({})
    await app.initialize()

    dev = make_initialized_device(app)
    dev.model = "model1"
    dev.manufacturer = "manufacturer1"

    assert image_with_metadata.version == 0x12345678

    query_cmd = Ota.ServerCommandDefs.query_next_image.schema(
        field_control=Ota.QueryNextImageCommand.FieldControl.HardwareVersion,
        manufacturer_code=0x1234,
        image_type=0x5678,
        current_file_version=0x12345678 - 5,
        hardware_version=3,
    )

    assert image_with_metadata.check_compatibility(dev, query_cmd)

    # The file version is ignored when checking compatibility
    assert image_with_metadata.check_compatibility(
        dev, query_cmd.replace(current_file_version=0x12345678)
    )

    # The min and max current file versions are respected
    assert image_with_metadata.check_version(0x12345678 - 10)
    assert image_with_metadata.check_version(0x12345678 - 2)
    assert not image_with_metadata.check_version(0x12345678 - 11)
    assert not image_with_metadata.check_version(0x12345678 - 1)
    assert not image_with_metadata.check_version(0x12345678)

    assert not image_with_metadata.check_compatibility(
        dev, query_cmd.replace(image_type=0xAAAA)
    )

    assert not image_with_metadata.check_compatibility(
        dev, query_cmd.replace(manufacturer_code=0xAAAA)
    )

    with patch.object(dev, attribute="_model", new="model3"):
        assert not image_with_metadata.check_compatibility(dev, query_cmd)

    with patch.object(dev, attribute="_manufacturer", new="manufacturer3"):
        assert not image_with_metadata.check_compatibility(dev, query_cmd)

    assert not image_with_metadata.check_compatibility(
        dev, query_cmd.replace(hardware_version=0)
    )

    assert not image_with_metadata.check_compatibility(
        dev, query_cmd.replace(hardware_version=100)
    )

    # The image is super well-specified: if anything is missing, it becomes incompatible
    assert not image_with_metadata.check_compatibility(
        dev,
        query_cmd.replace(
            field_control=Ota.QueryNextImageCommand.FieldControl(0),
            hardware_version=None,
        ),
    )

    await app.shutdown()


async def test_metadata_fetch(image_with_metadata: OtaImageWithMetadata) -> None:
    image_without_firmware = image_with_metadata.replace(firmware=None)
    assert image_with_metadata.firmware is not None

    # Pretend we download the image contents
    object.__setattr__(
        image_without_firmware.metadata,
        "_fetch",
        AsyncMock(return_value=image_with_metadata.firmware.serialize()),
    )

    # New image is identical
    new_img = await image_without_firmware.fetch()
    assert new_img == image_with_metadata


@pytest.mark.parametrize(
    ("kwargs", "expected_trusted", "specificity_boost"),
    [
        ({}, False, 0),
        ({"trusted": False}, False, 0),
        ({"trusted": True}, True, 10000),
    ],
)
def test_metadata_trusted_specificity(
    image_with_metadata: OtaImageWithMetadata,
    kwargs: dict,
    expected_trusted: bool,
    specificity_boost: int,
) -> None:
    """Test trusted field and its effect on specificity."""
    img = image_with_metadata.replace(
        metadata=image_with_metadata.metadata.replace(**kwargs)
    )

    assert img.metadata.trusted is expected_trusted
    assert img.specificity == image_with_metadata.specificity + specificity_boost


def test_repr_with_firmware(image_with_metadata: OtaImageWithMetadata) -> None:
    """Test that repr summarizes firmware size instead of dumping raw bytes."""
    r = repr(image_with_metadata)
    assert r.startswith("OtaImageWithMetadata(metadata=")
    assert image_with_metadata.firmware is not None
    expected_size = image_with_metadata.firmware.header.image_size
    assert f"firmware=<OTAImage: {expected_size} bytes>" in r
    # Ensure the raw firmware bytes are not present
    assert "fw_image" not in r


def test_repr_without_firmware(image_with_metadata: OtaImageWithMetadata) -> None:
    """Test that repr handles missing firmware gracefully."""
    img = image_with_metadata.replace(firmware=None)
    r = repr(img)
    assert r.startswith("OtaImageWithMetadata(metadata=")
    assert "firmware=None)" in r
