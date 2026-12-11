"""OTA manager for Zigpy. initial implementation from: https://github.com/zigpy/zigpy/pull/1102"""

from __future__ import annotations

import asyncio
from asyncio import timeout as asyncio_timeout
from collections.abc import Callable
import contextlib
from typing import TYPE_CHECKING

import zigpy.datastructures
import zigpy.exceptions
import zigpy.ota
import zigpy.types as t
from zigpy.zcl import ClusterType, foundation
from zigpy.zcl.clusters.general import (
    ImageBlockCommand,
    ImagePageCommand,
    Ota,
    QueryNextImageCommand,
)

if TYPE_CHECKING:
    from typing import Self

    from zigpy.device import ZigbeeDevice
    from zigpy.ota.providers import OtaImageWithMetadata


# Maximum time without a block request from the device, or since we sent it a block,
# to detect when OTA has permanently stalled
MAX_TIME_WITHOUT_PROGRESS = 30

# Separate timeout for the final block, to give devices time to finally verify the OTA.
# Some take more than a minute (e.g. ~75 s for the LiXee ZLinky_TIC).
FINAL_BLOCK_TIMEOUT = 300

# Separate timeout for the first block request after the image has been offered. Some
# devices prepare their flash before downloading and only start requesting blocks after
# a long delay (e.g. ~31s for the Schneider EKO07259, ~76s for the WDE002497).
FIRST_BLOCK_TIMEOUT = 180


def _image_block_size_for_manufacturer(
    manufacturer_code: int, requested_size: int
) -> int:
    if manufacturer_code in (4474, 4405):
        # Insta (4474) and Dresden Elektronik (4405) have issues above 40 bytes
        base_size = 40
    elif manufacturer_code == 4129:
        # Legrand (4129) is not capped
        base_size = requested_size
    else:
        # Cap everything else
        base_size = 50

    return min(base_size, requested_size)


