"""Event tests."""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from zigpy.event import EventBase, suppress_events
from zigpy.event.event_base import EventListener


class EventGenerator(EventBase):
    """Event generator for testing."""


class Event:
    """Event class for testing."""

    event = "test"
    event_type = "testing"


def test_event_base_unsubs():
    """Test event base class."""
    event = EventGenerator()
    assert not event._event_listeners
    assert not event._global_listeners

    callback = MagicMock()

    unsub = event.on_event("test", callback)
    assert event._event_listeners == {
        "test": [EventListener(callback=callback, with_context=False)]
    }
    unsub()
    assert event._event_listeners == {"test": []}

    unsub = event.on_all_events(callback)
    assert event._global_listeners == [
        EventListener(callback=callback, with_context=False)
    ]
    unsub()
    assert not event._global_listeners

    unsub = event.once("test", callback)
    assert "test" in event._event_listeners
    assert len(event._event_listeners["test"]) == 1
    unsub()
    assert event._event_listeners == {"test": []}


def test_event_base_unsub_twice():
    """Test that unsubscribing a second time does nothing."""
    event = EventGenerator()
    removed = MagicMock()
    kept = MagicMock()

    unsub_event = event.on_event("test", removed)
    unsub_all = event.on_all_events(removed)
    event.on_event("test", kept)
    event.on_all_events(kept)

    for _ in range(2):
        unsub_event()
        unsub_all()

    listener = EventListener(callback=kept, with_context=False)
    assert event._event_listeners == {"test": [listener]}
    assert event._global_listeners == [listener]


def test_event_base_emit():
    """Test event base class."""
    event = EventGenerator()
    assert not event._event_listeners
    assert not event._global_listeners

    callback = MagicMock()

    event.once("test", callback)
    event.emit("test")
    assert callback.called

    callback.reset_mock()
    event.emit("test")
    assert not callback.called

    unsub = event.on_event("test", callback)
    event.emit("test")
    assert callback.called
    unsub()

    callback.reset_mock()
    unsub = event.on_all_events(callback)
    event.emit("test")
    assert callback.called
    unsub()

    assert "test" in event._event_listeners
    assert event._event_listeners == {"test": []}
    assert not event._global_listeners


def test_event_base_emit_data():
    """Test event base class."""
    event = EventGenerator()
    assert not event._event_listeners
    assert not event._global_listeners

    callback = MagicMock()

    event.once("test", callback)
    event.emit("test", "data")
    assert callback.called
    assert callback.call_args[0] == ("data",)

    callback.reset_mock()
    event.emit("test", "data")
    assert not callback.called

    unsub = event.on_event("test", callback)
    event.emit("test", "data")
    assert callback.called
    assert callback.call_args[0] == ("data",)
    unsub()

    callback.reset_mock()
    unsub = event.on_all_events(callback)
    event.emit("test", "data")
    assert callback.called
    assert callback.call_args[0] == ("data",)
    unsub()

    assert "test" in event._event_listeners
    assert event._event_listeners == {"test": []}
    assert not event._global_listeners


async def test_event_base_emit_coro():
    """Test event base class."""
    event = EventGenerator()
    assert not event._event_listeners
    assert not event._global_listeners

    callback = AsyncMock()

    event.once("test", callback)
    event.emit("test", "data")

    await asyncio.gather(*event._event_tasks)

    assert callback.await_count == 1
    assert callback.mock_calls == [call("data")]
    assert not event._event_tasks

    callback.reset_mock()

    unsub = event.on_event("test", callback)
    event.emit("test", "data")

    await asyncio.gather(*event._event_tasks)

    assert callback.await_count == 1
    assert callback.mock_calls == [call("data")]
    unsub()
    assert not event._event_tasks

    callback.reset_mock()

    unsub = event.on_all_events(callback)
    event.emit("test", "data")

    await asyncio.gather(*event._event_tasks)

    assert callback.await_count == 1
    assert callback.mock_calls == [call("data")]
    unsub()
    assert not event._event_tasks

    test_event = Event()
    event.on_event(test_event.event, event._handle_event_protocol)
    event.handle_test = AsyncMock()

    event.emit(test_event.event, test_event)

    await asyncio.gather(*event._event_tasks)

    assert event.handle_test.await_count == 1
    assert event.handle_test.mock_calls == [call(test_event)]
    assert not event._event_tasks


async def test_event_emit_with_context():
    """Test event emitting with context."""

    event = EventGenerator()
    async_callback = AsyncMock()
    sync_callback = MagicMock()

    event.once("test", sync_callback, with_context=True)
    event.once("test", async_callback, with_context=True)
    event.emit("test", "data")

    await asyncio.gather(*event._event_tasks)

    sync_callback.assert_called_once_with("test", "data")
    async_callback.assert_awaited_once_with("test", "data")


def test_handle_event_protocol():
    """Test event base class."""

    event_handler = EventGenerator()
    event_handler.handle_test = MagicMock()
    event_handler.on_event("test", event_handler._handle_event_protocol)

    event = Event()
    event_handler.emit(event.event, event)

    assert event_handler.handle_test.called
    assert event_handler.handle_test.call_args[0] == (event,)


def test_event_base_emit_listener_error(caplog: pytest.LogCaptureFixture) -> None:
    """Test a failing listener does not abort the emit or skip other listeners."""
    event = EventGenerator()

    before = MagicMock()
    failing = MagicMock(side_effect=RuntimeError("listener failed"))
    after = MagicMock()
    on_all = MagicMock()

    event.on_event("test", before)
    event.on_event("test", failing)
    event.on_event("test", after)
    event.on_all_events(on_all)

    with caplog.at_level(logging.ERROR):
        event.emit("test", "data")

    before.assert_called_once_with("data")
    failing.assert_called_once_with("data")
    after.assert_called_once_with("data")
    on_all.assert_called_once_with("data")
    assert "Error calling listener" in caplog.text
    assert "listener failed" in caplog.text


def test_suppress_events() -> None:
    """Test suppress_events context manager."""
    emitter = EventGenerator()
    received = []

    emitter.on_event("test", lambda data: received.append(data))

    emitter.emit("test", "before")

    with suppress_events():
        emitter.emit("test", "during")

        with pytest.raises(RuntimeError):  # noqa: PT012
            with suppress_events():
                emitter.emit("test", "during (nested)")
                raise RuntimeError()

        emitter.emit("test", "during (nested, after)")

    emitter.emit("test", "after")

    assert received == ["before", "after"]


def test_handle_event_protocol_no_event(caplog: pytest.LogCaptureFixture):
    """Test event base class."""

    event_handler = EventGenerator()
    event_handler.on_event("not_test", event_handler._handle_event_protocol)
    event = Event()
    event_handler.emit("not_test", event)

    assert "Received unknown event:" in caplog.text
