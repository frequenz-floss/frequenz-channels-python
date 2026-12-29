# License: MIT
# Copyright © 2022 Frequenz Energy-as-a-Service GmbH

"""A channel to broadcast messages to all receivers."""

from __future__ import annotations

import logging
import weakref
from asyncio import AbstractEventLoop, Event, get_running_loop
from collections import deque
from typing import Generic, TypeVar

from frequenz.core.warnings import ignoring_deprecations
from typing_extensions import deprecated, override

from ._exceptions import ChannelClosedError
from ._generic import ChannelMessageT
from ._receiver import Receiver, ReceiverStoppedError
from ._sender import (
    CloneableSubscribableSender,
    SenderClosedError,
    SenderError,
    SenderHasNoReceiversError,
)

_logger = logging.getLogger(__name__)

_DEFAULT_BUFFER_SIZE = 50
"""The default buffer size of broadcast receivers."""


def _check_buffer_size(buffer_size: int) -> int:
    """Return the buffer size, after checking that it is valid.

    Args:
        buffer_size: The buffer size to check.

    Returns:
        The buffer size.

    Raises:
        ValueError: If the buffer size is smaller than 1.
    """
    if buffer_size < 1:
        raise ValueError(
            f"The receiver's buffer_size must be at least 1, not {buffer_size}"
        )
    return buffer_size


