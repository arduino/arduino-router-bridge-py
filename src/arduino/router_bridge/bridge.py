# SPDX-FileCopyrightText: Copyright (C) Arduino s.r.l. and/or its affiliated companies
#
# SPDX-License-Identifier: MPL-2.0

"""The public Bridge handle: a thin facade over the internal connection."""

import weakref
from collections.abc import Callable
from typing import Any

from .connection import _BridgeConnection


class Bridge:
    """A MessagePack-RPC bridge to an Arduino Router.

    Instances are independent: create one per router you need to talk to, call
    ``connect()`` to establish the link, and ``disconnect()`` when done. It can
    also be used as a context manager, and an instance that becomes garbage
    collected disconnects automatically as a safety net.

    How an instance is shared is the caller's concern: an embedding runtime that
    needs a process-wide bridge creates one instance and exposes it itself.

    Provided handlers run sequentially, in arrival order, on a dedicated dispatcher
    thread; a slow handler delays the handlers queued after it. A handler may send
    notifications, but must not call back into the bridge with ``call``, ``provide`` or
    ``unprovide``: the peer may be blocked waiting for the handler's own response, so
    nested calls risk deadlocks and request loops and are rejected with a RuntimeError.

    Examples:
        bridge = Bridge()
        bridge.connect()
        temperature = bridge.call("get_temperature", "sensor1")
        bridge.provide("get_status", lambda: "ok")
        bridge.notify("set_led", "green", True)
        bridge.disconnect()
    """

    def __init__(
        self, address: str | None = None, max_message_size: int = 1024 * 1024, max_pending_handlers: int = 1024
    ):
        """Creates a bridge for the given router address without connecting.

        Args:
            address (str, optional): The router address, either "unix://<path>" or "tcp://<host>:<port>".
                If None, the router is looked up at ``/var/run/arduino-router/arduino-router.sock``,
                then at ``/var/run/arduino-router.sock``: the first that exists is used.
            max_message_size (int): Maximum size in bytes of a single incoming message; the
                connection is dropped and re-established when the peer exceeds it. Defaults to 1 MiB.
            max_pending_handlers (int): Maximum number of queued handler executions; further
                requests are rejected as busy and further notifications dropped. Also bounds memory:
                at most this many queued messages, each up to max_message_size. Defaults to 1024.

        Raises:
            ValueError: If the address scheme is not supported, the address is incomplete, or
                unix:// is used on a platform without unix socket support.
        """
        self._connection = _BridgeConnection(address, max_message_size, max_pending_handlers)
        # The connection never references the Bridge instance, collecting an abandoned instance stops it.
        weakref.finalize(self, self._connection._signal_stop)

    @property
    def address(self) -> str:
        """The router address this bridge points to. Without an explicit address, the default
        location the router has a socket at right now."""
        return self._connection.address

    def connect(self, timeout: float | None = None) -> bool:
        """Connects to the router, waiting until the connection is established.
        Reaching the router is retried until it succeeds, and the connection is
        re-established automatically whenever it is lost. On a bridge that is
        already connecting, it just waits.

        Args:
            timeout (float, optional): Maximum time to wait in seconds. Waits indefinitely if None.

        Returns:
            bool: True if connected, False if the timeout expired first; on timeout
                the bridge keeps connecting in the background.
        """
        self._connection.start()
        return self._connection.wait_connected(timeout)

    def disconnect(self) -> None:
        """Closes the connection and releases resources. Idempotent and safe to call
        even if ``connect()`` was never called; ``connect()`` can be called again afterwards.
        """
        self._connection.stop()

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.disconnect()

    def notify(self, method_name: str, *params: Any) -> None:
        """Sends a notification to the microcontroller without waiting for a response.
        Best-effort: never blocks waiting for a connection, the notification is
        dropped if the router is not connected.

        Args:
            method_name (str): The name of the method to notify on the microcontroller.
            *params: The parameters to pass to the method.

        Examples:
            bridge.notify("set_led", "green", True)
        """
        self._connection.notify(method_name, *params)

    def call(self, method_name: str, *params: Any, timeout: float | None = 10) -> Any:
        """Calls a method on the microcontroller and waits for a response.
        Raises an exception if the call fails or times out.

        Args:
            method_name (str): The name of the method to call on the microcontroller.
            *params: The parameters to pass to the method.
            timeout (float, optional): The maximum time to wait for a response in seconds.
                If None, waits indefinitely. Defaults to 10s.

        Raises:
            RpcError: If the peer answers with an error, e.g. the method does not exist. It is a
                ValueError carrying the peer's error ``code`` and ``message``.
            TimeoutError: If the call takes more time than the specified timeout.
            ConnectionError: If the router is not reachable within the timeout (at most 3s),
                or the connection drops or is stopped while waiting.
            RuntimeError: If invoked from a provided handler (nested calls are not
                supported), or if the call fails unexpectedly.

        Examples:
            temperature = bridge.call("get_temperature", "sensor1")
        """
        return self._connection.call(method_name, *params, timeout=timeout)

    def provide(self, method_name: str, handler: Callable[..., Any]) -> None:
        """Makes a method available to the microcontroller, so it can call it remotely.
        The handler should be a callable that can take arguments.

        Registration is declarative: the handler is recorded immediately, registered
        with the router as soon as a connection is available, and re-registered
        transparently on every reconnection. A method name belongs to one client: providing
        one that another client already provides is a programming error, so the handler is
        dropped and ValueError raised. When the registration runs later in the background,
        because the bridge is not connected yet, the conflict is logged as an error instead.

        The handler may send notifications but must not call back into the bridge with
        ``call``, ``provide`` or ``unprovide``: nested calls are rejected with a RuntimeError.

        Args:
            method_name (str): The name under which the function should be provided to the microcontroller.
            handler (callable): The function to call when the microcontroller requires it.

        Raises:
            ValueError: If handler is not callable, or another client already provides the method.
            RuntimeError: If invoked from a provided handler.

        Examples:
            bridge.provide("get_country", get_country)
        """
        self._connection.provide(method_name, handler)

    def unprovide(self, method_name: str) -> None:
        """Makes a method no more available to the microcontroller. Callers of the method
        receive a "method not found" error from then on. Routers predating ``$/unregister``
        keep the name bound to this bridge until it disconnects.

        Args:
            method_name (str): The name under which the function is already provided to the microcontroller.

        Raises:
            RuntimeError: If invoked from a provided handler.

        Examples:
            bridge.unprovide("get_country")
        """
        self._connection.unprovide(method_name)
