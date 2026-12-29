# License: MIT
# Copyright © 2022 Frequenz Energy-as-a-Service GmbH

"""Tests for the Broadcast implementation."""

import asyncio
import gc
import re
import warnings
from dataclasses import dataclass
from typing import TypeGuard, assert_never

import pytest
from frequenz.core.warnings import asserting_no_deprecations

from frequenz.channels import (
    Broadcast,
    BroadcastChannel,
    ChannelClosedError,
    Receiver,
    ReceiverStoppedError,
    Sender,
    SenderClosedError,
    SenderError,
    SenderHasNoReceiversError,
    TransientSenderError,
    select,
    selected_from,
)

# These tests use the deprecated Broadcast on purpose.
pytestmark = pytest.mark.filterwarnings("once::DeprecationWarning")


def test_broadcast_is_deprecated() -> None:
    """Ensure `Broadcast` warns it is deprecated, and what to use instead."""
    with pytest.deprecated_call(
        match=r"^frequenz\.channels\.Broadcast is deprecated\. "
        r"Use frequenz\.channels\.BroadcastChannel instead\.$"
    ):
        _ = Broadcast[int](name="deprecation-test")


async def test_broadcast() -> None:
    """Ensure sent messages are received by all receivers."""
    bcast: Broadcast[int] = Broadcast(name="meter_5")

    num_receivers = 5
    num_senders = 5
    expected_sum = num_senders * num_receivers * num_receivers * (num_receivers + 1) / 2

    # a list of `num_receivers` elements, where each element with get
    # incremented by values the corresponding receiver receives.  Once the run
    # finishes, we will check if their sum equals `expected_sum`.
    recv_trackers = [0] * num_receivers

    async def send_msg(chan: Sender[int]) -> None:
        # send one message for each receiver
        for ctr in range(num_receivers):
            await chan.send(ctr + 1)

    async def update_tracker_on_receive(receiver_id: int, recv: Receiver[int]) -> None:
        while True:
            try:
                msg = await recv.receive()
            except ReceiverStoppedError as err:
                assert err.receiver is recv
                assert isinstance(err.__cause__, ChannelClosedError)
                return
            recv_trackers[receiver_id] += msg

    receivers = []
    for ctr in range(num_receivers):
        receivers.append(update_tracker_on_receive(ctr, bcast.new_receiver()))

    receivers_runs = asyncio.gather(*receivers)
    senders = []
    for ctr in range(num_senders):
        senders.append(send_msg(bcast.new_sender()))

    await asyncio.gather(*senders)
    await bcast.aclose()
    await receivers_runs

    actual_sum = 0
    for ctr in recv_trackers:
        # ensure all receivers have got messages
        assert ctr > 0
        actual_sum += ctr
    assert actual_sum == expected_sum


async def test_broadcast_none_messages() -> None:
    """Ensure None messages can be sent and received."""
    bcast: Broadcast[int | None] = Broadcast(name="any_channel")

    sender = bcast.new_sender()
    receiver = bcast.new_receiver()

    await sender.send(5)
    assert await receiver.receive() == 5

    await sender.send(None)
    assert await receiver.receive() is None

    await sender.send(10)
    assert await receiver.receive() == 10


async def test_broadcast_after_close() -> None:
    """Ensure closed channels can't get new messages."""
    bcast: Broadcast[int] = Broadcast(name="meter_5")

    receiver = bcast.new_receiver()
    sender = bcast.new_sender()

    await bcast.aclose()

    with pytest.raises(SenderError):
        await sender.send(5)
    with pytest.raises(ReceiverStoppedError) as excinfo:
        await receiver.receive()
    assert excinfo.value.receiver is receiver
    assert isinstance(excinfo.value.__cause__, ChannelClosedError)
    assert excinfo.value.__cause__.channel is bcast