@deprecated(
    "frequenz.channels.Broadcast is deprecated. "
    "Use frequenz.channels.BroadcastChannel instead."
)
class Broadcast(  # pylint: disable=too-many-instance-attributes
    Generic[ChannelMessageT]
):
    """A channel that delivers all messages to all receivers.

    Deprecated:
        Deprecated since v1.12.0. Use
        [`BroadcastChannel`][frequenz.channels.BroadcastChannel] instead.

    Senders and receivers are created with
    [`.new_sender()`][frequenz.channels.Broadcast.new_sender] and
    [`.new_receiver()`][frequenz.channels.Broadcast.new_receiver].  Unless it is
    created with `auto_close=True`, the channel stays open until it is closed with
    [`.aclose()`][frequenz.channels.Broadcast.aclose].
    """

    def __init__(
        self,
        *,
        name: str,
        resend_latest: bool = False,
        auto_close: bool = False,
    ) -> None:
        """Initialize this channel.

        Args:
            name: The name of the channel. This is for logging purposes, and it will be
                shown in the string representation of the channel.
            resend_latest: When True, every time a new receiver is created with
                [`.new_receiver()`][frequenz.channels.Broadcast.new_receiver], the last
                message sent to the channel will be sent to the new receiver
                automatically, unless it was `None` or the channel was closed.  A
                message sent while the channel had no receivers counts too.  This allows
                new receivers on slow streams to get the latest message as soon as they
                are created, without having to wait for the next message on the channel
                to arrive.  It is safe to be set in data/reporting channels, but is not
                recommended for use in channels that stream control instructions.
            auto_close: If True, the channel is closed when its last sender is
                closed, or when a receiver waits for messages while the channel has
                no senders.  A `send()` while it has no receivers raises a
                [`SenderHasNoReceiversError`][frequenz.channels.SenderHasNoReceiversError].
        """
        self._name: str = name
        """The name of the broadcast channel.

        Only used for debugging purposes.
        """

        self._wakeup: Event = Event()
        """The event receivers wait on for new messages or state changes.

        Each wake-up replaces it with a fresh event, then sets the old one, which wakes
        up all receivers waiting on it.  It can be set from synchronous code running on
        the receivers' event loop, like
        [`BroadcastReceiver.close()`][frequenz.channels.BroadcastReceiver.close].
        """

        self._wakeup_loop: AbstractEventLoop | None = None
        """The loop of the receivers waiting on `_wakeup`, cleared on each wake-up."""

        self._sender_count: int = 0
        """The number of senders attached to this channel."""

        self._receivers: dict[
            int, weakref.ReferenceType[BroadcastReceiver[ChannelMessageT]]
        ] = {}
        """The receivers attached to the channel, indexed by their hash()."""

        self._closed: bool = False
        """Whether the channel is closed."""

        self._latest: ChannelMessageT | None = None
        """The latest message sent to the channel."""

        self._auto_close_enabled: bool = auto_close
        """Whether the channel closes itself when it has no senders left.

        If `True`, `send()` also raises while the channel has no receivers.  See the
        `auto_close` argument.
        """

        self._default_buffer_size: int = _DEFAULT_BUFFER_SIZE
        """The default buffer size of receivers created with `BroadcastSender.subscribe()`."""

        self._default_warn_on_overflow: bool = True
        """The default overflow warning setting of subscribed receivers."""

        self.resend_latest: bool = resend_latest
        """Whether to resend the latest message to new receivers.

        See the `resend_latest` argument of the constructor.
        """

    @property
    def name(self) -> str:
        """The name of this channel.

        This is for logging purposes, and it will be shown in the string representation
        of this channel.
        """
        return self._name

    @property
    def is_closed(self) -> bool:
        """Whether this channel is closed.

        Any further attempts to use this channel after it is closed will result in an
        exception.
        """
        return self._closed

    async def aclose(self) -> None:
        """Close this channel.

        Any further attempts to [`send()`][frequenz.channels.Sender.send] data
        will raise a [`SenderError`][frequenz.channels.SenderError].

        Receivers will still be able to drain the pending items on their queues,
        but after that, subsequent
        [`receive()`][frequenz.channels.Receiver.receive] calls will raise a
        [`ReceiverStoppedError`][frequenz.channels.ReceiverStoppedError].
        """
        self._latest = None
        self._closed = True
        self._wake_receivers()

    def _wake_receivers(self) -> None:
        """Wake up all receivers waiting for new messages."""
        wakeup, self._wakeup = self._wakeup, Event()
        loop, self._wakeup_loop = self._wakeup_loop, None
        # Receivers can't be woken up once their loop is closed, and `set()` would
        # raise.  Any other error from `set()` is raised.
        if loop is not None and loop.is_closed():
            return
        wakeup.set()

    def new_sender(self) -> BroadcastSender[ChannelMessageT]:
        """Return a new sender attached to this channel."""
        return BroadcastSender(self)

    def new_receiver(
        self, *, name: str | None = None, limit: int = 50, warn_on_overflow: bool = True
    ) -> BroadcastReceiver[ChannelMessageT]:
        """Return a new receiver attached to this channel.

        Broadcast receivers have their own buffer, and when messages are not
        being consumed fast enough and the buffer fills up, old messages will
        get dropped just in this receiver.

        Args:
            name: A name to identify the receiver in the logs.
            limit: Number of messages the receiver can hold in its buffer.
            warn_on_overflow: Whether to log a warning when the receiver's
                buffer is full and a message is dropped.

        Returns:
            A new receiver attached to this channel.
        """
        recv: BroadcastReceiver[ChannelMessageT] = BroadcastReceiver(
            self, name=name, buffer_size=limit, warn_on_overflow=warn_on_overflow
        )
        self._receivers[hash(recv)] = weakref.ref(recv)
        if self.resend_latest and self._latest is not None:
            recv._enqueue(self._latest)  # pylint: disable=protected-access
        return recv

    def __str__(self) -> str:
        """Return a string representation of this channel."""
        return f"{type(self).__name__}:{self._name}"

    def __repr__(self) -> str:
        """Return a string representation of this channel."""
        return (
            f"{type(self).__name__}(name={self._name!r}, "
            f"resend_latest={self.resend_latest!r}):<"
            f"latest={self._latest!r}, "
            f"receivers={len(self._receivers)!r}, "
            f"closed={self._closed!r}>"
        )


_T = TypeVar("_T")


