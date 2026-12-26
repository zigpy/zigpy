from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import errno
import logging
from unittest import mock
from unittest.mock import ANY, Mock, PropertyMock, call
from zoneinfo import ZoneInfo

import pytest

import zigpy.application
import zigpy.config as conf
from zigpy.datastructures import RequestLimiter
import zigpy.device
import zigpy.endpoint
from zigpy.exceptions import (
    DeliveryError,
    NetworkNotFormed,
    NetworkSettingsInconsistent,
    TransientConnectionError,
)
import zigpy.ota
import zigpy.state
from zigpy.time import TimeSnapshot
import zigpy.types as t
from zigpy.zcl import clusters, foundation
from zigpy.zcl.clusters.greenpower import GreenPowerProxy
import zigpy.zdo.types as zdo_t

from .async_mock import AsyncMock, MagicMock, patch, sentinel
from .conftest import (
    NCP_IEEE,
    App,
    FeaturelessApp,
    make_app,
    make_ieee,
    make_neighbor,
    make_neighbor_from_device,
    make_node_desc,
)


@pytest.fixture
def ieee():
    return make_ieee()


async def test_permit(app, ieee):
    app.devices[ieee] = MagicMock()
    app.devices[ieee].zdo.permit = AsyncMock()
    app.permit_ncp = AsyncMock()
    await app.permit(node=(1, 1, 1, 1, 1, 1, 1, 1))
    assert app.devices[ieee].zdo.permit.call_count == 0
    assert app.permit_ncp.call_count == 0
    await app.permit(node=ieee)
    assert app.devices[ieee].zdo.permit.call_count == 1
    assert app.permit_ncp.call_count == 0
    await app.permit(node=NCP_IEEE)
    assert app.devices[ieee].zdo.permit.call_count == 1
    assert app.permit_ncp.call_count == 1


async def test_local_timezone(app):
    now = datetime(2026, 7, 15, tzinfo=UTC)
    assert app.local_timezone is None
    assert not TimeSnapshot.compute(app.local_timezone, now).authoritative

    app.local_timezone = ZoneInfo("Europe/Berlin")
    first = TimeSnapshot.compute(app.local_timezone, now)
    assert first.time_zone == 3600
    assert first.dst_shift == 3600


async def test_new_local_timezone():
    zone = ZoneInfo("Europe/Berlin")
    config = {conf.CONF_DEVICE: {conf.CONF_DEVICE_PATH: "/dev/null"}}
    with (
        patch.object(App, "_load_db", new_callable=AsyncMock),
        patch.object(App, "startup", new_callable=AsyncMock) as startup,
    ):
        application = await App.new(config, start_radio=False, local_timezone=zone)
    assert application.local_timezone is zone
    startup.assert_not_called()


async def test_permit_delivery_failure(app, ieee):
    def zdo_permit(*args, **kwargs):
        raise DeliveryError("Failed")

    app.devices[ieee] = MagicMock()
    app.devices[ieee].zdo.permit = zdo_permit
    app.permit_ncp = AsyncMock()
    await app.permit(node=ieee)
    assert app.permit_ncp.call_count == 0


async def test_permit_broadcast(app):
    app.permit_ncp = AsyncMock()
    app.send_packet = AsyncMock()
    await app.permit(time_s=30)
    # Two broadcasts: standard Mgmt_Permit_Joining_req plus the GP
    # ProxyCommissioningMode that opens the GP commissioning window.
    assert app.send_packet.call_count == 2
    assert app.permit_ncp.await_args_list == [call(30)]

    [packet] = [
        c.args[0]
        for c in app.send_packet.mock_calls
        if c.args[0].cluster_id == zdo_t.ZDOCmd.Mgmt_Permit_Joining_req
    ]
    assert packet.dst.addr_mode == t.AddrMode.Broadcast
    assert packet.dst.address == t.BroadcastAddress.ALL_ROUTERS_AND_COORDINATOR

    # TSN, duration, TC significance
    assert packet.data.serialize() == bytes([packet.tsn, 30, 0])


async def test_handle_join_green_power_alias(app):
    """A sink announcing a GPD alias with the invalid IEEE address is not a join."""
    app.handle_join(nwk=0x1234, ieee=t.EUI64.UNKNOWN, parent_nwk=None)

    assert all(dev.nwk != 0x1234 for dev in app.devices.values())
    assert t.EUI64.UNKNOWN not in app.devices


@pytest.mark.parametrize("node", [None, make_ieee(), NCP_IEEE])
async def test_permit_opens_gp_window(app, node):
    """GP commissioning is network-wide, even when joining is limited to one node."""
    app.devices[make_ieee()] = MagicMock()
    app.devices[make_ieee()].zdo.permit = AsyncMock()
    app.permit_ncp = AsyncMock()
    app.send_packet = AsyncMock()

    await app.permit(time_s=60, node=node)

    assert app.green_power.is_commissioning

    gp_packets = [
        c.args[0]
        for c in app.send_packet.mock_calls
        if c.args[0].cluster_id == GreenPowerProxy.cluster_id
    ]
    assert len(gp_packets) == 1
    assert gp_packets[0].dst.addr_mode == t.AddrMode.Broadcast

    await app.green_power.shutdown()


@patch("zigpy.device.Device.initialize", new_callable=AsyncMock)
async def test_join_handler_skip(init_mock, app, ieee):
    node_desc = make_node_desc()

    app.handle_join(1, ieee, None)
    app.get_device(ieee).node_desc = node_desc

    app.handle_join(1, ieee, None)
    assert app.get_device(ieee).node_desc == node_desc


async def test_join_handler_change_id(app, ieee):
    app.handle_join(1, ieee, None)
    app.handle_join(2, ieee, None)
    assert app.devices[ieee].nwk == 2


async def test_unknown_device_left(app, ieee):
    with patch.object(app, "listener_event", wraps=app.listener_event):
        app.handle_leave(0x1234, ieee)
        app.listener_event.assert_not_called()


async def test_known_device_left(app, ieee):
    dev = app.add_device(ieee, 0x1234)

    with patch.object(app, "listener_event", wraps=app.listener_event):
        app.handle_leave(0x1234, ieee)
        app.listener_event.assert_called_once_with("device_left", dev)


async def _remove(
    app, ieee, retval, zdo_reply=True, delivery_failure=True, has_node_desc=True
):
    async def leave(*args, **kwargs):
        if zdo_reply:
            return retval
        elif delivery_failure:
            raise DeliveryError("Error")
        else:
            raise TimeoutError

    device = MagicMock(spec=zigpy.device.ZigbeeDevice)
    device.ieee = ieee
    device.nwk = 0x1234
    device.zdo = MagicMock()
    device.zdo.leave.side_effect = leave

    if has_node_desc:
        device.node_desc = zdo_t.NodeDescriptor(1, 64, 142, 4388, 82, 255, 0, 255, 0)
    else:
        device.node_desc = None

    app.devices[ieee] = device
    await app.remove(ieee)
    for _i in range(1, 20):
        await asyncio.sleep(0)
    assert ieee not in app.devices


async def test_remove(app, ieee):
    """Test remove with successful zdo status."""

    with patch.object(app, "_remove_device", wraps=app._remove_device) as remove_device:
        await _remove(app, ieee, [0])
        assert remove_device.await_count == 1


async def test_remove_with_failed_zdo(app, ieee):
    """Test remove with unsuccessful zdo status."""

    with patch.object(app, "_remove_device", wraps=app._remove_device) as remove_device:
        await _remove(app, ieee, [1])
        assert remove_device.await_count == 1


async def test_remove_nonexistent(app, ieee):
    with patch.object(app, "_remove_device", AsyncMock()) as remove_device:
        await app.remove(ieee)
        for _i in range(1, 20):
            await asyncio.sleep(0)
        assert ieee not in app.devices
        assert remove_device.await_count == 0


async def test_remove_with_unreachable_device(app, ieee):
    with patch.object(app, "_remove_device", wraps=app._remove_device) as remove_device:
        await _remove(app, ieee, [0], zdo_reply=False)
        assert remove_device.await_count == 1


async def test_remove_with_reply_timeout(app, ieee):
    with patch.object(app, "_remove_device", wraps=app._remove_device) as remove_device:
        await _remove(app, ieee, [0], zdo_reply=False, delivery_failure=False)
        assert remove_device.await_count == 1


async def test_remove_without_node_desc(app, ieee):
    with patch.object(app, "_remove_device", wraps=app._remove_device) as remove_device:
        await _remove(app, ieee, [0], has_node_desc=False)
        assert remove_device.await_count == 1


@pytest.mark.parametrize("rejoin", [False, True])
@pytest.mark.parametrize("remove_children", [False, True])
async def test_remove_leave_options(
    app, make_initialized_device, remove_children, rejoin
):
    """The options reach the device. Its parent is told whether it may rejoin."""
    device = make_initialized_device(app)
    device.node_desc.logical_type = zdo_t.LogicalType.EndDevice
    parent = make_initialized_device(app)
    app.topology.neighbors[parent.ieee] = [make_neighbor_from_device(device)]

    with (
        patch.object(device.zdo, "leave", AsyncMock()) as leave,
        patch.object(parent.zdo, "Mgmt_Leave_req", AsyncMock()) as parent_leave,
    ):
        await app.remove(device.ieee, remove_children=remove_children, rejoin=rejoin)
        await asyncio.gather(*app._tasks, *parent.zdo._tasks)

    assert leave.mock_calls == [call(remove_children=remove_children, rejoin=rejoin)]

    [(ieee, options)] = [c.args for c in parent_leave.await_args_list]
    assert ieee == device.ieee
    assert (parent.zdo.LeaveOptions.Rejoin in options) == rejoin


async def test_remove_tears_down_device_after_leave_response(app, ieee):
    """The leave response of an uninitialized device must not restart initialization."""
    loop_errors = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: loop_errors.append(context)
    )

    dev = app.add_device(ieee, 0x9C52)
    assert not dev.is_initialized

    sent = []

    async def send_packet(packet):
        sent.append(packet)

    app.send_packet = AsyncMock(side_effect=send_packet)

    await app.remove(ieee)
    for _i in range(1, 20):
        await asyncio.sleep(0)

    # The leave request was sent, respond to it like the device would
    assert [p.cluster_id for p in sent] == [zdo_t.ZDOCmd.Mgmt_Leave_req]
    tsn = sent[0].tsn

    app.packet_received(
        t.ZigbeePacket(
            src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=dev.nwk),
            src_ep=0,
            dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
            dst_ep=0,
            tsn=tsn,
            profile_id=0,
            cluster_id=zdo_t.ZDOCmd.Mgmt_Leave_rsp,
            data=t.SerializableBytes(bytes([tsn, zdo_t.Status.SUCCESS])),
        )
    )

    for _i in range(1, 20):
        await asyncio.sleep(0)

    # The leave response re-scheduled initialization, which sent one request before
    # the device was torn down together with its tasks
    assert [p.cluster_id for p in sent] == [
        zdo_t.ZDOCmd.Mgmt_Leave_req,
        zdo_t.ZDOCmd.Node_Desc_req,
    ]
    assert ieee not in app.devices
    assert not dev.initializing
    assert not dev._tasks
    assert not dev._on_remove_callbacks

    # Nothing else is sent to the departed device afterwards
    num_sent = len(sent)
    await asyncio.sleep(0.1)
    assert len(sent) == num_sent

    # Cancelling the tracked initialize task did not blow up its done callback
    assert loop_errors == []


async def test_remove_tears_down_replacement_device(app, ieee):
    """A distinct object registered under the same IEEE during removal is removed too."""
    old_dev = app.add_device(ieee, 0x1234)
    old_dev.on_remove = MagicMock(wraps=old_dev.on_remove)

    leave_started = asyncio.Event()
    leave_finished = asyncio.Event()

    async def leave(*args, **kwargs):
        leave_started.set()
        await leave_finished.wait()
        return [zdo_t.Status.SUCCESS]

    old_dev.zdo.leave = AsyncMock(side_effect=leave)

    await app.remove(ieee)
    await leave_started.wait()

    new_dev = app.add_device(ieee, 0x1234)
    assert new_dev is not old_dev
    new_dev.on_remove = MagicMock(wraps=new_dev.on_remove)

    leave_finished.set()

    for _i in range(1, 20):
        await asyncio.sleep(0)

    assert ieee not in app.devices
    assert old_dev.on_remove.call_count == 1
    assert new_dev.on_remove.call_count == 1
    assert not old_dev._tasks
    assert not new_dev._on_remove_callbacks