async def test_broadcast_overflow() -> None:
    """Ensure messages sent to full broadcast receivers get dropped."""
    from frequenz.channels._broadcast import (  # pylint: disable=import-outside-toplevel
        BroadcastReceiver,
    )

    bcast: Broadcast[int] = Broadcast(name="meter_5")

    big_recv_size = 10
    small_recv_size = int(big_recv_size / 2)
    sender = bcast.new_sender()

    big_receiver = bcast.new_receiver(name="named-recv", limit=big_recv_size)
    assert isinstance(big_receiver, BroadcastReceiver)
    small_receiver = bcast.new_receiver(limit=small_recv_size)
    assert isinstance(small_receiver, BroadcastReceiver)

    async def drain_receivers() -> tuple[int, int]:
        big_sum = 0
        small_sum = 0
        while len(big_receiver) > 0:
            msg = await big_receiver.receive()
            assert msg is not None
            big_sum += msg

        while len(small_receiver) > 0:
            msg = await small_receiver.receive()
            assert msg is not None
            small_sum += msg
        return (big_sum, small_sum)

    # we send `big_recv_size` messages first, then drain the receivers, then
    # send `big_recv_size` messages again.  Then get the sum.
    total_messages = 2 * big_recv_size
    big_sum = 0
    small_sum = 0
    for ctr in range(total_messages):
        await sender.send(ctr + 1)
        if (ctr + 1) % big_recv_size == 0:
            big, small = await drain_receivers()
            big_sum += big
            small_sum += small

    assert big_sum == total_messages * (total_messages + 1) / 2

    # small_sum should be sum of `small_recv_size+1 .. big_recv_size`, and
    # big_sum should be the numbers from `big_recv_size+small_recv_size+1` to
    # `2 * big_recv_size`.
    assert small_sum == (
        small_recv_size * (small_recv_size + big_recv_size + 1) / 2
    ) + (
        small_recv_size
        * (2 * big_recv_size + (small_recv_size + big_recv_size + 1))
        / 2
    )


async def test_broadcast_resend_latest() -> None:
    """Check if new receivers get the latest message when resend_latest is set."""
    bcast: Broadcast[int] = Broadcast(name="new_recv_test", resend_latest=True)

    sender = bcast.new_sender()
    old_recv = bcast.new_receiver()
    for val in range(0, 10):
        await sender.send(val)
    new_recv = bcast.new_receiver()

    await sender.send(100)

    assert await old_recv.receive() == 0
    assert await new_recv.receive() == 9
    assert await new_recv.receive() == 100


async def test_broadcast_no_resend_latest() -> None:
    """Ensure new receivers don't get the latest message when resend_latest isn't set."""
    bcast: Broadcast[int] = Broadcast(name="new_recv_test", resend_latest=False)

    sender = bcast.new_sender()
    old_recv = bcast.new_receiver()
    for val in range(0, 10):
        await sender.send(val)
    new_recv = bcast.new_receiver()

    await sender.send(100)

    assert await old_recv.receive() == 0
    assert await new_recv.receive() == 100


async def test_broadcast_async_iterator() -> None:
    """Check that the broadcast receiver works as an async iterator."""
    bcast: Broadcast[int] = Broadcast(name="iter_test")

    sender = bcast.new_sender()
    receiver = bcast.new_receiver()

    async def send_messages() -> None:
        for val in range(0, 10):
            await sender.send(val)
        await bcast.aclose()

    sender_task = asyncio.create_task(send_messages())

    received = []
    async for recv in receiver:
        received.append(recv)

    assert received == list(range(0, 10))

    await sender_task


async def test_broadcast_map() -> None:
    """Ensure map runs on all incoming messages."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()

    # transform int receiver into bool receiver.
    receiver: Receiver[bool] = chan.new_receiver().map(lambda num: num > 10)

    await sender.send(8)
    await sender.send(12)

    assert (await receiver.receive()) is False
    assert (await receiver.receive()) is True


async def test_broadcast_map_close_receiver() -> None:
    """Ensure closing a map stops the receiver."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()

    receiver_1 = chan.new_receiver()
    receiver_2 = chan.new_receiver()
    plus_100_rx = receiver_1.map(lambda num: num + 100)

    await sender.send(1)

    assert (await plus_100_rx.receive()) == 101
    assert (await receiver_2.receive()) == 1

    plus_100_rx.close()

    await sender.send(2)

    with pytest.raises(ReceiverStoppedError):
        _ = await plus_100_rx.receive()

    with pytest.raises(ReceiverStoppedError):
        _ = await receiver_1.receive()

    assert (await receiver_2.receive()) == 2

    await sender.send(3)

    assert (await receiver_2.receive()) == 3

    receiver_2.close()

    with pytest.raises(ReceiverStoppedError):
        _ = await receiver_2.receive()