class BroadcastSender(CloneableSubscribableSender[_T]):
    """A sender to send messages to the broadcast channel.

    Should not be created directly, but through
    [`BroadcastChannel`][frequenz.channels.BroadcastChannel] or the
    [`.clone()`][frequenz.channels.BroadcastSender.clone] method of an existing sender.
    """

    def __init__(self, channel: Broadcast[_T], /) -> None:
        """Initialize this sender.

        Args:
            channel: A reference to the broadcast channel this sender belongs to.
        """
        self._channel: Broadcast[_T] = channel
        """The broadcast channel this sender belongs to."""

        self._closed: bool = False
        """Whether this sender is closed."""

        self._channel._sender_count += 1

    @property
    def sender_count(self) -> int:
        """The number of open senders attached to this sender's channel."""
        return self._channel._sender_count  # pylint: disable=protected-access

    @property
    def has_receivers(self) -> bool:
        """Whether this sender's channel is open and has any receivers.

        Producers can check this to stop producing messages that nobody would
        receive.  While this is `False`, an open sender of an open
        [`BroadcastChannel`][frequenz.channels.BroadcastChannel] raises a
        [`SenderHasNoReceiversError`][frequenz.channels.SenderHasNoReceiversError]
        from [`send()`][frequenz.channels.BroadcastSender.send] until a new receiver is
        created with [`subscribe()`][frequenz.channels.BroadcastSender.subscribe].

        This doesn't check whether this sender itself is closed.
        """
        # pylint: disable=protected-access
        return not self._channel._closed and any(
            recv_ref() is not None for recv_ref in self._channel._receivers.values()
        )

    @override
    async def send(self, message: _T, /) -> None:  # noqa: DOC502 (raised indirectly)
        """Send a message to all broadcast receivers.

        This delegates to
        [`send_nowait()`][frequenz.channels.BroadcastSender.send_nowait]; use
        `send_nowait()` directly when calling from synchronous code.

        Args:
            message: The message to be broadcast.

        Raises:
            SenderError: If the underlying channel was closed.
                A [`ChannelClosedError`][frequenz.channels.ChannelClosedError] is
                set as the cause.
            SenderClosedError: If this sender was closed.
            SenderHasNoReceiversError: If this sender and its channel are open, but the
                channel has no receivers, and it is a
                [`BroadcastChannel`][frequenz.channels.BroadcastChannel] or a
                `Broadcast` created with `auto_close=True`.
        """
        self.send_nowait(message)

    def send_nowait(self, message: _T, /) -> None:  # noqa: DOC503 (raised indirectly)
        """Send a message to all broadcast receivers without waiting.

        When a receiver's buffer is full, its oldest message is dropped to make room
        for the new one, so this method never fails because a buffer is full.

        Call this only from the thread that runs the event loop of the channel's
        receivers.  From another thread, tasks waiting on any receiver of the channel
        might not wake up, and in asyncio debug mode this raises a `RuntimeError`.

        Args:
            message: The message to be broadcast.

        Raises:
            SenderError: If the underlying channel was closed.
                A [`ChannelClosedError`][frequenz.channels.ChannelClosedError] is
                set as the cause.
            SenderClosedError: If this sender was closed.
            SenderHasNoReceiversError: If this sender and its channel are open, but the
                channel has no receivers, and it is a
                [`BroadcastChannel`][frequenz.channels.BroadcastChannel] or a
                `Broadcast` created with `auto_close=True`.
        """
        self._check_open()
        # pylint: disable=protected-access
        stale_refs = []
        for _hash, recv_ref in self._channel._receivers.items():
            recv = recv_ref()
            if recv is None:
                stale_refs.append(_hash)
                continue
            recv._enqueue(message)
        for _hash in stale_refs:
            del self._channel._receivers[_hash]
        self._channel._latest = message
        if self._channel._auto_close_enabled and len(self._channel._receivers) == 0:
            raise SenderHasNoReceiversError(self)
        self._channel._wake_receivers()
        # pylint: enable=protected-access

    @override
    async def aclose(self) -> None:
        """Close this sender.

        After a sender is closed, it can no longer be used to send messages. Any
        attempt to send a message through a closed sender will raise a
        [`SenderClosedError`][frequenz.channels.SenderClosedError].
        """
        if self._closed:
            return
        self._closed = True
        self._channel._sender_count -= 1

        if (
            self._channel._sender_count == 0  # pylint: disable=protected-access
            and self._channel._auto_close_enabled  # pylint: disable=protected-access
        ):
            await self._channel.aclose()

    def _check_open(self) -> None:
        """Check that this sender and its channel are open.

        Raises:
            SenderError: If the underlying channel is closed.
            SenderClosedError: If this sender is closed.
        """
        if self._closed:
            raise SenderClosedError(self)
        if self._channel._closed:  # pylint: disable=protected-access
            raise SenderError("The channel was closed", self) from ChannelClosedError(
                self._channel
            )

    @override
    def clone(self) -> BroadcastSender[_T]:  # noqa: DOC502 (raised indirectly)
        """Return a clone of this sender.

        Returns:
            A new sender attached to this sender's channel.

        Raises:
            SenderError: If the underlying channel is closed.
            SenderClosedError: If this sender is closed.
        """
        self._check_open()
        return BroadcastSender(self._channel)

    @override
    def subscribe(  # noqa: DOC502 (raised indirectly)
        self,
        name: str | None = None,
        *,
        buffer_size: int | None = None,
        warn_on_overflow: bool | None = None,
    ) -> BroadcastReceiver[_T]:
        """Return a new receiver attached to this sender's channel.

        Args:
            name: A name to identify the receiver in the logs.
            buffer_size: Number of messages the receiver can hold in its buffer.  If
                `None` or not given, the buffer size the `BroadcastChannel` was
                created with is used, or `50` for a `Broadcast`.  It must be at
                least 1.
            warn_on_overflow: Whether to log a warning when the receiver's buffer is
                full and a message is dropped.  If `None`, the `warn_on_overflow`
                setting the `BroadcastChannel` was created with is used, or `True`
                for a `Broadcast`.

        Returns:
            A new receiver attached to this sender's channel.

        Raises:
            SenderError: If the underlying channel is closed.
            SenderClosedError: If this sender is closed.
            ValueError: If the buffer size is smaller than 1.
        """
        self._check_open()
        # pylint: disable=protected-access
        return self._channel.new_receiver(
            name=name,
            limit=(
                self._channel._default_buffer_size
                if buffer_size is None
                else _check_buffer_size(buffer_size)
            ),
            warn_on_overflow=(
                self._channel._default_warn_on_overflow
                if warn_on_overflow is None
                else warn_on_overflow
            ),
        )
        # pylint: enable=protected-access

    def __str__(self) -> str:
        """Return a string representation of this sender."""
        return f"{self._channel}:{type(self).__name__}"

    def __repr__(self) -> str:
        """Return a string representation of this sender."""
        return f"{type(self).__name__}({self._channel!r})"


