# SPDX-FileCopyrightText: Copyright (C) Arduino s.r.l. and/or its affiliated companies
#
# SPDX-License-Identifier: MPL-2.0

"""Connection lifecycle behind the public Bridge facade: composes a Transport, a
PendingCalls registry and a Dispatcher into the reconnect/read loops and message routing."""

import logging
import queue
import threading
import time

import msgpack

from . import protocol
from .dispatch import Dispatcher
from .pending import PendingCalls
from .transport import DEFAULT_ADDRESS, Transport, default_address, parse_address

logger = logging.getLogger(__name__)

_reconnect_delay = 3.0  # seconds

__all__ = ["DEFAULT_ADDRESS", "_BridgeConnection"]


class _BridgeConnection:
    """Internal connection manager: owns the transport, the background read/reconnect thread and the dispatching.

    The background threads never reference this connection, so an unreachable handle can be garbage collected.
    """

    def __init__(
        self, address: str | None = None, max_message_size: int = 1024 * 1024, max_pending_handlers: int = 1024
    ):
        """Creates a connection without connecting; see ``Bridge`` for the parameters."""
        self._address = address
        parse_address(self.address)  # Rejects an unusable address here, not in the background
        self._max_message_size = max_message_size

        self._pending = PendingCalls()
        self._dispatcher = Dispatcher(max_pending_handlers, self._send_response)
        # Methods the router routes to this connection: tells a harmless re-registration from a conflict on
        # routers that answer "route already exists" to both. Set operations are atomic, no lock needed
        self._registered = set()

        self._transport = None
        self._transport_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()  # Serializes start()/stop()
        self._is_connected_flag = threading.Event()  # This avoids locking recv calls
        self._connect_error = None  # Why the last connection attempt failed, reported to senders while disconnected
        self._stop_event = threading.Event()
        self._read_thread = None

    @property
    def address(self) -> str:
        """The address a connection attempt made now would use: the given one, else the router's default location."""
        return default_address() if self._address is None else self._address

    def start(self):
        """Starts the background loops; returns immediately, connecting and retrying in the background."""
        with self._lifecycle_lock:
            if self._read_thread is not None and self._read_thread.is_alive():
                return
            self._stop_event.clear()
            self._dispatcher.start()
            self._read_thread = threading.Thread(target=self._conn_manager, name="Bridge.read_loop", daemon=True)
            self._read_thread.start()

    def stop(self):
        """Stops the background loops and closes the connection. Idempotent; blocks briefly while
        the threads wind down, so contexts that must not block use ``_signal_stop`` instead.
        """
        with self._lifecycle_lock:
            self._signal_stop()

            if self._read_thread is not None and self._read_thread is not threading.current_thread():
                self._read_thread.join(timeout=_reconnect_delay + 1.0)
                if self._read_thread.is_alive():
                    logger.warning(f"Background thread '{self._read_thread.name}' did not terminate in time.")
            self._read_thread = None
            self._dispatcher.join(timeout=_reconnect_delay + 1.0)

        self._pending.fail_all(ConnectionError("Bridge connection stopped."))

    def _signal_stop(self):
        """Signals the loops to exit and tears down the transport. Never blocks, so it is safe
        from a weakref finalizer: the daemon threads notice the stop event on their own.
        """
        self._stop_event.set()
        self._is_connected_flag.clear()

        # close() wakes a blocked recv()/send(); _transport_lock is never held during those, so this cannot deadlock
        with self._transport_lock:
            transport = self._transport
            self._transport = None
        if transport is not None:
            transport.close()

        self._dispatcher.signal_stop()

    def wait_connected(self, timeout: float | None = None) -> bool:
        """Waits until connected: True if connected, False if the timeout expired first."""
        return self._is_connected_flag.wait(timeout)

    def notify(self, method_name: str, *params):
        """Sends a notification, best-effort: never waits for a connection, dropped if disconnected."""
        try:
            self._send_bytes(protocol.pack_notification(method_name, params))
        except ConnectionError as e:
            logger.debug(f"Dropped notification for method '{method_name}': {e}")
        except Exception as e:
            logger.error(f"Failed to send notification for method '{method_name}': {e}")

    def call(self, method_name: str, *params, timeout: float | None = 10):
        """Calls a method and waits for its response (indefinitely if timeout is None).
        While disconnected, waits for a reconnection within the timeout, then raises ConnectionError.
        Rejected on the dispatcher thread: the peer may be blocked waiting for the handler's
        own response, so nested calls risk deadlocks and request loops.
        """
        if self._dispatcher.on_dispatch_thread():
            raise RuntimeError(
                f"Cannot call '{method_name}' from a provided handler: nested bridge calls are not supported. "
                "Use notify for fire-and-forget messages."
            )

        resp_queue = queue.Queue(maxsize=1)

        def on_result(result):
            resp_queue.put((True, result))

        def on_error(error):
            resp_queue.put((False, error))

        deadline = None if timeout is None else time.monotonic() + timeout
        connect_timeout = _reconnect_delay if timeout is None else min(timeout, _reconnect_delay)
        msgid = self._pending.register(on_result, on_error)

        try:
            self._send_bytes(protocol.pack_request(msgid, method_name, params), connect_timeout=connect_timeout)
        except ConnectionError as e:
            self._pending.pop(msgid)
            raise ConnectionError(f"Failed to call method '{method_name}': {e}") from e
        except Exception as e:
            self._pending.pop(msgid)
            raise RuntimeError(f"Failed to call method '{method_name}': {e}") from e

        try:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            (success, response) = resp_queue.get(timeout=remaining)
            if success:
                return response
            elif isinstance(response, Exception):
                # The connection dropped or was stopped while the request was pending
                raise ConnectionError(f"Request '{method_name}' failed: {response}") from response
            else:
                err_code, err_msg = response
                raise protocol.RpcError(method_name, err_code, err_msg)
        except queue.Empty:
            # Timed out waiting for response
            if self._pending.pop(msgid):
                try:
                    self.notify("$/cancelRequest", msgid)
                except Exception:
                    pass
            raise TimeoutError(f"Request '{method_name}' timed out after {timeout}s")
        except Exception:
            self._pending.pop(msgid)  # Ensure the pending entry is cleaned up on any exception path
            raise

    def provide(self, method_name: str, handler):
        """Records the handler and registers it with the router once connected, re-registering
        transparently on every reconnection. Raises ValueError if another client already provides
        the method; on a reconnection, where nobody is waiting, the conflict is logged instead.
        """
        self._reject_on_dispatch_thread("provide", method_name)
        self._dispatcher.add(method_name, handler)

        if self._is_connected_flag.is_set():
            self._register(method_name)  # Otherwise registered on connection

    def unprovide(self, method_name: str):
        """Removes the handler and unregisters it from the router."""
        self._reject_on_dispatch_thread("unprovide", method_name)
        if self._dispatcher.remove(method_name) is None:
            return  # Nothing to unregister

        if self._is_connected_flag.is_set():
            self._unregister(method_name)  # Otherwise a new connection simply starts without it

    def _reject_on_dispatch_thread(self, operation: str, method_name: str):
        """Registrations are calls, and handlers must not call: the peer may be blocked on the handler's response."""
        if self._dispatcher.on_dispatch_thread():
            raise RuntimeError(
                f"Cannot {operation} '{method_name}' from a provided handler: registrations are not supported there."
            )

    def _register(self, method_name: str):
        """Registers a method with the router. Two clients providing the same method is a
        programming error: the handler is dropped, never to be registered again, and ValueError raised.
        """
        try:
            self.call("$/register", method_name)
            self._registered.add(method_name)
        except Exception as e:
            code = e.code if isinstance(e, protocol.RpcError) else None
            if code != protocol.ROUTE_ALREADY_EXISTS_ERR:
                logger.error(f"Failed to register method '{method_name}': {e}")
            elif method_name not in self._registered:
                self._dispatcher.remove(method_name)
                raise ValueError(f"Method '{method_name}' is already provided by another client.") from e

    def _register_or_log(self, method_name: str):
        """Registers from the connection thread, where a conflict can only be reported in the log."""
        try:
            self._register(method_name)
        except ValueError as e:
            logger.error(str(e))

    def _unregister(self, method_name: str):
        """Unregisters a method from the router. A router predating $/unregister keeps routing the
        name here until disconnection, and those requests are answered with a "method not found" error.
        """
        try:
            self.call("$/unregister", method_name)
            self._registered.discard(method_name)
        except Exception as e:
            code = e.code if isinstance(e, protocol.RpcError) else None
            if code != protocol.METHOD_NOT_AVAILABLE_ERR:  # Routers predating $/unregister answer so: expected
                logger.error(f"Failed to unregister method '{method_name}': {e}")

    def _conn_manager(self):
        """Alternates between connecting to the router and running the read loop, until stopped."""
        while not self._stop_event.is_set():
            # Ensure we're connected to the router
            self._connect()  # This retries internally until connected or stop() is requested
            if self._stop_event.is_set():
                break
            self._read_loop()  # This blocks until connection is lost or errors out
            if self._stop_event.is_set():
                break
            self._stop_event.wait(_reconnect_delay)

    def _connect(self):
        """Retries periodically until we have a clean connection. This method **must be** the only
        one allowed to set _is_connected_flag: that keeps the recv path lockless.
        Always entered with no transport published: every path that ends a connection drops it.
        """
        while not self._stop_event.is_set():
            try:
                # Looked up on every attempt: the router's sockets can appear while we retry
                transport = Transport.connect(*parse_address(self.address))
            except Exception as e:
                self._connect_error = e
                logger.error(f"Failed to connect to router: {e}")
                self._stop_event.wait(_reconnect_delay)
                continue

            self._connect_error = None
            self._registered.clear()  # A new connection starts unknown to the router
            with self._transport_lock:
                self._transport = transport
            self._is_connected_flag.set()

            if self._stop_event.is_set():
                # stop() may have run before the transport was published: undo and bail out
                self._is_connected_flag.clear()
                with self._transport_lock:
                    self._transport = None
                transport.close()
                return

            self._register_provided_methods()
            return

    def _register_provided_methods(self):
        """Registers all provided methods after a (re)connection, in a separate thread:
        each call blocks for a response that only arrives once the read loop runs.
        """
        methods = self._dispatcher.method_names()
        if not methods:
            return

        def register():
            for method in methods:
                self._register_or_log(method)

        threading.Thread(target=register, name="Bridge.register_methods_on_connect", daemon=True).start()

    def _drop_transport(self, transport) -> bool:
        """Forces the given transport down so _conn_manager reconnects and resyncs the stream.
        Safe from any thread; a no-op once the transport has been replaced. Returns True when
        this call took the transport down, so the caller can report the drop exactly once.
        """
        self._is_connected_flag.clear()
        with self._transport_lock:
            if transport is None or self._transport is not transport:
                return False  # Already replaced by a newer transport or dropped
            self._transport = None
        transport.close()
        return True

    def _read_loop(self):
        """Reads and processes messages until the connection is lost or stop is requested;
        reconnection is the caller's job.
        """
        transport = self._transport
        if transport is None:
            return  # stop() tore the transport down before the read loop started
        unpacker = msgpack.Unpacker(max_buffer_size=self._max_message_size)
        try:
            while not self._stop_event.is_set():
                try:
                    data = transport.recv(4096)
                    if not data:
                        # EOF also follows our own close(): only a still-published transport was closed by the peer
                        with self._transport_lock:
                            closed_by_router = self._transport is transport
                        if closed_by_router:
                            logger.info("Connection closed by router")
                        break
                    unpacker.feed(data)
                    for msg in unpacker:
                        self._handle_msg(msg)
                except msgpack.exceptions.BufferFull:
                    logger.error(f"Incoming message exceeds the {self._max_message_size} bytes limit, reconnecting")
                    break
                except ConnectionResetError as e:
                    logger.warning(f"Connection reset in read loop: {e}")
                    break
                except Exception as e:
                    if self._stop_event.is_set():
                        break
                    logger.error(f"Unexpected error in read loop: {e}")
                    break
        finally:
            # Tear the transport down so _connect rebuilds it: on a buffer-limit or decode error the
            # socket is still alive but the stream is desynced, but is_alive would call it healthy
            self._drop_transport(transport)
            self._pending.fail_all(ConnectionError("Connection to router lost."))

    def _handle_msg(self, msg: list):
        """Routes one message: requests and notifications to the dispatcher, responses to their pending call."""
        if not msg or not isinstance(msg, list):
            logger.warning("Invalid RPC message received (must be a non-empty list).")
            return

        msg_type = msg[0]
        try:
            if msg_type == protocol.REQUEST:
                msgid, method_name, params = protocol.parse_request(msg)
                handler = self._dispatcher.lookup(method_name)
                if handler is None:
                    self._send_response(
                        msgid, [protocol.FUNCTION_NOT_FOUND_ERR, f"Method not found: '{method_name}'"], None
                    )
                elif not self._dispatcher.submit(handler, method_name, msgid, params):
                    logger.warning(f"Handler queue full, rejecting request for method '{method_name}'")
                    self._send_response(msgid, [protocol.GENERIC_ERR, "Server busy: too many pending requests."], None)

            elif msg_type == protocol.RESPONSE:
                msgid, error, result = protocol.parse_response(msg)
                self._resolve_response(msgid, error, result)

            elif msg_type == protocol.NOTIFICATION:
                method_name, params = protocol.parse_notification(msg)
                handler = self._dispatcher.lookup(method_name)
                # msgid None marks a notification: no response, a full queue drops it
                if handler is not None and not self._dispatcher.submit(handler, method_name, None, params):
                    logger.warning(f"Handler queue full, dropping notification for method '{method_name}'")

            else:
                logger.warning(f"Invalid RPC message type received: {msg_type}")

        except ValueError as ve:
            logger.error(f"Message validation error: {ve}")
        except Exception as e:
            logger.error(f"Unexpected error while handling message: {e}")

    def _resolve_response(self, msgid: int, error: list | None, result):
        """Completes the pending call the response belongs to, if it is still pending."""
        pending = self._pending.pop(msgid)
        if pending is None:
            logger.warning(f"Response for unknown msgid {msgid} received.")
            return

        on_result, on_error = pending
        if error is None or result is not None:
            on_result(result)
        else:
            on_error(error)

    def _send_response(self, msgid: int, err: list | None, response):
        """Packs and sends a response; err is None or an [err_code, err_msg] pair."""
        try:
            # Don't wait for a reconnection: the requester's msgid belongs to the connection that carried it.
            self._send_bytes(protocol.pack_response(msgid, err, response))
        except ConnectionError:
            pass  # Response sending is best-effort if connection drops while handling request.
        except Exception as e:  # e.g., msgpack encoding error
            logger.error(f"Failed to pack/send response: {e}")

    def _send_bytes(self, packed_data: bytes, connect_timeout: float = 0.0):
        """Sends packed data. A disconnected bridge is given connect_timeout seconds to be
        reconnected by _conn_manager before the send fails with ConnectionError.
        """
        if not self._is_connected_flag.wait(timeout=connect_timeout):
            reason = self._connect_error
            raise ConnectionError(f"Not connected to router: {reason}" if reason else "Not connected to router.")

        with self._transport_lock:
            transport = self._transport
        if transport is None:
            raise ConnectionError("No connection object for router, send failed.")

        try:
            transport.send_all(packed_data)
        except OSError as e:
            # A stalled or partial send leaves the stream desynced: drop the transport so it resyncs. A send
            # stalls when the peer stops reading, e.g. the microcontroller is busy and the router is throttled
            # by it: the stream is then still healthy but we cannot tell that from a dead peer, so report it
            if self._drop_transport(transport):
                logger.warning(
                    f"Send failed ({e}): dropping the connection to resync, pending calls fail and "
                    "notifications are discarded until reconnected"
                )
            raise ConnectionError(f"Send failed due to socket error: {e}")
