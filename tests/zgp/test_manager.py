"""Tests for Green Power Manager."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import logging
from unittest.mock import call

import freezegun
import pytest

from tests.async_mock import AsyncMock
from tests.conftest import App, FeaturelessApp, make_app
from tests.zgp.conftest import (
    COMMISSIONING_NOTIFICATION_ID,
    KEY,
    STEP_UP,
    commission,
    commission_individual_key,
    commissioning_payload,
    encrypted_gp_packet,
    make_commissioning_options,
    make_gp_packet,
    make_tunnel_packet,
    sent_command,
    wait_for_gp_processing,
)
from zigpy.device import GreenPowerDevice
from zigpy.exceptions import DeliveryError
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.greenpower import (
    CommissioningNotificationSchema,
    GreenPowerProxy,
    PairingSchema,
    ProxyCommissioningModeSchema,
    ResponseSchema,
)
import zigpy.zdo.types as zdo_types
from zigpy.zgp.commands import (
    GPChannelConfigurationPayload,
    GPChannelRequestPayload,
    GPCommissioningReplyOptions,
    GPCommissioningReplyPayload,
    GPGenericSwitchConfiguration,
    GPSwitchInformation,
)
from zigpy.zgp.crypto import build_gpdf_header, encrypt_payload, encrypt_security_key
from zigpy.zgp.manager import GPDF_LIFETIME
from zigpy.zgp.types import (
    GP_ENDPOINT,
    GP_GROUP_ID,
    ApplicationID,
    CommunicationMode,
    DeviceID,
    GPDCommandID,
    GPDCommandPayload,
    GPLinkQuality,
    GPPGPDLink,
    ProxyCommissioningModeExitMode,
    SecurityKeyType,
    SecurityLevel,
    SecurityStatus,
    SrcID,
    SwitchType,
)
from zigpy.zgp.util import derive_alias, synthetic_ieee

ENCRYPTED_KEY, _mic = encrypt_security_key(0x11223344, KEY)
KEY_MIC = int.from_bytes(_mic, "little")

ENCRYPTED_COMMISSIONING = commissioning_payload(
    security_level=SecurityLevel.Encrypted,
    key_type=SecurityKeyType.IndividualKey,
    key=KEY,
    outgoing_counter=7,
)
UNPROTECTED_COMMISSIONING = commissioning_payload()


def encrypted_success_packet(
    src_id: int, frame_counter: int, key: bytes = KEY
) -> t.ZigbeeGpPacket:
    return encrypted_gp_packet(
        src_id, frame_counter, bytes([GPDCommandID.SuccessReport]), key
    )


async def test_permit_join_window(app, manager):
    """Proxies are told to enter commissioning mode for the window, then to exit."""
    await manager.permit_join(time_s=60)
    assert manager.is_commissioning

    await manager.permit_join(time_s=0)
    assert not manager.is_commissioning

    enter, exit_ = [
        sent_command(c.args[0], ProxyCommissioningModeSchema)
        for c in app.send_packet.mock_calls
    ]

    assert enter.options.enter
    assert enter.options.exit_mode == ProxyCommissioningModeExitMode.OnExplicitExit
    assert enter.window == 60
    assert not exit_.options.enter
    assert exit_.window is None


async def test_permit_join_send_failure(app, manager):
    """The window is not opened if the proxies could not be told about it."""
    app.send_packet = AsyncMock(side_effect=TimeoutError)

    with pytest.raises(TimeoutError):
        await manager.permit_join(time_s=60)

    assert not manager.is_commissioning


async def test_commissioning_window_closed(app, manager):
    await commission(app, 0x11223344, UNPROTECTED_COMMISSIONING)

    assert synthetic_ieee(0x11223344) not in app.devices
    assert len(app.device_initialized.mock_calls) == 0


@pytest.mark.parametrize(
    ("payload", "frame_counter", "expected"),
    [
        # Minimal: DeviceID only. An unprotected GPD has no security frame counter, the
        # GPDF's MAC sequence number is used instead
        (
            UNPROTECTED_COMMISSIONING,
            5,
            {
                "device_id": DeviceID.OnOffSwitch,
                "security_level": SecurityLevel.NoSecurity,
                "security_key_type": SecurityKeyType.NoKey,
                "security_key": None,
                "frame_counter": 5,
                "extra_commissioning_payload": b"",
            },
        ),
        # Data trailing the payload is kept, Moes GPDs append their Tuya product ID
        (
            UNPROTECTED_COMMISSIONING + b"qerh7pox@GP0001\xcb",
            1,
            {
                "device_id": DeviceID.OnOffSwitch,
                "extra_commissioning_payload": b"qerh7pox@GP0001\xcb",
            },
        ),
        # Key in the clear
        (
            commissioning_payload(
                security_level=SecurityLevel.Encrypted, key=KEY, outgoing_counter=7
            ),
            1,
            {
                "security_level": SecurityLevel.Encrypted,
                "security_key_type": SecurityKeyType.NoKey,
                "security_key": t.KeyData(KEY),
                "frame_counter": 7,
            },
        ),
        # Key protected with the TC-LK
        (
            commissioning_payload(
                security_level=SecurityLevel.Encrypted,
                key=ENCRYPTED_KEY,
                key_mic=KEY_MIC,
                outgoing_counter=7,
            ),
            1,
            {"security_key": t.KeyData(KEY), "frame_counter": 7},
        ),
        # An outgoing counter of 0 is a valid counter, not an absent one
        (
            commissioning_payload(
                security_level=SecurityLevel.FullFrameCounterAndMIC,
                key=KEY,
                outgoing_counter=0,
            ),
            999,
            {"frame_counter": 0},
        ),
        # The security fields of an unprotected GPD are ignored (A.4.2.1.1.3)
        (
            commissioning_payload(
                security_level=SecurityLevel.NoSecurity,
                key_type=SecurityKeyType.IndividualKey,
                key=KEY,
                outgoing_counter=7,
            ),
            5,
            {
                "security_level": SecurityLevel.NoSecurity,
                "security_key_type": SecurityKeyType.NoKey,
                "security_key": None,
                "frame_counter": 5,
            },
        ),
        # Switch information: 2 contacts as a button, no contacts closed
        (
            commissioning_payload(
                DeviceID.GenericSwitch,
                switch_information=GPSwitchInformation(
                    configuration=GPGenericSwitchConfiguration(
                        num_contacts=2, switch_type=SwitchType.Button, _reserved=0
                    ),
                    contact_status=t.bitmap8(0),
                ),
            ),
            1,
            {
                "device_id": DeviceID.GenericSwitch,
                "switch_configuration": GPGenericSwitchConfiguration(
                    num_contacts=2, switch_type=SwitchType.Button, _reserved=0
                ),
            },
        ),
        (
            commissioning_payload(
                security_level=SecurityLevel.NoSecurity,
                rx_on_capability=1,
                fixed_location=1,
            ),
            1,
            {"rx_on_capability": True, "fixed_location": True},
        ),
    ],
)
async def test_commissioning(app, manager, payload, frame_counter, expected):
    await manager.permit_join(time_s=60)

    await commission(app, 0x11223344, payload, frame_counter=frame_counter)

    dev = app.devices[synthetic_ieee(0x11223344)]

    for name, value in expected.items():
        assert getattr(dev, name) == value


@pytest.mark.parametrize(
    ("src_id", "payload"),
    [
        # SrcID 0x00000000 is unspecified (A.1.4.1.4)
        (0x00000000, UNPROTECTED_COMMISSIONING),
        # Truncated payload: a DeviceID without Options
        (0x11223344, b"\xff"),
        # The reserved security level 0b01 has no defined processing (A.1.4.1.3)
        (0x11223344, commissioning_payload(security_level=SecurityLevel.Reserved)),
        # A protected GPD must announce its frame counter (A.3.9.2.1.2)
        (
            0x11223344,
            commissioning_payload(
                security_level=SecurityLevel.FullFrameCounterAndMIC,
                key_type=SecurityKeyType.IndividualKey,
                key=KEY,
            ),
        ),
        (
            0x11223344,
            commissioning_payload(
                security_level=SecurityLevel.Encrypted,
                key_type=SecurityKeyType.IndividualKey,
                key=KEY,
            ),
        ),
        # The key MIC does not verify
        (
            0x11223344,
            commissioning_payload(
                security_level=SecurityLevel.Encrypted,
                key=ENCRYPTED_KEY,
                key_mic=0xDEADDEAD,
                outgoing_counter=7,
            ),
        ),
        # A protected GPD without a key (A.3.9.1 step 13.g)
        (
            0x11223344,
            commissioning_payload(
                security_level=SecurityLevel.Encrypted,
                key_type=SecurityKeyType.IndividualKey,
                outgoing_counter=7,
            ),
        ),
        (
            0x11223344,
            commissioning_payload(
                security_level=SecurityLevel.FullFrameCounterAndMIC,
                key_type=SecurityKeyType.IndividualKey,
                outgoing_counter=7,
            ),
        ),
        # Requesting a key does not help, this sink provisions none
        (
            0x11223344,
            commissioning_payload(
                security_level=SecurityLevel.Encrypted,
                key_type=SecurityKeyType.IndividualKey,
                outgoing_counter=7,
                security_key_request=1,
            ),
        ),
    ],
)
async def test_commissioning_rejected(app, manager, src_id, payload):
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    await commission(app, src_id, payload)

    assert synthetic_ieee(src_id) not in app.devices
    assert len(app.send_packet.mock_calls) == 0


async def test_commissioning_registers_and_pairs(app, manager):
    """A new GPD joins, and proxies are paired in pre-commissioned groupcast mode."""
    app.subscribe_to_multicast_group = AsyncMock(wraps=app.subscribe_to_multicast_group)
    app.state.network_info.security_level = 5

    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    await commission(app, 0xAABBCCDD, UNPROTECTED_COMMISSIONING)

    dev = app.devices[synthetic_ieee(0xAABBCCDD)]
    assert call("device_joined", dev) in app.listener_event.mock_calls
    assert app.device_initialized.mock_calls == [call(dev)]

    # The sink joins the GP group to receive the groupcast GP Notifications
    assert app.subscribe_to_multicast_group.mock_calls == [
        call(GP_GROUP_ID, endpoint_id=GP_ENDPOINT)
    ]
    alias = derive_alias(SrcID(0xAABBCCDD))

    # The alias is announced before the proxies are paired (A.3.9.1 19.e-f)
    [annce, packet] = [c.args[0] for c in app.send_packet.mock_calls]

    assert annce.cluster_id == zdo_types.ZDOCmd.Device_annce
    assert annce.profile_id == 0
    assert annce.src_ep == 0
    assert annce.dst_ep == 0
    assert annce.dst.address == t.BroadcastAddress.RX_ON_WHEN_IDLE
    # Sent as the alias itself, with a fixed sequence number (A.3.6.3.4.2)
    assert annce.alias_src == alias
    assert annce.alias_seq == 0
    assert annce.tsn == 0

    # The ZDO TSN, then an invalid IEEE address and the security capability
    tsn, data = t.uint8_t.deserialize(annce.data.serialize())
    assert tsn == 0
    assert t.deserialize(
        data, zdo_types.CLUSTERS[zdo_types.ZDOCmd.Device_annce][1]
    ) == (
        [alias, t.EUI64.UNKNOWN, zdo_types.MACCapabilityFlags.SecurityCapable],
        b"",
    )

    pairing = sent_command(packet, PairingSchema)

    assert pairing.options.add_sink
    assert pairing.options.communication_mode == (
        CommunicationMode.GroupcastForwardToCommGroup
    )
    assert pairing.gpd_id == 0xAABBCCDD
    assert pairing.sink_group == GP_GROUP_ID
    assert pairing.sink_ieee is None
    assert pairing.sink_nwk_addr is None


async def test_commissioning_records_link(app, manager):
    """The commissioning GPDF is the latest reception from the GPD."""
    await manager.permit_join(time_s=60)

    packet = make_gp_packet(
        0x11223344, GPDCommandID.CommissioningRequest, UNPROTECTED_COMMISSIONING
    ).replace(
        timestamp=datetime(2026, 10, 14, 12, 0, 0, tzinfo=UTC),
        lqi=t.uint8_t(170),
        rssi=t.int8s(-70),
    )

    app.gp_packet_received(packet)
    await wait_for_gp_processing()

    dev = app.devices[synthetic_ieee(0x11223344)]
    assert dev.last_seen == packet.timestamp.timestamp()
    assert dev.lqi == 170
    assert dev.rssi == -70


async def test_device_annce_only_on_first_commissioning(app, manager):
    """A re-commissioned GPD already occupies its alias (A.3.9.1 19.e)."""
    await manager.permit_join(time_s=60)
    await commission(app, 0xAABBCCDD, UNPROTECTED_COMMISSIONING)
    app.send_packet.reset_mock()

    await commission(app, 0xAABBCCDD, UNPROTECTED_COMMISSIONING, frame_counter=2)

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert packet.alias_src is None
    assert sent_command(packet, PairingSchema).options.add_sink


async def test_device_annce_unsupported(app, manager, caplog):
    """A radio that cannot send as an alias announces the alias as itself."""

    async def send_packet(packet: t.ZigbeePacket) -> None:
        if packet.alias_src is not None:
            raise NotImplementedError

    app.send_packet = AsyncMock(side_effect=send_packet)

    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    with caplog.at_level(logging.DEBUG):
        await commission(app, 0xAABBCCDD, UNPROTECTED_COMMISSIONING)

    assert synthetic_ieee(0xAABBCCDD) in app.devices
    assert "announcing 0xCCDD as ourselves" in caplog.text

    [aliased, fallback, pairing] = [c.args[0] for c in app.send_packet.mock_calls]
    assert aliased.alias_src == derive_alias(SrcID(0xAABBCCDD))
    # The payload is the same, only the aliasing is dropped
    assert fallback.alias_src is None
    assert fallback.alias_seq is None
    assert fallback.cluster_id == zdo_types.ZDOCmd.Device_annce
    assert fallback.data == aliased.data
    assert fallback.tsn != 0
    assert sent_command(pairing, PairingSchema).options.add_sink


@pytest.mark.parametrize("exc", [DeliveryError("Failed to enqueue"), TimeoutError()])
@pytest.mark.parametrize("alias_supported", [True, False])
async def test_device_annce_failure(app, manager, caplog, exc, alias_supported):
    """A new GPD is still paired with the proxies when its announcement fails."""

    async def send_packet(packet: t.ZigbeePacket) -> None:
        if packet.alias_src is not None and not alias_supported:
            raise NotImplementedError

        if packet.cluster_id == zdo_types.ZDOCmd.Device_annce:
            raise exc

    await manager.permit_join(time_s=60)
    app.send_packet = AsyncMock(side_effect=send_packet)
    await commission(app, 0xAABBCCDD, UNPROTECTED_COMMISSIONING)

    assert synthetic_ieee(0xAABBCCDD) in app.devices
    assert "Failed to announce" in caplog.text

    packets = [c.args[0] for c in app.send_packet.mock_calls]
    assert packets[0].cluster_id == zdo_types.ZDOCmd.Device_annce
    assert sent_command(packets[-1], PairingSchema).options.add_sink


async def test_recommissioning_replaces_device(app, manager):
    """Re-commissioning swaps the device object, announced like a re-interview."""
    await manager.permit_join(time_s=60)

    await commission(app, 0x12345678, UNPROTECTED_COMMISSIONING)

    old_device = app.devices[synthetic_ieee(0x12345678)]
    old_task = old_device.create_task(asyncio.Event().wait())

    await commission(
        app, 0x12345678, commissioning_payload(DeviceID.GenericSwitch), frame_counter=2
    )

    new_device = app.devices[synthetic_ieee(0x12345678)]
    assert new_device is not old_device
    assert new_device.device_id == DeviceID.GenericSwitch

    # The old device object is cleaned up
    await asyncio.sleep(0)
    assert old_task.cancelled()

    assert app.device_initialized.mock_calls == [call(old_device)]
    assert call("device_reinterviewed", new_device) in app.listener_event.mock_calls
    assert call("device_joined", new_device) not in app.listener_event.mock_calls


@pytest.mark.parametrize(
    ("security_level", "key", "outgoing_counter", "frame_counter"),
    [
        # A replayed Commissioning GPDF with an older counter is ignored
        (SecurityLevel.Encrypted, KEY, 50, 100),
        (SecurityLevel.Encrypted, KEY, 200, 200),
        (SecurityLevel.FullFrameCounterAndMIC, KEY, 50, 100),
        # Another key is another GPD security context
        (SecurityLevel.Encrypted, bytes(range(16, 32)), 50, 50),
        # An unprotected GPD has no security frame counter, its outgoing counter is
        # ignored and the GPDF's MAC sequence number is kept
        (SecurityLevel.NoSecurity, None, 50, 2),
    ],
)
async def test_recommissioning_keeps_frame_counter(
    app, manager, security_level, key, outgoing_counter, frame_counter
):
    """Re-commissioning cannot lower the replay baseline of a protected GPD."""
    await manager.permit_join(time_s=60)

    await commission(
        app,
        0x11223344,
        commissioning_payload(
            security_level=SecurityLevel.Encrypted, key=KEY, outgoing_counter=100
        ),
    )
    await commission(
        app,
        0x11223344,
        commissioning_payload(
            security_level=security_level, key=key, outgoing_counter=outgoing_counter
        ),
        frame_counter=2,
    )

    assert app.devices[synthetic_ieee(0x11223344)].frame_counter == frame_counter


async def test_recommissioning_equal_counter_is_accepted(app, manager):
    """A retry with an unchanged outgoing counter can re-commission the GPD."""
    await manager.permit_join(time_s=60)
    payload = commissioning_payload(
        security_level=SecurityLevel.Encrypted, key=KEY, outgoing_counter=100
    )
    await commission(app, 0x11223344, payload)
    ieee = synthetic_ieee(0x11223344)
    original = app.devices[ieee]

    await commission(app, 0x11223344, payload, frame_counter=2)

    assert app.devices[ieee] is not original
    assert app.devices[ieee].frame_counter == 100


@pytest.mark.parametrize(
    ("payload", "gpp_short_addr", "temp_master", "security_level", "security_key_type"),
    [
        # Tunneled by a proxy. RxAfterTx without RxOnCapability still gets a reply
        # (A.3.9.1 13.j)
        (
            UNPROTECTED_COMMISSIONING,
            0x5678,
            0x5678,
            SecurityLevel.NoSecurity,
            SecurityKeyType.NoKey,
        ),
        (
            commissioning_payload(
                security_level=SecurityLevel.NoSecurity, rx_on_capability=1
            ),
            0x5678,
            0x5678,
            SecurityLevel.NoSecurity,
            SecurityKeyType.NoKey,
        ),
        (
            commissioning_payload(
                security_level=SecurityLevel.Encrypted, key=KEY, outgoing_counter=7
            ),
            0x5678,
            0x5678,
            SecurityLevel.Encrypted,
            SecurityKeyType.NoKey,
        ),
        (
            commissioning_payload(
                security_level=SecurityLevel.FullFrameCounterAndMIC,
                key=KEY,
                outgoing_counter=7,
            ),
            0x5678,
            0x5678,
            SecurityLevel.FullFrameCounterAndMIC,
            SecurityKeyType.NoKey,
        ),
        # Key protected with the TC-LK
        (
            commissioning_payload(
                security_level=SecurityLevel.Encrypted,
                key_type=SecurityKeyType.IndividualKey,
                key=ENCRYPTED_KEY,
                key_mic=KEY_MIC,
                outgoing_counter=7,
            ),
            0x5678,
            0x5678,
            SecurityLevel.Encrypted,
            SecurityKeyType.IndividualKey,
        ),
    ],
)
async def test_commissioning_reply(
    app,
    manager,
    payload,
    gpp_short_addr,
    temp_master,
    security_level,
    security_key_type,
):
    """A listening GPD gets a reply echoing its security, via its proxy (A.3.9.1 13.j)."""
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    await commission(
        app, 0x11223344, payload, gpp_short_addr=gpp_short_addr, rx_after_tx=True
    )

    # The GPD is paired once its Success GPDF arrives
    [reply] = [c.args[0] for c in app.send_packet.mock_calls]
    response = sent_command(reply, ResponseSchema)
    assert response.temp_master_short_addr == temp_master
    assert response.gpd_command_id == GPDCommandID.CommissioningReply

    command, rest = GPCommissioningReplyPayload.deserialize(
        response.gpd_command_payload
    )

    assert not rest
    assert command.options.security_level == security_level
    assert command.options.key_type == security_key_type
    assert not command.options.pan_id_present
    assert not command.options.security_key_present


@pytest.mark.parametrize(
    ("payload", "success", "repeated_success"),
    [
        (
            UNPROTECTED_COMMISSIONING,
            make_gp_packet(0x11223344, GPDCommandID.SuccessReport, frame_counter=2),
            make_gp_packet(0x11223344, GPDCommandID.SuccessReport, frame_counter=3),
        ),
        (
            ENCRYPTED_COMMISSIONING,
            encrypted_success_packet(0x11223344, 8),
            encrypted_success_packet(0x11223344, 9),
        ),
    ],
)
async def test_bidirectional_commissioning(
    app, manager, payload, success, repeated_success
):
    """A GPD listening for a reply is paired once its Success GPDF arrives (A.3.9.1)."""
    app.subscribe_to_multicast_group = AsyncMock(wraps=app.subscribe_to_multicast_group)
    app.send_gpdf = AsyncMock()

    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    await commission(app, 0x11223344, payload, rx_after_tx=True)

    # Only the Commissioning Reply is sent, by the radio that heard the GPD. The GPD is
    # not registered yet
    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == 0x0000
    [reply] = app.send_gpdf.mock_calls
    assert reply.kwargs["command_id"] == GPDCommandID.CommissioningReply
    assert synthetic_ieee(0x11223344) not in app.devices
    assert len(app.device_initialized.mock_calls) == 0
    assert len(app.subscribe_to_multicast_group.mock_calls) == 0
    app.send_packet.reset_mock()

    app.gp_packet_received(success)
    await wait_for_gp_processing()

    dev = app.devices[synthetic_ieee(0x11223344)]
    assert app.device_initialized.mock_calls == [call(dev)]
    assert app.subscribe_to_multicast_group.mock_calls == [
        call(GP_GROUP_ID, endpoint_id=GP_ENDPOINT)
    ]

    [_, packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, PairingSchema).options.add_sink
    app.send_packet.reset_mock()

    # The GPD can repeat its Success GPDF with an incremented frame counter
    app.gp_packet_received(repeated_success)
    await wait_for_gp_processing()

    assert len(app.send_packet.mock_calls) == 0
    assert app.device_initialized.mock_calls == [call(dev)]


@pytest.mark.parametrize(
    "success",
    [
        # Not the commissioned key
        encrypted_success_packet(0x11223344, 8, key=bytes(16)),
        # Not fresher than the outgoing counter of the Commissioning GPDF (A.3.9.2)
        encrypted_success_packet(0x11223344, 7),
        # Not protected as agreed
        make_gp_packet(0x11223344, GPDCommandID.SuccessReport, frame_counter=8),
    ],
)
async def test_bidirectional_commissioning_success_rejected(app, manager, success):
    """A Success GPDF that fails its checks does not finish commissioning."""
    await manager.permit_join(time_s=60)
    await commission(app, 0x11223344, ENCRYPTED_COMMISSIONING, rx_after_tx=True)
    app.send_packet.reset_mock()

    app.gp_packet_received(success)
    await wait_for_gp_processing()

    assert synthetic_ieee(0x11223344) not in app.devices
    assert len(app.send_packet.mock_calls) == 0


def tunneled_success_packet(
    src_id: int,
    frame_counter: int,
    security_level: SecurityLevel,
    key: bytes = KEY,
) -> t.ZigbeePacket:
    """A protected Success GPDF forwarded by a proxy that could not verify it.

    The proxy is not paired with the GPD yet, so it forwards the GPDF unprocessed in
    a GP Commissioning Notification with its MIC (A.3.9.1 step 17.b.i).
    """
    header = build_gpdf_header(
        src_id,
        frame_counter,
        security_level=security_level,
        individual_key=True,
        auto_commissioning=False,
        rx_after_tx=False,
    )
    ciphertext, mic = encrypt_payload(
        src_id,
        frame_counter,
        key,
        bytes([GPDCommandID.SuccessReport]),
        header=header,
        security_level=security_level,
    )

    command = CommissioningNotificationSchema(
        options=make_commissioning_options(
            security_level=security_level,
            # The proxy reports the derived individual key type for an individual
            # key it does not have (A.3.9.2.1.1)
            security_key_type=SecurityKeyType.DerivedIndividual,
            security_failed=1,
        ),
        gpd_id=src_id,
        frame_counter=frame_counter,
        command_id=GPDCommandID(ciphertext[0]),
        payload=GPDCommandPayload(ciphertext[1:]),
        gpp_short_addr=0x1234,
        gpp_gpd_link=GPPGPDLink(rssi=20, link_quality=GPLinkQuality.High),
        mic=int.from_bytes(mic, "little"),
    )

    return make_tunnel_packet(
        COMMISSIONING_NOTIFICATION_ID,
        command.serialize(),
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x1234),
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
    )


@pytest.mark.parametrize(
    ("payload", "security_level"),
    [
        (ENCRYPTED_COMMISSIONING, SecurityLevel.Encrypted),
        (
            commissioning_payload(
                security_level=SecurityLevel.FullFrameCounterAndMIC,
                key_type=SecurityKeyType.IndividualKey,
                key=KEY,
                outgoing_counter=7,
            ),
            SecurityLevel.FullFrameCounterAndMIC,
        ),
    ],
)
async def test_bidirectional_commissioning_through_proxy(
    app, manager, payload, security_level
):
    """The sink security processes a Success GPDF the forwarding proxy could not."""
    await manager.permit_join(time_s=60)
    await commission(app, 0x11223344, payload, rx_after_tx=True, gpp_short_addr=0x1234)
    app.send_packet.reset_mock()

    app.packet_received(tunneled_success_packet(0x11223344, 8, security_level))
    await wait_for_gp_processing()

    dev = app.devices[synthetic_ieee(0x11223344)]
    assert dev.security_level == security_level
    assert dev.frame_counter == 8
    assert app.device_initialized.mock_calls == [call(dev)]

    [_, packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, PairingSchema).options.add_sink


@pytest.mark.parametrize(
    "security_level",
    [SecurityLevel.Encrypted, SecurityLevel.FullFrameCounterAndMIC],
)
async def test_bidirectional_commissioning_through_proxy_rejected(
    app, manager, security_level
):
    """A tunneled Success GPDF protected with another key is rejected."""
    await manager.permit_join(time_s=60)
    await commission(
        app,
        0x11223344,
        ENCRYPTED_COMMISSIONING,
        rx_after_tx=True,
        gpp_short_addr=0x1234,
    )
    app.send_packet.reset_mock()

    app.packet_received(
        tunneled_success_packet(0x11223344, 8, security_level, key=bytes(16))
    )
    await wait_for_gp_processing()

    assert synthetic_ieee(0x11223344) not in app.devices
    assert len(app.send_packet.mock_calls) == 0


async def advance(frozen, seconds: int) -> None:
    """Advance the frozen clock and run the loop timers that came due."""
    frozen.tick(seconds)

    # The loop runs due timers after the callbacks already scheduled, so it takes a
    # second iteration to resume after them
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def close_window(manager, frozen) -> None:
    await manager.permit_join(time_s=0)


async def close_and_reopen_window(manager, frozen) -> None:
    await manager.permit_join(time_s=0)
    await manager.permit_join(time_s=60)


async def expire_window(manager, frozen) -> None:
    await advance(frozen, 61)


async def expire_and_reopen_window(manager, frozen) -> None:
    await advance(frozen, 61)
    await manager.permit_join(time_s=60)


async def extend_window(manager, frozen) -> None:
    await advance(frozen, 30)
    await manager.permit_join(time_s=60)
    await advance(frozen, 45)


@pytest.mark.parametrize(
    ("change_window", "commissioned"),
    [
        (close_window, False),
        # An explicit close ends commissioning in progress
        (close_and_reopen_window, False),
        # The Success GPDF is only accepted in commissioning mode (A.3.9.1 step 18.a)
        (expire_window, False),
        # An abandoned commissioning does not take over the GPD in later windows
        (expire_and_reopen_window, False),
        (extend_window, True),
    ],
)
async def test_bidirectional_commissioning_window_changes(
    app, manager, change_window, commissioned
):
    """Commissioning in progress follows the window until its Success GPDF."""
    # The clock keeps ticking for the TempMaster election (Dmax)
    with freezegun.freeze_time(tick=True) as frozen:
        await manager.permit_join(time_s=60)
        await commission(app, 0x11223344, ENCRYPTED_COMMISSIONING, rx_after_tx=True)

        await change_window(manager, frozen)

        app.gp_packet_received(encrypted_success_packet(0x11223344, 8))
        await wait_for_gp_processing()

    assert (synthetic_ieee(0x11223344) in app.devices) is commissioned


async def test_bidirectional_recommissioning(app, manager):
    """A re-commissioned GPD keeps its registration until its Success GPDF arrives."""
    await manager.permit_join(time_s=60)
    await commission(app, 0x11223344, UNPROTECTED_COMMISSIONING)
    old_device = app.devices[synthetic_ieee(0x11223344)]

    await commission(
        app, 0x11223344, ENCRYPTED_COMMISSIONING, frame_counter=2, rx_after_tx=True
    )
    assert app.devices[synthetic_ieee(0x11223344)] is old_device

    app.gp_packet_received(encrypted_success_packet(0x11223344, 8))
    await wait_for_gp_processing()

    new_device = app.devices[synthetic_ieee(0x11223344)]
    assert new_device is not old_device
    assert new_device.security_level == SecurityLevel.Encrypted
    assert call("device_reinterviewed", new_device) in app.listener_event.mock_calls


async def test_bidirectional_commissioning_fallback(app, manager):
    """A GPD falling back to unidirectional commissioning is paired right away."""
    await manager.permit_join(time_s=60)
    await commission(app, 0x11223344, ENCRYPTED_COMMISSIONING, rx_after_tx=True)
    await commission(
        app, 0x11223344, ENCRYPTED_COMMISSIONING, frame_counter=2, rx_after_tx=False
    )

    dev = app.devices[synthetic_ieee(0x11223344)]
    assert app.device_initialized.mock_calls == [call(dev)]
    app.send_packet.reset_mock()

    # Its Success GPDF no longer finishes anything
    app.gp_packet_received(encrypted_success_packet(0x11223344, 8))
    await wait_for_gp_processing()

    assert app.devices[synthetic_ieee(0x11223344)] is dev
    assert len(app.send_packet.mock_calls) == 0


async def test_duplicate_commissioning_dropped(app, manager):
    """The same commissioning GPDF forwarded by two proxies is processed once."""
    await manager.permit_join(time_s=60)

    packet = make_gp_packet(
        0xEEEE5555, GPDCommandID.CommissioningRequest, UNPROTECTED_COMMISSIONING
    )

    app.gp_packet_received(packet)
    await wait_for_gp_processing()
    app.gp_packet_received(packet)
    await wait_for_gp_processing()

    assert len(app.device_initialized.mock_calls) == 1


async def test_ieee_addressing_ignored(app, manager):
    """Commissioning GPDFs from IEEE-addressed GPDs are not supported."""
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    app.gp_packet_received(
        t.ZigbeeGpPacket(
            application_id=ApplicationID.IEEE,
            ieee=t.EUI64.convert("11:22:33:44:55:66:77:88"),
            endpoint=t.uint8_t(1),
            command_id=GPDCommandID.CommissioningRequest,
            payload=t.SerializableBytes(UNPROTECTED_COMMISSIONING),
            frame_counter=t.uint32_t(1),
        )
    )
    await wait_for_gp_processing()

    assert len(app.device_initialized.mock_calls) == 0
    assert len(app.send_packet.mock_calls) == 0


@pytest.mark.parametrize(
    ("channel", "next_channel"),
    [
        (20, 15),
        (15, 25),
    ],
)
async def test_channel_request(app, manager, channel, next_channel):
    """A Channel Request is answered with the operational channel, on the GPD's."""
    app.state.network_info.channel = channel
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    app.gp_packet_received(
        make_gp_packet(
            0x12345678,
            GPDCommandID.ChannelRequest,
            GPChannelRequestPayload(
                next_channel=next_channel - 11, second_next_channel=26 - 11
            ).serialize(),
            gpp_short_addr=0x1234,
        )
    )
    await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    response = sent_command(packet, ResponseSchema)

    # A Maintenance frame is queued for SrcID 0 (A.1.5.2.2)
    assert response.gpd_id == 0x00000000
    assert response.temp_master_short_addr == 0x1234
    assert response.temp_master_tx_channel.transmit_channel == next_channel - 11
    assert response.gpd_command_id == GPDCommandID.ChannelConfiguration

    configuration, _ = GPChannelConfigurationPayload.deserialize(
        response.gpd_command_payload
    )
    assert configuration.operational_channel == channel - 11
    assert configuration.basic