class BroadcastReceiver(Receiver[_T]):
    """A receiver to receive messages from the broadcast channel.

    Should not be created directly, but through
    [`BroadcastChannel`][frequenz.channels.BroadcastChannel] or the
    [`BroadcastSender.subscribe()`][frequenz.channels.BroadcastSender.subscribe]
    method of an existing sender.
    """

    def __init__(
        self,
        channel: Broadcast[_T],
        /,
        *,
        name: str | None,
        buffer_size: int,
        warn_on_overflow: bool,
    ) -> None:
        """Initialize this receiver.

        Broadcast receivers have their own buffer, and when messages are not
        being consumed fast enough and the buffer fills up, old messages will
        get dropped just in this receiver.

        Args:
            channel: A reference to the broadcast channel this receiver belongs to.
            name: A name to identify the receiver in the logs. If `None` an
                `id(self)`-based name will be used.  This is only for debugging
                purposes, it will be shown in the string representation of the
                receiver.
            buffer_size: Number of messages the receiver can hold in its buffer.
            warn_on_overflow: Whether to log a warning when the receiver's
                buffer is full and a message is dropped.
        """
        self._warn_on_overflow: bool = warn_on_overflow

        self._name: str = name if name is not None else f"{id(self):_}"
        """The name to identify the receiver.

        Only used for debugging purposes.
        """

        self._channel: Broadcast[_T] = channel
        """The broadcast channel that this receiver belongs to."""

        self._q: deque[_T] = deque(maxlen=buffer_size)
        """The receiver's internal message queue."""

        self._closed: bool = False
        """Whether the receiver is closed."""

    def _enqueue(self, message: _T, /) -> None:
        """Put a message into this receiver's queue.

        To be called by broadcast senders.  If the receiver's queue is already
        full, drop the oldest message to make room for the incoming message, and
        log a warning.

        Args:
            message: The message to be sent.
        """
        if len(self._q) == self._q.maxlen:
            self._q.popleft()
            if self._warn_on_overflow:
                _logger.warning(
                    "Broadcast receiver [%s] is full. Oldest message was dropped.",
                    self,
                )
        self._q.append(message)

    @property
    def has_senders(self) -> bool:
        """Whether this receiver's channel is open and has any senders.

        A [`BroadcastChannel`][frequenz.channels.BroadcastChannel] is closed as soon
        as its last sender is closed.  So once this is `False` on a
        `BroadcastChannel`, it stays `False`, and no new messages will arrive.  The
        messages already in this receiver's buffer can still be received, unless this
        receiver is closed.

        A sender that was garbage-collected without being closed still counts.

        This doesn't check whether this receiver itself is closed.
        """
        # pylint: disable=protected-access
        return not self._channel._closed and self._channel._sender_count > 0

    def __len__(self) -> int:
        """Return the number of unconsumed messages in the broadcast receiver.

        Returns:
            Number of items in the receiver's internal queue.
        """
        return len(self._q)

    @override
    async def ready(self) -> bool:
        """Wait until the receiver is ready with a message or an error.

        Once a call to [`.ready()`][frequenz.channels.BroadcastReceiver.ready] has
        finished, the message should be read with a call to
        [`.consume()`][frequenz.channels.BroadcastReceiver.consume]
        ([`receive()`][frequenz.channels.Receiver.receive] or iterated over). The
        receiver will remain ready (this method will return immediately) until it is
        consumed.

        Returns:
            Whether the receiver is still active.
        """
        # if there are still messages to consume from the queue, return immediately
        if self._q:
            return True

        # Use a while loop here, because receivers are woken up on every channel
        # state change, not only when a message for this receiver arrives.
        # pylint: disable=protected-access
        while len(self._q) == 0:
            if self._channel._closed or self._closed:
                return False
            if self._channel._auto_close_enabled and self._channel._sender_count == 0:
                await self._channel.aclose()
                return False
            if self._channel._wakeup_loop is None:
                self._channel._wakeup_loop = get_running_loop()
            await self._channel._wakeup.wait()
        return True
        # pylint: enable=protected-access

    @override
    def consume(self) -> _T:
        """Return the latest message once the receiver is ready.

        [`ready()`][frequenz.channels.BroadcastReceiver.ready] must be called before each call to
        [`consume()`][frequenz.channels.BroadcastReceiver.consume].

        Returns:
            The next message that was received.

        Raises:
            ReceiverStoppedError: If there is some problem with the receiver.
        """
        if not self._q and self._channel._closed:  # pylint: disable=protected-access
            raise ReceiverStoppedError(self) from ChannelClosedError(self._channel)

        if self._closed:
            raise ReceiverStoppedError(self)

        assert self._q, "`consume()` must be preceded by a call to `ready()`"
        return self._q.popleft()

    @override
    def close(self) -> None:
        """Close the receiver.

        After calling this method, the messages left in the receiver's buffer are
        dropped, and trying to receive a message raises a
        [`ReceiverStoppedError`][frequenz.channels.ReceiverStoppedError].

        Call this only from the thread that runs the event loop of the channel's
        receivers.  From another thread, tasks waiting on any receiver of the channel
        might not wake up.  If asyncio debug mode is on and a task is waiting, this also
        raises a `RuntimeError`, and the waiting tasks stay stuck.
        """
        self._closed = True
        self._q.clear()
        # pylint: disable=protected-access
        self._channel._receivers.pop(hash(self), None)
        self._channel._wake_receivers()
        # pylint: enable=protected-access

    def __str__(self) -> str:
        """Return a string representation of this receiver."""
        return f"{self._channel}:{type(self).__name__}:{self._name}"

    def __repr__(self) -> str:
        """Return a string representation of this receiver."""
        buffer_size = self._q.maxlen
        assert buffer_size is not None
        return (
            f"{type(self).__name__}(name={self._name!r}, buffer_size={buffer_size!r}, "
            f"{self._channel!r}):<id={id(self)!r}, used={len(self._q)!r}>"
        )


