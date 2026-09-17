from __future__ import annotations

import collections
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Sequence
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
import enum
import functools
import itertools
import logging
import types
from typing import TYPE_CHECKING, Any, Final, TypeVar, cast
import warnings

from zigpy import util
from zigpy.const import APS_REPLY_TIMEOUT
from zigpy.event import EventBase
from zigpy.exceptions import InvalidDefaultResponse
import zigpy.types as t
from zigpy.typing import UNDEFINED, UndefinedType
from zigpy.zcl import foundation
from zigpy.zcl.foundation import BaseAttributeDefs, BaseCommandDefs, CommandSchema

from .helpers import (
    UNMIGRATED_MANUFACTURER_CODE,
    AttributeCache,
    AttributeCacheLoadResult,
    AttributeCacheRow,
    AttributeCacheRowChange,
    ReportingConfig,
    UnsupportedAttribute,
    _convert_attribute_value,
)

if TYPE_CHECKING:
    from zigpy.endpoint import BaseEndpoint
    from zigpy.ota import OtaImagesResult
    from zigpy.zcl.clusters.general import QueryNextImageCommand


LOGGER = logging.getLogger(__name__)

# Cap on the serialized size of attribute records in a single Write_Attributes or
# Configure_Reporting request. Matches the OTA image-block size we've validated in
# the wild, which stays under the unfragmented Zigbee APS budget even with worst-
# case NWK security and source routing overhead.
MAX_ATTRIBUTE_RECORDS_BYTES = 50

# Cap on the number of attributes per Read_Attributes request. Reads can't use a
# byte budget because the response size depends on the (potentially variable-
# length) attribute values, which aren't known when chunking.
MAX_READ_ATTRIBUTES_PER_REQ = 5

_RecordT = TypeVar("_RecordT")


def _chunk_records_by_size(
    records: Iterable[_RecordT],
    get_size: Callable[[_RecordT], int],
    *,
    max_bytes: int = MAX_ATTRIBUTE_RECORDS_BYTES,
) -> list[list[_RecordT]]:
    """Split records into chunks of at most max_bytes, except oversized records."""
    chunks: list[list[_RecordT]] = []
    chunk_size = 0

    for record in records:
        record_size = get_size(record)

        if record_size > max_bytes:
            # Chunking can't shrink a single record, so send it alone and let the
            # device reject it. `max_bytes + 1` keeps the next record out of this
            # chunk, whatever its size.
            LOGGER.debug(
                "Record exceeds the %d byte request budget (%d bytes), sending it"
                " on its own",
                max_bytes,
                record_size,
            )
            chunks.append([record])
            chunk_size = max_bytes + 1
            continue

        if not chunks or chunk_size + record_size > max_bytes:
            chunks.append([])
            chunk_size = 0

        chunks[-1].append(record)
        chunk_size += record_size

    return chunks


class ClusterType(enum.IntEnum):
    Server = 0
    Client = 1


@dataclass(kw_only=True, frozen=True)
class AttributeReadEvent:
    """Event generated when an attribute has been read."""

    event_type: Final[str] = "attribute_read"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str
    attribute_id: int
    manufacturer_code: int | None
    raw_value: Any
    # Reads answered by quirks from their own cache have no data type
    data_type: foundation.DataTypeId | None
    value: Any | None


@dataclass(kw_only=True, frozen=True)
class AttributeReportedEvent:
    """Event generated when an attribute has been reported."""

    event_type: Final[str] = "attribute_report"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str | None
    attribute_id: int
    manufacturer_code: int | None
    raw_value: Any
    data_type: foundation.DataTypeId
    value: Any


@dataclass(kw_only=True, frozen=True)
class AttributeWrittenEvent:
    """Event generated when an attribute is written."""

    event_type: Final[str] = "attribute_written"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str
    attribute_id: int
    manufacturer_code: int | None
    raw_value: Any
    data_type: foundation.DataTypeId
    value: Any | None
    status: foundation.Status


@dataclass(kw_only=True, frozen=True)
class AttributeUpdatedEvent:
    """Event generated when an attribute has been updated externally (deprecated)."""

    event_type: Final[str] = "attribute_updated"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str | None
    attribute_id: int
    manufacturer_code: int | None
    value: Any


@dataclass(kw_only=True, frozen=True)
class AttributeUnsupportedEvent:
    """Event generated when an attribute is found to be unsupported."""

    event_type: Final[str] = "attribute_unsupported"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str
    attribute_id: int
    manufacturer_code: int | None


@dataclass(kw_only=True, frozen=True)
class AttributeReportingConfiguredEvent:
    """Event generated when attribute reporting is configured."""

    event_type: Final[str] = "attribute_reporting_configured"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str
    attribute_id: int
    manufacturer_code: int | None
    min_interval: int
    max_interval: int
    reportable_change: Any | None


@dataclass(kw_only=True, frozen=True)
class AttributeClearedEvent:
    """Event generated when an attribute is cleared."""

    event_type: Final[str] = "attribute_cleared"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    attribute_name: str
    attribute_id: int
    manufacturer_code: int | None


@dataclass(kw_only=True, frozen=True)
class OtaQueryCacheUpdatedEvent:
    """Event generated when OTA query_next_image fields are cached on a cluster."""

    event_type: Final[str] = "ota_query_cache_updated"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    manufacturer_code: int
    image_type: int
    current_file_version: int
    hardware_version: int | None


@dataclass(kw_only=True, frozen=True)
class OtaImageAvailableEvent:
    """Event generated when OTA image availability has been checked for a device."""

    event_type: Final[str] = "ota_image_available"

    device_ieee: str
    endpoint_id: int | None
    cluster_type: ClusterType
    cluster_id: int
    images_result: OtaImagesResult
    query_cmd: QueryNextImageCommand


@dataclass(kw_only=True, frozen=True)
class OtaQueryCacheClearedEvent:
    """Event generated when OTA query cache is cleared after a successful update."""

    event_type: Final[str] = "ota_query_cache_cleared"

    device_ieee: str
    endpoint_id: int | None


def convert_list_schema(
    schema: Sequence[type], command_id: int, direction: foundation.Direction
) -> type[t.Struct]:
    schema_dict = {}

    for i, param_type in enumerate(schema, start=1):
        name = f"param{i}"
        real_type = next(c for c in param_type.__mro__ if c.__name__ != "Optional")

        if real_type is not param_type:
            name += "?"

        schema_dict[name] = real_type

    temp = foundation.ZCLCommandDef(
        schema=schema_dict,
        direction=direction,
        id=command_id,
        name="schema",
    )

    return temp.with_compiled_schema().schema