async def test_broadcast_filter() -> None:
    """Ensure filter keeps only the messages that pass the filter."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()

    # filter out all numbers less than 10.
    receiver: Receiver[int] = chan.new_receiver().filter(lambda num: num > 10)

    await sender.send(8)
    await sender.send(12)
    await sender.send(5)
    await sender.send(15)

    assert (await receiver.receive()) == 12
    assert (await receiver.receive()) == 15


async def test_broadcast_filter_close_receiver() -> None:
    """Ensure closing a filter stops the receiver."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()

    receiver_1 = chan.new_receiver()
    receiver_2 = chan.new_receiver()

    gt_10_rx = receiver_1.filter(lambda num: num > 10)

    await sender.send(1)
    assert (await receiver_2.receive()) == 1

    await sender.send(100)
    assert (await gt_10_rx.receive()) == 100
    assert (await receiver_2.receive()) == 100

    gt_10_rx.close()

    await sender.send(2)

    with pytest.raises(ReceiverStoppedError):
        _ = await gt_10_rx.receive()
    with pytest.raises(ReceiverStoppedError):
        _ = await receiver_1.receive()

    assert (await receiver_2.receive()) == 2

    await sender.send(3)
    assert (await receiver_2.receive()) == 3

    receiver_2.close()

    with pytest.raises(ReceiverStoppedError):
        _ = await receiver_2.receive()


async def test_broadcast_filter_type_guard() -> None:
    """Ensure filter type guard works."""
    chan = Broadcast[int | str](name="input-chan")
    sender = chan.new_sender()

    def _is_int(num: int | str) -> TypeGuard[int]:
        return isinstance(num, int)

    # filter out objects that are not integers.
    receiver = chan.new_receiver().filter(_is_int)

    await sender.send("hello")
    await sender.send(8)

    message = await receiver.receive()
    assert message == 8
    is_int = False
    match message:
        case int():
            is_int = True
        case unexpected:
            assert_never(unexpected)
    assert is_int


async def test_broadcast_receiver_drop() -> None:
    """Ensure deleted receivers get cleaned up."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()

    receiver1 = chan.new_receiver()
    receiver2 = chan.new_receiver()

    await sender.send(10)

    assert 10 == await receiver1.receive()
    assert 10 == await receiver2.receive()

    # pylint: disable=protected-access
    assert len(chan._receivers) == 2

    del receiver2

    await sender.send(20)

    assert len(chan._receivers) == 1
    # pylint: enable=protected-access


async def test_type_variance() -> None:
    """Ensure that the type variance of Broadcast is working."""

    @dataclass
    class Broader:
        """A broad class."""

        value: int

    class Actual(Broader):
        """Actual class."""

    class Narrower(Actual):
        """A narrower class."""

    chan = Broadcast[Actual](name="input-chan")

    sender: Sender[Narrower] = chan.new_sender()
    receiver: Receiver[Broader] = chan.new_receiver()

    await sender.send(Narrower(10))
    assert (await receiver.receive()).value == 10


async def test_broadcast_close_receiver() -> None:
    """Ensure closing a receiver stops the receiver."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()

    receiver_1 = chan.new_receiver()
    receiver_2 = chan.new_receiver()

    await sender.send(1)

    assert (await receiver_1.receive()) == 1
    assert (await receiver_2.receive()) == 1

    receiver_1.close()

    await sender.send(2)

    with pytest.raises(ReceiverStoppedError):
        _ = await receiver_1.receive()

    assert (await receiver_2.receive()) == 2

    await sender.send(3)

    assert (await receiver_2.receive()) == 3

    receiver_2.close()

    with pytest.raises(ReceiverStoppedError):
        _ = await receiver_2.receive()


async def test_broadcast_close_receiver_while_waiting() -> None:
    """Ensure closing a receiver wakes up a task waiting on it."""
    chan = Broadcast[int](name="input-chan")
    receiver = chan.new_receiver()

    waiter = asyncio.create_task(receiver.ready())
    await asyncio.sleep(0)
    assert not waiter.done()

    receiver.close()

    assert await asyncio.wait_for(waiter, timeout=1.0) is False