class BroadcastChannel(
    tuple[BroadcastSender[ChannelMessageT], BroadcastReceiver[ChannelMessageT]]
):
    """A channel that delivers all messages to all receivers.

    # Description

    [`BroadcastChannel`][frequenz.channels.BroadcastChannel]s can have multiple
    [senders][frequenz.channels.BroadcastSender] and multiple
    [receivers][frequenz.channels.BroadcastReceiver]. Each message sent through
    any of the senders will be received by all receivers.

    <center>
    ```bob
    .---------. msg1                           msg1,msg2  .-----------.
    | Sender  +------.                        .---------->| Receiver  |
    '---------'      |      .----------.     |            '-----------'
                     +----->| Channel  +-----+
    .---------.      |      '----------'     |            .-----------.
    | Sender  +------'                       '----------->| Receiver  |
    '---------' msg2                           msg1,msg2  '-----------'
    ```
    </center>

    !!! Note inline end "Characteristics"

        * **Buffered:** Yes, with one buffer per receiver
        * **Buffer full policy:** Drop oldest message
        * **Multiple receivers:** Yes
        * **Multiple senders:** Yes
        * **Thread-safe:** No

    This channel is buffered, and when messages are not being consumed fast
    enough and the buffer fills up, old messages will get dropped.

    Each receiver has its own buffer, so messages will only be dropped for
    receivers that can't keep up with the senders, and not for the whole
    channel.

    Instantiating this class creates a new broadcast channel, and returns an
    initial sender and receiver.  Further senders and receivers can be created
    with the [`BroadcastSender.clone()`][frequenz.channels.BroadcastSender.clone]
    and
    [`BroadcastSender.subscribe()`][frequenz.channels.BroadcastSender.subscribe]
    methods respectively.

    When a sender or a receiver is not needed anymore, it should be closed with
    [`BroadcastSender.aclose()`][frequenz.channels.BroadcastSender.aclose] or
    [`BroadcastReceiver.close()`][frequenz.channels.BroadcastReceiver.close].

    The channel closes itself when all its senders are closed.  This is what each side
    sees:

    * As soon as all senders are closed, the channel is closed.  Receivers can still
      drain the messages pending in their buffers, but after that,
      [`receive()`][frequenz.channels.Receiver.receive] raises a
      [`ReceiverStoppedError`][frequenz.channels.ReceiverStoppedError], and `async
      for` loops over them end.

    * While all receivers are closed or garbage-collected,
      [`send()`][frequenz.channels.BroadcastSender.send] drops the message and raises a
      [`SenderHasNoReceiversError`][frequenz.channels.SenderHasNoReceiversError].  The
      channel stays open, so once
      [`subscribe()`][frequenz.channels.BroadcastSender.subscribe] creates a new
      receiver, sending works again.  With `resend_latest=True`, that receiver first
      gets the last message sent, unless it was `None`, even if `send()` raised.

    Senders can check
    [`has_receivers`][frequenz.channels.BroadcastSender.has_receivers] to stop
    producing messages that nobody would receive, and receivers can check
    [`has_senders`][frequenz.channels.BroadcastReceiver.has_senders] to find out
    whether new messages can still arrive.

    Tip:
        Close every sender, also when a task fails, for example with
        `async with contextlib.aclosing(sender):`.  A sender that is never closed keeps
        the channel open, even if it was garbage-collected, and its receivers keep
        waiting for messages.

        Close the initial receiver if it isn't needed, instead of binding it to `_`.
        Until `_` is reassigned or goes out of scope, that receiver stays attached:
        [`has_receivers`][frequenz.channels.BroadcastSender.has_receivers] stays
        `True`, and the receiver's buffer fills up.

    This channel is useful, for example, to implement a pub/sub pattern, where
    multiple consumers can subscribe to a channel to receive all messages.

    # Examples

    Example: Send a few numbers to a receiver
        This is a very simple example that sends a few numbers from a single sender to
        a single receiver.  The receiver stops when the sender is closed.

        ```python
        import asyncio

        from frequenz.channels import BroadcastChannel, Receiver, Sender


        async def send(sender: Sender[int]) -> None:
            for message in range(3):
                print(f"sending {message}")
                await sender.send(message)
            await sender.aclose()


        async def receive(receiver: Receiver[int]) -> None:
            async for message in receiver:
                print(f"received {message}")
            print("all senders are closed")


        async def main() -> None:
            sender, receiver = BroadcastChannel[int](name="numbers")

            async with asyncio.TaskGroup() as task_group:
                task_group.create_task(send(sender))
                task_group.create_task(receive(receiver))


        asyncio.run(main())
        ```

        The output should look something like (although the sending and received might
        appear more interleaved):

        ```
        sending 0
        sending 1
        sending 2
        received 0
        received 1
        received 2
        all senders are closed
        ```

    Example: Send a few numbers from multiple senders to multiple receivers
        This is a more complex example that sends a few numbers from multiple senders to
        multiple receivers.  The receivers stop when all senders are closed.

        ```python
        import asyncio

        from frequenz.channels import BroadcastChannel, Receiver, Sender


        async def send(name: str, sender: Sender[int], start: int, stop: int) -> None:
            for message in range(start, stop):
                print(f"{name} sending {message}")
                await sender.send(message)
            await sender.aclose()


        async def receive(name: str, receiver: Receiver[int]) -> None:
            async for message in receiver:
                print(f"{name} received {message}")
                await asyncio.sleep(0.1)  # sleep (or work) with the data


        async def main() -> None:
            sender_1, receiver_1 = BroadcastChannel[int](name="numbers")
            sender_2 = sender_1.clone()
            receiver_2 = sender_1.subscribe()

            async with asyncio.TaskGroup() as task_group:
                task_group.create_task(send("sender_1", sender_1, 10, 13))
                task_group.create_task(send("sender_2", sender_2, 20, 22))
                task_group.create_task(receive("receiver_1", receiver_1))
                task_group.create_task(receive("receiver_2", receiver_2))


        asyncio.run(main())
        ```

        The output should look something like this (although the sending and received
        might appear interleaved in a different way):

        ```
        sender_1 sending 10
        sender_1 sending 11
        sender_1 sending 12
        sender_2 sending 20
        sender_2 sending 21
        receiver_1 received 10
        receiver_2 received 10
        receiver_1 received 11
        receiver_2 received 11
        receiver_1 received 12
        receiver_2 received 12
        receiver_1 received 20
        receiver_2 received 20
        receiver_1 received 21
        receiver_2 received 21
        ```

    Example: Stop producing messages when nobody is listening
        This example produces messages only for as long as there are receivers to
        receive them.

        ```python
        import asyncio

        from frequenz.channels import BroadcastChannel, BroadcastSender, Receiver


        async def produce(sender: BroadcastSender[int]) -> None:
            counter = 0
            while sender.has_receivers:
                await sender.send(counter)
                counter += 1
                await asyncio.sleep(0.1)  # wait for (or compute) the next message
            print(f"no receivers left, stopping after {counter} messages")
            await sender.aclose()


        async def consume(receiver: Receiver[int]) -> None:
            for _ in range(3):
                print(f"received {await receiver.receive()}")
            receiver.close()


        async def main() -> None:
            sender, receiver = BroadcastChannel[int](name="numbers")

            async with asyncio.TaskGroup() as task_group:
                task_group.create_task(produce(sender))
                task_group.create_task(consume(receiver))


        asyncio.run(main())
        ```

        The output should be:

        ```
        received 0
        received 1
        received 2
        no receivers left, stopping after 3 messages
        ```
    """

    def __new__(  # noqa: DOC502 (raised indirectly)
        cls,
        name: str,
        *,
        resend_latest: bool = False,
        buffer_size: int = 50,
        warn_on_overflow: bool = True,
    ) -> BroadcastChannel[ChannelMessageT]:
        """Create a new BroadcastChannel instance.

        Args:
            name: The name of the channel. This is for logging purposes, and it will be
                shown in the string representation of the channel.
            resend_latest: When True, every time a new receiver is created with
                [`BroadcastSender.subscribe()`][frequenz.channels.BroadcastSender.subscribe],
                the last message sent to the channel will be sent to the new receiver
                automatically, unless it was `None`.  A message sent while the channel
                had no receivers counts too.  This allows new receivers on slow streams
                to get the latest message as soon as they are created, without having
                to wait for the next message on the channel to arrive.  It is safe to
                be set in data/reporting channels, but is not recommended for use in
                channels that stream control instructions.
            buffer_size: Number of messages each receiver can hold in its buffer, for
                the initial receiver and, by default, for receivers created with
                [`BroadcastSender.subscribe()`][frequenz.channels.BroadcastSender.subscribe].
                It must be at least 1.
            warn_on_overflow: Whether to log a warning when a receiver's buffer is full
                and a message is dropped.  Applies to the initial receiver and, by
                default, to receivers created with
                [`BroadcastSender.subscribe()`][frequenz.channels.BroadcastSender.subscribe].

        Returns:
            A new BroadcastChannel instance that can be destructured into an initial
                sender and receiver.

        Raises:
            ValueError: If the buffer size is smaller than 1.
        """
        # Broadcast is deprecated, but it is an implementation detail of this
        # class, so users shouldn't be warned about it.
        with ignoring_deprecations():
            channel = Broadcast[ChannelMessageT](
                name=name, resend_latest=resend_latest, auto_close=True
            )
        # pylint: disable=protected-access
        channel._default_buffer_size = _check_buffer_size(buffer_size)
        channel._default_warn_on_overflow = warn_on_overflow
        # pylint: enable=protected-access
        sender = channel.new_sender()
        return tuple.__new__(cls, (sender, sender.subscribe(name=f"{name}_receiver")))
