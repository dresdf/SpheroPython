"""Bluetooth transport for spherov2.

Replaces the library's BleakAdapter, which hides link loss and reconnects by bare
address (an extra, flaky scan on Windows). spherov2 only needs an object with
``scan_toys(timeout)`` that returns a link when called with an address.
"""
import asyncio
import threading
from types import SimpleNamespace

import bleak


class BleTransport:
    """Finds droids over Bluetooth and opens links to them."""

    def __init__(self):
        """Start with no known devices."""
        self._devices = {}

    def scan_toys(self, timeout=5.0):
        """Scan for ``timeout`` seconds and return every device seen; spherov2 picks out the droids."""
        found = asyncio.run(bleak.BleakScanner.discover(timeout, return_adv=True))
        toys = []
        for device, adv in found.values():
            self._devices[device.address] = device
            toys.append(SimpleNamespace(address=device.address, name=adv.local_name or device.name))
        return toys

    def __call__(self, address):
        """Open a link to a device found by the last scans."""
        return BleLink(self._devices.get(address, address))


class BleLink:
    """One Bluetooth connection, with its own thread for bleak's asyncio event loop."""

    CONNECT_TIMEOUT = 15.0
    IO_TIMEOUT = 5.0

    def __init__(self, device):
        """Connect to ``device``, cleaning up if that fails."""
        self.lost = False
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name='ble', daemon=True)
        self._thread.start()
        self._client = bleak.BleakClient(device, disconnected_callback=self._on_disconnect,
                                         timeout=self.CONNECT_TIMEOUT)
        try:
            self._await(self._client.connect(), self.CONNECT_TIMEOUT + 5)
        except BaseException:
            self.close()
            raise

    def _on_disconnect(self, _client):
        """Mark the link as lost; called by bleak when the connection ends."""
        self.lost = True

    def _await(self, coroutine, timeout):
        """Run a coroutine on the link's event loop and wait for its result."""
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    def set_callback(self, uuid, callback):
        """Pass data the droid sends on characteristic ``uuid`` to ``callback``."""
        self._await(self._client.start_notify(uuid, callback), self.IO_TIMEOUT)

    def write(self, uuid, data):
        """Send bytes to the droid on characteristic ``uuid``."""
        # An exception here would kill spherov2's sender thread, so a failed write
        # marks the link lost instead; the controller then disconnects.
        if self.lost:
            return
        try:
            self._await(self._client.write_gatt_char(uuid, data, True), self.IO_TIMEOUT)
        except Exception:
            self.lost = True

    def close(self):
        """Disconnect and stop the event loop thread."""
        try:
            self._await(self._client.disconnect(), self.IO_TIMEOUT)
        except Exception:
            pass  # already disconnected
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(self.IO_TIMEOUT)
        if not self._thread.is_alive():
            self._loop.close()
