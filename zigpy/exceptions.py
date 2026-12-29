from __future__ import annotations

import typing

if typing.TYPE_CHECKING:
    import zigpy.backups
    from zigpy.zcl import foundation


class ZigbeeException(Exception):
    """Base exception class"""


class ResponseError(ZigbeeException):
    """A response was received but cannot be used"""


class ParsingError(ResponseError):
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


class SendError(DeliveryError):
    """Message could not be enqueued."""


class InvalidResponse(ResponseError):
    """A ZDO or ZCL response has an unsuccessful status code"""


class OtaImageDownloadError(ZigbeeException):
    """An OTA image could not be downloaded"""


class InvalidDefaultResponse(InvalidResponse):
    """A ZCL default response has an unsuccessful status code"""

    def __init__(
        self, message: str, command_id: int, status: foundation.Status
    ) -> None:
        super().__init__(message)
        self.command_id = command_id
        self.status = status


class UnexpectedDefaultResponse(ResponseError):
    """A successful ZCL default response was received instead of a specific response"""

    def __init__(self, message: str, command_id: int) -> None:
        super().__init__(message)
        self.command_id = command_id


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