def test_add_device(app, ieee):
    app.add_device(ieee, 8)
    app.add_device(ieee, 9)
    assert app.get_device(ieee).nwk == 9


def test_get_device_nwk(app, ieee):
    dev = app.add_device(ieee, 8)
    assert app.get_device(nwk=8) is dev


def test_get_device_ieee(app, ieee):
    dev = app.add_device(ieee, 8)
    assert app.get_device(ieee=ieee) is dev


def test_get_device_both(app, ieee):
    dev = app.add_device(ieee, 8)
    assert app.get_device(ieee=ieee, nwk=8) is dev


def test_get_device_missing(app, ieee):
    with pytest.raises(KeyError):
        app.get_device(nwk=8)


def test_device_property(app):
    app.add_device(nwk=0x0000, ieee=NCP_IEEE)
    assert app._device is app.get_device(ieee=NCP_IEEE)


def test_get_sequence(app):
    """Sequence numbers fit into a byte."""
    sequence = [App.get_sequence(app) for _ in range(512)]
    assert sequence == [*range(1, 256), 0] * 2


async def test_register_endpoints():
    """The configured endpoints are registered after the default ones."""
    descriptor = {
        "endpoint": 5,
        "profile": 0x0104,
        "device_type": 0x0051,
        "device_version": 0,
        "input_clusters": [0x0000],
        "output_clusters": [0x0006],
    }
    app = make_app({conf.CONF_ADDITIONAL_ENDPOINTS: [descriptor]})

    with patch.object(app, "add_endpoint") as add_endpoint:
        await app.register_endpoints()

    descriptors = [c.args[0] for c in add_endpoint.await_args_list]
    assert [d.endpoint for d in descriptors] == [1, 2, 242, 5]
    assert descriptors[-1] == zdo_t.SimpleDescriptor(**descriptor)


def test_ieee(app):
    assert app.state.node_info.ieee


def test_nwk(app):
    assert app.state.node_info.nwk is not None


def test_config(app):
    assert app.config == app._config


def test_deserialize(app, ieee):
    dev = MagicMock()
    app.deserialize(dev, 1, 1, b"")
    assert dev.deserialize.call_count == 1


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_handle_message_shim(app):
    dev = MagicMock()
    dev.nwk = 0x1234

    app.packet_received = MagicMock(spec_set=app.packet_received)
    app.handle_message(dev, 260, 1, 2, 3, b"data")

    assert app.packet_received.mock_calls == [
        call(
            t.ZigbeePacket(
                profile_id=260,
                cluster_id=1,
                src_ep=2,
                dst_ep=3,
                data=t.SerializableBytes(b"data"),
                src=t.AddrModeAddress(
                    addr_mode=t.AddrMode.NWK,
                    address=0x1234,
                ),
                dst=t.AddrModeAddress(
                    addr_mode=t.AddrMode.NWK,
                    address=0x0000,
                ),
            )
        )
    ]


@patch("zigpy.device.Device.is_initialized", new_callable=PropertyMock)
async def test_handle_message_uninitialized_dev(is_init_mock, app, ieee):
    uninitialized_packet_handler = MagicMock()
    app.register_uninitialized_packet_handler(uninitialized_packet_handler)

    dev = app.add_device(ieee, 0x1234)
    dev.packet_received = MagicMock()
    is_init_mock.return_value = False

    assert not dev.initializing

    def make_packet(
        profile_id: int, cluster_id: int, src_ep: int, dst_ep: int, data: bytes
    ) -> t.ZigbeePacket:
        return t.ZigbeePacket(
            profile_id=profile_id,
            cluster_id=cluster_id,
            src_ep=src_ep,
            dst_ep=dst_ep,
            data=t.SerializableBytes(data),
            src=t.AddrModeAddress(
                addr_mode=t.AddrMode.NWK,
                address=dev.nwk,
            ),
            dst=t.AddrModeAddress(
                addr_mode=t.AddrMode.NWK,
                address=0x0000,
            ),
        )

    # Power Configuration cluster not allowed, no endpoints
    app.packet_received(
        make_packet(profile_id=260, cluster_id=0x0001, src_ep=1, dst_ep=1, data=b"test")
    )
    assert dev.packet_received.call_count == 0
    assert uninitialized_packet_handler.call_count == 1

    # Device should be completing initialization
    assert dev.initializing

    # ZDO is allowed
    app.packet_received(
        make_packet(profile_id=260, cluster_id=0x0000, src_ep=0, dst_ep=0, data=b"test")
    )
    assert dev.packet_received.call_count == 1

    # Endpoint is uninitialized but Basic attribute read responses still work
    ep = dev.add_endpoint(1)
    app.packet_received(
        make_packet(profile_id=260, cluster_id=0x0000, src_ep=1, dst_ep=1, data=b"test")
    )
    assert dev.packet_received.call_count == 2

    # Others still do not
    app.packet_received(
        make_packet(profile_id=260, cluster_id=0x0001, src_ep=1, dst_ep=1, data=b"test")
    )
    assert dev.packet_received.call_count == 2
    assert uninitialized_packet_handler.call_count == 2

    # They work after the endpoint is initialized
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    app.packet_received(
        make_packet(profile_id=260, cluster_id=0x0001, src_ep=1, dst_ep=1, data=b"test")
    )
    assert dev.packet_received.call_count == 3
    assert uninitialized_packet_handler.call_count == 2


def test_get_dst_address(app):
    r = app.get_dst_address(MagicMock())
    assert r.addrmode == 3
    assert r.endpoint == 1


def test_props(app):
    assert app.state.network_info.channel is not None
    assert app.state.network_info.channel_mask is not None
    assert app.state.network_info.extended_pan_id is not None
    assert app.state.network_info.pan_id is not None
    assert app.state.network_info.nwk_update_id is not None


async def test_remove_parent_devices(app, make_initialized_device):
    """Test removing an end device with parents."""

    end_device = make_initialized_device(app)
    end_device.node_desc.logical_type = zdo_t.LogicalType.EndDevice

    router_1 = make_initialized_device(app)
    router_1.node_desc.logical_type = zdo_t.LogicalType.Router

    router_2 = make_initialized_device(app)
    router_2.node_desc.logical_type = zdo_t.LogicalType.Router

    parent = make_initialized_device(app)

    app.topology.neighbors[router_1.ieee] = [
        make_neighbor_from_device(router_2),
        make_neighbor_from_device(parent),
    ]
    app.topology.neighbors[router_2.ieee] = [
        make_neighbor_from_device(parent),
        make_neighbor_from_device(router_1),
    ]
    app.topology.neighbors[parent.ieee] = [
        make_neighbor_from_device(router_2),
        make_neighbor_from_device(router_1),
        make_neighbor_from_device(end_device),
        make_neighbor(ieee=make_ieee(123), nwk=0x9876),
    ]

    p1 = patch.object(end_device.zdo, "leave", AsyncMock())
    p2 = patch.object(end_device.zdo, "request", AsyncMock())
    p3 = patch.object(parent.zdo, "leave", AsyncMock())
    p4 = patch.object(parent.zdo, "request", AsyncMock())
    p5 = patch.object(router_1.zdo, "leave", AsyncMock())
    p6 = patch.object(router_1.zdo, "request", AsyncMock())
    p7 = patch.object(router_2.zdo, "leave", AsyncMock())
    p8 = patch.object(router_2.zdo, "request", AsyncMock())

    with p1, p2, p3, p4, p5, p6, p7, p8:
        await app.remove(end_device.ieee)
        for _i in range(1, 60):
            await asyncio.sleep(0)

        assert end_device.zdo.leave.await_count == 1
        assert end_device.zdo.request.await_count == 0
        assert router_1.zdo.leave.await_count == 0
        assert router_1.zdo.request.await_count == 0
        assert router_2.zdo.leave.await_count == 0
        assert router_2.zdo.request.await_count == 0
        assert parent.zdo.leave.await_count == 0
        assert parent.zdo.request.await_count == 1


@patch("zigpy.device.Device.schedule_initialize", new_callable=MagicMock)
@patch("zigpy.device.Device.schedule_group_membership_scan", new_callable=MagicMock)
@patch("zigpy.device.Device.is_initialized", new_callable=PropertyMock)
async def test_device_join_rejoin(is_init_mock, group_scan_mock, init_mock, app, ieee):
    app.listener_event = MagicMock()
    is_init_mock.return_value = False

    # First join is treated as a new join
    app.handle_join(0x0001, ieee, None)
    app.listener_event.assert_called_once_with("device_joined", ANY)
    app.listener_event.reset_mock()
    init_mock.assert_called_once()
    init_mock.reset_mock()

    # Second join with the same NWK is just a reset, not a join
    app.handle_join(0x0001, ieee, None)
    app.listener_event.assert_not_called()
    group_scan_mock.assert_not_called()

    # Since the device is still partially initialized, re-initialize it
    init_mock.assert_called_once()
    init_mock.reset_mock()

    # Another join with the same NWK but initialized will trigger a group re-scan
    is_init_mock.return_value = True

    app.handle_join(0x0001, ieee, None)
    is_init_mock.return_value = True
    app.listener_event.assert_not_called()
    group_scan_mock.assert_called_once()
    group_scan_mock.reset_mock()
    init_mock.assert_not_called()

    # Join with a different NWK but the same IEEE is a re-join
    app.handle_join(0x0002, ieee, None)
    app.listener_event.assert_called_once_with("device_joined", ANY)
    group_scan_mock.assert_not_called()
    init_mock.assert_called_once()


async def test_get_device(app):
    """The active coordinator is preferred over others loaded from the database."""

    app.add_device(t.EUI64.convert("11:11:11:11:22:22:22:22"), 0x0000)

    await app.startup()

    dev_2 = app.add_device(app.state.node_info.ieee, 0x0000)
    app.add_device(t.EUI64.convert("11:11:11:11:22:22:22:33"), 0x0000)

    assert app.get_device(nwk=0x0000) is dev_2


async def test_probe_success():
    config = {"path": "/dev/test"}

    with (
        patch.object(App, "connect") as connect,
        patch.object(App, "disconnect") as disconnect,
    ):
        result = await App.probe(config)

    assert set(config.items()) <= set(result.items())

    assert connect.await_count == 1
    assert disconnect.await_count == 1


async def test_probe_failure():
    config = {"path": "/dev/test"}

    with (
        patch.object(App, "connect", side_effect=asyncio.TimeoutError) as connect,
        patch.object(App, "disconnect") as disconnect,
    ):
        result = await App.probe(config)

    assert result is False

    assert connect.await_count == 1
    assert disconnect.await_count == 1


async def test_form_network(app):
    with patch.object(app, "write_network_info") as write1:
        await app.form_network()

    with patch.object(app, "write_network_info") as write2:
        await app.form_network()

    nwk_info1 = write1.mock_calls[0].kwargs["network_info"]
    node_info1 = write1.mock_calls[0].kwargs["node_info"]

    nwk_info2 = write2.mock_calls[0].kwargs["network_info"]
    node_info2 = write2.mock_calls[0].kwargs["node_info"]

    assert node_info1 == node_info2

    # Critical network settings are randomized
    assert nwk_info1.extended_pan_id != nwk_info2.extended_pan_id
    assert nwk_info1.pan_id != nwk_info2.pan_id
    assert nwk_info1.network_key != nwk_info2.network_key

    # The well-known TCLK is used
    assert (
        nwk_info1.tc_link_key.key
        == nwk_info2.tc_link_key.key
        == t.KeyData(b"ZigBeeAlliance09")
    )

    assert nwk_info1.channel in (11, 15, 20, 25)