async def test_channel_request_direct(app, manager):
    """A Channel Request heard by the radio is answered by the radio."""
    app.send_gpdf = AsyncMock()
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    app.gp_packet_received(
        make_gp_packet(
            0x12345678,
            GPDCommandID.ChannelRequest,
            GPChannelRequestPayload(
                next_channel=15 - 11, second_next_channel=26 - 11
            ).serialize(),
        )
    )
    await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    response = sent_command(packet, ResponseSchema)
    assert response.temp_master_short_addr == 0x0000
    assert response.gpd_id == 0x00000000
    assert app.send_gpdf.mock_calls == [
        call(
            target=None,
            command_id=GPDCommandID.ChannelConfiguration,
            payload=GPChannelConfigurationPayload(
                operational_channel=15 - 11, basic=1, _reserved=0
            ).serialize(),
            channel=15,
            lifetime=GPDF_LIFETIME,
        )
    ]


@pytest.mark.parametrize(
    ("proxy", "temp_master"),
    [
        # No node can transmit on the GPD's next channel
        (False, None),
        # A proxy with a worse link than the sink
        (True, 0x1234),
    ],
)
async def test_channel_request_other_channel(app, manager, caplog, proxy, temp_master):
    """The sink cannot transmit a Channel Configuration off the operational channel."""
    caplog.set_level(logging.DEBUG)
    app.send_gpdf = AsyncMock()
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    request = make_gp_packet(
        0x12345678,
        GPDCommandID.ChannelRequest,
        GPChannelRequestPayload(
            next_channel=25 - 11, second_next_channel=26 - 11
        ).serialize(),
    )
    app.gp_packet_received(request.replace(lqi=t.uint8_t(255), rssi=t.int8s(-20)))

    if proxy:
        app.gp_packet_received(
            request.replace(
                gpp_short_addr=t.NWK(0x1234),
                gpp_bidirectional_cap=True,
                gpp_tx_queue_full=False,
                lqi=t.uint8_t(0),
                rssi=t.int8s(-90),
            )
        )

    await wait_for_gp_processing()

    assert len(app.send_gpdf.mock_calls) == 0
    assert (
        "Sink cannot transmit to 00:00:00:00:12:34:56:78 on channel 25, only on the"
        " operational channel 15"
    ) in caplog.text

    responses = [
        sent_command(c.args[0], ResponseSchema).temp_master_short_addr
        for c in app.send_packet.mock_calls
    ]
    assert responses == ([] if temp_master is None else [temp_master])


