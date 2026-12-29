from __future__ import annotations

import typing

if typing.TYPE_CHECKING:
    from datetime import timedelta

    import zigpy.backups


class ZigbeeException(Exception):
    """Base exception class"""


class ParsingError(ZigbeeException):
    """Failed to parse a frame"""


class ControllerException(ZigbeeException):
    """Application controller failed in some way."""


class CannotWriteNetworkSettings(ZigbeeException):
    """The provided network settings cannot be written due to a radio limitation."""


class DestructiveWriteNetworkSettings(ZigbeeException):
    """The provided network settings will be written but in a destructive manner."""


class APIException(ZigbeeException):
    """Radio API failed in some way."""


class DeliveryError(ZigbeeException):
    """Message delivery failed in some way"""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class EnqueueError(DeliveryError):
    """The message was never sent"""


class RadioBusyError(EnqueueError):
    """The radio is temporarily out of capacity to send the message"""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        *,
        retry_in: timedelta | None = None,
    ) -> None:
        super().__init__(message, status)
        self.retry_in = retry_in


class BroadcastLimitError(RadioBusyError):
    """The radio cannot send another broadcast yet, unicasts are unaffected"""


class UnicastLimitError(RadioBusyError):
    """The radio has no free unicast slots, broadcasts are unaffected"""


class PayloadTooLongError(EnqueueError):
    """The message is too long to be sent"""


class NoRouteError(EnqueueError):
    """No route to the destination is known and route discovery is not allowed"""


class NetworkDownError(EnqueueError):
    """The radio is not on a network"""


class RadioNotConnectedError(EnqueueError):
    """The radio is not connected"""


class DeliveryFailedError(DeliveryError):
    """The radio sent the message but it was not delivered"""


class RouteDiscoveryFailedError(DeliveryFailedError):
    """Route discovery to the destination failed"""


class ChannelAccessFailureError(DeliveryFailedError):
    """The radio could not access the channel to transmit"""


class MacNoAckError(DeliveryFailedError):
    """The next hop did not acknowledge the frame at the MAC layer"""


class ApsNoAckError(DeliveryFailedError):
    """The destination did not acknowledge the message at the APS layer"""


class TransactionExpiredError(DeliveryFailedError):
    """The sleepy destination did not poll for the message before it expired"""


class SendCancelledError(DeliveryError):
    """The radio cancelled the message, it may or may not have been sent"""


class ConfirmTimeoutError(DeliveryError, TimeoutError):
    """The radio did not report whether the message was delivered"""


class InvalidResponse(ZigbeeException):
    """A ZDO or ZCL response has an unsuccessful status code"""


class OtaImageDownloadError(ZigbeeException):
    """An OTA image could not be downloaded"""


class RadioException(Exception):
    """Base exception class for radio exceptions"""


class TransientConnectionError(RadioException):
    """Connection to the radio failed but will likely succeed in the near future"""


class NetworkNotFormed(RadioException):
    """A network cannot be started because the radio has no stored network info"""


class FormationFailure(RadioException):
    """Network settings could not be written to the radio"""


class NetworkSettingsInconsistent(ZigbeeException):
    """Loaded network settings are different from what is in the database"""

    def __init__(
        self,
        message: str,
        new_state: zigpy.backups.NetworkBackup,
        old_state: zigpy.backups.NetworkBackup,
    ) -> None:
        super().__init__(message)
        self.new_state = new_state
        self.old_state = old_state


class CorruptDatabase(ZigbeeException):
    """The SQLite database is corrupt or otherwise inconsistent"""


class QuirksException(Exception):
    """Base exception class"""


class MultipleQuirksMatchException(QuirksException):
    """Thrown when multiple v2 quirks match a device"""