async def test_form_network_settings():
    """Every configured setting is written to the radio, unchanged."""
    app = make_app(
        {
            conf.CONF_NWK: {
                conf.CONF_NWK_CHANNEL: 20,
                conf.CONF_NWK_PAN_ID: 0x1234,
                conf.CONF_NWK_EXTENDED_PAN_ID: "11:22:33:44:55:66:77:88",
                conf.CONF_NWK_KEY: list(range(16)),
                conf.CONF_NWK_KEY_SEQ: 3,
                conf.CONF_NWK_TC_ADDRESS: "aa:bb:cc:dd:ee:ff:00:11",
                conf.CONF_NWK_TC_LINK_KEY: list(range(16, 32)),
                conf.CONF_NWK_UPDATE_ID: 5,
            }
        }
    )

    await app.form_network()

    assert app.write_network_info.mock_calls == [
        call(
            network_info=zigpy.state.NetworkInfo(
                extended_pan_id=t.ExtendedPanId.convert("11:22:33:44:55:66:77:88"),
                pan_id=t.PanId(0x1234),
                nwk_update_id=5,
                nwk_manager_id=t.NWK(0x0000),
                channel=20,
                channel_mask=t.Channels.CHANNEL_20,
                security_level=5,
                network_key=zigpy.state.Key(key=t.KeyData(range(16)), seq=3),
                tc_link_key=zigpy.state.Key(
                    key=t.KeyData(range(16, 32)),
                    partner_ieee=t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:11"),
                ),
                tx_power=conf.CONF_NWK_TX_POWER_SAFE,
            ),
            node_info=zigpy.state.NodeInfo(
                nwk=t.NWK(0x0000),
                ieee=t.EUI64.UNKNOWN,
                logical_type=zdo_t.LogicalType.Coordinator,
            ),
        )
    ]


@pytest.mark.parametrize("app_cls", [App, FeaturelessApp])
@pytest.mark.parametrize(
    ("config_override", "expected_tx_power", "should_warn"),
    [
        # No config: uses safe default
        ({}, 8, False),
        # Explicit tx_power configured: uses configured value
        ({"network": {"tx_power": 10}}, 10, False),
        ({"network": {"tx_power": -5}}, -5, False),
        ({"network": {"tx_power": 20}}, 20, True),
        # Country code configured: uses recommended power for country
        ({"network": {"country_code": "US"}}, 8, False),
        # Both country_code and explicit tx_power: uses explicit (ignores country)
        ({"network": {"country_code": "US", "tx_power": 9}}, 9, False),
    ],
)
@pytest.mark.filterwarnings("ignore::UserWarning")
async def test_form_network_tx_power(
    app_cls: type[zigpy.application.ControllerApplication],
    config_override: dict | None,
    expected_tx_power: int,
    should_warn: bool,
    caplog,
):
    app = make_app(config_override, app_base=app_cls)

    with (
        patch.object(app, "write_network_info") as write,
        caplog.at_level(logging.WARNING),
    ):
        await app.form_network()

        if should_warn:
            assert "Increasing the TX power" in caplog.text
        else:
            assert "Increasing the TX power" not in caplog.text

    nwk_info = write.mock_calls[0].kwargs["network_info"]
    assert nwk_info.tx_power == expected_tx_power


@pytest.mark.parametrize(
    ("app_cls", "config_override", "expected_tx_power"),
    [
        # No config: nothing is adjusted
        (App, {}, None),
        # Explicit tx_power configured: use configured value
        (App, {"network": {"tx_power": 10}}, 10),
        (App, {"network": {"tx_power": -5}}, -5),
        # Country code configured, no explicit tx_power: returns recommended power
        (App, {"network": {"country_code": "US"}}, 8),
        (App, {"network": {"country_code": "NL"}}, 10),
        # Both tx_power and country_code: prioritizes explicit
        (App, {"network": {"tx_power": 15, "country_code": "US"}}, 8),
        (App, {"network": {"tx_power": 15, "country_code": "NL"}}, 10),
        # With no firmware support, we have no way to detect maximums
        (FeaturelessApp, {"network": {"tx_power": 15, "country_code": "US"}}, 15),
        (FeaturelessApp, {"network": {"tx_power": 15, "country_code": "NL"}}, 15),
    ],
)
@pytest.mark.filterwarnings("ignore:Increasing the TX power:UserWarning")
async def test_startup_tx_power_config(
    app_cls: type[zigpy.application.ControllerApplication],
    config_override: dict,
    expected_tx_power: int | None,
) -> None:
    app = make_app(config_override, app_base=app_cls)

    with patch.object(app, "_set_tx_power", wraps=app._set_tx_power) as set_tx_power:
        await app.initialize()

    try:
        tx_power = set_tx_power.mock_calls[0].args[0]
    except IndexError:
        tx_power = None

    assert tx_power == expected_tx_power


@mock.patch("zigpy.util.pick_optimal_channel", return_value=22)
async def test_form_network_find_best_channel(pick_optimal_channel):
    app = make_app({conf.CONF_NWK: {conf.CONF_NWK_CHANNELS: [14, 22]}})
    orig_start_network = app.start_network

    async def start_network(*args, **kwargs):
        start_network.await_count += 1

        if start_network.await_count == 1:
            raise NetworkNotFormed

        return await orig_start_network(*args, **kwargs)

    start_network.await_count = 0
    app.start_network = start_network

    with patch.object(app, "write_network_info") as write:
        with patch.object(
            app.backups, "create_backup", wraps=app.backups.create_backup
        ) as create_backup:
            await app.form_network()

    assert start_network.await_count == 2

    # A temporary network will be formed first
    nwk_info1 = write.mock_calls[0].kwargs["network_info"]
    assert nwk_info1.channel == 14
    assert nwk_info1.stack_specific == {"form_quickly": True}

    # Then, after the scan, a better channel is chosen from the configured ones
    channels = t.Channels.from_channel_list([14, 22])
    pick_optimal_channel.assert_called_once_with(
        dict.fromkeys(range(11, 26 + 1), 80), channels=channels
    )
    nwk_info2 = write.mock_calls[1].kwargs["network_info"]
    assert nwk_info2.channel == 22
    assert nwk_info2.stack_specific == {}

    # Only a single backup will be present
    assert create_backup.await_count == 1


async def test_startup_formed():
    app = make_app({})
    app.start_network = AsyncMock(wraps=app.start_network)
    app.form_network = AsyncMock()
    app.permit = AsyncMock()

    await app.startup(auto_form=False)

    assert app.start_network.await_count == 1
    assert app.form_network.await_count == 0
    assert app.permit.await_args_list == [call(0)]


async def test_startup_not_formed():
    app = make_app({})
    app.start_network = AsyncMock(wraps=app.start_network)
    app.form_network = AsyncMock()
    app.load_network_info = AsyncMock(
        side_effect=[NetworkNotFormed(), NetworkNotFormed(), None]
    )
    app.permit = AsyncMock()

    app.backups.backups = []
    app.backups.restore_backup = AsyncMock()

    with pytest.raises(NetworkNotFormed):
        await app.startup(auto_form=False)

    assert app.start_network.await_count == 0
    assert app.form_network.await_count == 0
    assert app.permit.await_count == 0

    await app.startup(auto_form=True)

    assert app.start_network.await_count == 1
    assert app.form_network.await_count == 1
    assert app.permit.await_count == 1
    assert app.backups.restore_backup.await_count == 0


async def test_startup_not_formed_with_backup():
    app = make_app({})
    app.start_network = AsyncMock(wraps=app.start_network)
    app.load_network_info = AsyncMock(side_effect=[NetworkNotFormed(), None])
    app.permit = AsyncMock()

    app.backups.restore_backup = AsyncMock()
    app.backups.backups = [sentinel.OLD_BACKUP, sentinel.NEW_BACKUP]

    await app.startup(auto_form=True)

    assert app.start_network.await_count == 1
    app.backups.restore_backup.assert_called_once_with(sentinel.NEW_BACKUP)


@pytest.mark.parametrize("backups", [False, True])
@pytest.mark.parametrize("scans", [False, True])
@pytest.mark.parametrize(
    ("ota", "broadcasts"), [(False, True), (True, False), (True, True)]
)
async def test_startup_periodic_tasks(backups, scans, ota, broadcasts):
    """The periodic tasks are started as configured.

    The periods of backups and scans are in minutes, those of OTA checks in seconds.
    """
    app = make_app(
        {
            conf.CONF_NWK_BACKUP_ENABLED: backups,
            conf.CONF_NWK_BACKUP_PERIOD: 10,
            conf.CONF_TOPO_SCAN_ENABLED: scans,
            conf.CONF_TOPO_SCAN_PERIOD: 20,
            conf.CONF_OTA: {
                conf.CONF_OTA_ENABLED: ota,
                conf.CONF_OTA_PROVIDERS: [],
                conf.CONF_OTA_BROADCAST_ENABLED: broadcasts,
                conf.CONF_OTA_BROADCAST_INITIAL_DELAY: 30,
                conf.CONF_OTA_BROADCAST_INTERVAL: 40,
            },
        }
    )

    with (
        patch.object(app.backups, "start_periodic_backups") as start_backups,
        patch.object(app.topology, "start_periodic_scans") as start_scans,
        patch.object(app.ota, "start_periodic_broadcasts") as start_broadcasts,
        patch.object(app.green_power, "startup") as start_green_power,
    ):
        await app.startup()

    assert start_backups.mock_calls == [call(period=600)] * backups
    assert start_scans.mock_calls == [call(period=1200)] * scans
    assert start_broadcasts.mock_calls == [call(initial_delay=30, interval=40)] * (
        ota and broadcasts
    )
    assert start_green_power.await_count == 1


def with_attributes(obj, **attrs):
    for k, v in attrs.items():
        setattr(obj, k, v)

    return obj


@pytest.mark.parametrize(
    "error",
    [
        with_attributes(OSError("Network is unreachable"), errno=errno.ENETUNREACH),
        ConnectionRefusedError(),
    ],
)
async def test_startup_failure_transient_error(error):
    app = make_app({conf.CONF_NWK_BACKUP_ENABLED: False})

    with patch.object(app, "connect", side_effect=[error]):
        with pytest.raises(TransientConnectionError):
            await app.startup()


@patch("zigpy.backups.BackupManager.from_network_state")
@patch("zigpy.backups.BackupManager.most_recent_backup")
async def test_initialize_compatible_backup(
    mock_most_recent_backup, mock_backup_from_state
):
    app = make_app({conf.CONF_NWK_VALIDATE_SETTINGS: True})
    mock_backup_from_state.return_value.is_compatible_with.return_value = True

    await app.initialize()

    mock_backup_from_state.return_value.is_compatible_with.assert_called_once()
    mock_most_recent_backup.assert_called_once()


@patch("zigpy.backups.BackupManager.from_network_state")
@patch("zigpy.backups.BackupManager.most_recent_backup")
async def test_initialize_incompatible_backup(
    mock_most_recent_backup, mock_backup_from_state
):
    app = make_app({conf.CONF_NWK_VALIDATE_SETTINGS: True})
    mock_backup_from_state.return_value.is_compatible_with.return_value = False

    with pytest.raises(NetworkSettingsInconsistent) as exc:
        await app.initialize()

    mock_backup_from_state.return_value.is_compatible_with.assert_called_once()
    mock_most_recent_backup.assert_called_once()

    assert exc.value.old_state is mock_most_recent_backup()
    assert exc.value.new_state is mock_backup_from_state.return_value


async def test_relays_received_device_exists(app):
    device = MagicMock()

    app._discover_unknown_device = AsyncMock(spec_set=app._discover_unknown_device)
    app.get_device = MagicMock(spec_set=app.get_device, return_value=device)
    app.handle_relays(nwk=0x1234, relays=[0x5678, 0xABCD])

    app.get_device.assert_called_once_with(nwk=0x1234)
    assert device.relays == [0x5678, 0xABCD]
    assert app._discover_unknown_device.call_count == 0


async def test_relays_received_device_does_not_exist(app):
    app._discover_unknown_device = AsyncMock(spec_set=app._discover_unknown_device)
    app.get_device = MagicMock(wraps=app.get_device)
    app.handle_relays(nwk=0x1234, relays=[0x5678, 0xABCD])

    app.get_device.assert_called_once_with(nwk=0x1234)
    app._discover_unknown_device.assert_called_once_with(nwk=0x1234)