async def test_commissioning_reply_direct(app, manager):
    """A Commissioning GPDF heard by the radio is answered by the radio."""
    app.send_gpdf = AsyncMock()
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    await commission(app, 0x11223344, UNPROTECTED_COMMISSIONING, rx_after_tx=True)

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == 0x0000
    assert app.send_gpdf.mock_calls == [
        call(
            target=SrcID(0x11223344),
            command_id=GPDCommandID.CommissioningReply,
            payload=GPCommissioningReplyPayload(
                options=GPCommissioningReplyOptions(
                    pan_id_present=0,
                    security_key_present=0,
                    key_encrypted=0,
                    security_level=SecurityLevel.NoSecurity,
                    key_type=SecurityKeyType.NoKey,
                )
            ).serialize(),
            channel=15,
            lifetime=GPDF_LIFETIME,
        )
    ]


@pytest.mark.parametrize(
    ("app_base", "send_gpdf"),
    [
        (FeaturelessApp, None),
        (App, AsyncMock(side_effect=DeliveryError("GPDF expired"))),
    ],
)
async def test_commissioning_reply_not_sent(app_base, send_gpdf):
    """A Commissioning Reply that is not sent does not stop commissioning."""
    app = make_app({}, app_base=app_base)
    app.state.network_info.channel = 15
    manager = app.green_power

    if send_gpdf is not None:
        app.send_gpdf = send_gpdf

    await manager.permit_join(time_s=60)
    await commission(app, 0x11223344, UNPROTECTED_COMMISSIONING, rx_after_tx=True)

    # The GPD can still finish commissioning with its Success GPDF
    app.gp_packet_received(
        make_gp_packet(0x11223344, GPDCommandID.SuccessReport, frame_counter=2)
    )
    await wait_for_gp_processing()

    assert synthetic_ieee(0x11223344) in app.devices