class OTAManager:
    """Class to manage OTA updates for a device."""

    def __init__(
        self,
        device: ZigbeeDevice,
        image: OtaImageWithMetadata,
        progress_callback=None,
        force: bool = False,
    ) -> None:
        self.device = device
        self.ota_cluster = device.find_cluster(
            cluster_id=Ota.cluster_id, cluster_type=ClusterType.Client
        )

        self.image = image
        self._image_data = image.firmware.serialize()

        # A new update replaces the image the device may still be finishing
        self.ota_cluster.last_transferred_image = None
        self._transferred = False
        self._rejected = False
        self.progress_callback = progress_callback
        self.force = force

        self._upgrade_end_future = asyncio.get_running_loop().create_future()
        self._stall_timer = zigpy.datastructures.ReschedulableTimeout(
            self._stall_callback
        )

        # The image notify is only a hint, the device drives the actual OTA process
        self._notify_task: asyncio.Task[None] | None = None
        self._device_responded = False
        self._last_block_requested = False
        self._block_requested = False
        self._first_block_timeout_armed = False

        # Whether the device asked us about this image, or only about other images
        self._image_requested = False
        self._other_image_queried = False

        # Only the most recent image page request is served
        self._page_task: asyncio.Task[None] | None = None

        # Fast polling only speeds the update up, see `begin_fast_polling`
        self._fast_poll_task: asyncio.Task[None] | None = None

        self.stack = contextlib.ExitStack()

    def __enter__(self) -> Self:
        self.stack.enter_context(
            self.device._application.callback_for_response(
                src=self.device,
                filters=[
                    Ota.ServerCommandDefs.query_next_image.schema(),
                ],
                callback=self._image_query_req,
            )
        )

        self.stack.enter_context(
            self.device._application.callback_for_response(
                src=self.device,
                filters=[
                    Ota.ServerCommandDefs.image_block.schema(),
                ],
                callback=self._image_block_req,
            )
        )

        self.stack.enter_context(
            self.device._application.callback_for_response(
                src=self.device,
                filters=[
                    Ota.ServerCommandDefs.image_page.schema(),
                ],
                callback=self._image_page_req,
            )
        )

        self.stack.enter_context(
            self.device._application.callback_for_response(
                src=self.device,
                filters=[
                    Ota.ServerCommandDefs.upgrade_end.schema(),
                ],
                callback=self._upgrade_end,
            )
        )

        return self

    def __exit__(self, *exc_details) -> None:
        self.stack.close()
        self._cancel_page()

        # Let the OTA cluster answer the device's Upgrade End Request for this image if
        # it arrives after the update has ended
        if self._transferred and not self._rejected:
            header = self.image.firmware.header
            self.ota_cluster.last_transferred_image = (
                header.manufacturer_id,
                header.image_type,
                header.file_version,
            )

    def _stall_callback(self) -> None:
        """Handle the stall timer expiring."""
        if self._other_image_queried and not self._image_requested:
            # The device only ever asked for its other images, not for this one
            self._finish(foundation.Status.NO_IMAGE_AVAILABLE)
        else:
            self._finish(foundation.Status.TIMEOUT)

    def _finish(self, status: foundation.Status) -> None:
        """Finish the OTA process."""
        self._stall_timer.cancel()
        self._cancel_notify()
        self._cancel_page()

        if not self._upgrade_end_future.done():
            self._upgrade_end_future.set_result(status)

    def _cancel_notify(self) -> None:
        """Stop sending the image notify, it is no longer needed."""
        if self._notify_task is not None:
            self._notify_task.cancel()

    def _cancel_page(self) -> None:
        """Stop sending the blocks of the current image page."""
        if self._page_task is not None:
            self._page_task.cancel()

    def _on_device_request(self, *, other_image: bool = False) -> None:
        """Handle the device sending us an OTA request."""
        if other_image:
            # This is not an answer to our Image Notify, so keep it going and wait
            self._other_image_queried = True
            return

        self._image_requested = True

        if self._device_responded:
            return

        self._device_responded = True

        # A pending image notify or fast poll request would delay our responses to the
        # device: they hold the device's request slot until they complete or time out
        self._cancel_notify()

        if self._fast_poll_task is not None:
            self._fast_poll_task.cancel()

        # Make sure the OTA cannot stall forever once the device has started talking to
        # us. Only the first request does this, so it can never shorten a longer timeout
        # set by the handlers (e.g. for the final block).
        if not self._upgrade_end_future.done():
            self._stall_timer.reschedule(MAX_TIME_WITHOUT_PROGRESS)

    def _on_block_request(self) -> None:
        """Handle the device requesting its first block."""
        if self._block_requested:
            return

        self._block_requested = True

        # The transfer has started, so we no longer need to wait for the first block
        if not self._upgrade_end_future.done():
            self._stall_timer.reschedule(MAX_TIME_WITHOUT_PROGRESS)

    async def _image_query_req(
        self, hdr: foundation.ZCLHeader, command: QueryNextImageCommand
    ) -> None:
        """Handle image query request."""
        # Devices with several firmware images (e.g. one per chip) query for each of
        # them. A query for another image is not about this update, so don't end it.
        other_image = not self.force and (
            command.manufacturer_code != self.image._manufacturer_id
            or command.image_type != self.image._image_type
        )

        self._on_device_request(other_image=other_image)

        if other_image:
            self.device.debug(
                "OTA ignoring query for another image (manufacturer 0x%04X, type"
                " 0x%04X) during the update",
                command.manufacturer_code,
                command.image_type,
            )
            try:
                await self.ota_cluster.query_next_image_response(
                    status=foundation.Status.NO_IMAGE_AVAILABLE, tsn=hdr.tsn
                )
            except Exception as ex:  # noqa: BLE001
                self.device.debug("OTA query_next_image handler exception", exc_info=ex)

            return

        # If we try to send a device an old image (e.g. cache issue), don't bother
        if not self.force and (
            not self.image.check_compatibility(self.device, command)
            or not self.image.check_version(command.current_file_version)
        ):
            status = foundation.Status.NO_IMAGE_AVAILABLE
        else:
            status = foundation.Status.SUCCESS

        try:
            await self.ota_cluster.query_next_image_response(
                status=status,
                manufacturer_code=self.image.firmware.header.manufacturer_id,
                image_type=self.image.firmware.header.image_type,
                file_version=self.image.firmware.header.file_version,
                image_size=self.image.firmware.header.image_size,
                tsn=hdr.tsn,
            )
        except Exception as ex:  # noqa: BLE001
            self.device.debug("OTA query_next_image handler exception", exc_info=ex)
            status = foundation.Status.FAILURE

        if status != foundation.Status.SUCCESS:
            self._finish(status)
        elif (
            not self._block_requested
            and not self._first_block_timeout_armed
            and not self._upgrade_end_future.done()
        ):
            # The device may take a while to start the transfer after accepting the
            # image, the shorter timeout applies once it has requested a block. This
            # is only armed once, so repeated queries cannot extend the wait forever.
            self._first_block_timeout_armed = True
            self._stall_timer.reschedule(FIRST_BLOCK_TIMEOUT)

    async def _finish_malformed_image_block_response(self, handler: str, tsn: int):
        """Create an image block response failure."""
        try:
            await self.ota_cluster.image_block_response(
                status=foundation.Status.MALFORMED_COMMAND, tsn=tsn
            )
        except Exception as ex:  # noqa: BLE001
            self.device.debug(
                "OTA %s handler[MALFORMED_COMMAND] exception", handler, exc_info=ex
            )

        self._finish(foundation.Status.MALFORMED_COMMAND)

    def _block_stall_timeout(self) -> float:
        """Return how long the device may take to send its next request."""
        # Once the device has asked for the last block, it may take longer to finish
        if self._last_block_requested:
            return FINAL_BLOCK_TIMEOUT

        return MAX_TIME_WITHOUT_PROGRESS

    def _image_transferred(self) -> None:
        """Remember that the end of the image is being sent to the device."""
        self._transferred = True

    async def _image_block_req(
        self, hdr: foundation.ZCLHeader, command: ImageBlockCommand
    ) -> None:
        """Handle image block request."""
        self._on_device_request()
        self._on_block_request()
        default_image_block_size = _image_block_size_for_manufacturer(
            command.manufacturer_code, command.maximum_data_size
        )
        block = self._image_data[
            command.file_offset : command.file_offset + default_image_block_size
        ]

        if not block:
            await self._finish_malformed_image_block_response(
                "image_block", tsn=hdr.tsn
            )
            return

        # A device may download parts of the image again, only its latest request counts
        self._last_block_requested = command.file_offset + len(block) >= len(
            self._image_data
        )

        # The device may have the last block and verify the image before our send of it
        # succeeds (it is retried, e.g. after a lost acknowledgement) or even if it fails
        if self._last_block_requested:
            self._image_transferred()

        # The device is still downloading, even if our answer to it is delayed (e.g.
        # it is queued behind other requests). Measure the stall from its requests.
        if not self._upgrade_end_future.done():
            self._stall_timer.reschedule(self._block_stall_timeout())

        try:
            async with self.device.application.request_priority(t.PacketPriority.LOW):
                await self.ota_cluster.image_block_response(
                    status=foundation.Status.SUCCESS,
                    manufacturer_code=self.image.firmware.header.manufacturer_id,
                    image_type=self.image.firmware.header.image_type,
                    file_version=self.image.firmware.header.file_version,
                    file_offset=command.file_offset,
                    image_data=block,
                    tsn=hdr.tsn,
                )

            if not self._upgrade_end_future.done():
                self._stall_timer.reschedule(self._block_stall_timeout())

            # Image block requests can sometimes succeed after the device aborts the
            # update. We should not allow the progress callback to be called.
            if (
                self.progress_callback is not None
                and not self._upgrade_end_future.done()
            ):
                self.progress_callback(
                    command.file_offset + len(block), len(self._image_data)
                )
        except Exception as ex:  # noqa: BLE001
            self.device.debug("OTA image_block handler exception", exc_info=ex)

    async def _image_page_req(
        self, hdr: foundation.ZCLHeader, command: ImagePageCommand
    ) -> None:
        """Handle image page request."""
        self._on_device_request()
        self._on_block_request()
        offset = command.file_offset
        max_block_size = _image_block_size_for_manufacturer(
            command.manufacturer_code, command.maximum_data_size
        )
        bytes_remaining = min(
            command.page_size, len(self._image_data) - command.file_offset
        )

        # Blocks of zero bytes would never advance through the page
        if bytes_remaining <= 0 or max_block_size <= 0:
            await self._finish_malformed_image_block_response(
                "image_page_req",
                tsn=hdr.tsn,
            )
            return

        # The device is still downloading, measure the stall from its requests too
        if not self._upgrade_end_future.done():
            self._stall_timer.reschedule(
                MAX_TIME_WITHOUT_PROGRESS + command.response_spacing / 1000
            )

        # A repeated page request (e.g. after a page timeout) replaces the current one
        self._cancel_page()
        self._page_task = asyncio.current_task()

        while bytes_remaining > 0 and not self._upgrade_end_future.done():
            block_size = min(max_block_size, bytes_remaining)
            block = self._image_data[offset : offset + block_size]
            offset += block_size
            bytes_remaining -= block_size

            # As for block requests, the device may get the last block even if this fails
            if offset >= len(self._image_data):
                self._image_transferred()

            try:
                # OTA sometimes is overwhelmingly fast, we should allow higher priority
                # requests to make it through
                async with self.device.application.request_priority(
                    t.PacketPriority.LOW
                ):
                    # Once we have a way to send requests without waiting for replies,
                    # this can be converted to just `self.ota_cluster.image_block_response`.
                    await self.ota_cluster.request(
                        general=False,
                        command_id=Ota.ClientCommandDefs.image_block_response.id,
                        schema=Ota.ClientCommandDefs.image_block_response.schema,
                        expect_reply=False,
                        # Page responses are sent without APS acks (ZCL R8 11.13.7.4)
                        ask_for_ack=False,
                        # kwargs
                        status=foundation.Status.SUCCESS,
                        manufacturer_code=self.image.firmware.header.manufacturer_id,
                        image_type=self.image.firmware.header.image_type,
                        file_version=self.image.firmware.header.file_version,
                        file_offset=offset - block_size,
                        image_data=block,
                    )

                if self._upgrade_end_future.done():
                    return

                if offset < len(self._image_data):
                    # We wait for the response spacing before sending the next block
                    self._stall_timer.reschedule(
                        MAX_TIME_WITHOUT_PROGRESS + command.response_spacing / 1000
                    )
                else:
                    self._stall_timer.reschedule(FINAL_BLOCK_TIMEOUT)

                if (
                    self.progress_callback is not None
                    and not self._upgrade_end_future.done()
                ):
                    self.progress_callback(
                        offset - block_size + len(block), len(self._image_data)
                    )
            except Exception as ex:  # noqa: BLE001
                self.device.debug("OTA image_page handler exception", exc_info=ex)
                return

            # Delay according to what the device asks
            await asyncio.sleep(command.response_spacing / 1000)

    async def _upgrade_end(
        self, hdr: foundation.ZCLHeader, command: foundation.CommandSchema
    ) -> None:
        """Handle upgrade end request."""
        self._on_device_request()

        if command.status != foundation.Status.SUCCESS:
            # The device will not apply this image
            self._rejected = True

            # A failed upgrade gets a successful Default Response, never an Upgrade End
            # Response telling the device when to upgrade (ZCL R8 11.13.9.4)
            if not hdr.frame_control.disable_default_response:
                try:
                    await self.ota_cluster.general_command(
                        foundation.GeneralCommand.Default_Response,
                        hdr.command_id,
                        foundation.Status.SUCCESS,
                        tsn=hdr.tsn,
                    )
                except Exception as ex:  # noqa: BLE001
                    self.device.debug(
                        "OTA upgrade_end default response exception", exc_info=ex
                    )

            self._finish(command.status)
            return

        try:
            await self.ota_cluster.upgrade_end_response(
                manufacturer_code=self.image.firmware.header.manufacturer_id,
                image_type=self.image.firmware.header.image_type,
                file_version=self.image.firmware.header.file_version,
                current_time=0x00000000,
                upgrade_time=0x00000000,
                tsn=hdr.tsn,
            )

            self._finish(command.status)
        except Exception as ex:  # noqa: BLE001
            self.device.debug("OTA upgrade_end handler exception", exc_info=ex)
            self._finish(foundation.Status.FAILURE)

    async def _send_image_notify(self) -> None:
        """Send the image notify command."""
        try:
            await self.ota_cluster.image_notify(
                payload_type=(
                    self.ota_cluster.ImageNotifyCommand.PayloadType.QueryJitter
                ),
                query_jitter=100,
            )
        except Exception as ex:  # noqa: BLE001
            # Sleepy end devices often cannot receive unsolicited commands. Image notify
            # is optional and the device can still query for the image on its own.
            self.device.debug("OTA image_notify handler exception", exc_info=ex)
            self.device.info(
                "OTA image notify could not be delivered, waiting %ss for the device to"
                " request the image. Battery-powered devices may need to be woken up.",
                MAX_TIME_WITHOUT_PROGRESS,
            )

    async def begin_fast_polling(self, stack: contextlib.AsyncExitStack) -> None:
        """Ask the device to poll faster for the rest of the update.

        This only speeds up the transfer. The device can still request the image on its
        own if it cannot be reached right now, and once it does, it is awake and we stop
        asking so that our responses are not held up.
        """
        self._fast_poll_task = asyncio.create_task(
            stack.enter_async_context(self.device.fast_poll_mode())
        )

        try:
            # The device can send a request before fast polling is set up, which
            # cancels the task. We do not want to cancel ourselves here.
            await asyncio.wait([self._fast_poll_task])
        finally:
            self._fast_poll_task.cancel()

        if self._fast_poll_task.cancelled():
            self.device.debug("OTA started by the device, not waiting for fast polling")
            return

        exc = self._fast_poll_task.exception()

        if isinstance(exc, (TimeoutError, zigpy.exceptions.DeliveryError)):
            self.device.info(
                "OTA could not ask the device to poll faster, continuing: %r", exc
            )
        elif exc is not None:
            raise exc

    async def notify(self) -> None:
        """Notify device of new image."""
        # The device is already talking to us, there is nothing to notify it about
        if self._device_responded:
            return

        self._notify_task = asyncio.create_task(self._send_image_notify())

        try:
            # The device can respond before sending the notify completes, in which case
            # the notify is cancelled. We do not want to cancel ourselves here.
            await asyncio.wait([self._notify_task])
        finally:
            self._notify_task.cancel()

        # Once the device has responded, the request handlers manage the stall timer
        if not self._device_responded and not self._upgrade_end_future.done():
            self._stall_timer.reschedule(MAX_TIME_WITHOUT_PROGRESS)

    async def wait(self) -> foundation.Status:
        """Wait for upgrade end response."""
        return await self._upgrade_end_future