async def test_broadcast_closed_receiver_drops_buffered_messages() -> None:
    """Ensure closing a receiver drops its buffered messages and stops `select()`."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()
    receiver = chan.new_receiver()
    filtered = chan.new_receiver().filter(lambda _: True)
    await sender.send(1)
    receiver.close()
    filtered.close()

    assert len(receiver) == 0
    assert not await receiver.ready()

    async def stopped(recv: Receiver[int]) -> list[bool]:
        return [
            selected.was_stopped
            async for selected in select(recv)
            if selected_from(selected, recv)
        ]

    assert await asyncio.wait_for(stopped(receiver), timeout=1.0) == [True]
    assert await asyncio.wait_for(stopped(filtered), timeout=1.0) == [True]


async def test_broadcast_receiver_closed_while_waking() -> None:
    """Ensure a receiver closed while it wakes up isn't reported as ready."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()
    receiver = chan.new_receiver()

    waiter = asyncio.create_task(receiver.ready())
    await asyncio.sleep(0)
    await sender.send(1)
    receiver.close()

    assert await asyncio.wait_for(waiter, timeout=1.0) is False


def _leave_waiter_on_closed_loop(receiver: Receiver[int]) -> None:
    """Leave a task waiting on the receiver in an event loop that is then closed."""

    async def wait() -> None:
        asyncio.create_task(receiver.ready())
        await asyncio.sleep(0)

    # The loop is closed without cancelling the waiting task.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(wait())
    finally:
        loop.close()


def test_broadcast_wake_after_loop_closed() -> None:
    """Ensure waking receivers works after a waiting receiver's loop closed."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()
    receiver = chan.new_receiver()
    receiver_2 = chan.new_receiver()

    _leave_waiter_on_closed_loop(receiver)
    receiver_2.close()
    with pytest.raises(ReceiverStoppedError):
        receiver_2.consume()

    _leave_waiter_on_closed_loop(receiver)
    asyncio.run(sender.send(1))
    assert receiver.consume() == 1

    _leave_waiter_on_closed_loop(receiver)
    asyncio.run(chan.aclose())
    assert chan.is_closed
    # pylint: disable-next=protected-access
    assert chan._wakeup_loop is None


def test_broadcast_wake_from_other_thread_in_debug_mode() -> None:
    """Ensure a wake-up from another thread still fails in debug mode."""

    async def close_in_thread() -> None:
        chan = Broadcast[int](name="input-chan")
        receiver = chan.new_receiver()
        receiver_2 = chan.new_receiver()
        asyncio.create_task(receiver.ready())
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError, match="Non-thread-safe operation"):
            await asyncio.to_thread(receiver_2.close)

    # The failed wake-up leaves the waiting task stuck, so this loop is closed
    # without cancelling it.
    loop = asyncio.new_event_loop()
    loop.set_debug(True)
    try:
        loop.run_until_complete(close_in_thread())
    finally:
        loop.close()


async def test_broadcast_channel_does_not_warn() -> None:
    """Ensure creating a `BroadcastChannel` doesn't emit deprecation warnings."""
    with asserting_no_deprecations():
        _ = BroadcastChannel[int](name="no-deprecations-test")


async def test_broadcast_no_receivers_after_all_receivers_closed() -> None:
    """Ensure sending fails once all receivers are closed."""
    sender, receiver = BroadcastChannel[int](name="auto-close-test")

    receiver_2 = sender.subscribe()

    await sender.send(1)

    assert (await receiver.receive()) == 1
    assert (await receiver_2.receive()) == 1

    receiver.close()

    await sender.send(2)

    assert (await receiver_2.receive()) == 2

    receiver_2.close()

    with pytest.raises(
        SenderError,
        match=f"^Sender {re.escape(str(sender))} has no receivers$",
    ) as excinfo:
        await sender.send(3)
    assert isinstance(excinfo.value, SenderHasNoReceiversError)
    assert isinstance(excinfo.value, TransientSenderError)
    assert excinfo.value.__cause__ is None


async def test_broadcast_auto_close_on_all_senders_closed() -> None:
    """Ensure broadcast auto close works when all senders are closed."""
    sender, receiver = BroadcastChannel[int](name="auto-close-test")

    await sender.send(1)

    assert (await receiver.receive()) == 1

    sender_2 = sender.clone()

    await sender.aclose()

    await sender_2.send(2)

    await sender_2.aclose()

    assert (await receiver.receive()) == 2

    with pytest.raises(ReceiverStoppedError) as excinfo:
        await receiver.receive()
    assert isinstance(excinfo.value.__cause__, ChannelClosedError)


async def test_broadcast_subscribe_after_last_receiver_closed() -> None:
    """Ensure a channel without receivers can get new ones after a failed send."""
    sender, receiver = BroadcastChannel[int](name="auto-close-test")

    receiver.close()
    with pytest.raises(SenderHasNoReceiversError):
        await sender.send(0)

    receiver_2 = sender.subscribe()
    await sender.send(1)
    assert await receiver_2.receive() == 1