async def test_channel_request_window_closed(app, manager):
    """A Channel Request outside of commissioning mode is dropped (A.3.9.1 7.a)."""
    app.gp_packet_received(
        make_gp_packet(
            0x12345678,
            GPDCommandID.ChannelRequest,
            GPChannelRequestPayload(next_channel=0, second_next_channel=0).serialize(),
        )
    )
    await wait_for_gp_processing()

    assert len(app.send_packet.mock_calls) == 0


async def test_channel_request_invalid(app, manager):
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    app.gp_packet_received(make_gp_packet(0x12345678, GPDCommandID.ChannelRequest, b""))
    await wait_for_gp_processing()

    assert len(app.send_packet.mock_calls) == 0


def add_secured_gpd(app) -> GreenPowerDevice:
    dev = GreenPowerDevice(
        app, application_id=ApplicationID.SrcID, src_id=SrcID(0x12345678)
    )
    dev.device_id = DeviceID.OnOffSwitch
    dev.security_key = t.KeyData(KEY)
    dev.security_level = SecurityLevel.FullFrameCounterAndMIC
    dev.security_key_type = SecurityKeyType.IndividualKey
    dev.frame_counter = t.uint32_t(10)
    app.devices[dev.ieee] = dev

    return dev


def decommissioning_packet(**kwargs) -> t.ZigbeeGpPacket:
    return t.ZigbeeGpPacket(
        **{
            "application_id": ApplicationID.SrcID,
            "src_id": SrcID(0x12345678),
            "command_id": GPDCommandID.DecommissioningRequest,
            "frame_counter": t.uint32_t(11),
            "security_level": SecurityLevel.FullFrameCounterAndMIC,
            "security_key_type": SecurityKeyType.IndividualKey,
            "security_status": SecurityStatus.SecuritySuccess,
            **kwargs,
        }
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        # Replayed frame counter
        {"frame_counter": t.uint32_t(10)},
        # Unprotected frame for a GPD commissioned with security
        {
            "security_level": SecurityLevel.NoSecurity,
            "security_key_type": SecurityKeyType.NoKey,
            "security_status": SecurityStatus.NoSecurity,
        },
        # Another key type
        {"security_key_type": SecurityKeyType.NWKKey},
        # Failed security processing
        {"security_status": SecurityStatus.AuthFailure},
    ],
)
async def test_decommissioning_rejected(app, manager, kwargs):
    """Decommissioning is only acted upon if it passes the checks (A.3.5.2.4)."""
    dev = add_secured_gpd(app)

    app.gp_packet_received(decommissioning_packet(**kwargs))
    await wait_for_gp_processing()

    assert app.devices[dev.ieee] is dev
    assert call("device_removed", dev) not in app.listener_event.mock_calls
    assert len(app.send_packet.mock_calls) == 0