async def test_request_concurrency():
    current_concurrency = 0
    peak_concurrency = 0

    class SlowApp(App):
        async def _send_packet(self, packet):
            nonlocal current_concurrency, peak_concurrency

            current_concurrency += 1
            peak_concurrency = max(peak_concurrency, current_concurrency)

            await asyncio.sleep(0.1)
            current_concurrency -= 1

            if packet % 10 == 7:
                # Fail randomly
                raise DeliveryError("Failure")

    app = make_app({conf.CONF_MAX_CONCURRENT_REQUESTS: 16}, app_base=SlowApp)

    assert current_concurrency == 0
    assert peak_concurrency == 0

    await asyncio.gather(
        *[
            app.send_packet(t.ZigbeePacket(priority=t.PacketPriority.HIGH))
            for i in range(100)
        ],
        return_exceptions=True,
    )

    assert current_concurrency == 0
    assert peak_concurrency == 16


@pytest.fixture
def device():
    device = MagicMock(spec=zigpy.device.ZigbeeDevice)
    device.nwk = 0xABCD
    device.ieee = t.EUI64.convert("aa:bb:cc:dd:11:22:33:44")
    device._concurrent_requests_semaphore = MagicMock()

    return device


@pytest.fixture
def packet(app, device):
    return t.ZigbeePacket(
        src=t.AddrModeAddress(
            addr_mode=t.AddrMode.NWK, address=app.state.node_info.nwk
        ),
        src_ep=0x9A,
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
        dst_ep=0xBC,
        tsn=0xDE,
        profile_id=0x1234,
        cluster_id=0x0006,
        data=t.SerializableBytes(b"test data"),
        source_route=None,
        extended_timeout=False,
        tx_options=t.TransmitOptions.NONE,
    )


async def test_request(app, device, packet):
    app.build_source_route_to = MagicMock(spec_set=app.build_source_route_to)

    async def send_request(app, **kwargs):
        kwargs = {
            "device": device,
            "profile": 0x1234,
            "cluster": 0x0006,
            "src_ep": 0x9A,
            "dst_ep": 0xBC,
            "sequence": 0xDE,
            "data": b"test data",
            "expect_reply": True,
            "use_ieee": False,
            "extended_timeout": False,
            **kwargs,
        }

        return await app.request(**kwargs)

    # Test sending with NWK
    status, msg = await send_request(app)
    assert status == zigpy.zcl.foundation.Status.SUCCESS
    assert isinstance(msg, str)

    app.send_packet.assert_called_once_with(
        packet.replace(priority=t.PacketPriority.NORMAL)
    )
    app.send_packet.reset_mock()

    # Test sending with IEEE
    await send_request(app, use_ieee=True)
    app.send_packet.assert_called_once_with(
        packet.replace(
            src=t.AddrModeAddress(
                addr_mode=t.AddrMode.IEEE,
                address=app.state.node_info.ieee,
            ),
            dst=t.AddrModeAddress(
                addr_mode=t.AddrMode.IEEE,
                address=device.ieee,
            ),
            priority=t.PacketPriority.NORMAL,
        )
    )
    app.send_packet.reset_mock()

    # Source routing leaves the route to the radio
    app.build_source_route_to.return_value = [0x000A, 0x000B]

    with patch.dict(app.config, {conf.CONF_SOURCE_ROUTING: True}):
        await send_request(app)

    assert app.build_source_route_to.mock_calls == []
    assert app.send_packet.mock_calls == [
        call(packet.replace(priority=t.PacketPriority.NORMAL))
    ]
    app.send_packet.reset_mock()

    # Test sending without waiting for a reply
    status, msg = await send_request(app, expect_reply=False)

    app.send_packet.assert_called_once_with(
        packet.replace(
            tx_options=t.TransmitOptions.ACK, priority=t.PacketPriority.NORMAL
        )
    )
    app.send_packet.reset_mock()

    # Test explicit ACK control (enabled)
    status, msg = await send_request(app, ask_for_ack=True)

    app.send_packet.assert_called_once_with(
        packet.replace(
            tx_options=t.TransmitOptions.ACK, priority=t.PacketPriority.NORMAL
        )
    )
    app.send_packet.reset_mock()

    # Test explicit ACK control (disabled)
    status, msg = await send_request(app, ask_for_ack=False)

    app.send_packet.assert_called_once_with(
        packet.replace(
            tx_options=t.TransmitOptions(0), priority=t.PacketPriority.NORMAL
        )
    )
    app.send_packet.reset_mock()

    # Test the longer timeout for sleepy devices
    await send_request(app, extended_timeout=True)

    app.send_packet.assert_called_once_with(
        packet.replace(extended_timeout=True, priority=t.PacketPriority.NORMAL)
    )


async def test_force_route_discovery(app, device, packet) -> None:
    await app.request(
        device=device,
        profile=0x1234,
        cluster=0x0006,
        src_ep=0x9A,
        dst_ep=0xBC,
        sequence=0xDE,
        data=b"test data",
        expect_reply=True,
        use_ieee=False,
        extended_timeout=False,
        force_route_discovery=True,
    )

    assert app.send_packet.mock_calls == [
        call(
            packet.replace(
                tx_options=packet.tx_options | t.TransmitOptions.FORCE_ROUTE_DISCOVERY,
                priority=t.PacketPriority.NORMAL,
            )
        ),
    ]


async def test_request_aps_encryption(app, device, packet) -> None:
    await app.request(
        device=device,
        profile=0x1234,
        cluster=0x0006,
        src_ep=0x9A,
        dst_ep=0xBC,
        sequence=0xDE,
        data=b"test data",
        expect_reply=True,
        use_ieee=False,
        extended_timeout=False,
        aps_encryption=True,
    )

    assert app.send_packet.mock_calls == [
        call(
            packet.replace(
                tx_options=packet.tx_options | t.TransmitOptions.APS_Encryption,
                priority=t.PacketPriority.NORMAL,
            )
        ),
    ]


def test_build_source_route_has_relays(app):
    device = MagicMock()
    device.relays = [0x1234, 0x5678]

    assert app.build_source_route_to(device) == [0x5678, 0x1234]


def test_build_source_route_no_relays(app):
    device = MagicMock()
    device.relays = None

    assert app.build_source_route_to(device) is None


async def test_send_mrequest(app, packet):
    status, msg = await app.mrequest(
        group_id=0xABCD,
        profile=0x1234,
        cluster=0x0006,
        src_ep=0x9A,
        sequence=0xDE,
        data=b"test data",
        hops=12,
        non_member_radius=34,
    )
    assert status == zigpy.zcl.foundation.Status.SUCCESS
    assert isinstance(msg, str)

    app.send_packet.assert_called_once_with(
        packet.replace(
            dst=t.AddrModeAddress(addr_mode=t.AddrMode.Group, address=0xABCD),
            dst_ep=None,
            radius=12,
            non_member_radius=34,
            tx_options=t.TransmitOptions.NONE,
            priority=t.PacketPriority.NORMAL,
        )
    )


async def test_send_broadcast(app, packet):
    status, msg = await app.broadcast(
        profile=0x1234,
        cluster=0x0006,
        src_ep=0x9A,
        dst_ep=0xBC,
        grpid=0x0000,  # unused
        radius=12,
        sequence=0xDE,
        data=b"test data",
        broadcast_address=t.BroadcastAddress.RX_ON_WHEN_IDLE,
    )
    assert status == zigpy.zcl.foundation.Status.SUCCESS
    assert isinstance(msg, str)

    app.send_packet.assert_called_once_with(
        packet.replace(
            dst=t.AddrModeAddress(
                addr_mode=t.AddrMode.Broadcast,
                address=t.BroadcastAddress.RX_ON_WHEN_IDLE,
            ),
            radius=12,
            tx_options=t.TransmitOptions.NONE,
            priority=t.PacketPriority.NORMAL,
        )
    )


@pytest.fixture
def zdo_packet(app, device):
    return t.ZigbeePacket(
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
        dst=t.AddrModeAddress(
            addr_mode=t.AddrMode.NWK, address=app.state.node_info.nwk
        ),
        src_ep=0x00,  # ZDO
        dst_ep=0x00,
        tsn=0xDE,
        profile_id=0x0000,
        cluster_id=0x0000,
        data=t.SerializableBytes(b""),
        source_route=None,
        extended_timeout=False,
        tx_options=t.TransmitOptions.ACK,
        lqi=123,
        rssi=-80,
    )


@patch("zigpy.device.Device.initialize", AsyncMock())
async def test_packet_received_new_device_zdo_announce(app, device, zdo_packet):
    app.handle_join = MagicMock(wraps=app.handle_join)

    zdo_data = zigpy.zdo.ZDO(None)._serialize(
        zdo_t.ZDOCmd.Device_annce,
        *{
            "NWKAddr": device.nwk,
            "IEEEAddr": device.ieee,
            "Capability": 0x00,
        }.values(),
    )

    zdo_packet.cluster_id = zdo_t.ZDOCmd.Device_annce
    zdo_packet.data = t.SerializableBytes(
        t.uint8_t(zdo_packet.tsn).serialize() + zdo_data
    )
    app.packet_received(zdo_packet)

    app.handle_join.assert_called_once_with(
        nwk=device.nwk, ieee=device.ieee, parent_nwk=None
    )

    zigpy_device = app.get_device(ieee=device.ieee)
    assert zigpy_device.lqi == zdo_packet.lqi
    assert zigpy_device.rssi == zdo_packet.rssi


@patch("zigpy.device.Device.initialize", AsyncMock())
async def test_packet_received_new_device_discovery(app, device, zdo_packet):
    app.handle_join = MagicMock(wraps=app.handle_join)

    async def send_packet(packet):
        if packet.dst_ep != 0x00 or packet.cluster_id != zdo_t.ZDOCmd.IEEE_addr_req:
            return

        hdr, args = zigpy.zdo.ZDO(None).deserialize(
            packet.cluster_id, packet.data.serialize()
        )
        assert args == list(
            {
                "NWKAddrOfInterest": device.nwk,
                "RequestType": zdo_t.AddrRequestType.Single,
                "StartIndex": 0,
            }.values()
        )

        zdo_data = zigpy.zdo.ZDO(None)._serialize(
            zdo_t.ZDOCmd.IEEE_addr_rsp,
            *{
                "Status": zdo_t.Status.SUCCESS,
                "IEEEAddr": device.ieee,
                "NWKAddr": device.nwk,
                "NumAssocDev": 0,
                "StartIndex": 0,
                "NWKAddrAssocDevList": [],
            }.values(),
        )

        # Receive the IEEE address reply
        zdo_packet.data = t.SerializableBytes(
            t.uint8_t(zdo_packet.tsn).serialize() + zdo_data
        )
        zdo_packet.cluster_id = zdo_t.ZDOCmd.IEEE_addr_rsp
        app.packet_received(zdo_packet)

    app.send_packet = AsyncMock(side_effect=send_packet)

    # Receive a bogus packet first, to trigger device discovery
    bogus_packet = zdo_packet.replace(dst_ep=0x01, src_ep=0x01)
    app.packet_received(bogus_packet)

    await asyncio.sleep(0.1)

    app.handle_join.assert_called_once_with(
        nwk=device.nwk, ieee=device.ieee, parent_nwk=None, handle_rejoin=False
    )

    zigpy_device = app.get_device(ieee=device.ieee)
    assert zigpy_device.lqi == zdo_packet.lqi
    assert zigpy_device.rssi == zdo_packet.rssi


@patch("zigpy.device.Device.initialize", AsyncMock())
async def test_packet_received_ieee_no_rejoin(app, device, zdo_packet, caplog):
    device.is_initialized = True
    app.devices[device.ieee] = device

    app.handle_join = MagicMock(wraps=app.handle_join)

    zdo_data = zigpy.zdo.ZDO(None)._serialize(
        zdo_t.ZDOCmd.IEEE_addr_rsp,
        *{
            "Status": zdo_t.Status.SUCCESS,
            "IEEEAddr": device.ieee,
            "NWKAddr": device.nwk,
        }.values(),
    )

    zdo_packet.cluster_id = zdo_t.ZDOCmd.IEEE_addr_rsp
    zdo_packet.data = t.SerializableBytes(
        t.uint8_t(zdo_packet.tsn).serialize() + zdo_data
    )
    app.packet_received(zdo_packet)

    assert "joined the network" not in caplog.text

    app.handle_join.assert_called_once_with(
        nwk=device.nwk, ieee=device.ieee, parent_nwk=None, handle_rejoin=False
    )

    assert len(device.schedule_group_membership_scan.mock_calls) == 0
    assert len(device.schedule_initialize.mock_calls) == 0