async def test_broadcast_no_receivers_after_last_receiver_dropped() -> None:
    """Ensure sending fails once the last receiver is garbage-collected."""
    sender, receiver = BroadcastChannel[int](name="auto-close-test")

    del receiver
    gc.collect()

    with pytest.raises(SenderHasNoReceiversError):
        await sender.send(1)


async def test_broadcast_no_auto_close_send_without_receivers() -> None:
    """Ensure a non-auto-closing `Broadcast` keeps a message sent without receivers.

    With `resend_latest=True`, a receiver created later gets it.
    """
    chan = Broadcast[int](name="no-auto-close-test", resend_latest=True)
    sender = chan.new_sender()

    await sender.send(1)

    receiver = chan.new_receiver()
    assert await asyncio.wait_for(receiver.receive(), timeout=1.0) == 1


async def test_broadcast_send_without_receivers_resent() -> None:
    """Ensure a message sent without receivers is resent to new receivers."""
    sender, receiver = BroadcastChannel[int](name="resend-test", resend_latest=True)
    await sender.send(1)
    receiver.close()

    with pytest.raises(SenderHasNoReceiversError):
        await sender.send(2)

    receiver_2 = sender.subscribe()
    assert await asyncio.wait_for(receiver_2.receive(), timeout=1.0) == 2


async def test_broadcast_no_receivers_deprecated_auto_close() -> None:
    """Ensure an auto-closing `Broadcast` stays open when sending without receivers."""
    chan = Broadcast[int](name="auto-close-test", auto_close=True)
    sender = chan.new_sender()

    with pytest.raises(SenderHasNoReceiversError):
        await sender.send(1)
    assert not chan.is_closed


async def test_broadcast_last_sender_aclose_wakes_receivers() -> None:
    """Ensure closing the last sender wakes up a waiting receiver at once."""
    sender, receiver = BroadcastChannel[int](name="auto-close-test")

    waiter = asyncio.create_task(receiver.ready())
    await asyncio.sleep(0)
    assert not waiter.done()

    await sender.aclose()
    await asyncio.sleep(0)

    assert waiter.done()
    assert waiter.result() is False


async def test_broadcast_unclosed_sender_keeps_channel_open() -> None:
    """Ensure a garbage-collected sender that wasn't closed keeps the channel open."""
    sender, receiver = BroadcastChannel[int](name="auto-close-test")
    sender_2 = sender.clone()

    del sender
    gc.collect()
    await sender_2.aclose()

    assert receiver.has_senders


async def test_broadcast_auto_close_without_senders() -> None:
    """Ensure an auto-closing `Broadcast` without senders closes when received from."""
    chan = Broadcast[int](name="auto-close-test", auto_close=True)
    receiver = chan.new_receiver()
    assert not chan.is_closed

    assert not await asyncio.wait_for(receiver.ready(), timeout=1.0)
    assert chan.is_closed


async def test_broadcast_closed_channels_remain_closed() -> None:
    """Ensure that a closed channel can't be resurrected."""
    chan = Broadcast[int](name="closed-test")
    sender = chan.new_sender()

    await chan.aclose()

    with pytest.raises(SenderError) as excinfo:
        await sender.send(1)
    assert isinstance(excinfo.value.__cause__, ChannelClosedError)

    with pytest.raises(SenderError) as excinfo:
        _ = sender.subscribe()
    assert isinstance(excinfo.value.__cause__, ChannelClosedError)

    with pytest.raises(SenderError) as excinfo:
        _ = sender.clone()
    assert isinstance(excinfo.value.__cause__, ChannelClosedError)


async def test_broadcast_closed_sender() -> None:
    """Ensure a closed sender can't be used to send, clone or subscribe."""
    sender, _receiver = BroadcastChannel[int](name="closed-sender-test")
    sender_2 = sender.clone()
    await sender.aclose()
    assert sender_2.sender_count == 1

    with pytest.raises(SenderClosedError):
        await sender.send(1)
    with pytest.raises(SenderClosedError):
        _ = sender.clone()
    with pytest.raises(SenderClosedError):
        _ = sender.subscribe()