async def test_decommissioning(app, manager):
    dev = add_secured_gpd(app)

    app.gp_packet_received(decommissioning_packet())
    await wait_for_gp_processing()

    assert dev.ieee not in app.devices
    assert call("device_removed", dev) in app.listener_event.mock_calls

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    pairing = sent_command(packet, PairingSchema)
    assert pairing.options.remove_gpd
    assert pairing.gpd_id == 0x12345678


async def test_decommissioning_unknown_device(app, manager):
    """Decommissioning from an unknown GPD is ignored."""
    app.gp_packet_received(
        make_gp_packet(0xDEADBEEF, GPDCommandID.DecommissioningRequest)
    )
    await wait_for_gp_processing()

    assert len(app.send_packet.mock_calls) == 0


@pytest.mark.parametrize(
    ("src_ids", "unsubscribed"),
    [
        # The last GPD is removed
        ([0x11112222], True),
        # Another GPD still uses the group
        ([0x11112222, 0x44445555], False),
    ],
)
async def test_decommissioning_leaves_gp_group(app, manager, src_ids, unsubscribed):
    """The sink leaves the GP group once no commissioned GPD uses it."""
    app.unsubscribe_from_multicast_group = AsyncMock(
        wraps=app.unsubscribe_from_multicast_group
    )

    for src_id in src_ids:
        dev = GreenPowerDevice(
            app, application_id=ApplicationID.SrcID, src_id=SrcID(src_id)
        )
        dev.security_level = SecurityLevel.NoSecurity
        dev.security_key_type = SecurityKeyType.NoKey
        app.devices[dev.ieee] = dev

    manager.decommission(app.devices[synthetic_ieee(0x11112222)])
    await wait_for_gp_processing()

    assert synthetic_ieee(0x11112222) not in app.devices
    assert app.unsubscribe_from_multicast_group.mock_calls == (
        [call(GP_GROUP_ID, endpoint_id=GP_ENDPOINT)] if unsubscribed else []
    )