@patch("zigpy.device.Device.initialize", AsyncMock())
async def test_packet_received_ieee_rejoin(app, device, zdo_packet, caplog):
    device.is_initialized = True
    app.devices[device.ieee] = device

    app.handle_join = MagicMock(wraps=app.handle_join)

    zdo_data = zigpy.zdo.ZDO(None)._serialize(
        zdo_t.ZDOCmd.IEEE_addr_rsp,
        *{
            "Status": zdo_t.Status.SUCCESS,
            "IEEEAddr": device.ieee,
            "NWKAddr": device.nwk + 1,  # NWK has changed
        }.values(),
    )

    zdo_packet.cluster_id = zdo_t.ZDOCmd.IEEE_addr_rsp
    zdo_packet.data = t.SerializableBytes(
        t.uint8_t(zdo_packet.tsn).serialize() + zdo_data
    )
    app.packet_received(zdo_packet)

    assert "joined the network" not in caplog.text

    app.handle_join.assert_called_once_with(
        nwk=device.nwk, ieee=device.ieee, parent_nwk=None, handle_rejoin=False
    )

    assert len(device.schedule_initialize.mock_calls) == 1


async def test_bad_zdo_packet_received(app, device):
    device.is_initialized = True
    app.devices[device.ieee] = device

    bogus_zdo_packet = t.ZigbeePacket(
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
        src_ep=1,
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
        dst_ep=0,  # bad destination endpoint
        tsn=180,
        profile_id=260,
        cluster_id=6,
        data=t.SerializableBytes(b"\x08n\n\x00\x00\x10\x00"),
        lqi=255,
        rssi=-30,
    )

    app.packet_received(bogus_zdo_packet)

    assert len(device.packet_received.mock_calls) == 1


def test_get_device_with_address_nwk(app, device):
    app.devices[device.ieee] = device

    assert (
        app.get_device_with_address(
            t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk)
        )
        is device
    )
    assert (
        app.get_device_with_address(
            t.AddrModeAddress(addr_mode=t.AddrMode.IEEE, address=device.ieee)
        )
        is device
    )

    with pytest.raises(ValueError):
        app.get_device_with_address(
            t.AddrModeAddress(addr_mode=t.AddrMode.Group, address=device.nwk)
        )

    with pytest.raises(KeyError):
        app.get_device_with_address(
            t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk + 1)
        )


async def test_request_future_matching(app, make_initialized_device):
    device = make_initialized_device(app)
    device._packet_debouncer.filter = MagicMock(return_value=False)
    ota = device.endpoints[1].add_output_cluster(clusters.general.Ota.cluster_id)

    orig_listeners = app._req_listeners[device].copy()

    req_hdr, req_cmd = ota._create_request(
        general=False,
        command_id=ota.commands_by_name["query_next_image"].id,
        schema=ota.commands_by_name["query_next_image"].schema,
        disable_default_response=False,
        direction=foundation.Direction.Client_to_Server,
        args=(),
        kwargs={
            "field_control": 0,
            "manufacturer_code": 0x1234,
            "image_type": 0x5678,
            "current_file_version": 0x11112222,
        },
    )

    packet = t.ZigbeePacket(
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
        src_ep=1,
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
        dst_ep=1,
        tsn=req_hdr.tsn,
        profile_id=260,
        cluster_id=ota.cluster_id,
        data=t.SerializableBytes(req_hdr.serialize() + req_cmd.serialize()),
        lqi=255,
        rssi=-30,
    )

    assert app._req_listeners[device] == orig_listeners

    with app.wait_for_response(
        device, [ota.commands_by_name["query_next_image"].schema()]
    ) as rsp_fut:
        # Attach two listeners
        with app.wait_for_response(
            device, [ota.commands_by_name["query_next_image"].schema()]
        ) as rsp_fut2:
            assert app._req_listeners[device]

            # Listeners are resolved FIFO
            app.packet_received(packet)
            assert rsp_fut.done()
            assert not rsp_fut2.done()

            app.packet_received(packet)
            assert rsp_fut.done()
            assert rsp_fut2.done()

            # Unhandled packets are ignored
            app.packet_received(packet)

            rsp_hdr, rsp_cmd = await rsp_fut
            assert rsp_hdr == req_hdr
            assert rsp_cmd == req_cmd
            assert rsp_cmd.current_file_version == 0x11112222

    assert app._req_listeners[device] == orig_listeners


async def test_request_callback_matching(app, make_initialized_device):
    device = make_initialized_device(app)
    device._packet_debouncer.filter = MagicMock(return_value=False)
    ota = device.endpoints[1].add_output_cluster(clusters.general.Ota.cluster_id)

    orig_listeners = app._req_listeners[device].copy()

    req_hdr, req_cmd = ota._create_request(
        general=False,
        command_id=ota.commands_by_name["query_next_image"].id,
        schema=ota.commands_by_name["query_next_image"].schema,
        disable_default_response=False,
        direction=foundation.Direction.Client_to_Server,
        args=(),
        kwargs={
            "field_control": 0,
            "manufacturer_code": 0x1234,
            "image_type": 0x5678,
            "current_file_version": 0x11112222,
        },
    )

    packet = t.ZigbeePacket(
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
        src_ep=1,
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
        dst_ep=1,
        tsn=req_hdr.tsn,
        profile_id=260,
        cluster_id=ota.cluster_id,
        data=t.SerializableBytes(req_hdr.serialize() + req_cmd.serialize()),
        lqi=255,
        rssi=-30,
    )

    mock_callback = mock.Mock()

    assert app._req_listeners[device] == orig_listeners

    with app.callback_for_response(
        device, [ota.commands_by_name["query_next_image"].schema()], mock_callback
    ):
        assert app._req_listeners[device] != orig_listeners

        asyncio.get_running_loop().call_soon(app.packet_received, packet)
        asyncio.get_running_loop().call_soon(app.packet_received, packet)
        asyncio.get_running_loop().call_soon(app.packet_received, packet)

        await asyncio.sleep(0.1)

        assert len(mock_callback.mock_calls) == 3
        assert mock_callback.mock_calls == [mock.call(req_hdr, req_cmd)] * 3

    assert app._req_listeners[device] == orig_listeners


async def test_energy_scan_default(app):
    await app.startup()

    raw_scan_results = [
        170,
        191,
        181,
        165,
        179,
        169,
        196,
        163,
        174,
        162,
        190,
        186,
        191,
        178,
        204,
        187,
    ]
    coordinator = app._device
    coordinator.zdo.Mgmt_NWK_Update_req = AsyncMock(
        return_value=[
            zdo_t.Status.SUCCESS,
            t.Channels.ALL_CHANNELS,
            29,
            10,
            raw_scan_results,
        ]
    )

    results = await app.energy_scan(
        channels=t.Channels.ALL_CHANNELS, duration_exp=2, count=3
    )

    assert len(results) == 16
    assert results == dict(zip(range(11, 26 + 1), raw_scan_results, strict=True))
    assert coordinator.zdo.Mgmt_NWK_Update_req.mock_calls == [
        call(
            zdo_t.NwkUpdate(
                ScanChannels=t.Channels.ALL_CHANNELS, ScanDuration=2, ScanCount=3
            )
        )
    ]


async def test_energy_scan_not_implemented(app):
    """Energy scanning still "works" even when the radio doesn't implement it."""
    await app.startup()
    app._device.zdo.Mgmt_NWK_Update_req.side_effect = TimeoutError()

    results = await app.energy_scan(
        channels=t.Channels.ALL_CHANNELS, duration_exp=2, count=1
    )
    assert results == dict.fromkeys(range(11, 26 + 1), 0)


async def test_startup_broadcast_failure_due_to_interference(app, caplog):
    err = DeliveryError(
        "Failed to deliver packet: <TXStatus.MAC_CHANNEL_ACCESS_FAILURE: 225>", 225
    )

    with mock.patch.object(app, "permit", side_effect=err):
        with caplog.at_level(logging.WARNING):
            await app.startup()

    # The application will still start up, however
    assert "Failed to send startup broadcast" in caplog.text
    assert "interference" in caplog.text


async def test_startup_broadcast_failure_other(app, caplog):
    with mock.patch.object(app, "permit", side_effect=DeliveryError("Error", 123)):
        with pytest.raises(DeliveryError, match="^Error$"):
            await app.startup()


@patch("zigpy.application.CHANNEL_CHANGE_SETTINGS_RELOAD_DELAY_S", 0.1)
@patch("zigpy.application.CHANNEL_CHANGE_BROADCAST_DELAY_S", 0.01)
async def test_move_network_to_new_channel():
    # Disable periodic backups to test on-demand backup creation
    app = make_app({conf.CONF_NWK_BACKUP_ENABLED: False})

    async def nwk_update(*args, **kwargs):
        async def inner():
            await asyncio.sleep(
                zigpy.application.CHANNEL_CHANGE_SETTINGS_RELOAD_DELAY_S * 5
            )
            NwkUpdate = args[0]
            app.state.network_info.channel = list(NwkUpdate.ScanChannels)[0]
            app.state.network_info.nwk_update_id = NwkUpdate.nwkUpdateId

        asyncio.create_task(inner())  # noqa: RUF006

    await app.startup()

    assert app.state.network_info.channel != 26

    with (
        patch.object(
            app._device.zdo, "Mgmt_NWK_Update_req", side_effect=nwk_update
        ) as mock_update,
        patch.object(app.backups, "create_backup", new=AsyncMock()) as mock_backup,
    ):
        await app.move_network_to_channel(new_channel=26, num_broadcasts=10)

        # Verify backup is created to persist the new channel
        assert len(mock_backup.mock_calls) == 1

    assert app.state.network_info.channel == 26
    assert len(mock_update.mock_calls) == 1


async def test_move_network_to_new_channel_noop(app):
    await app.startup()

    old_channel = app.state.network_info.channel

    with patch("zigpy.zdo.broadcast") as mock_broadcast:
        await app.move_network_to_channel(new_channel=old_channel)

    assert app.state.network_info.channel == old_channel
    assert len(mock_broadcast.mock_calls) == 0


async def test_startup_multiple_dblistener(app):
    app._dblistener = AsyncMock()
    app.connect = AsyncMock(side_effect=RuntimeError())

    with pytest.raises(RuntimeError):
        await app.startup()

    with pytest.raises(RuntimeError):
        await app.startup()

    # The database listener will not be shut down automatically
    assert len(app._dblistener.shutdown.mock_calls) == 0


async def test_listener_events(app, make_initialized_device):
    """Listeners hear about initialized devices and every message they send."""
    device = make_initialized_device(app)
    listener = MagicMock()
    app.add_listener(listener)

    app.device_initialized(device)
    assert listener.raw_device_initialized.mock_calls == [call(device)]
    assert listener.device_initialized.mock_calls == [call(device)]

    app.packet_received(
        t.ZigbeePacket(
            src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=device.nwk),
            src_ep=1,
            dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
            dst_ep=2,
            profile_id=260,
            cluster_id=6,
            data=t.SerializableBytes(b"\x18\x01\x0a\x00\x00\x10\x01"),
        )
    )
    assert listener.handle_message.mock_calls == [
        call(device, 260, 6, 1, 2, b"\x18\x01\x0a\x00\x00\x10\x01")
    ]


async def test_connection_lost(app):
    exc = RuntimeError()
    listener = MagicMock()

    app.add_listener(listener)
    app.connection_lost(exc)

    listener.connection_lost.assert_called_with(exc)


async def test_watchdog(app):
    error = RuntimeError()

    app = make_app({})
    app._watchdog_period = 0.1
    app._watchdog_feed = AsyncMock(side_effect=[None, None, error])
    app.connection_lost = MagicMock()

    assert app._watchdog_task is None
    await app.startup()
    assert app._watchdog_task is not None

    # We call it once during startup synchronously
    assert app._watchdog_feed.mock_calls == [call()]
    assert app.connection_lost.mock_calls == []

    await asyncio.sleep(0.5)

    assert app._watchdog_feed.mock_calls == [call(), call(), call()]
    assert app.connection_lost.mock_calls == [call(error)]
    assert app._watchdog_task.done()


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_permit_with_key(app):
    app = make_app({})

    app.permit_with_link_key = AsyncMock()

    with pytest.raises(ValueError):
        await app.permit_with_key(
            node=t.EUI64.convert("aa:bb:cc:dd:11:22:33:44"),
            code=b"invalid code that is far too long and of the wrong parity",
            time_s=60,
        )

    assert app.permit_with_link_key.mock_calls == []

    await app.permit_with_key(
        node=t.EUI64.convert("aa:bb:cc:dd:11:22:33:44"),
        code=bytes.fromhex("11223344556677884AF7"),
        time_s=60,
    )

    assert app.permit_with_link_key.mock_calls == [
        call(
            node=t.EUI64.convert("aa:bb:cc:dd:11:22:33:44"),
            link_key=t.KeyData.convert("41618FC0C83B0E14A589954B16E31466"),
            time_s=60,
        )
    ]