class Cluster(util.ListenableMixin, util.CatchingTaskMixin, EventBase):
    """A cluster on an endpoint"""

    class AttributeDefs(BaseAttributeDefs):
        pass

    class ServerCommandDefs(BaseCommandDefs):
        pass

    class ClientCommandDefs(BaseCommandDefs):
        pass

    # Custom clusters for quirks subclass Cluster but should not be stored in any global
    # registries, since they're device-specific and collide with existing clusters.
    _skip_registry: bool = False

    # Most clusters are identified by a single cluster ID
    cluster_id: t.uint16_t = None

    # If set, this manufacturer code will be used for all manufacturer-specific
    # attributes and commands in this cluster.
    manufacturer_id_override: t.uint16_t | UndefinedType | None = UNDEFINED

    # Clusters are accessible by name from their endpoint as an attribute
    ep_attribute: str = None

    # All traffic on this cluster is APS encrypted with the device's link key
    aps_encryption: bool = False

    # Manufacturer specific clusters exist between 0xFC00 and 0xFFFF. This exists solely
    # to remove the need to create 1024 "ManufacturerSpecificCluster" instances.
    cluster_id_range: tuple[t.uint16_t, t.uint16_t] = None

    # Internal cache to speed up attribute finding. Nested layering, keyed by:
    # attr_id, is_manufacturer_specific, manufacturer_code
    _attributes_by_id: dict[
        int,
        dict[
            bool | None,
            dict[int | UndefinedType | None, foundation.ZCLAttributeDef],
        ],
    ] = {}

    # Deprecated: clusters contain attributes and both client and server commands
    attributes: dict[int, foundation.ZCLAttributeDef] = {}
    client_commands: dict[int, foundation.ZCLCommandDef] = {}
    server_commands: dict[int, foundation.ZCLCommandDef] = {}
    attributes_by_name: dict[str, foundation.ZCLAttributeDef] = {}
    commands_by_name: dict[str, foundation.ZCLCommandDef] = {}

    # Internal caches and indices
    _registry: dict = {}
    _registry_range: dict = {}

    def __init_subclass__(cls) -> None:
        if cls.cluster_id is not None:
            cls.cluster_id = t.ClusterId(cls.cluster_id)

        # Compile the old command definitions
        for commands in [cls.server_commands, cls.client_commands]:
            for command_id, command in list(commands.items()):
                if isinstance(command, tuple):
                    # Backwards compatibility with old command tuples
                    name, schema, direction = command
                    command = foundation.ZCLCommandDef(
                        id=command_id,
                        name=name,
                        schema=convert_list_schema(schema, command_id, direction),
                        direction=direction,
                    )

                command = command.replace(id=command_id).with_compiled_schema()
                commands[command.id] = command

        # Compile the old attribute definitions
        for attr_id, attr in list(cls.attributes.items()):
            if isinstance(attr, tuple):
                if len(attr) == 2:
                    attr_name, attr_type = attr
                    attr_manuf_specific = False
                else:
                    attr_name, attr_type, attr_manuf_specific = attr

                attr = foundation.ZCLAttributeDef(
                    id=attr_id,
                    name=attr_name,
                    type=attr_type,
                    is_manufacturer_specific=attr_manuf_specific,
                )
            else:
                attr = attr.replace(id=attr_id)

            cls.attributes[attr.id] = attr.replace(id=attr_id)

        # Create new definitions from old-style definitions authored by this class
        # itself: an MRO-inherited `attributes` dict is keyed purely by attribute ID
        # and cannot represent two same-ID attributes (e.g. a standard and a
        # manufacturer-specific one), so rebuilding from it would drop one of them
        if cls.__dict__.get("attributes") and "AttributeDefs" not in cls.__dict__:
            cls.AttributeDefs = types.new_class(  # type: ignore[misc]
                name="AttributeDefs",
                bases=(BaseAttributeDefs,),
            )

            for attr in cls.attributes.values():
                setattr(cls.AttributeDefs, attr.name, attr)

        if (
            cls.__dict__.get("server_commands")
            and "ServerCommandDefs" not in cls.__dict__
        ):
            cls.ServerCommandDefs = types.new_class(  # type: ignore[misc]
                name="ServerCommandDefs",
                bases=(BaseCommandDefs,),
            )

            for command in cls.server_commands.values():
                setattr(cls.ServerCommandDefs, command.name, command)

        if (
            cls.__dict__.get("client_commands")
            and "ClientCommandDefs" not in cls.__dict__
        ):
            cls.ClientCommandDefs = types.new_class(  # type: ignore[misc]
                name="ClientCommandDefs",
                bases=(BaseCommandDefs,),
            )

            for command in cls.client_commands.values():
                setattr(cls.ClientCommandDefs, command.name, command)

        # Check the old definitions for duplicates
        for old_defs in [cls.attributes, cls.server_commands, cls.client_commands]:
            counts = collections.Counter(d.name for d in old_defs.values())

            if len(counts) != sum(counts.values()):
                duplicates = [n for n, c in counts.items() if c > 1]
                raise TypeError(f"Duplicate definitions exist for {duplicates}")

        # Populate the `name` and `manufacturer_code` attribute of every definition
        for defs in (cls.ServerCommandDefs, cls.ClientCommandDefs, cls.AttributeDefs):
            for name in dir(defs):
                if name.startswith("_") or name.endswith("_"):
                    continue

                definition = getattr(defs, name)

                if isinstance(definition, foundation.ZCLCommandDef):
                    direction = (
                        foundation.Direction.Client_to_Server
                        if defs is cls.ClientCommandDefs
                        else foundation.Direction.Server_to_Client
                    )

                    if (
                        definition.direction is not None
                        and definition.direction != direction
                    ):
                        warnings.warn(
                            f"Command {definition.name!r} has an incorrect direction, please remove the `direction` kwarg",
                            DeprecationWarning,
                            stacklevel=2,
                        )
                        LOGGER.warning(
                            "Command %r has an incorrect direction, please remove the `direction` kwarg",
                            definition.name,
                            stacklevel=2,
                        )

                    object.__setattr__(definition, "direction", direction)

                if isinstance(
                    definition,
                    foundation.ZCLCommandDef | foundation.ZCLAttributeDef,
                ):
                    if definition.name is None:
                        object.__setattr__(definition, "name", name)
                    elif definition.name != name:
                        raise TypeError(
                            f"Definition name {definition.name!r} does not match"
                            f" attribute name {name!r}"
                        )

        # Compile the schemas
        for defs in (cls.ServerCommandDefs, cls.ClientCommandDefs):
            for name in dir(defs):
                definition = getattr(defs, name)

                if isinstance(definition, foundation.ZCLCommandDef):
                    setattr(defs, definition.name, definition.with_compiled_schema())

        # Create a way to look up attributes (with manufacturer_code) internally
        cls._attributes_by_id = {}

        for attr_def in cls.AttributeDefs:
            if attr_def.id not in cls._attributes_by_id:
                cls._attributes_by_id[attr_def.id] = {True: {}, False: {}, None: {}}

            is_manuf = attr_def.is_manufacturer_specific
            cls._attributes_by_id[attr_def.id][is_manuf][attr_def.manufacturer_code] = (
                attr_def
            )

        # Recreate the old structures using the new-style definitions
        cls.attributes = {attr.id: attr for attr in cls.AttributeDefs}
        cls.client_commands = {cmd.id: cmd for cmd in cls.ClientCommandDefs}
        cls.server_commands = {cmd.id: cmd for cmd in cls.ServerCommandDefs}
        cls.attributes_by_name = {attr.name: attr for attr in cls.AttributeDefs}

        all_cmds: Iterable[foundation.ZCLCommandDef] = itertools.chain(
            cls.ClientCommandDefs, cls.ServerCommandDefs
        )
        cls.commands_by_name = {cmd.name: cmd for cmd in all_cmds}

        if cls._skip_registry:
            return

        if cls.cluster_id is not None:
            cls._registry[cls.cluster_id] = cls

        if cls.cluster_id_range is not None:
            cls._registry_range[cls.cluster_id_range] = cls

    def __init__(self, endpoint: BaseEndpoint, is_server: bool = True) -> None:
        super().__init__()
        self._endpoint: BaseEndpoint = endpoint
        self._type: ClusterType = (
            ClusterType.Server if is_server else ClusterType.Client
        )

        # We proxy `_attr_cache` because custom quirks can overwrite it with a dict
        self._attr_cache_internal: AttributeCache = AttributeCache(self)

        # Register event handlers for cache side effects, allowing quirks to
        # override emit() or the handler to prevent cache modifications.
        self.on_event(
            AttributeUnsupportedEvent.event_type, self._on_attribute_unsupported
        )

        # Attribute IDs (and their manufacturer codes) that are currently being passed
        # through a quirk's `_update_attribute`, see `_quirk_attribute_update`
        self._quirk_attribute_updates: dict[int, int | None] = {}

    @property
    def _attr_cache(self) -> AttributeCache:
        """Attribute cache accessor."""
        return self._attr_cache_internal

    @_attr_cache.setter
    def _attr_cache(self, new_value: dict[str, Any]) -> None:
        """Deprecated accessor to update the attribute cache directly."""
        LOGGER.warning(
            "Updating the attribute cache directly is deprecated and will stop working"
            " in the near future. Please contribute your custom quirk to"
            " https://github.com/zigpy/zha-device-handlers/ or update your code.",
            stacklevel=2,
        )

        for key, value in new_value.items():
            self._update_attribute(key, value)

    @contextlib.contextmanager
    def _quirk_attribute_update(
        self, attrid: int, manufacturer_code: int | None
    ) -> Generator[None, None, None]:
        """Track a reported or read attribute passing through `_update_attribute`.

        While active, `_update_attribute` calls with this attribute ID on this cluster
        do not emit an `AttributeUpdatedEvent` (the caller emits the appropriate event
        instead) and resolve the attribute definition with the manufacturer code, so
        that manufacturer-specific attributes with conflicting IDs are stored
        correctly. Other attributes, clusters, and cluster instances updated by the
        quirk are unaffected.

        This state is intentionally kept on the cluster instance instead of in a
        context variable: tasks and timers started by a quirk inherit context
        variables, which would apply the above to unrelated updates performed later.
        """
        previous = self._quirk_attribute_updates.get(attrid, UNDEFINED)
        self._quirk_attribute_updates[attrid] = manufacturer_code

        try:
            yield
        finally:
            if previous is UNDEFINED:
                del self._quirk_attribute_updates[attrid]
            else:
                self._quirk_attribute_updates[attrid] = previous

    def _legacy_apply_quirk_attribute_update(
        self,
        attr_def: foundation.ZCLAttributeDef,
        value: Any,
        type_value: foundation.TypeValue,
    ) -> Any | None:
        """Update an attribute and return the cached value (possibly transformed).

        Returns None if the quirk swallowed the attribute (no super() call).
        """
        manufacturer_code = self._get_effective_manufacturer_code(attr_def)

        with self._quirk_attribute_update(attr_def.id, manufacturer_code):
            self._update_attribute(attr_def.id, value)

        try:
            cached_value = self._attr_cache.get_value(attr_def)
        except KeyError:
            # Quirk swallowed the attribute
            return None

        # Only a value that the quirk did not transform is cached as it was received.
        # Reads answered by quirks from their own cache were never on the wire.
        if type_value.type is not None and cached_value == value:
            self._attr_cache.set_value(attr_def, value, type_value=type_value)

        return cached_value

    @classmethod
    def find_attributes(
        cls,
        name_or_id: int | str | foundation.ZCLAttributeDef,
        *,
        manufacturer_code: int | UndefinedType | None = UNDEFINED,
    ) -> list[foundation.ZCLAttributeDef]:
        if isinstance(name_or_id, foundation.ZCLAttributeDef):
            return [cls.attributes_by_name[name_or_id.name]]
        elif isinstance(name_or_id, str):
            return [cls.attributes_by_name[name_or_id]]
        elif isinstance(name_or_id, int):
            candidates = cls._attributes_by_id[name_or_id]
            manuf_specific = candidates[True]
            non_manuf_specific = candidates[False]
            maybe_manuf_specific = candidates[None]

            if manufacturer_code is not UNDEFINED:
                results = []

                if manufacturer_code is None:
                    # Explicitly no manufacturer code
                    if None in non_manuf_specific:
                        results.append(non_manuf_specific[None])
                    if UNDEFINED in non_manuf_specific:
                        results.append(non_manuf_specific[UNDEFINED])
                    if UNDEFINED in maybe_manuf_specific:
                        results.append(maybe_manuf_specific[UNDEFINED])
                else:
                    # Try exact manufacturer-specific match
                    if manufacturer_code in manuf_specific:
                        results.append(manuf_specific[manufacturer_code])

                    # Try manufacturer-specific without explicit code (deprecation)
                    if UNDEFINED in manuf_specific:
                        results.append(manuf_specific[UNDEFINED])

                if not results:
                    raise KeyError(manufacturer_code)

                return results

            # No manufacturer code filter: return all candidates
            return (
                list(manuf_specific.values())
                + list(non_manuf_specific.values())
                + list(maybe_manuf_specific.values())
            )
        else:
            raise TypeError(  # noqa: TRY004
                f"Attribute must be a definition, string, or integer,"
                f" not {name_or_id!r} ({type(name_or_id)!r})"
            )

    @classmethod
    def find_attribute(
        cls,
        name_or_id: int | str | foundation.ZCLAttributeDef,
        *,
        manufacturer_code: int | UndefinedType | None = UNDEFINED,
    ) -> foundation.ZCLAttributeDef:
        all_candidates = cls.find_attributes(
            name_or_id, manufacturer_code=manufacturer_code
        )

        # Non-integer lookups always return a single result
        if not isinstance(name_or_id, int):
            return all_candidates[0]

        if manufacturer_code is not UNDEFINED:
            # Emit deprecation warning for manufacturer-specific attrs without
            # an explicit manufacturer_code
            if (
                manufacturer_code is not None
                and all_candidates[0].manufacturer_code is UNDEFINED
                and all_candidates[0].is_manufacturer_specific is True
            ):
                warnings.warn(
                    f"Attribute {all_candidates[0].name!r} has"
                    f" `is_manufacturer_specific` without an explicit"
                    f" `manufacturer_code`. Please set"
                    f" `manufacturer_code=0x{manufacturer_code:04X}`.",
                    DeprecationWarning,
                    stacklevel=2,
                )

            return all_candidates[0]

        if len(all_candidates) > 1:
            candidates = cls._attributes_by_id[name_or_id]
            raise KeyError(
                f"Multiple definitions exist for attribute ID {name_or_id:#06x},"
                f" please specify a manufacturer code: {candidates!r}"
            )

        return all_candidates[0]

    def is_attribute_unsupported(
        self, attr: int | str | foundation.ZCLAttributeDef
    ) -> bool:
        """Return whether an attribute is unsupported."""
        attr_def = self.find_attribute(attr)
        return self._attr_cache.is_unsupported(attr_def)

    @classmethod
    def from_id(
        cls, endpoint: BaseEndpoint, cluster_id: int, is_server: bool = True
    ) -> Cluster:
        cluster_id = t.ClusterId(cluster_id)

        if cluster_id in cls._registry:
            return cls._registry[cluster_id](endpoint, is_server)

        for (start, end), cluster in cls._registry_range.items():
            if start <= cluster_id <= end:
                cluster = cluster(endpoint, is_server)
                cluster.cluster_id = cluster_id
                return cluster

        LOGGER.debug("Unknown cluster 0x%04X", cluster_id)

        cluster = cls(endpoint, is_server)
        cluster.cluster_id = cluster_id
        return cluster

    def deserialize(
        self, data: bytes
    ) -> tuple[foundation.ZCLHeader, CommandSchema | bytes]:
        self.debug("Received ZCL frame: %r", data.hex(" "))

        hdr, data = foundation.ZCLHeader.deserialize(data)
        self.debug("Decoded ZCL frame header: %r", hdr)

        if hdr.frame_control.frame_type == foundation.FrameType.CLUSTER_COMMAND:
            # Cluster command
            if hdr.direction == foundation.Direction.Server_to_Client:
                commands = self.client_commands
            else:
                commands = self.server_commands

            if hdr.command_id not in commands:
                self.debug(
                    "Unknown cluster command %s %r", hdr.command_id, data.hex(" ")
                )
                return hdr, data

            command = commands[hdr.command_id]
        else:
            # General command
            if hdr.command_id not in foundation.GENERAL_COMMANDS:
                self.debug(
                    "Unknown foundation command %s %r", hdr.command_id, data.hex(" ")
                )
                return hdr, data

            command_id = foundation.GeneralCommand(hdr.command_id)
            command = foundation.GENERAL_COMMANDS[command_id]

        response, data = command.schema.deserialize(data)

        self.debug("Decoded ZCL frame: %s:%r", type(self).__name__, response)

        if data:
            self.debug("Data remains after deserializing ZCL frame: %r", data.hex(" "))

        return hdr, response

    def _create_request(
        self,
        *,
        general: bool,
        command_id: foundation.GeneralCommand | int,
        schema: type[CommandSchema],
        manufacturer: int | None = None,
        tsn: int | None = None,
        disable_default_response: bool,
        direction: foundation.Direction,
        # Schema args and kwargs
        args: tuple[Any, ...],
        kwargs: Any,
    ) -> tuple[foundation.ZCLHeader, CommandSchema]:
        request = schema(*args, **kwargs)
        request.serialize()  # Throw an error before generating a new TSN

        if tsn is None:
            tsn = self._endpoint.device.get_sequence()

        frame_control = foundation.FrameControl(
            frame_type=(
                foundation.FrameType.GLOBAL_COMMAND
                if general
                else foundation.FrameType.CLUSTER_COMMAND
            ),
            is_manufacturer_specific=(manufacturer is not None),
            direction=direction,
            disable_default_response=disable_default_response,
            reserved=0b000,
        )

        hdr = foundation.ZCLHeader(
            frame_control=frame_control,
            manufacturer=manufacturer,
            tsn=tsn,
            command_id=command_id,
        )

        return hdr, request

    async def request(
        self,
        general: bool,
        command_id: foundation.GeneralCommand | int | t.uint8_t,
        schema: type[t.Struct],
        *args,
        manufacturer: int | t.uint16_t | None = None,
        expect_reply: bool = True,
        use_ieee: bool = False,
        ask_for_ack: bool | None = None,
        disable_default_response: bool | None = None,
        priority: int | None = None,
        tsn: int | t.uint8_t | None = None,
        timeout=APS_REPLY_TIMEOUT,
        retries: int | None = None,
        retry_delay: float | None = None,
        **kwargs,
    ):
        if disable_default_response is None:
            disable_default_response = self.is_client

        hdr, request = self._create_request(
            general=general,
            command_id=command_id,
            schema=schema,
            manufacturer=manufacturer,
            tsn=tsn,
            disable_default_response=disable_default_response,
            direction=(
                foundation.Direction.Server_to_Client
                if self.is_client
                else foundation.Direction.Client_to_Server
            ),
            args=args,
            kwargs=kwargs,
        )

        self.debug("Sending request header: %r", hdr)
        self.debug("Sending request: %r", request)
        data = hdr.serialize() + request.serialize()

        return await self._endpoint.request(
            cluster=self.cluster_id,
            sequence=hdr.tsn,
            data=data,
            command_id=hdr.command_id,
            timeout=timeout,
            expect_reply=expect_reply,
            use_ieee=use_ieee,
            ask_for_ack=ask_for_ack,
            priority=priority,
            retries=retries,
            retry_delay=retry_delay,
            aps_encryption=self.aps_encryption,
        )

    async def reply(
        self,
        general: bool,
        command_id: foundation.GeneralCommand | int | t.uint8_t,
        schema: type[t.Struct],
        *args,
        manufacturer: int | t.uint16_t | None = None,
        tsn: int | t.uint8_t | None = None,
        timeout=APS_REPLY_TIMEOUT,
        expect_reply: bool = False,
        use_ieee: bool = False,
        ask_for_ack: bool | None = None,
        disable_default_response: bool | None = None,
        priority: int | None = None,
        retries: int | None = None,
        retry_delay: float | None = None,
        **kwargs,
    ) -> None:
        if disable_default_response is None:
            disable_default_response = True

        hdr, request = self._create_request(
            general=general,
            command_id=command_id,
            schema=schema,
            manufacturer=manufacturer,
            tsn=tsn,
            disable_default_response=disable_default_response,
            direction=(
                foundation.Direction.Server_to_Client
                if self.is_client
                else foundation.Direction.Client_to_Server
            ),
            args=args,
            kwargs=kwargs,
        )

        self.debug("Sending reply header: %r", hdr)
        self.debug("Sending reply: %r", request)
        data = hdr.serialize() + request.serialize()

        return await self._endpoint.reply(
            cluster=self.cluster_id,
            sequence=hdr.tsn,
            data=data,
            command_id=hdr.command_id,
            timeout=timeout,
            expect_reply=expect_reply,
            use_ieee=use_ieee,
            ask_for_ack=ask_for_ack,
            priority=priority,
            retries=retries,
            retry_delay=retry_delay,
            aps_encryption=self.aps_encryption,
        )

    def handle_message(
        self,
        hdr: foundation.ZCLHeader,
        args: list[Any],
    ) -> None:
        self.debug(
            "Received command 0x%02X (TSN %d): %s", hdr.command_id, hdr.tsn, args
        )
        if hdr.frame_control.is_cluster:
            self.handle_cluster_request(hdr, args)
            self.listener_event("cluster_command", hdr.tsn, hdr.command_id, args)
            return
        self.listener_event("general_command", hdr, args)
        self.handle_cluster_general_request(hdr, args)

    def handle_cluster_request(
        self,
        hdr: foundation.ZCLHeader,
        args: list[Any],
        *,
        # This parameter is unused and kept only for backwards compatibility
        dst_addressing: t.AddrMode | None = None,
    ):
        self.debug(
            "No explicit handler for cluster command 0x%02x: %s",
            hdr.command_id,
            args,
        )

        if not hdr.frame_control.disable_default_response:
            self.send_default_rsp(
                hdr,
                foundation.Status.SUCCESS,
            )

    def _handle_read_attributes(
        self, attribute_ids: list[int], *handler_args: Any
    ) -> list[foundation.ReadAttributeRecord]:
        """Read attributes via `handle_read_attribute_*`, forwarding extra arguments."""
        records = []

        for attrid in attribute_ids:
            record = foundation.ReadAttributeRecord(attrid=attrid)
            records.append(record)

            try:
                attr_def = self.find_attribute(attrid)
            except KeyError:
                record.status = foundation.Status.UNSUPPORTED_ATTRIBUTE
                continue

            attr_read_func = getattr(
                self, f"handle_read_attribute_{attr_def.name}", None
            )

            if attr_read_func is None:
                record.status = foundation.Status.UNSUPPORTED_ATTRIBUTE
                continue

            record.status = foundation.Status.SUCCESS
            record.value = foundation.TypeValue(
                type=attr_def.zcl_type,
                value=attr_read_func(*handler_args),
            )

        return records

    def handle_cluster_general_request(
        self,
        hdr: foundation.ZCLHeader,
        args: list,
        *,
        # This parameter is unused and kept only for backwards compatibility
        dst_addressing: t.AddrMode | None = None,
    ) -> None:
        if hdr.command_id == foundation.GeneralCommand.Read_Attributes:
            records = self._handle_read_attributes(args.attribute_ids)
            # We do not emit a default response here because a ReadAttributesResponse is
            # sent instead
            self.create_catching_task(self.read_attributes_rsp(records, tsn=hdr.tsn))
            return

        if hdr.command_id == foundation.GeneralCommand.Report_Attributes:
            for attr in args.attribute_reports:
                try:
                    attr_def = self.find_attribute(
                        attr.attrid, manufacturer_code=hdr.manufacturer
                    )
                except KeyError:
                    attr_def = None

                if attr_def is None:
                    value = attr.value.value
                    # Unknown attribute, update and emit reported event
                    with self._quirk_attribute_update(attr.attrid, hdr.manufacturer):
                        self._update_attribute(attr.attrid, value)

                    self.emit(
                        AttributeReportedEvent.event_type,
                        AttributeReportedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=None,
                            attribute_id=attr.attrid,
                            manufacturer_code=hdr.manufacturer,
                            raw_value=attr.value.value,
                            data_type=attr.value.type,
                            value=value,
                        ),
                    )
                    continue

                try:
                    value = _convert_attribute_value(attr_def, attr.value)
                except (ValueError, TypeError):
                    self.warning(
                        "Dropping reported value %r of attribute %s: it does not fit"
                        " type %s",
                        attr.value,
                        attr_def.name,
                        attr_def.type,
                        exc_info=True,
                    )
                    continue

                cached_value = self._legacy_apply_quirk_attribute_update(
                    attr_def, value, attr.value
                )

                if cached_value is None:
                    # Quirk swallowed the attribute
                    continue
                elif cached_value != value:
                    # Quirk transformed the value, emit AttributeUpdatedEvent
                    self.emit(
                        AttributeUpdatedEvent.event_type,
                        AttributeUpdatedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=hdr.manufacturer,
                            value=cached_value,
                        ),
                    )
                else:
                    # Value unchanged, emit AttributeReportedEvent
                    self.emit(
                        AttributeReportedEvent.event_type,
                        AttributeReportedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr.attrid,
                            manufacturer_code=hdr.manufacturer,
                            raw_value=attr.value.value,
                            data_type=attr.value.type,
                            value=value,
                        ),
                    )

        # ZCL R8 2.5.12.2: a Default Response is never sent in response to another
        # Default Response
        if (
            hdr.command_id != foundation.GeneralCommand.Default_Response
            and not hdr.frame_control.disable_default_response
        ):
            self.send_default_rsp(
                hdr,
                foundation.Status.SUCCESS,
            )

    async def read_attributes_raw(
        self, attributes: list[int], manufacturer: int | None = None, **kwargs
    ) -> foundation.ReadAttributesResponse | foundation.DefaultResponse:
        result = await self._read_attributes(
            [t.uint16_t(a) for a in attributes], manufacturer=manufacturer, **kwargs
        )

        return cast(
            foundation.ReadAttributesResponse | foundation.DefaultResponse, result
        )

    def _get_effective_manufacturer_code(
        self,
        definition: foundation.ZCLAttributeDef | foundation.ZCLCommandDef,
        manufacturer: int | UndefinedType | None = UNDEFINED,
    ) -> int | None:
        """Get the effective manufacturer code for an attribute or command."""

        # If a command overrides the manufacturer code, it takes priority
        if manufacturer is not UNDEFINED:
            return manufacturer

        # Otherwise, use what the definition has set explicitly
        if definition.manufacturer_code is not UNDEFINED:
            return definition.manufacturer_code

        # Or implicitly
        if definition.is_manufacturer_specific is not None:
            if not definition.is_manufacturer_specific:
                return None

            return (
                self.manufacturer_id_override
                if self.manufacturer_id_override is not UNDEFINED
                else self.endpoint.device.manufacturer_id
            )

        # Finally, fall back to spec-compliant behavior and use a manufacturer code for
        # any commands destined for a manufacturer-specific cluster
        if 0xFC00 <= self.cluster_id <= 0xFFFF:
            return (
                self.manufacturer_id_override
                if self.manufacturer_id_override is not UNDEFINED
                else self.endpoint.device.manufacturer_id
            )

        return None

    def _resolve_unmigrated_manufacturer_code(
        self, attr_id: int
    ) -> int | None | UndefinedType:
        """Try to resolve the manufacturer code of an unmigrated attribute.

        When multiple attribute definitions share an ID, the manufacturer-specific one
        is preferred if there are exactly two candidates (one standard, one
        manufacturer-specific). Otherwise the attribute is considered ambiguous and
        skipped (left unmigrated).
        """
        try:
            attr_defs = self.find_attributes(attr_id)
        except KeyError:
            self.debug("No attribute %r to migrate, skipping", attr_id)
            return UNDEFINED

        manuf_attrs = [
            a for a in attr_defs if self._get_effective_manufacturer_code(a) is not None
        ]

        if len(attr_defs) == 1:
            attr_def = attr_defs[0]
        elif len(attr_defs) == 2 and len(manuf_attrs) == 1:
            # One standard + one manufacturer-specific: prefer manufacturer-specific
            attr_def = manuf_attrs[0]
        else:
            self.debug(
                "No unique attribute %r to migrate, skipping (candidates: %r)",
                attr_id,
                attr_defs,
            )
            return UNDEFINED

        return self._get_effective_manufacturer_code(attr_def)

    def migrate_attribute_cache_row(self, row: AttributeCacheRow, value: Any) -> bool:
        """Migrate the cached value of an attribute this cluster no longer defines.

        Called while the database loads, only for quirked devices and only for rows of
        attribute IDs the cluster does not define. Only the device's store should be
        relied on. Return `True` if the row was migrated, which deletes it.
        """
        return False

    def _defines_attribute_id(self, attr_id: int) -> bool:
        """Whether the cluster defines the attribute ID under any manufacturer code."""
        try:
            self.find_attributes(attr_id)
        except KeyError:
            return False

        return True

    def _migrate_attribute_cache_row(self, row: AttributeCacheRow, value: Any) -> bool:
        try:
            migrated = self.migrate_attribute_cache_row(row, value)
        except Exception:  # noqa: BLE001
            self.warning(
                "Failed to migrate attribute 0x%04X, keeping it",
                row.attr_id,
                exc_info=True,
            )
            return False

        if migrated:
            self.debug("Migrated attribute 0x%04X", row.attr_id)

        return bool(migrated)

    def _load_attribute_cache_row(
        self,
        row: AttributeCacheRow,
        *,
        existing_keys: set[tuple],
        result: AttributeCacheLoadResult,
        migrate: bool = False,
    ) -> tuple[foundation.ZCLAttributeDef, Any] | None:
        """Populate the attribute cache from a database row.

        With `migrate`, a row of an attribute the cluster does not define is offered to
        `migrate_attribute_cache_row` first, and deleted if it is migrated.

        Returns the attribute definition and value, if the row is a known attribute.
        """
        new_row, loaded = self._read_attribute_cache_row(
            row, existing_keys, migrate=migrate
        )

        if new_row != row:
            result.changes.append(AttributeCacheRowChange(old=row, new=new_row))

        return loaded

    def _read_attribute_cache_row(
        self,
        row: AttributeCacheRow,
        existing_keys: set[tuple],
        *,
        migrate: bool,
    ) -> tuple[AttributeCacheRow | None, tuple[foundation.ZCLAttributeDef, Any] | None]:
        manufacturer_code = row.manufacturer_code

        if manufacturer_code == UNMIGRATED_MANUFACTURER_CODE:
            resolved_manufacturer_code = self._resolve_unmigrated_manufacturer_code(
                row.attr_id
            )

            if resolved_manufacturer_code is not UNDEFINED:
                # A row with the resolved code already exists, it populates the cache
                if (
                    row._replace(manufacturer_code=resolved_manufacturer_code).key
                    in existing_keys
                ):
                    return None, None

                manufacturer_code = resolved_manufacturer_code

        new_row = row._replace(manufacturer_code=manufacturer_code)
        last_updated = datetime.fromtimestamp(row.last_updated, UTC)

        try:
            attr_def = self.find_attribute(
                row.attr_id,
                manufacturer_code=(
                    UNDEFINED
                    if manufacturer_code == UNMIGRATED_MANUFACTURER_CODE
                    else manufacturer_code
                ),
            )
        except KeyError:
            self.debug("Unknown attribute %r", row.attr_id)
            attr_def = None

        if row.status != foundation.Status.SUCCESS:
            # Unsupported unknown attributes are dropped
            if attr_def is not None:
                self._attr_cache.mark_unsupported(attr_def)

            return new_row, None

        # A single row that cannot be loaded must not stop the rest from loading
        try:
            value, type_value = self._decode_attribute_cache_value(row, attr_def)
        except Exception as exc:  # noqa: BLE001
            # The definition changed, e.g. by a quirk or a zigpy update
            self.debug(
                "Stored value %r of attribute 0x%04X cannot be loaded, deleting it: %r",
                row.value,
                row.attr_id,
                exc,
            )
            return None, None

        if attr_def is None:
            # An `unk` value can only be decoded with the definition that is gone
            if (
                migrate
                and row.data_type != foundation.DataTypeId.unk
                and not self._defines_attribute_id(row.attr_id)
                and self._migrate_attribute_cache_row(row, value)
            ):
                return None, None

            self._attr_cache.set_legacy_value(
                row.attr_id, value, last_updated=last_updated
            )
            return new_row, None

        self._attr_cache.set_value(
            attr_def, value, type_value=type_value, last_updated=last_updated
        )
        return new_row, (attr_def, value)

    @staticmethod
    def _decode_attribute_cache_value(
        row: AttributeCacheRow, attr_def: foundation.ZCLAttributeDef | None
    ) -> tuple[Any, foundation.TypeValue | None]:
        """Decode a stored value, along with its wire representation if it has one."""
        if row.data_type is None:
            # Untyped values come from quirks and are loaded as-is, except for EUI64
            # values that the old SQLite adapter stored as strings
            if (
                attr_def is not None
                and isinstance(row.value, str)
                and issubclass(attr_def.type, t.EUI64)
            ):
                with contextlib.suppress(ValueError):
                    return attr_def.type.convert(row.value), None

            return row.value, None

        type_value, rest = foundation.TypeValue.deserialize(
            bytes([row.data_type]) + row.value
        )

        if rest:
            raise ValueError(f"Stored value has trailing data: {rest!r}")

        if attr_def is None:
            return type_value.value, type_value

        return _convert_attribute_value(attr_def, type_value), type_value

    async def read_attributes(
        self,
        attributes: list[int | str | foundation.ZCLAttributeDef],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | UndefinedType | None = UNDEFINED,
        *,
        split_requests: bool = True,
        **kwargs,
    ) -> Any:
        """Read attributes from the device.

        Setting ``split_requests`` to ``False`` disables fixed-size chunking, but
        attributes with different manufacturer codes are still read separately.
        Attributes omitted from a response or reported as ``INSUFFICIENT_SPACE`` are
        also re-read individually.
        """
        # Find definition objects for every attribute
        attribute_defs: list[foundation.ZCLAttributeDef] = []

        # And keep track of the original object, for return values
        attribute_map: dict[
            foundation.ZCLAttributeDef, int | str | foundation.ZCLAttributeDef
        ] = {}

        for attribute in attributes:
            # This lookup can fail if we pass an integer attribute ID and two attributes
            # sharing an ID exist
            attr_def = self.find_attribute(attribute, manufacturer_code=manufacturer)
            attribute_defs.append(attr_def)

            if attr_def in attribute_map:
                raise ValueError(
                    f"Cannot read the same attribute twice in the same call: {attr_def}"
                )

            attribute_map[attr_def] = attribute

        # Attribute read commands share a manufacturer code (or lack of one), we need to
        # group heterogeneous reads into separate requests
        reads_by_manuf_code: defaultdict[
            int | None, list[foundation.ZCLAttributeDef]
        ] = defaultdict(list)

        # Pre-fill the success and failure dicts with cached information, if necessary
        success = {}
        failure = {}

        for attr_def in attribute_defs:
            if allow_cache or only_cache:
                try:
                    cached_value = self._attr_cache.get_value(attr_def)
                except KeyError:
                    pass
                except UnsupportedAttribute:
                    failure[attribute_map[attr_def]] = (
                        foundation.Status.UNSUPPORTED_ATTRIBUTE
                    )
                    continue
                else:
                    # If an attribute was in the cache, we do not read it
                    success[attribute_map[attr_def]] = cached_value
                    continue

            # Otherwise, populate the groups of attributes to read
            effective_manuf = self._get_effective_manufacturer_code(attr_def)
            reads_by_manuf_code[effective_manuf].append(attr_def)

        if only_cache:
            LOGGER.debug(
                "Reading only from cache, skipping reads: %s", reads_by_manuf_code
            )
            return success, failure

        # Now, we can perform the reads for each manufacturer code group
        for manufacturer_code, attribute_group in reads_by_manuf_code.items():
            retry_attrs: list[foundation.ZCLAttributeDef] = []

            if split_requests:
                chunks = [
                    attribute_group[i : i + MAX_READ_ATTRIBUTES_PER_REQ]
                    for i in range(0, len(attribute_group), MAX_READ_ATTRIBUTES_PER_REQ)
                ]
            else:
                # Read every attribute in the group with a single request
                chunks = [attribute_group]

            for chunk in chunks:
                try:
                    result = await self.read_attributes_raw(
                        [attr_def.id for attr_def in chunk],
                        manufacturer=manufacturer_code,
                        **kwargs,
                    )
                except InvalidDefaultResponse as exc:
                    # If we get back a default response, all reads in the chunk failed
                    for attr_def in chunk:
                        failure[attribute_map[attr_def]] = exc.status

                    continue

                retry_attrs.extend(
                    self._process_read_attributes_response(
                        result,
                        chunk,
                        attribute_map,
                        manufacturer_code,
                        success,
                        failure,
                        # A single-attribute chunk is already being read in isolation,
                        # so there is nothing to gain from a solo re-read
                        allow_retry=len(chunk) > 1,
                    )
                )

            # Attributes whose records did not fit in the response frame
            # (`INSUFFICIENT_SPACE`) or were omitted from it entirely are re-read one
            # at a time, giving each value the whole frame (ZCL R8 §2.5.2.3). An
            # attribute that still does not fit when read alone is a terminal failure.
            for attr_def in retry_attrs:
                try:
                    result = await self.read_attributes_raw(
                        [attr_def.id],
                        manufacturer=manufacturer_code,
                        **kwargs,
                    )
                except InvalidDefaultResponse as exc:
                    failure[attribute_map[attr_def]] = exc.status
                    continue

                self._process_read_attributes_response(
                    result,
                    [attr_def],
                    attribute_map,
                    manufacturer_code,
                    success,
                    failure,
                    allow_retry=False,
                )

        return success, failure

    def _process_read_attributes_response(
        self,
        result: foundation.ReadAttributesResponse | foundation.DefaultResponse,
        chunk: list[foundation.ZCLAttributeDef],
        attribute_map: dict[
            foundation.ZCLAttributeDef, int | str | foundation.ZCLAttributeDef
        ],
        manufacturer_code: int | None,
        success: dict,
        failure: dict,
        *,
        allow_retry: bool,
    ) -> list[foundation.ZCLAttributeDef]:
        """Process a Read Attributes Response, updating `success`/`failure` in place."""

        # A real device never answers a read with a successful default response. A
        # group request always does (`Group.request` synthesizes one), since nothing
        # replies to a multicast. Either way, no value was read.
        if isinstance(result, foundation.DefaultResponse):
            for attr_def in chunk:
                failure[attribute_map[attr_def]] = foundation.Status.FAILURE

            return []

        # All reads in this chunk used the same manufacturer code
        seen_attr_ids: set[int] = set()

        # The read response should contain only these attributes
        potential_attributes = {attr_def.id: attr_def for attr_def in chunk}
        insufficient_space_attrs: list[foundation.ZCLAttributeDef] = []

        for record in result.status_records:
            attr_def = potential_attributes[record.attrid]
            seen_attr_ids.add(record.attrid)

            if record.status == foundation.Status.INSUFFICIENT_SPACE and allow_retry:
                # The value did not fit; re-read it alone with the full frame
                insufficient_space_attrs.append(attr_def)
            elif record.status == foundation.Status.SUCCESS:
                if record.value.value is None:
                    # TODO: remove this workaround when `LocalDataCluster` and
                    # `_VALID_ATTRIBUTES` are removed from quirks. There is no
                    # way for `value` to actually be `None` when read from a
                    # real device.
                    value = None
                else:
                    value = _convert_attribute_value(attr_def, record.value)

                success[attribute_map[attr_def]] = value

                cached_value = self._legacy_apply_quirk_attribute_update(
                    attr_def, value, record.value
                )

                if cached_value is None:
                    # Quirk swallowed the attribute
                    continue
                elif cached_value != value:
                    # Quirk transformed the value, emit AttributeUpdatedEvent
                    self.emit(
                        AttributeUpdatedEvent.event_type,
                        AttributeUpdatedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=manufacturer_code,
                            value=cached_value,
                        ),
                    )
                else:
                    # Value unchanged, emit AttributeReadEvent
                    self.emit(
                        AttributeReadEvent.event_type,
                        AttributeReadEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=manufacturer_code,
                            raw_value=record.value.value,
                            data_type=record.value.type,
                            value=value,
                        ),
                    )
            else:
                if record.status == foundation.Status.UNSUPPORTED_ATTRIBUTE:
                    self.emit(
                        AttributeUnsupportedEvent.event_type,
                        AttributeUnsupportedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=manufacturer_code,
                        ),
                    )

                failure[attribute_map[attr_def]] = record.status

        # Attributes omitted from the response entirely (ZCL R8 §2.5.2.3): re-read
        # them individually, or mark them failed if this was already a solo re-read.
        for attr_def in chunk:
            if attr_def.id in seen_attr_ids:
                continue

            if allow_retry:
                insufficient_space_attrs.append(attr_def)
            else:
                failure[attribute_map[attr_def]] = foundation.Status.INSUFFICIENT_SPACE

        return insufficient_space_attrs

    def _on_attribute_unsupported(self, event: AttributeUnsupportedEvent) -> None:
        """Handle an attribute being reported as unsupported by the device."""
        attr_def = self.find_attribute(event.attribute_name)
        self._attr_cache.mark_unsupported(attr_def)

    def update_attribute(
        self, attrid: int | t.uint16_t | foundation.ZCLAttributeDef, value: Any
    ) -> None:
        """Update specified attribute with specified value"""
        self._update_attribute(attrid, value)

    def _update_attribute(
        self, attrid: int | t.uint16_t | foundation.ZCLAttributeDef, value: Any
    ) -> None:
        # If this attribute ID is currently being passed through a quirk (see
        # `_quirk_attribute_update`), the `AttributeUpdatedEvent` is suppressed and the
        # manufacturer code tracked for it is used to find the attribute. Other
        # attributes and clusters updated by quirks emit their own events.
        manufacturer_code: int | UndefinedType | None = UNDEFINED

        if isinstance(attrid, int):
            manufacturer_code = self._quirk_attribute_updates.get(attrid, UNDEFINED)

        suppressed = manufacturer_code is not UNDEFINED

        try:
            attr_def = self.find_attribute(attrid, manufacturer_code=manufacturer_code)
        except KeyError:
            if value is not None:
                self._attr_cache.set_legacy_value(attrid, value)

                if not suppressed:
                    self.emit(
                        AttributeUpdatedEvent.event_type,
                        AttributeUpdatedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=None,
                            attribute_id=attrid,
                            manufacturer_code=None,
                            value=value,
                        ),
                    )

                    # Legacy `listener_event`, will be removed in the near future
                    self.listener_event(
                        "attribute_updated", attrid, value, datetime.now(UTC)
                    )

            return

        if value is None:
            self._attr_cache.remove(attr_def)
            self.emit(
                AttributeClearedEvent.event_type,
                AttributeClearedEvent(
                    device_ieee=str(self.endpoint.device.ieee),
                    endpoint_id=self.endpoint.endpoint_id,
                    cluster_type=self._type,
                    cluster_id=self.cluster_id,
                    attribute_name=attr_def.name,
                    attribute_id=attr_def.id,
                    manufacturer_code=self._get_effective_manufacturer_code(attr_def),
                ),
            )
        else:
            self._attr_cache.set_value(attr_def, value)

            if not suppressed:
                self.emit(
                    AttributeUpdatedEvent.event_type,
                    AttributeUpdatedEvent(
                        device_ieee=str(self.endpoint.device.ieee),
                        endpoint_id=self.endpoint.endpoint_id,
                        cluster_type=self._type,
                        cluster_id=self.cluster_id,
                        attribute_name=attr_def.name,
                        attribute_id=attr_def.id,
                        manufacturer_code=self._get_effective_manufacturer_code(
                            attr_def
                        ),
                        value=value,
                    ),
                )

                # Legacy `listener_event`, will be removed in the near future
                self.listener_event(
                    "attribute_updated", attrid, value, datetime.now(UTC)
                )

    async def write_attributes_raw(
        self,
        attributes: list[foundation.Attribute],
        manufacturer_code: int | None = None,
        **kwargs,
    ) -> foundation.WriteAttributesResponseSchema | foundation.DefaultResponse:
        """Write attributes to the device without any validation or caching."""
        result = await self._write_attributes(
            attributes, manufacturer=manufacturer_code, **kwargs
        )

        return cast(
            foundation.WriteAttributesResponseSchema | foundation.DefaultResponse,
            result,
        )

    async def write_attributes(
        self,
        attributes: dict[str | int | foundation.ZCLAttributeDef, Any],
        manufacturer: int | UndefinedType | None = UNDEFINED,
        *,
        update_cache: bool = True,
        **kwargs,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        """Write attributes to device with internal 'attributes' validation."""

        # Group attributes by effective manufacturer code
        writes_by_manuf_code: defaultdict[
            int | None, list[tuple[foundation.ZCLAttributeDef, Any]]
        ] = defaultdict(list)

        for attr, value in attributes.items():
            attr_def = self.find_attribute(attr, manufacturer_code=manufacturer)
            effective_manuf = self._get_effective_manufacturer_code(attr_def)
            writes_by_manuf_code[effective_manuf].append((attr_def, value))

        # Write each group separately and merge results
        results: list[foundation.WriteAttributesStatusRecord] = []

        for manufacturer_code, attribute_list in writes_by_manuf_code.items():
            zcl_attrs: list[foundation.Attribute] = []
            attr_defs: dict[int, foundation.ZCLAttributeDef] = {}
            attribute_values: dict[int, Any] = {}
            type_values: dict[int, foundation.TypeValue] = {}

            for attr_def, value in attribute_list:
                attr_defs[attr_def.id] = attr_def
                attribute_values[attr_def.id] = value

                zcl_attr = foundation.Attribute(attr_def.id, foundation.TypeValue())
                zcl_attr.value.type = attr_def.zcl_type
                zcl_attr.value.value = attr_def.type(value)
                zcl_attrs.append(zcl_attr)
                type_values[attr_def.id] = zcl_attr.value

            records_group: list[foundation.WriteAttributesStatusRecord] = []

            for chunk in _chunk_records_by_size(
                zcl_attrs, lambda a: len(a.serialize())
            ):
                try:
                    result = await self.write_attributes_raw(
                        chunk, manufacturer_code=manufacturer_code, **kwargs
                    )
                except InvalidDefaultResponse as exc:
                    # If we get back a default response, all writes failed
                    records_group.extend(
                        foundation.WriteAttributesStatusRecord(
                            status=exc.status, attrid=zcl_attr.attrid
                        )
                        for zcl_attr in chunk
                    )
                else:
                    # A real device never answers a write with a successful default
                    # response but a group request always does. Nothing confirmed
                    # the write.
                    if isinstance(result, foundation.DefaultResponse):
                        records_group.extend(
                            foundation.WriteAttributesStatusRecord(
                                status=foundation.Status.FAILURE, attrid=zcl_attr.attrid
                            )
                            for zcl_attr in chunk
                        )
                    # Check for global success (status=SUCCESS, attrid=None)
                    elif (
                        len(result.status_records) == 1
                        and result.status_records[0].status == foundation.Status.SUCCESS
                        and result.status_records[0].attrid is None
                    ):
                        # Global success: all attributes succeeded
                        records_group.extend(
                            foundation.WriteAttributesStatusRecord(
                                status=foundation.Status.SUCCESS,
                                attrid=zcl_attr.attrid,
                            )
                            for zcl_attr in chunk
                        )
                    else:
                        # Only failed writes are in the response. Attributes not
                        # present implicitly succeeded.
                        failed_attrids = {r.attrid for r in result.status_records}
                        for zcl_attr in chunk:
                            if zcl_attr.attrid in failed_attrids:
                                records_group.extend(
                                    r
                                    for r in result.status_records
                                    if r.attrid == zcl_attr.attrid
                                )
                            else:
                                records_group.append(
                                    foundation.WriteAttributesStatusRecord(
                                        status=foundation.Status.SUCCESS,
                                        attrid=zcl_attr.attrid,
                                    )
                                )

            results.extend(records_group)

            if not update_cache:
                continue

            # Finally, emit events for the group
            for record in records_group:
                attr_def = attr_defs[record.attrid]

                if record.status == foundation.Status.SUCCESS:
                    self._attr_cache.set_value(
                        attr_def,
                        attribute_values[record.attrid],
                        type_value=type_values[record.attrid],
                    )
                elif record.status == foundation.Status.UNSUPPORTED_ATTRIBUTE:
                    self.emit(
                        AttributeUnsupportedEvent.event_type,
                        AttributeUnsupportedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=manufacturer_code,
                        ),
                    )

                self.emit(
                    AttributeWrittenEvent.event_type,
                    AttributeWrittenEvent(
                        device_ieee=str(self.endpoint.device.ieee),
                        endpoint_id=self.endpoint.endpoint_id,
                        cluster_type=self._type,
                        cluster_id=self.cluster_id,
                        attribute_name=attr_def.name,
                        attribute_id=attr_def.id,
                        manufacturer_code=manufacturer_code,
                        raw_value=type_values[record.attrid].value,
                        data_type=type_values[record.attrid].type,
                        value=attribute_values[record.attrid],
                        status=record.status,
                    ),
                )

        # TODO: ditch the low-level return type
        return [results]

    async def read_attributes_structured_raw(
        self,
        attributes: list[foundation.ReadAttributeStructured],
        manufacturer_code: int | None = None,
        **kwargs,
    ) -> foundation.ReadAttributesResponse | foundation.DefaultResponse:
        """Read attributes (structured) from the device."""
        return await self._read_attributes_structured(
            attributes, manufacturer=manufacturer_code, **kwargs
        )

    async def write_attributes_structured_raw(
        self,
        attributes: list[foundation.WriteAttributeStructured],
        manufacturer_code: int | None = None,
        **kwargs,
    ) -> (
        foundation.WriteAttributesStructuredResponseSchema | foundation.DefaultResponse
    ):
        """Write attributes (structured) to the device."""
        return await self._write_attributes_structured(
            attributes, manufacturer=manufacturer_code, **kwargs
        )

    async def bind(self, **kwargs):
        return await self._endpoint.device.zdo.bind(cluster=self, **kwargs)

    async def unbind(self):
        return await self._endpoint.device.zdo.unbind(cluster=self)

    async def configure_reporting(
        self,
        attribute: foundation.ZCLAttributeDef | int | str,
        min_interval: int,
        max_interval: int,
        reportable_change: int,
    ) -> dict[foundation.ZCLAttributeDef, foundation.Status]:
        """Configure attribute reporting for a single attribute."""
        attr_def = self.find_attribute(attribute)
        return await self.configure_reporting_multiple(
            {
                attr_def: ReportingConfig(
                    min_interval=min_interval,
                    max_interval=max_interval,
                    reportable_change=reportable_change,
                ),
            }
        )

    async def configure_reporting_raw(
        self,
        config_records: list[foundation.AttributeReportingConfig],
        manufacturer_code: int | None = None,
        **kwargs,
    ) -> foundation.ConfigureReportingResponseSchema | foundation.DefaultResponse:
        result = await self._configure_reporting(
            config_records,
            manufacturer=manufacturer_code,
            **kwargs,
        )

        return cast(
            foundation.ConfigureReportingResponseSchema | foundation.DefaultResponse,
            result,
        )

    async def configure_reporting_multiple(
        self, config: dict[foundation.ZCLAttributeDef, ReportingConfig]
    ) -> dict[foundation.ZCLAttributeDef, foundation.Status]:
        """Configure attribute reporting for multiple attributes in the same request."""

        # Group attributes by effective manufacturer code
        reporting_by_manuf_code: defaultdict[
            int | None,
            list[
                tuple[foundation.ZCLAttributeDef, foundation.AttributeReportingConfig]
            ],
        ] = defaultdict(list)

        for attr_def, reporting_config in config.items():
            cfg = foundation.AttributeReportingConfig()
            cfg.direction = foundation.ReportingDirection.SendReports
            cfg.attrid = attr_def.id
            cfg.datatype = attr_def.zcl_type
            cfg.min_interval = reporting_config.min_interval
            cfg.max_interval = reporting_config.max_interval
            cfg.reportable_change = reporting_config.reportable_change

            effective_manuf = self._get_effective_manufacturer_code(attr_def)
            reporting_by_manuf_code[effective_manuf].append((attr_def, cfg))

        results: dict[foundation.ZCLAttributeDef, foundation.Status] = {}

        for manufacturer_code, reporting_configs in reporting_by_manuf_code.items():
            group_results: dict[foundation.ZCLAttributeDef, foundation.Status] = {}

            for chunk in _chunk_records_by_size(
                reporting_configs, lambda pair: len(pair[1].serialize())
            ):
                try:
                    rsp = await self.configure_reporting_raw(
                        [cfg for _attr_def, cfg in chunk],
                        manufacturer_code=manufacturer_code,
                    )
                except InvalidDefaultResponse as exc:
                    # If we get back a default response, all reports failed
                    for attr_def, _cfg in chunk:
                        group_results[attr_def] = exc.status

                    continue

                # A real device never answers with a successful default response but
                # a group request always does. Nothing confirmed the configuration.
                if isinstance(rsp, foundation.DefaultResponse):
                    for attr_def, _cfg in chunk:
                        group_results[attr_def] = foundation.Status.FAILURE

                    continue

                records = rsp.status_records

                # Check for global success (status=SUCCESS, attrid=None)
                if (
                    len(records) == 1
                    and records[0].status == foundation.Status.SUCCESS
                    and records[0].attrid is None
                ):
                    # Global success: all attributes succeeded
                    for attr_def, _cfg in chunk:
                        group_results[attr_def] = foundation.Status.SUCCESS
                else:
                    # Only failed reports are in the response. Attributes not
                    # present implicitly succeeded.
                    failed_attrids = {r.attrid: r.status for r in records}
                    for attr_def, _cfg in chunk:
                        if attr_def.id in failed_attrids:
                            group_results[attr_def] = failed_attrids[attr_def.id]
                        else:
                            group_results[attr_def] = foundation.Status.SUCCESS

            for attr_def, status in group_results.items():
                if status == foundation.Status.SUCCESS:
                    self._attr_cache.remove_unsupported(attr_def)
                    self.emit(
                        AttributeReportingConfiguredEvent.event_type,
                        AttributeReportingConfiguredEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=manufacturer_code,
                            min_interval=config[attr_def].min_interval,
                            max_interval=config[attr_def].max_interval,
                            reportable_change=config[attr_def].reportable_change,
                        ),
                    )
                elif status == foundation.Status.UNSUPPORTED_ATTRIBUTE:
                    self.emit(
                        AttributeUnsupportedEvent.event_type,
                        AttributeUnsupportedEvent(
                            device_ieee=str(self.endpoint.device.ieee),
                            endpoint_id=self.endpoint.endpoint_id,
                            cluster_type=self._type,
                            cluster_id=self.cluster_id,
                            attribute_name=attr_def.name,
                            attribute_id=attr_def.id,
                            manufacturer_code=manufacturer_code,
                        ),
                    )

            results.update(group_results)

        return results

    def command(
        self,
        command_id: foundation.GeneralCommand | int | t.uint8_t,
        *args,
        manufacturer: int | t.uint16_t | UndefinedType | None = None,
        expect_reply: bool = True,
        **kwargs,
    ):
        command = self.server_commands[command_id]

        # Quirks override `def command` but provide their own signature that has
        # `manufacturer` default to `None`. We treat this as UNDEFINED.
        if manufacturer is None:
            manufacturer = UNDEFINED

        return self.request(
            False,
            command_id,
            command.schema,
            *args,
            manufacturer=self._get_effective_manufacturer_code(command, manufacturer),
            expect_reply=expect_reply,
            **kwargs,
        )

    def client_command(
        self,
        command_id: foundation.GeneralCommand | int | t.uint8_t,
        *args,
        manufacturer: int | t.uint16_t | UndefinedType | None = UNDEFINED,
        **kwargs,
    ):
        command = self.client_commands[command_id]

        return self.reply(
            False,
            command_id,
            command.schema,
            *args,
            # No quirks override or touch `client_command` so we can keep this simple
            manufacturer=self._get_effective_manufacturer_code(command, manufacturer),
            **kwargs,
        )

    @property
    def cluster_type(self) -> ClusterType:
        """Return the type of this cluster."""
        return self._type

    @property
    def is_client(self) -> bool:
        """Return True if this is a client cluster."""
        return self._type == ClusterType.Client

    @property
    def is_server(self) -> bool:
        """Return True if this is a server cluster."""
        return self._type == ClusterType.Server

    @property
    def name(self) -> str:
        return self.__class__.__name__

    @property
    def endpoint(self) -> BaseEndpoint:
        return self._endpoint

    @property
    def commands(self):
        return list(self.ServerCommandDefs)

    def log(self, lvl: int, msg: str, *args, **kwargs) -> None:
        msg = "[%s:%s:0x%04x] " + msg
        args = (
            self._endpoint.device.name,
            self._endpoint.endpoint_id,
            self.cluster_id,
            *args,
        )
        return LOGGER.log(lvl, msg, *args, **kwargs)

    def __getattr__(self, name: str) -> functools.partial:
        try:
            cmd = getattr(self.ClientCommandDefs, name)
        except AttributeError:
            pass
        else:
            return functools.partial(self.client_command, cmd.id)

        try:
            cmd = getattr(self.ServerCommandDefs, name)
        except AttributeError:
            pass
        else:
            return functools.partial(self.command, cmd.id)

        raise AttributeError(f"No such command name: {name}")

    def get_cached_value(self, key: int | str | foundation.ZCLAttributeDef) -> Any:
        """Get cached attribute."""
        attr_def = self.find_attribute(key)
        return self._attr_cache.get_value(attr_def)

    def get(self, key: int | str, default: Any | None = None) -> Any:
        """Get cached attribute."""
        attr_def = self.find_attribute(key)
        try:
            return self._attr_cache.get_value(attr_def)
        except (KeyError, UnsupportedAttribute):
            return default

    def __getitem__(self, key: int | str) -> Any:
        """Return cached value of the attr."""
        attr_def = self.find_attribute(key)
        return self._attr_cache.get_value(attr_def)

    def general_command(
        self,
        command_id: foundation.GeneralCommand,
        *args,
        manufacturer: int | t.uint16_t | None = None,
        expect_reply: bool = True,
        tsn: int | t.uint8_t | None = None,
        **kwargs,
    ):
        command = foundation.GENERAL_COMMANDS[command_id]

        if command.direction == foundation.Direction.Server_to_Client:
            # should reply be retryable?
            return self.reply(
                True,
                command.id,
                command.schema,
                *args,
                manufacturer=manufacturer,
                tsn=tsn,
                **kwargs,
            )

        return self.request(
            True,
            command.id,
            command.schema,
            *args,
            manufacturer=manufacturer,
            expect_reply=expect_reply,
            tsn=tsn,
            **kwargs,
        )

    _configure_reporting = functools.partialmethod(
        general_command, foundation.GeneralCommand.Configure_Reporting
    )
    _read_attributes = functools.partialmethod(
        general_command, foundation.GeneralCommand.Read_Attributes
    )
    read_attributes_rsp = functools.partialmethod(
        general_command, foundation.GeneralCommand.Read_Attributes_rsp
    )
    _write_attributes = functools.partialmethod(
        general_command, foundation.GeneralCommand.Write_Attributes
    )
    _read_attributes_structured = functools.partialmethod(
        general_command, foundation.GeneralCommand.Read_Attributes_Structured
    )
    _write_attributes_structured = functools.partialmethod(
        general_command, foundation.GeneralCommand.Write_Attributes_Structured
    )
    discover_attributes = functools.partialmethod(
        general_command, foundation.GeneralCommand.Discover_Attributes
    )
    discover_attributes_extended = functools.partialmethod(
        general_command, foundation.GeneralCommand.Discover_Attribute_Extended
    )
    discover_commands_received = functools.partialmethod(
        general_command, foundation.GeneralCommand.Discover_Commands_Received
    )
    discover_commands_generated = functools.partialmethod(
        general_command, foundation.GeneralCommand.Discover_Commands_Generated
    )

    def send_default_rsp(
        self,
        hdr: foundation.ZCLHeader,
        status: foundation.Status = foundation.Status.SUCCESS,
    ) -> None:
        """Send default response unconditionally."""
        self.create_catching_task(
            self.general_command(
                foundation.GeneralCommand.Default_Response,
                hdr.command_id,
                status,
                tsn=hdr.tsn,
                priority=t.PacketPriority.LOW,
                retries=self.endpoint.device.reply_retries,
            )
        )

    def add_unsupported_attribute(
        self,
        attr: int | str | foundation.ZCLAttributeDef,
        *,
        manufacturer_code: int | UndefinedType | None = UNDEFINED,
    ) -> None:
        """Adds unsupported attribute."""
        attr_def = self.find_attribute(attr, manufacturer_code=manufacturer_code)

        self.emit(
            AttributeUnsupportedEvent.event_type,
            AttributeUnsupportedEvent(
                device_ieee=str(self.endpoint.device.ieee),
                endpoint_id=self.endpoint.endpoint_id,
                cluster_type=self._type,
                cluster_id=self.cluster_id,
                attribute_name=attr_def.name,
                attribute_id=attr_def.id,
                manufacturer_code=self._get_effective_manufacturer_code(attr_def),
            ),
        )


# Import to populate the registry
from . import clusters  # noqa: F401, E402, isort:skip