@pytest.mark.parametrize(
    ("src_ids", "subscribed"),
    [
        ([], False),
        ([0x11112222, 0x33332222, 0x44445555], True),
    ],
)
async def test_startup_joins_gp_group(app, manager, src_ids, subscribed):
    """The GP group is joined once on startup, if any GPD is commissioned."""
    app.subscribe_to_multicast_group = AsyncMock(wraps=app.subscribe_to_multicast_group)

    for src_id in src_ids:
        dev = GreenPowerDevice(
            app, application_id=ApplicationID.SrcID, src_id=SrcID(src_id)
        )
        app.devices[dev.ieee] = dev

    await manager.startup()

    assert app.subscribe_to_multicast_group.mock_calls == (
        [call(GP_GROUP_ID, endpoint_id=GP_ENDPOINT)] if subscribed else []
    )


async def test_shutdown(app, manager):
    """Shutdown closes the window and cancels commissioning still in progress."""
    await manager.permit_join(time_s=60)

    app.gp_packet_received(
        make_gp_packet(
            0x11223344, GPDCommandID.CommissioningRequest, UNPROTECTED_COMMISSIONING
        )
    )
    await manager.shutdown()

    assert not manager.is_commissioning
    assert synthetic_ieee(0x11223344) not in app.devices


async def test_shutdown_cancels_unstarted_temp_master_election(app, manager):
    """A cancelled election does not leave candidates behind."""
    await manager.permit_join(time_s=60)
    app.gp_packet_received(
        make_gp_packet(
            0x11223344,
            GPDCommandID.CommissioningRequest,
            UNPROTECTED_COMMISSIONING,
            rx_after_tx=True,
        )
    )

    await manager.shutdown()

    assert not manager._temp_master_candidates


@pytest.mark.parametrize(
    ("security_level", "mac_seq_num_capability", "frame_counter"),
    [
        (SecurityLevel.NoSecurity, False, None),
        (SecurityLevel.NoSecurity, True, 1234),
        (SecurityLevel.FullFrameCounterAndMIC, False, 1234),
        (SecurityLevel.Encrypted, False, 1234),
    ],
)
async def test_pairing_frame_counter_presence(
    app, manager, security_level, mac_seq_num_capability, frame_counter
):
    """The frame counter is only sent if the GPD has one to check (A.3.3.5.2)."""
    dev = GreenPowerDevice(
        app, application_id=ApplicationID.SrcID, src_id=SrcID(0x12345678)
    )
    dev.device_id = DeviceID.OnOffSwitch
    dev.mac_seq_num_capability = mac_seq_num_capability
    dev.security_level = security_level
    dev.security_key_type = SecurityKeyType.NoKey
    dev.frame_counter = t.uint32_t(1234)

    await manager.send_pairing(dev, add_sink=True)

    pairing = sent_command(app.send_packet.mock_calls[0].args[0], PairingSchema)

    assert pairing.options.security_frame_counter_present == (frame_counter is not None)
    assert pairing.frame_counter == frame_counter