async def update_firmware(
    device: ZigbeeDevice,
    image: OtaImageWithMetadata,
    progress_callback: Callable[[int, int, float], None] | None = None,
    force: bool = False,
) -> foundation.Status:
    """Update the firmware on a Zigbee device."""
    # Fetch firmware if not already downloaded (deferred download for trusted providers)
    if image.firmware is None:
        try:
            async with asyncio_timeout(zigpy.ota.OTA_FETCH_TIMEOUT):
                image = await image.fetch()
        except TimeoutError as exc:
            raise zigpy.exceptions.OtaImageDownloadError(
                "Timed out downloading the firmware image"
            ) from exc
        except Exception as exc:
            raise zigpy.exceptions.OtaImageDownloadError(
                f"Failed to download the firmware image: {str(exc) or repr(exc)}"
            ) from exc

    if force:
        # Force it to send the image even if it's the same version
        image = image.replace(
            metadata=image.metadata.replace(file_version=0xFFFFFFFF - 1),
            firmware=image.firmware.replace(
                header=image.firmware.header.replace(file_version=0xFFFFFFFF - 1)
            ),
        )

    def progress(current: int, total: int):
        progress = (100 * current) / total
        device.info(
            "OTA upgrade progress: (%d / %d): %0.4f%%",
            current,
            total,
            progress,
        )
        if progress_callback is not None:
            progress_callback(current, total, progress)

    # Listen for the device's OTA requests before preparing it: a sleepy device is
    # often woken up to start the update and may ask for the image right away
    with OTAManager(device, image, progress_callback=progress, force=force) as ota:
        async with contextlib.AsyncExitStack() as stack:
            # Ask the device to start fast polling before we send the OTA image
            await ota.begin_fast_polling(stack)
            await ota.notify()
            return await ota.wait()