async def test_broadcast_subscribe_default_options(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ensure receivers subscribed to a `Broadcast` use the default options."""
    chan = Broadcast[int](name="subscribe-defaults-test")
    sender = chan.new_sender()
    receiver = sender.subscribe()

    with caplog.at_level("WARNING", logger="frequenz.channels._broadcast"):
        for i in range(51):
            await sender.send(i)

    assert len(receiver) == 50
    assert "is full. Oldest message was dropped." in caplog.text

    silent = sender.subscribe(warn_on_overflow=False)
    assert not silent._warn_on_overflow  # pylint: disable=protected-access


async def test_broadcast_subscribe_inherits_receiver_options() -> None:
    """Ensure subscribed receivers default to the channel's receiver options."""
    sender, receiver = BroadcastChannel[int](
        name="options-test", buffer_size=2, warn_on_overflow=False
    )
    subscribed = sender.subscribe()
    overridden = sender.subscribe(buffer_size=3, warn_on_overflow=True)

    for i in range(4):
        await sender.send(i)

    assert [len(receiver), len(subscribed), len(overridden)] == [2, 2, 3]
    # pylint: disable=protected-access
    assert not receiver._warn_on_overflow
    assert not subscribed._warn_on_overflow
    assert overridden._warn_on_overflow
    # pylint: enable=protected-access


async def test_broadcast_has_receivers() -> None:
    """Ensure senders report whether their channel has receivers."""
    sender, receiver = BroadcastChannel[int](name="has-receivers-test")
    receiver_2 = sender.subscribe()
    assert sender.has_receivers

    receiver.close()
    assert sender.has_receivers

    receiver_2.close()
    assert not sender.has_receivers


async def test_broadcast_has_receivers_after_last_receiver_dropped() -> None:
    """Ensure `has_receivers` doesn't count garbage-collected receivers."""
    sender, receiver = BroadcastChannel[int](name="has-receivers-test")

    del receiver
    gc.collect()

    assert not sender.has_receivers


async def test_broadcast_has_senders() -> None:
    """Ensure receivers report whether their channel has senders."""
    sender, receiver = BroadcastChannel[int](name="has-senders-test")
    sender_2 = sender.clone()
    assert receiver.has_senders

    await sender.aclose()
    assert receiver.has_senders

    await sender_2.send(1)
    await sender_2.aclose()
    assert not receiver.has_senders
    assert await receiver.receive() == 1


async def test_broadcast_closed_endpoints_still_report_other_side() -> None:
    """Ensure `has_receivers` and `has_senders` ignore the endpoint's own state."""
    sender, receiver = BroadcastChannel[int](name="has-closed-test")
    sender_2 = sender.clone()
    receiver_2 = sender.subscribe()

    await sender.aclose()
    receiver.close()

    assert sender.has_receivers and sender_2.has_receivers
    assert receiver.has_senders and receiver_2.has_senders


async def test_broadcast_has_receivers_and_senders_no_auto_close() -> None:
    """Ensure non-auto-closing channels report their senders and receivers."""
    chan = Broadcast[int](name="input-chan")
    sender = chan.new_sender()
    assert not sender.has_receivers

    receiver = chan.new_receiver()
    assert sender.has_receivers
    assert receiver.has_senders

    await sender.aclose()
    assert not receiver.has_senders

    sender_2 = chan.new_sender()
    assert receiver.has_senders

    await chan.aclose()
    assert not receiver.has_senders
    assert not sender_2.has_receivers


async def test_broadcast_channel_str() -> None:
    """Ensure BroadcastChannel endpoints are named like Broadcast ones."""
    sender, receiver = BroadcastChannel[int](name="str-test")

    assert str(sender) == "Broadcast:str-test:BroadcastSender"
    assert str(receiver) == "Broadcast:str-test:BroadcastReceiver:str-test_receiver"
    assert repr(sender).startswith("BroadcastSender(Broadcast(name='str-test'")


async def test_broadcast_channel_closed_error_holds_broadcast() -> None:
    """Ensure a closed `BroadcastChannel` reports a `Broadcast` in its error."""
    sender, receiver = BroadcastChannel[int](name="closed-error-test")
    await sender.aclose()

    with pytest.raises(ReceiverStoppedError) as excinfo:
        await receiver.receive()

    assert isinstance(excinfo.value.__cause__, ChannelClosedError)
    assert isinstance(excinfo.value.__cause__.channel, Broadcast)


async def test_broadcast_channel_not_deprecated() -> None:
    """Ensure creating a BroadcastChannel doesn't emit deprecation warnings."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _ = BroadcastChannel[int](name="no-warnings-test")


async def test_broadcast_send_nowait() -> None:
    """Ensure `send_nowait()` delivers messages and wakes waiting receivers."""
    assert not hasattr(Sender, "send_nowait")
    sender, receiver_1 = BroadcastChannel[int | None](name="send-nowait-test")
    receiver_2 = sender.subscribe()

    def send_sync(value: int | None) -> None:
        sender.send_nowait(value)

    send_sync(1)
    send_sync(None)
    assert [await receiver_1.receive(), await receiver_1.receive()] == [1, None]
    assert [await receiver_2.receive(), await receiver_2.receive()] == [1, None]

    waiter_1 = asyncio.create_task(receiver_1.receive())
    waiter_2 = asyncio.create_task(receiver_2.receive())
    await asyncio.sleep(0)
    assert not waiter_1.done() and not waiter_2.done()

    send_sync(2)
    assert await asyncio.wait_for(waiter_1, timeout=1.0) == 2
    assert await asyncio.wait_for(waiter_2, timeout=1.0) == 2

    with pytest.raises(TypeError):
        # pylint: disable-next=unexpected-keyword-arg,no-value-for-parameter
        sender.send_nowait(message=3)  # type: ignore[call-arg]


def test_broadcast_send_nowait_without_running_loop() -> None:
    """Ensure `send_nowait()` works from sync code with no running event loop."""
    sender, receiver = BroadcastChannel[int](name="send-nowait-sync-test")
    sender.send_nowait(10)

    async def receive_and_close() -> int:
        message = await receiver.receive()
        await sender.aclose()
        return message

    assert asyncio.run(receive_and_close()) == 10


async def test_broadcast_send_nowait_overflow(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ensure `send_nowait()` drops the oldest message when a buffer is full."""
    sender, receiver = BroadcastChannel[int](
        name="send-nowait-overflow-test", buffer_size=3, warn_on_overflow=True
    )
    with caplog.at_level("WARNING", logger="frequenz.channels._broadcast"):
        for message in range(5):
            sender.send_nowait(message)

    assert len(receiver) == 3
    assert [await receiver.receive() for _ in range(3)] == [2, 3, 4]
    assert "is full. Oldest message was dropped." in caplog.text


async def test_broadcast_send_nowait_closed_channel() -> None:
    """Ensure `send_nowait()` raises `SenderError` on a closed channel."""
    chan = Broadcast[int](name="send-nowait-closed-channel-test")
    sender = chan.new_sender()
    await chan.aclose()

    with pytest.raises(SenderError) as excinfo:
        sender.send_nowait(1)
    assert excinfo.value.sender is sender
    assert isinstance(excinfo.value.__cause__, ChannelClosedError)
    assert excinfo.value.__cause__.channel is chan


async def test_broadcast_send_nowait_closed_sender() -> None:
    """Ensure `send_nowait()` raises `SenderClosedError` on a closed sender."""
    sender, _receiver = BroadcastChannel[int](name="send-nowait-closed-sender-test")
    sender_2 = sender.clone()
    await sender.aclose()

    with pytest.raises(SenderClosedError) as excinfo:
        sender.send_nowait(1)
    assert excinfo.value.sender is sender

    await sender_2.aclose()
    with pytest.raises(SenderClosedError) as excinfo_2:
        sender_2.send_nowait(1)
    assert excinfo_2.value.sender is sender_2


async def test_broadcast_send_nowait_no_receivers() -> None:
    """Ensure `send_nowait()` raises `SenderHasNoReceiversError` without receivers."""
    sender, receiver = BroadcastChannel[int](
        name="send-nowait-no-receivers-test", resend_latest=True
    )
    receiver.close()

    with pytest.raises(
        SenderHasNoReceiversError,
        match=f"^Sender {re.escape(str(sender))} has no receivers$",
    ) as excinfo:
        sender.send_nowait(1)
    assert isinstance(excinfo.value, TransientSenderError)
    assert excinfo.value.sender is sender
    assert excinfo.value.__cause__ is None

    receiver_2 = sender.subscribe()
    assert await asyncio.wait_for(receiver_2.receive(), timeout=1.0) == 1
    sender.send_nowait(2)
    assert await asyncio.wait_for(receiver_2.receive(), timeout=1.0) == 2