async def test_pairing_carries_key_in_the_clear(app, manager):
    """GP Pairing carries the Sink Table key as-is, proxies store it unmodified."""
    dev = GreenPowerDevice(
        app, application_id=ApplicationID.SrcID, src_id=SrcID(0x12345678)
    )
    dev.device_id = DeviceID.OnOffSwitch
    dev.security_key = t.KeyData(KEY)
    dev.security_level = SecurityLevel.Encrypted
    dev.security_key_type = SecurityKeyType.IndividualKey
    dev.frame_counter = t.uint32_t(0)

    await manager.send_pairing(dev, add_sink=True)

    pairing = sent_command(app.send_packet.mock_calls[0].args[0], PairingSchema)

    assert pairing.options.security_key_present
    assert pairing.options.security_level == SecurityLevel.Encrypted
    assert pairing.options.security_key_type == SecurityKeyType.IndividualKey
    assert pairing.key == t.KeyData(KEY)


async def open_window(app, manager) -> None:
    await manager.permit_join(time_s=60)


async def request_channel(app, manager) -> None:
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    app.gp_packet_received(
        make_gp_packet(
            0x12345678,
            GPDCommandID.ChannelRequest,
            GPChannelRequestPayload(next_channel=0, second_next_channel=0).serialize(),
            gpp_short_addr=0x1234,
        )
    )
    await wait_for_gp_processing()


async def pair(app, manager) -> None:
    dev = GreenPowerDevice(
        app, application_id=ApplicationID.SrcID, src_id=SrcID(0x12345678)
    )
    dev.device_id = DeviceID.OnOffSwitch
    dev.security_level = SecurityLevel.NoSecurity
    dev.security_key_type = SecurityKeyType.NoKey

    await manager.send_pairing(dev, add_sink=True)


@pytest.mark.parametrize(
    ("send", "command"),
    [
        (open_window, GreenPowerProxy.ClientCommandDefs.proxy_commissioning_mode),
        (request_channel, GreenPowerProxy.ClientCommandDefs.response),
        # Read client-to-server, 0x01 would be a GP Pairing Search
        (pair, GreenPowerProxy.ClientCommandDefs.pairing),
    ],
)
async def test_commands_sent_server_to_client(app, manager, send, command):
    """The sink is the GP cluster server, so commands to proxies are server-to-client."""
    await send(app, manager)

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    hdr, _ = foundation.ZCLHeader.deserialize(packet.data.serialize())

    assert packet.dst == t.AddrModeAddress(
        addr_mode=t.AddrMode.Broadcast, address=t.BroadcastAddress.RX_ON_WHEN_IDLE
    )
    assert packet.src_ep == packet.dst_ep == GP_ENDPOINT
    assert hdr.frame_control.frame_type == foundation.FrameType.CLUSTER_COMMAND
    assert hdr.direction == foundation.Direction.Server_to_Client
    assert hdr.frame_control.disable_default_response
    assert hdr.command_id == command.id
    assert hdr.tsn == packet.tsn

    sent_command(packet, command.schema)


def commissioning_notification(
    src_id: int,
    frame_counter: int,
    payload: bytes,
    *,
    gpp_short_addr: int,
    bidirectional_cap: bool,
    link_quality: GPLinkQuality = GPLinkQuality.High,
    rssi: int = 20,
) -> t.ZigbeePacket:
    """A Commissioning GPDF with RxAfterTx, tunneled by a proxy."""
    command = CommissioningNotificationSchema(
        options=make_commissioning_options(
            rx_after_tx=1, bidirectional_cap=int(bidirectional_cap)
        ),
        gpd_id=src_id,
        frame_counter=frame_counter,
        command_id=GPDCommandID.CommissioningRequest,
        payload=GPDCommandPayload(payload),
        gpp_short_addr=gpp_short_addr,
        gpp_gpd_link=GPPGPDLink(rssi=rssi, link_quality=link_quality),
    )

    return make_tunnel_packet(
        COMMISSIONING_NOTIFICATION_ID,
        command.serialize(),
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=gpp_short_addr),
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
    )


@pytest.mark.parametrize(
    ("forwarders", "temp_master"),
    [
        # The first proxy to forward cannot transmit to the GPD
        (
            [(0x1111, False, GPLinkQuality.Excellent, 30), (0x2222, True, 0, 0)],
            0x2222,
        ),
        # The best link among bidirectional proxies, in any order of arrival
        (
            [(0x1111, True, GPLinkQuality.Poor, 30), (0x2222, True, 2, 0)],
            0x2222,
        ),
        # Equal Link quality: the higher RSSI
        ([(0x1111, True, 2, 10), (0x2222, True, 2, 11)], 0x2222),
        # Equal link: the lower short address
        ([(0x2222, True, 2, 10), (0x1111, True, 2, 10)], 0x1111),
        # No bidirectional proxy: the best link of all
        ([(0x1111, False, 1, 10), (0x2222, False, 2, 10)], 0x2222),
        # The coordinator received the GPDF directly, without a link value
        ([None, (0x2222, True, 0, 0)], 0x2222),
    ],
)
async def test_temp_master_election(app, manager, forwarders, temp_master):
    """The sink elects the TempMaster from the instances within Dmax (A.3.6.2.3)."""
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    for forwarder in forwarders:
        if forwarder is None:
            app.gp_packet_received(
                make_gp_packet(
                    0x11223344,
                    GPDCommandID.CommissioningRequest,
                    ENCRYPTED_COMMISSIONING,
                    rx_after_tx=True,
                )
            )
            continue

        gpp_short_addr, bidirectional_cap, link_quality, rssi = forwarder
        app.packet_received(
            commissioning_notification(
                0x11223344,
                1,
                ENCRYPTED_COMMISSIONING,
                gpp_short_addr=gpp_short_addr,
                bidirectional_cap=bidirectional_cap,
                link_quality=GPLinkQuality(link_quality),
                rssi=rssi,
            )
        )

    await wait_for_gp_processing()

    # One GP Response for the GPDF, however many proxies forwarded it
    [reply] = [c.args[0] for c in app.send_packet.mock_calls]
    response = sent_command(reply, ResponseSchema)
    assert response.temp_master_short_addr == temp_master
    assert response.gpd_command_id == GPDCommandID.CommissioningReply


async def test_temp_master_election_tx_queue_full(app, manager):
    """A bidirectional proxy with a full gpTxQueue is not a candidate (A.3.6.2.3)."""
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    for gpp_short_addr, tx_queue_full, lqi in ((0x1111, True, 255), (0x2222, False, 0)):
        app.gp_packet_received(
            make_gp_packet(
                0x12345678,
                GPDCommandID.ChannelRequest,
                GPChannelRequestPayload(
                    next_channel=15 - 11, second_next_channel=26 - 11
                ).serialize(),
                gpp_short_addr=gpp_short_addr,
                rx_after_tx=True,
            ).replace(
                lqi=t.uint8_t(lqi),
                gpp_bidirectional_cap=True,
                gpp_tx_queue_full=tx_queue_full,
            )
        )

    await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == 0x2222