async def test_probe(app):
    class BaudSpecificApp(App):
        _probe_configs = [
            {conf.CONF_DEVICE_BAUDRATE: 57600},
            {conf.CONF_DEVICE_BAUDRATE: 115200},
        ]

        async def connect(self):
            if self._config[conf.CONF_DEVICE][conf.CONF_DEVICE_BAUDRATE] != 115200:
                raise TimeoutError

    # Only one baudrate is valid
    assert (await BaudSpecificApp.probe({conf.CONF_DEVICE_PATH: "/dev/null"})) == {
        conf.CONF_DEVICE_PATH: "/dev/null",
        conf.CONF_DEVICE_BAUDRATE: 115200,
        conf.CONF_DEVICE_FLOW_CONTROL: None,
    }

    class NeverConnectsApp(App):
        async def connect(self):
            raise TimeoutError

    # No settings will work
    assert (await NeverConnectsApp.probe({conf.CONF_DEVICE_PATH: "/dev/null"})) is False


async def test_network_scan(app) -> None:
    beacons = [
        t.NetworkBeacon(
            pan_id=t.NWK(0x1234),
            extended_pan_id=t.EUI64.convert("11:22:33:44:55:66:77:88"),
            channel=11,
            nwk_update_id=1,
            permit_joining=True,
            stack_profile=2,
            lqi=255,
            rssi=-80,
        ),
        t.NetworkBeacon(
            pan_id=t.NWK(0xABCD),
            extended_pan_id=t.EUI64.convert("11:22:33:44:55:66:77:88"),
            channel=15,
            nwk_update_id=2,
            permit_joining=False,
            stack_profile=2,
            lqi=255,
            rssi=-40,
        ),
    ]

    with patch.object(app, "_network_scan") as mock_scan:
        mock_scan.return_value.__aiter__.return_value = beacons

        results = [
            b
            async for b in app.network_scan(
                channels=t.Channels.from_channel_list([11, 15]),
                duration_exp=1,
            )
        ]

    assert results == beacons
    assert mock_scan.mock_calls == [
        call(
            channels=t.Channels.from_channel_list([11, 15]),
            duration_exp=1,
        ),
        call().__aiter__(),
    ]


async def test_packet_capture(app) -> None:
    packets = [
        t.CapturedPacket(
            timestamp=datetime(2021, 1, 1, 0, 0, 0, tzinfo=UTC),
            rssi=-60,
            lqi=250,
            channel=15,
            data=bytes.fromhex("02007f"),
        ),
        t.CapturedPacket(
            timestamp=datetime(2021, 1, 1, 0, 0, 1, tzinfo=UTC),
            rssi=-70,
            lqi=240,
            channel=15,
            data=bytes.fromhex(
                "61886fefbe445600004802653c00001e1228eea3dd0046b8a11c004b120000631ea30c"
                "f9079829433d9b6165c3b56171df2557407024"
            ),
        ),
    ]

    with patch.object(app, "_packet_capture") as mock_capture:
        mock_capture.return_value.__aiter__.return_value = packets

        results = [p async for p in app.packet_capture(channel=15)]

    assert results == packets

    assert packets[0].compute_fcs() == b"\xc8\x3e"
    assert packets[1].compute_fcs() == b"\x63\x7d"

    with patch.object(app, "_packet_capture_change_channel"):
        await app.packet_capture_change_channel(channel=25)
        assert app._packet_capture_change_channel.mock_calls == [call(channel=25)]


async def test_request_priority(app) -> None:
    app._concurrent_requests_semaphore = RequestLimiter(
        max_concurrency=1, capacities={t.PacketPriority.LOW: 1}
    )

    with patch.object(app, "_send_packet", wraps=app._send_packet) as mock_send_packet:
        packet_low = Mock(name="LOW", priority=t.PacketPriority.LOW)
        packet_normal = Mock(name="NORMAL", priority=t.PacketPriority.NORMAL)
        packet_high = Mock(name="HIGH", priority=t.PacketPriority.HIGH)
        packet_critical = Mock(name="CRITICAL", priority=t.PacketPriority.CRITICAL)

        await asyncio.gather(
            app.send_packet(packet_low),
            app.send_packet(packet_normal),
            app.send_packet(packet_high),
            app.send_packet(packet_critical),
        )

    assert mock_send_packet.mock_calls == [
        # The low priority packet made it through first, locking up the queue
        call(packet_low),
        # The critical one bypasses all others even though it's sent last
        call(packet_critical),
        call(packet_high),
        call(packet_normal),
    ]


async def test_request_priority_context_concurrency(app, packet):
    """Test that request_priority contexts work correctly with concurrent tasks."""
    # Limit concurrency to see priority ordering effects
    app._concurrent_requests_semaphore = RequestLimiter(
        max_concurrency=1, capacities={t.PacketPriority.LOW: 1}
    )

    with patch.object(app, "_send_packet", wraps=app._send_packet) as mock_send:

        async def task_with_priority(name: str, priority: int):
            async with app.request_priority(priority):
                await app.send_packet(packet.replace(data=name.encode()))

        # Start multiple concurrent tasks with different priority contexts
        await asyncio.gather(
            asyncio.create_task(task_with_priority("low", t.PacketPriority.LOW)),
            asyncio.create_task(task_with_priority("normal", t.PacketPriority.NORMAL)),
            asyncio.create_task(task_with_priority("high", t.PacketPriority.HIGH)),
            asyncio.create_task(
                task_with_priority("critical", t.PacketPriority.CRITICAL)
            ),
        )

    # Verify packets were processed in priority order, not send order
    assert mock_send.mock_calls == [
        # The low priority task started first but gets processed in priority order
        call(packet.replace(data=b"low")),
        call(packet.replace(data=b"critical")),
        call(packet.replace(data=b"high")),
        call(packet.replace(data=b"normal")),
    ]


async def test_can_write_network_settings(app) -> None:
    # The default is True
    assert await app.can_write_network_settings(
        network_info=app.state.network_info, node_info=app.state.node_info
    )


async def test_shutdown_stops_tasks():
    """The shutdown cancels all tasks and then disconnects the radio."""
    app = make_app(
        {
            conf.CONF_WATCHDOG_ENABLED: True,
            conf.CONF_NWK_BACKUP_ENABLED: True,
            conf.CONF_TOPO_SCAN_ENABLED: True,
            conf.CONF_OTA: {
                conf.CONF_OTA_ENABLED: True,
                conf.CONF_OTA_PROVIDERS: [],
                conf.CONF_OTA_BROADCAST_ENABLED: True,
            },
        }
    )
    tasks_before = asyncio.all_tasks()

    await app.startup()
    await app.permit(60)
    app.create_task(asyncio.Event().wait(), name="request")

    # Watchdog, backups, topology scans, OTA broadcasts and the request
    tasks = asyncio.all_tasks() - tasks_before
    assert len(tasks) == 5
    assert app.green_power.is_commissioning

    running = tasks

    async def disconnect():
        nonlocal running
        _, running = await asyncio.wait(tasks, timeout=1)

    # The tasks were cancelled before, so they end while the radio disconnects
    with patch.object(app, "disconnect", side_effect=disconnect) as mock_disconnect:
        await app.shutdown()

    assert mock_disconnect.await_count == 1
    assert not running
    assert not app.green_power.is_commissioning


async def test_shutdown_device_remove_fails(app, ieee, caplog):
    """Test shutdown continues if a device fails to be removed."""
    dev = app.add_device(ieee, 0x1234)

    with patch.object(dev, "on_remove", side_effect=Exception("Boom!")):
        with caplog.at_level(logging.WARNING):
            await app.shutdown()

    assert "Failed to remove device" in caplog.text
    assert "Boom!" in caplog.text


async def test_callback_wrapping(
    app: zigpy.application.ControllerApplication, ieee, caplog
) -> None:
    """Test that exceptions are caught and logged for wrapped callbacks."""
    dev = app.add_device(ieee, 0x1234)

    def _callback():
        raise ValueError("Boom!")

    callback = app.wrap_callback(dev, _callback)
    with caplog.at_level(logging.WARNING):
        callback()

    assert caplog.record_tuples == [
        (
            "zigpy.application",
            logging.WARNING,
            (
                "Device <ZigbeeDevice model=None manuf=None nwk=0x1234 "
                "ieee=07:06:05:04:03:02:01:00 is_initialized=False> "
                "callback failed - ValueError('Boom!')"
            ),
        ),
    ]


async def test_callback_wrapping_async(
    app: zigpy.application.ControllerApplication, ieee, caplog
) -> None:
    """Test that exceptions are caught and logged for wrapped async callbacks."""
    dev = app.add_device(ieee, 0x1234)

    async def _callback():
        raise ValueError("Boom!")

    callback = app.wrap_callback(dev, _callback)
    with caplog.at_level(logging.WARNING):
        callback()
        tasks = app._tasks.copy()
        for task in tasks:
            await task

    assert caplog.record_tuples == [
        (
            "zigpy.application",
            logging.WARNING,
            (
                "Device <ZigbeeDevice model=None manuf=None nwk=0x1234 "
                "ieee=07:06:05:04:03:02:01:00 is_initialized=False> "
                "callback failed - ValueError('Boom!')"
            ),
        ),
    ]


async def test_device_reinterviewed_with_db(app):
    """Test _device_reinterviewed removes old device from DB before saving new one."""

    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()

    # Set up a mock DB listener
    db_listener = MagicMock()
    db_listener._remove_device = AsyncMock()
    app._dblistener = db_listener
    old_dev.add_context_listener(db_listener)

    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT
    ep = shadow.add_endpoint(1)
    ep.profile_id = 260
    ep.device_type = 0x0100
    ep.status = zigpy.endpoint.Status.ZDO_INIT

    app.devices[ieee] = shadow
    await app._device_reinterviewed(old_dev, shadow)

    # DB removal should have been called for the old device
    db_listener._remove_device.assert_awaited_once_with(old_dev, force_commit=False)


async def test_device_reinterviewed_skips_device_removed_during_swap(app):
    """A device removed while the old one is deleted from the DB is not re-registered."""
    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()

    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT
    ep = shadow.add_endpoint(1)
    ep.profile_id = 260
    ep.device_type = 0x0100
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    app.devices[ieee] = shadow

    async def remove_old_device(device, **kwargs):
        # The device is removed while the DB delete is awaited
        app.devices.pop(ieee)
        shadow.on_remove()

    db_listener = MagicMock()
    db_listener._remove_device = AsyncMock(side_effect=remove_old_device)
    app._dblistener = db_listener

    with patch.object(app, "listener_event", wraps=app.listener_event):
        await app._device_reinterviewed(old_dev, shadow)

        assert ieee not in app.devices
        assert call("device_reinterviewed", ANY) not in app.listener_event.mock_calls
        assert call("device_reinterview_failure", old_dev) in (
            app.listener_event.mock_calls
        )


async def test_device_reinterviewed_keeps_rejoined_device_during_swap(app):
    """A device removed and re-added while the old one is deleted from the DB wins."""
    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()

    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT
    ep = shadow.add_endpoint(1)
    ep.profile_id = 260
    ep.device_type = 0x0100
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    app.devices[ieee] = shadow

    fresh_devices = []

    async def remove_and_rejoin(device, **kwargs):
        # The device is removed and re-added while the DB delete is awaited
        app.devices.pop(ieee)
        shadow.on_remove()
        fresh_devices.append(app.add_device(ieee, t.NWK(0x5678)))

    db_listener = MagicMock()
    db_listener._remove_device = AsyncMock(side_effect=remove_and_rejoin)
    app._dblistener = db_listener

    with patch.object(app, "listener_event", wraps=app.listener_event):
        await app._device_reinterviewed(old_dev, shadow)

        assert app.devices[ieee] is fresh_devices[0]
        assert call("device_reinterviewed", ANY) not in app.listener_event.mock_calls
        assert call("device_reinterview_failure", old_dev) in (
            app.listener_event.mock_calls
        )


async def test_reinterview_device_public_api(app):
    """Test reinterview_device delegates to dev.reinterview()."""
    ieee = make_ieee()
    nwk = t.NWK(0x1234)
    dev = app.add_device(ieee=ieee, nwk=nwk)
    dev.reinterview = AsyncMock()

    await app.reinterview_device(ieee)

    dev.reinterview.assert_awaited_once()


async def test_reinterview_device_not_found(app):
    """Test reinterview_device raises KeyError for unknown device."""
    with pytest.raises(KeyError):
        await app.reinterview_device(make_ieee(99))


async def test_device_reinterviewed_preserves_groups(app):
    """Test _device_reinterviewed migrates group memberships to the new device."""
    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()
    old_ep = old_dev.add_endpoint(1)
    old_ep.profile_id = 260
    old_ep.device_type = 0x0100
    old_ep.status = zigpy.endpoint.Status.ZDO_INIT

    # Add old endpoint to groups
    group_10 = app.groups.add_group(10, "Group 10")
    group_20 = app.groups.add_group(20, "Group 20")
    group_10.add_member(old_ep, suppress_event=True)
    group_20.add_member(old_ep, suppress_event=True)
    assert old_ep.unique_id in group_10
    assert old_ep.unique_id in group_20

    # Create shadow with matching endpoint
    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT
    new_ep = shadow.add_endpoint(1)
    new_ep.profile_id = 260
    new_ep.device_type = 0x0100
    new_ep.status = zigpy.endpoint.Status.ZDO_INIT

    app.devices[ieee] = shadow
    await app._device_reinterviewed(old_dev, shadow)

    new_dev = app.devices[ieee]
    new_ep = new_dev.endpoints[1]

    # Group members should point to new endpoint objects, not old ones
    assert group_10[new_ep.unique_id] is new_ep
    assert group_10[new_ep.unique_id] is not old_ep
    assert group_20[new_ep.unique_id] is new_ep
    assert group_20[new_ep.unique_id] is not old_ep

    # New endpoint should know about its group memberships
    assert 10 in new_ep.member_of
    assert 20 in new_ep.member_of

    # Old endpoint should no longer be a member
    assert not old_ep.member_of


async def test_device_reinterviewed_skips_group_removed_during_swap(app):
    """If a group is removed while `_remove_device` is awaiting, restoration skips it
    instead of raising and aborting the reinterview.
    """
    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()
    old_ep = old_dev.add_endpoint(1)
    old_ep.profile_id = 260
    old_ep.device_type = 0x0100
    old_ep.status = zigpy.endpoint.Status.ZDO_INIT

    surviving = app.groups.add_group(10, "Group 10")
    doomed = app.groups.add_group(20, "Group 20")
    surviving.add_member(old_ep, suppress_event=True)
    doomed.add_member(old_ep, suppress_event=True)

    # Simulate the race: between `_remove_device` returning and group restoration
    # running, group 20 is removed. We trigger this by patching the dblistener's
    # `_remove_device` to drop the group as a side effect.
    db_listener = MagicMock()

    async def fake_remove(_dev, **kwargs):
        app.groups.pop(20, None)

    db_listener._remove_device = AsyncMock(side_effect=fake_remove)
    app._dblistener = db_listener
    old_dev.add_context_listener(db_listener)

    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT
    new_ep = shadow.add_endpoint(1)
    new_ep.profile_id = 260
    new_ep.device_type = 0x0100
    new_ep.status = zigpy.endpoint.Status.ZDO_INIT

    app.devices[ieee] = shadow
    await app._device_reinterviewed(old_dev, shadow)

    new_dev = app.devices[ieee]
    new_ep = new_dev.endpoints[1]

    # Surviving group has the new endpoint; doomed group is gone, no KeyError raised.
    assert new_ep.unique_id in surviving
    assert 20 not in app.groups
    app.listener_event.assert_any_call("device_reinterviewed", new_dev)


async def test_device_reinterviewed_finalization_failure_propagates(app):
    """Test that _device_reinterviewed lets exceptions propagate to reinterview()."""
    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()
    old_dev.model = "OldModel"

    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT

    # Make _finalize_device fail
    app._finalize_device = Mock(side_effect=RuntimeError("finalization boom"))

    # Exception should propagate — reinterview() is responsible for restoration
    app.devices[ieee] = shadow

    with pytest.raises(RuntimeError, match="finalization boom"):
        await app._device_reinterviewed(old_dev, shadow)


async def test_device_reinterviewed_persists_relays(app):
    """Test that relays are re-persisted after reinterview."""
    ieee = make_ieee()
    nwk = t.NWK(0x1234)

    old_dev = app.add_device(ieee=ieee, nwk=nwk)
    old_dev.node_desc = make_node_desc()
    old_dev._relays = t.Relays([t.NWK(0xAAAA)])

    db_listener = MagicMock()
    db_listener._remove_device = AsyncMock()
    app._dblistener = db_listener
    old_dev.add_context_listener(db_listener)

    shadow = zigpy.device.Device(app, ieee, nwk)
    shadow.node_desc = make_node_desc()
    shadow.status = zigpy.device.Status.ENDPOINTS_INIT
    ep = shadow.add_endpoint(1)
    ep.profile_id = 260
    ep.device_type = 0x0100
    ep.status = zigpy.endpoint.Status.ZDO_INIT

    app.devices[ieee] = shadow
    await app._device_reinterviewed(old_dev, shadow)

    new_dev = app.devices[ieee]

    # Relays should have been copied and re-persisted
    assert new_dev._relays == t.Relays([t.NWK(0xAAAA)])
    db_listener.device_relays_updated.assert_called_once_with(
        new_dev, t.Relays([t.NWK(0xAAAA)])
    )


async def test_device_resolver_registration(app, ieee):
    """A registered device resolver replaces the raw device with its final object."""
    resolved = []

    def resolver(device: zigpy.device.Device) -> zigpy.device.Device:
        resolved.append(device)
        replacement = zigpy.device.Device(app, device.ieee, device.nwk)
        replacement.node_desc = device.node_desc
        replacement.status = device.status
        return replacement

    app.register_device_resolver(resolver)

    dev = app.add_device(ieee, 0x1234)
    dev.node_desc = make_node_desc()
    dev.status = zigpy.device.Status.ENDPOINTS_INIT

    app.device_initialized(dev)

    assert resolved == [dev]
    assert app.devices[ieee] is not dev


async def test_device_resolver_new_kwarg():
    """The device resolver and packet handler can be provided when creating the app."""

    def resolver(device: zigpy.device.Device) -> zigpy.device.Device:
        return device

    def packet_handler(*args) -> None:
        return None

    app = await App.new(
        {
            conf.CONF_DATABASE: None,
            conf.CONF_DEVICE: {conf.CONF_DEVICE_PATH: "/dev/null"},
        },
        auto_form=False,
        start_radio=False,
        device_resolver=resolver,
        uninitialized_packet_handler=packet_handler,
    )
    assert app._device_resolver is resolver
    assert app._uninitialized_packet_handler is packet_handler

    app_default = await App.new(
        {
            conf.CONF_DATABASE: None,
            conf.CONF_DEVICE: {conf.CONF_DEVICE_PATH: "/dev/null"},
        },
        auto_form=False,
        start_radio=False,
    )
    assert app_default._device_resolver is None
    assert app_default._uninitialized_packet_handler is None


async def test_coordinator_group_subscribe_unsubscribe(
    app: zigpy.application.ControllerApplication,
) -> None:
    """Test that the coordinator can subscribe and unsubscribe from group messages."""
    await app.startup()

    # Subscribe to a group
    with patch.object(app, "_subscribe_to_multicast_group") as mock_subscribe:
        await app.subscribe_to_multicast_group(0x1234)
        await app.subscribe_to_multicast_group(0x1234, endpoint_id=2)
        assert mock_subscribe.mock_calls == [
            call(group_id=0x1234, endpoint_id=1),
            call(group_id=0x1234, endpoint_id=2),
        ]

    # Unsubscribe from a group
    with patch.object(app, "_unsubscribe_from_multicast_group") as mock_unsubscribe:
        await app.unsubscribe_from_multicast_group(0x1234)
        await app.unsubscribe_from_multicast_group(0x1234, endpoint_id=2)
        assert mock_unsubscribe.mock_calls == [
            call(group_id=0x1234, endpoint_id=1),
            call(group_id=0x1234, endpoint_id=2),
        ]


BLOCKED_DEVICE_LEAVE_INTERVAL = zigpy.application.BLOCKED_DEVICE_LEAVE_INTERVAL
BLOCKED_IEEE = t.EUI64.convert("00:11:22:33:44:55:66:77")


@pytest.fixture
def blocking_app():
    """Application with one blocked device."""
    return make_app({conf.CONF_BLOCKED_DEVICES: [str(BLOCKED_IEEE)]})


def _make_packet(nwk: int, cluster_id: int = 0x0006) -> t.ZigbeePacket:
    return t.ZigbeePacket(
        profile_id=260,
        cluster_id=cluster_id,
        src_ep=1,
        dst_ep=1,
        data=t.SerializableBytes(b"\x18\x01\x0a\x00\x00\x10\x01"),
        src=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=nwk),
        dst=t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x0000),
    )


def _leave_requests(app) -> list[t.ZigbeePacket]:
    return [
        c.args[0]
        for c in app.send_packet.mock_calls
        if c.args and c.args[0].cluster_id == zdo_t.ZDOCmd.Mgmt_Leave_req
    ]


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


async def test_blocked_device_join(blocking_app):
    """A blocked device joining is not added and is asked to leave."""
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=0x0000)
    await _settle()

    assert BLOCKED_IEEE not in blocking_app.devices
    assert not any(
        c.args and c.args[0] == "device_joined"
        for c in blocking_app.listener_event.mock_calls
    )

    # The device object used for the leave request leaves no store behind
    assert BLOCKED_IEEE not in blocking_app.device_stores

    [leave] = _leave_requests(blocking_app)
    assert leave.dst == t.AddrModeAddress(addr_mode=t.AddrMode.NWK, address=0x1234)

    # Neither `RemoveChildren` nor `Rejoin`: its children may be our own devices
    # The first byte is the ZDO sequence number
    assert leave.data.serialize()[1:] == BLOCKED_IEEE.serialize() + b"\x00"


async def test_blocked_device_join_other_device(blocking_app):
    """Devices that are not blocked still join normally."""
    ieee = make_ieee(0x40)
    blocking_app.handle_join(nwk=0x1234, ieee=ieee, parent_nwk=0x0000)
    await _settle()

    assert ieee in blocking_app.devices
    assert _leave_requests(blocking_app) == []


async def test_blocked_device_leave_rate_limited(blocking_app):
    """Repeated announcements send at most one leave request per interval."""
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    blocking_app.packet_received(_make_packet(0x1234))
    await _settle()

    assert len(_leave_requests(blocking_app)) == 1

    # Once the interval has passed, the device is asked again
    with patch("zigpy.application.BLOCKED_DEVICE_LEAVE_INTERVAL", 0):
        blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
        await _settle()

    assert len(_leave_requests(blocking_app)) == 2


async def test_blocked_device_nwk_rediscovered(blocking_app):
    """A blocked device's address is rediscovered at most once per interval."""
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )

    with patch("zigpy.application.time") as mock_time:
        mock_time.monotonic.return_value = 1000
        blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
        await _settle()

        for _ in range(5):
            blocking_app.packet_received(_make_packet(0x1234))
        await _settle()
        assert blocking_app._discover_unknown_device.call_count == 0

        # Once the interval has passed, the address may belong to another device
        mock_time.monotonic.return_value = 1000 + BLOCKED_DEVICE_LEAVE_INTERVAL

        for _ in range(5):
            blocking_app.packet_received(_make_packet(0x1234))
            blocking_app.handle_relays(nwk=0x1234, relays=[0x5678])
        await _settle()

        # One discovery, the other packets are still dropped while it is answered
        blocking_app._discover_unknown_device.assert_called_once_with(0x1234)

        # The IEEE address response shows it is still the blocked device
        blocking_app.handle_join(
            nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None, handle_rejoin=False
        )
        await _settle()

    assert list(blocking_app._blocked_device_nwks) == [0x1234]
    assert len(_leave_requests(blocking_app)) == 2