@pytest.mark.parametrize(
    ("app_base", "temp_master"),
    [
        # The sink competes on its link like any proxy
        (App, 0x0000),
        # Unless its radio cannot transmit GPDFs
        (FeaturelessApp, 0x2222),
    ],
)
async def test_temp_master_election_direct_sink(app_base, temp_master):
    """The sink is a candidate if it received the GPDF and can transmit GPDFs."""
    app = make_app({}, app_base=app_base)
    app.state.network_info.channel = 15
    manager = app.green_power

    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()
    app.gp_packet_received(
        make_gp_packet(
            0x11223344,
            GPDCommandID.CommissioningRequest,
            ENCRYPTED_COMMISSIONING,
            rx_after_tx=True,
        ).replace(lqi=t.uint8_t(255), rssi=t.int8s(-20))
    )
    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x2222,
            bidirectional_cap=False,
            link_quality=GPLinkQuality.Poor,
        )
    )
    await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == temp_master


@pytest.mark.parametrize(
    ("delay", "temp_master"),
    [(0.05, 0x2222), (0.15, 0x1111)],
)
async def test_temp_master_election_deadline(app, manager, delay, temp_master):
    """A delayed election task cannot admit candidates received after Dmax."""
    with freezegun.freeze_time() as frozen:
        await manager.permit_join(time_s=60)
        app.send_packet.reset_mock()
        app.packet_received(
            commissioning_notification(
                0x11223344,
                1,
                ENCRYPTED_COMMISSIONING,
                gpp_short_addr=0x1111,
                bidirectional_cap=True,
                link_quality=GPLinkQuality.Poor,
            )
        )
        frozen.tick(delay)
        app.packet_received(
            commissioning_notification(
                0x11223344,
                1,
                ENCRYPTED_COMMISSIONING,
                gpp_short_addr=0x2222,
                bidirectional_cap=True,
                link_quality=GPLinkQuality.Excellent,
            )
        )
        frozen.tick(1)
        await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == temp_master


async def test_temp_master_election_window_closed(app, manager):
    """No GP Response is sent if the window closes during the election."""
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()

    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x1111,
            bidirectional_cap=True,
        )
    )
    await asyncio.sleep(0)
    await manager.permit_join(time_s=0)
    app.send_packet.reset_mock()
    await wait_for_gp_processing()

    assert len(app.send_packet.mock_calls) == 0


@pytest.mark.parametrize("started", [False, True])
async def test_temp_master_election_window_reopened(app, manager, started):
    """Reopening the window cannot revive a GPDF from the previous window."""
    await manager.permit_join(time_s=60)
    manager._send_proxy_commissioning_mode = AsyncMock()
    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x1111,
            bidirectional_cap=True,
        )
    )
    if started:
        await asyncio.sleep(0)

    await manager.permit_join(time_s=0)
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()
    await wait_for_gp_processing()

    assert not app.send_packet.mock_calls
    assert manager.get_pending_device(synthetic_ieee(0x11223344)) is None


async def test_channel_election_window_reopened(app, manager):
    """A Channel Configuration is not sent for an earlier window."""
    await manager.permit_join(time_s=60)
    app.gp_packet_received(
        make_gp_packet(
            0x12345678,
            GPDCommandID.ChannelRequest,
            GPChannelRequestPayload(next_channel=4, second_next_channel=15).serialize(),
            gpp_short_addr=0x1111,
            rx_after_tx=True,
        )
    )
    await asyncio.sleep(0)
    await manager.permit_join(time_s=0)
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()
    await wait_for_gp_processing()

    assert not app.send_packet.mock_calls


async def test_temp_master_election_window_extended(app, manager):
    """Extending an open window keeps an election in progress."""
    await manager.permit_join(time_s=60)
    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x1111,
            bidirectional_cap=True,
        )
    )
    await asyncio.sleep(0)
    await manager.permit_join(time_s=120)
    app.send_packet.reset_mock()
    await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == 0x1111
    assert manager.get_pending_device(synthetic_ieee(0x11223344)) is not None


async def test_temp_master_election_retry_after_window_reopened(app, manager):
    """The same GPDF can start a fresh election in a new window."""
    await manager.permit_join(time_s=60)
    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x1111,
            bidirectional_cap=True,
        )
    )
    await asyncio.sleep(0)
    await manager.permit_join(time_s=0)
    await manager.permit_join(time_s=60)
    app.send_packet.reset_mock()
    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x2222,
            bidirectional_cap=True,
        )
    )
    await wait_for_gp_processing()

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == 0x2222
    assert manager.get_pending_device(synthetic_ieee(0x11223344)) is not None

    app.gp_packet_received(encrypted_success_packet(0x11223344, 8))
    await wait_for_gp_processing()
    assert synthetic_ieee(0x11223344) in app.devices


async def test_stale_commissioning_after_success(app, manager):
    """A Commissioning GPDF tunneled after the Success GPDF does not restart it.

    A proxy with a poor link forwards the GPD's last Commissioning GPDF after the
    TempMaster's Commissioning Reply was answered with Success. Commissioning the GPD
    again from it would divert its GPDFs to a pending device until the window closes.
    """
    await manager.permit_join(time_s=60)
    app.packet_received(
        commissioning_notification(
            0x11223344,
            1,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x1234,
            bidirectional_cap=True,
        )
    )
    await wait_for_gp_processing()
    app.packet_received(tunneled_success_packet(0x11223344, 8, SecurityLevel.Encrypted))
    await wait_for_gp_processing()

    ieee = synthetic_ieee(0x11223344)
    device = app.devices[ieee]
    assert device.frame_counter == 8
    app.send_packet.reset_mock()

    # The GPD's next Commissioning GPDF, with the outgoing counter 7 it carried
    app.packet_received(
        commissioning_notification(
            0x11223344,
            2,
            ENCRYPTED_COMMISSIONING,
            gpp_short_addr=0x5678,
            bidirectional_cap=False,
            link_quality=GPLinkQuality.Poor,
        )
    )
    await wait_for_gp_processing()

    assert manager.get_pending_device(ieee) is None
    assert app.devices[ieee] is device
    assert len(app.send_packet.mock_calls) == 0


@pytest.mark.parametrize(
    ("command_id", "payload"),
    [
        (GPDCommandID.CommissioningRequest, UNPROTECTED_COMMISSIONING),
        (
            GPDCommandID.ChannelRequest,
            GPChannelRequestPayload(next_channel=4, second_next_channel=4).serialize(),
        ),
    ],
)
async def test_window_closed_commissioning_gpdf_keeps_election(
    app, manager, command_id, payload
):
    """An unprotected commissioning GPDF outside of the window elects no TempMaster."""
    device = GreenPowerDevice(
        app, application_id=ApplicationID.SrcID, src_id=SrcID(0x12345678)
    )
    commission_individual_key(device)
    app.devices[device.ieee] = device

    app.gp_packet_received(
        encrypted_gp_packet(
            0x12345678,
            1000,
            bytes([GPDCommandID.StepUp]) + STEP_UP.serialize(),
            rx_after_tx=True,
        ).replace(
            gpp_short_addr=t.NWK(0x1111),
            gpp_bidirectional_cap=True,
            gpp_tx_queue_full=False,
        )
    )
    app.gp_packet_received(
        make_gp_packet(
            0x12345678, command_id, payload, gpp_short_addr=0x2222, rx_after_tx=True
        ).replace(gpp_bidirectional_cap=True, gpp_tx_queue_full=False)
    )
    await device.send_gpdf(GPDCommandID(0xFE), b"\x00")

    [packet] = [c.args[0] for c in app.send_packet.mock_calls]
    assert sent_command(packet, ResponseSchema).temp_master_short_addr == 0x1111