async def test_blocked_device_nwk_rediscovered_other_device(blocking_app):
    """An address rediscovered as another device's is no longer dropped."""
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)

    with patch("zigpy.application.BLOCKED_DEVICE_LEAVE_INTERVAL", 0):
        blocking_app.packet_received(_make_packet(0x1234))
    await _settle()
    blocking_app._discover_unknown_device.assert_called_once_with(0x1234)

    ieee = make_ieee(0x40)
    blocking_app.handle_join(
        nwk=0x1234, ieee=ieee, parent_nwk=None, handle_rejoin=False
    )

    assert blocking_app._blocked_device_nwks == {}
    assert blocking_app.get_device(nwk=0x1234).ieee == ieee


async def test_blocked_known_device_nwk_changed(blocking_app):
    """A device that joined before it was blocked keeps its address current."""
    dev = blocking_app.add_device(BLOCKED_IEEE, 0x1234)
    dev.packet_received = MagicMock()
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )

    blocking_app.handle_join(nwk=0x9999, ieee=BLOCKED_IEEE, parent_nwk=None)

    for _ in range(5):
        blocking_app.packet_received(_make_packet(0x9999))
    await _settle()

    assert dev.nwk == 0x9999
    assert blocking_app._discover_unknown_device.call_count == 0
    assert dev.packet_received.call_count == 0
    assert len(_leave_requests(blocking_app)) == 1

    # A known device keeps its store
    assert blocking_app.device_stores[BLOCKED_IEEE] is dev.store
    assert not dev.store.closed


async def test_blocked_device_relays(blocking_app):
    """Route records from a blocked device's address are dropped too."""
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)

    for _ in range(5):
        blocking_app.handle_relays(nwk=0x1234, relays=[0x5678])
    await _settle()

    assert blocking_app._discover_unknown_device.call_count == 0


async def test_blocked_coordinator_ignored():
    """The coordinator's own IEEE address is never blocked."""
    app = make_app({conf.CONF_BLOCKED_DEVICES: [str(NCP_IEEE)]})
    coordinator = app.add_device(NCP_IEEE, 0x0000)
    coordinator.packet_received = MagicMock()

    with patch.object(
        type(coordinator),
        "is_initialized",
        new_callable=PropertyMock,
        return_value=True,
    ):
        app.packet_received(_make_packet(0x0000))
    app.handle_join(nwk=0x0000, ieee=NCP_IEEE, parent_nwk=None)
    await _settle()

    assert coordinator.packet_received.call_count == 1
    assert app.devices[NCP_IEEE] is coordinator
    assert _leave_requests(app) == []


async def test_blocked_device_packet_from_known_nwk(blocking_app):
    """Packets from a blocked device's NWK are dropped without IEEE discovery."""
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )
    listener = MagicMock()
    blocking_app.add_listener(listener)

    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    blocking_app.packet_received(_make_packet(0x1234))
    await _settle()

    assert blocking_app._discover_unknown_device.call_count == 0
    assert listener.handle_message.call_count == 0
    assert BLOCKED_IEEE not in blocking_app.devices

    # An unrelated unknown address is still discovered
    blocking_app.packet_received(_make_packet(0x5678))
    await _settle()
    blocking_app._discover_unknown_device.assert_called_once_with(0x5678)


async def test_blocked_device_nwk_reused(blocking_app):
    """A device that takes over a blocked device's NWK is not dropped."""
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    assert 0x1234 in blocking_app._blocked_device_nwks

    ieee = make_ieee(0x40)
    blocking_app.handle_join(nwk=0x1234, ieee=ieee, parent_nwk=None)
    assert 0x1234 not in blocking_app._blocked_device_nwks

    dev = blocking_app.get_device(ieee=ieee)
    dev.packet_received = MagicMock()

    with patch.object(
        type(dev), "is_initialized", new_callable=PropertyMock, return_value=True
    ):
        blocking_app.packet_received(_make_packet(0x1234))

    assert dev.packet_received.call_count == 1


async def test_blocked_device_nwk_changed(blocking_app):
    """Only the most recent NWK address of a blocked device is remembered."""
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    blocking_app.handle_join(nwk=0x5678, ieee=BLOCKED_IEEE, parent_nwk=None)

    assert list(blocking_app._blocked_device_nwks) == [0x5678]


async def test_blocked_device_already_joined(blocking_app):
    """A device blocked after it joined stays known but is ignored and asked to leave."""
    dev = blocking_app.add_device(BLOCKED_IEEE, 0x1234)
    dev.packet_received = MagicMock()
    listener = MagicMock()
    blocking_app.add_listener(listener)

    blocking_app.packet_received(_make_packet(0x1234))
    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    await _settle()

    # Removing it is left to the user, zigpy's consumers may not be listening yet
    assert blocking_app.devices[BLOCKED_IEEE] is dev
    assert listener.device_removed.call_count == 0
    assert listener.device_joined.call_count == 0
    assert listener.handle_message.call_count == 0
    assert dev.packet_received.call_count == 0
    assert len(_leave_requests(blocking_app)) == 1
    assert list(blocking_app._blocked_device_nwks) == [0x1234]


async def test_blocked_known_device_takes_stale_address(blocking_app):
    """An already-known blocked device using an address another device has stored."""
    stale = blocking_app.add_device(make_ieee(0x40), 0x9999)
    stale.packet_received = MagicMock()
    stale.relays = [0x1111]
    dev = blocking_app.add_device(BLOCKED_IEEE, 0x1234)
    dev.packet_received = MagicMock()
    listener = MagicMock()
    blocking_app.add_listener(listener)

    # Both devices now have the address stored
    blocking_app.handle_join(nwk=0x9999, ieee=BLOCKED_IEEE, parent_nwk=None)
    blocking_app.devices[stale.ieee].nwk = 0x9999
    stale.nwk = 0x9999
    dev.nwk = 0x9999

    with patch.object(
        type(stale), "is_initialized", new_callable=PropertyMock, return_value=True
    ):
        blocking_app.packet_received(_make_packet(0x9999))
    blocking_app.handle_relays(nwk=0x9999, relays=[0x5678])
    await _settle()

    assert list(blocking_app._blocked_device_nwks) == [0x9999]
    assert stale.packet_received.call_count == 0
    assert dev.packet_received.call_count == 0
    assert listener.handle_message.call_count == 0
    assert stale.relays == [0x1111]


async def test_blocked_known_device_route_record_asked_to_leave(blocking_app):
    """A route record from a known blocked device is dropped and it is asked to leave."""
    dev = blocking_app.add_device(BLOCKED_IEEE, 0x1234)
    dev.relays = [0x1111]

    blocking_app.handle_relays(nwk=0x1234, relays=[0x5678])
    await _settle()

    assert dev.relays == [0x1111]
    assert len(_leave_requests(blocking_app)) == 1
    assert list(blocking_app._blocked_device_nwks) == [0x1234]


async def test_blocked_known_device_asked_again(blocking_app):
    """An already-known blocked device is asked to leave again while it keeps talking."""
    blocking_app.add_device(BLOCKED_IEEE, 0x1234)
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )

    with patch("zigpy.application.time") as mock_time:
        mock_time.monotonic.return_value = 1000
        blocking_app.packet_received(_make_packet(0x1234))
        blocking_app.packet_received(_make_packet(0x1234))
        await _settle()
        assert len(_leave_requests(blocking_app)) == 1

        mock_time.monotonic.return_value = 1000 + BLOCKED_DEVICE_LEAVE_INTERVAL
        blocking_app.packet_received(_make_packet(0x1234))
        await _settle()

    assert len(_leave_requests(blocking_app)) == 2


async def test_blocked_device_removed_by_user(blocking_app):
    """Once removed, a device blocked after it joined is handled like any other."""
    blocking_app.add_device(BLOCKED_IEEE, 0x1234)
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )

    with patch.object(blocking_app, "_remove_device", AsyncMock()):
        await blocking_app.remove(BLOCKED_IEEE)
    blocking_app.devices.pop(BLOCKED_IEEE)

    # Its address is unknown now, so it is discovered first
    blocking_app.packet_received(_make_packet(0x1234))
    blocking_app._discover_unknown_device.assert_called_once_with(0x1234)

    blocking_app.handle_join(
        nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None, handle_rejoin=False
    )
    await _settle()

    assert BLOCKED_IEEE not in blocking_app.devices
    assert list(blocking_app._blocked_device_nwks) == [0x1234]
    assert len(_leave_requests(blocking_app)) == 1


async def test_blocked_device_left(blocking_app):
    """The address of a blocked device that left is no longer dropped."""
    blocking_app._discover_unknown_device = AsyncMock(
        spec_set=blocking_app._discover_unknown_device
    )

    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
    blocking_app.handle_leave(nwk=0x1234, ieee=BLOCKED_IEEE)
    assert blocking_app._blocked_device_nwks == {}

    # A device that now uses the address and wasn't heard joining is discovered
    blocking_app.packet_received(_make_packet(0x1234))
    blocking_app._discover_unknown_device.assert_called_once_with(0x1234)


async def test_blocked_device_leave_cleans_up(blocking_app):
    """The device object used to send the leave request unregisters its callbacks."""
    listeners_before = sum(len(v) for v in blocking_app._req_listeners.values())

    with patch("zigpy.application.BLOCKED_DEVICE_LEAVE_INTERVAL", 0):
        for _ in range(3):
            blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
            await _settle()

    assert len(_leave_requests(blocking_app)) == 3
    assert sum(len(v) for v in blocking_app._req_listeners.values()) == listeners_before


async def test_blocked_device_leave_fails(blocking_app, caplog):
    """A leave request that cannot be delivered is only logged."""
    blocking_app.send_packet.side_effect = DeliveryError("failed")

    with caplog.at_level(logging.DEBUG):
        blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)
        await asyncio.sleep(1)

    assert "Failed to send leave request to blocked device" in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_blocked_coordinator_startup_warning(caplog):
    """Blocking the coordinator's own IEEE address logs a warning on startup."""
    app = make_app({conf.CONF_BLOCKED_DEVICES: [str(NCP_IEEE)]})
    app.permit = AsyncMock()

    with caplog.at_level(logging.WARNING):
        await app.startup(auto_form=False)

    assert "Ignoring the coordinator's own IEEE address" in caplog.text


async def test_blocked_device_takes_stale_address(blocking_app):
    """A blocked device using an address another device still has stored is dropped."""
    stale = blocking_app.add_device(make_ieee(0x40), 0x1234)
    stale.packet_received = MagicMock()
    stale.relays = [0x1111]
    listener = MagicMock()
    blocking_app.add_listener(listener)

    blocking_app.handle_join(nwk=0x1234, ieee=BLOCKED_IEEE, parent_nwk=None)

    with patch.object(
        type(stale), "is_initialized", new_callable=PropertyMock, return_value=True
    ):
        blocking_app.packet_received(_make_packet(0x1234))
    blocking_app.handle_relays(nwk=0x1234, relays=[0x5678])
    await _settle()

    assert stale.packet_received.call_count == 0
    assert listener.handle_message.call_count == 0
    assert stale.relays == [0x1111]

    # Once the stored device announces itself with the address again, it is its own
    stale.packet_received.reset_mock()
    blocking_app.handle_join(nwk=0x1234, ieee=stale.ieee, parent_nwk=None)
    assert blocking_app._blocked_device_nwks == {}

    with patch.object(
        type(stale), "is_initialized", new_callable=PropertyMock, return_value=True
    ):
        blocking_app.packet_received(_make_packet(0x1234))

    assert stale.packet_received.call_count == 1


async def test_blocked_device_coordinator_address(blocking_app):
    """A blocked device claiming the coordinator's address never shadows it."""
    blocking_app.handle_join(nwk=0x0000, ieee=BLOCKED_IEEE, parent_nwk=None)

    assert blocking_app._blocked_device_nwks == {}
