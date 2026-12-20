"""A packet-level fake R2-D2 and BB-9E, so the app can be tried and tested without hardware."""
import math
import queue
import struct
import threading
import time
from types import SimpleNamespace

from spherov2.controls.v2 import Packet
from spherov2.toy.bb9e import BB9E
from spherov2.toy.r2d2 import R2D2

NOTIFY_SEQ = 0xff
DROIDS = {'SIM-1': ('D2-SIM0', R2D2), 'SIM-2': ('GB-SIM0', BB9E)}
R2_ONLY = {(22, 11), (23, 13), (23, 15), (23, 20), (23, 21), (23, 22), (23, 37), (23, 42), (23, 57),
           (26, 8), (26, 9), (26, 10)}


class BusyError(Exception):
    """Raised to make the simulated droid answer 'busy'."""


class SimTransport:
    """Stands in for BleTransport and offers the simulated droids."""

    def __init__(self):
        """Start without a connection; ``link`` is the latest one, for tests to inspect."""
        self.link = None

    def scan_toys(self, timeout=5.0):
        """Return the simulated droids after a short pause."""
        time.sleep(min(timeout, .2))
        return [SimpleNamespace(address=address, name=name) for address, (name, _) in DROIDS.items()]

    def __call__(self, address):
        """Connect to the simulated droid at ``address``."""
        self.link = SimLink(*DROIDS[address])
        return self.link


class SimLink:
    """A simulated droid: takes command packets, keeps state and sends replies and notifications."""

    def __init__(self, name, model):
        """Set the droid's starting state and start its reply and sensor threads."""
        self.model = model
        self.lost = False
        self.log = []  # (did, cid, data) of every command received
        self.speed = self.heading = 0
        self.head = 0.0
        self.leg = 2
        self.hide_leg = False  # report UNKNOWN, as real droids can
        self.busy = 0  # reject this many stop commands
        self.volume = 128
        self.battery_state = 3  # OK
        self.trophy = False
        self.name = name.encode()
        self.leds = [0] * 8
        self.interval = self.mask = self.ext_mask = 0
        self.x = self.y = 0.0
        self._callback = None
        self._decoder = Packet.Collector(self._handle)
        self._out = queue.SimpleQueue()
        self._closed = threading.Event()
        threading.Thread(target=self._reply_loop, daemon=True).start()
        threading.Thread(target=self._sensor_loop, daemon=True).start()

    def set_callback(self, _uuid, callback):
        """Store the function that receives data from the droid."""
        self._callback = callback

    def write(self, uuid, data):
        """Receive command bytes from the app; the handshake and writes after link loss are ignored."""
        if uuid.startswith('00010002') and not self.lost:
            self._decoder.add(data)

    def close(self):
        """End the connection and its threads."""
        self._closed.set()
        self._out.put(None)

    def notify(self, did, cid, data=b''):
        """Send a notification that is not a reply to a command."""
        self._out.put(Packet(0, did, cid, NOTIFY_SEQ, None, None, bytearray(data)))

    def _reply_loop(self):
        """Send queued packets to the app with a short, realistic delay."""
        while (packet := self._out.get()) is not None:
            time.sleep(.01)
            if self._callback and not self.lost:
                self._callback(None, packet.build())

    def _handle(self, p):
        """Log a received command, run it and queue the reply or error."""
        data = bytes(p.data)
        self.log.append((p.did, p.cid, data))
        try:
            reply, err = self._execute(p.did, p.cid, data) or b'', Packet.Error.success
        except KeyError:
            reply, err = b'', Packet.Error.bad_command_id
        except BusyError:
            reply, err = b'', Packet.Error.busy
        self._out.put(Packet(Packet.Flags.is_response, p.did, p.cid, p.seq, None, None, bytearray(reply), err))

    def _execute(self, did, cid, d):
        """Apply a command to the state and return its reply data; KeyError means unsupported."""
        if self.model is BB9E and (did, cid) in R2_ONLY:
            raise KeyError
        if self.busy and (did, cid) == (22, 7) and not d[0]:
            self.busy -= 1
            raise BusyError
        match did, cid:
            case 22, 7:
                self.speed = -d[0] if d[3] & 1 else d[0]
                self.heading = (d[1] << 8) | d[2]
            case 23, 13:
                if d[0]:
                    self.leg = d[0]
                    self.notify(23, 38, d)
            case 23, 15:
                self.head, = struct.unpack('>f', d)
            case 23, 45:
                self.trophy = bool(d[0])
            case 24, 0:
                self.interval = (d[0] << 8) | d[1]
                self.mask = int.from_bytes(d[3:7], 'big')
            case 24, 12:
                self.ext_mask = int.from_bytes(d, 'big')
            case 24, 19:
                self.x = self.y = 0.0
            case 25, 3:
                self.name = d.rstrip(b'\0')
            case 26, 8:
                self.volume = d[0]
            case 26, 14:
                values = iter(d[2:])
                mask = (d[0] << 8) | d[1]
                for i in range(8):
                    if mask & 1 << i:
                        self.leds[i] = next(values)
            case 17, 23:
                self.notify(17, 24, struct.pack('>3H', 7, 0, 99))
            case 17, 36:
                self.notify(17, 37, struct.pack('>3H', 4, 0, 1))
            # Accepted, with no simulated effect
            case (19, 0 | 1 | 5 | 13 | 27) | (22, 1 | 6 | 11 | 12) | (23, 5 | 21 | 42 | 43 | 44 | 57) \
                    | (24, 15 | 17 | 23 | 24 | 25 | 27 | 28) | (26, 7 | 10 | 25) | (16, 2) | (31, 20 | 21):
                pass
            case _:
                return {
                    (16, 0): lambda: d,
                    (16, 1): lambda: bytes([2, 0]),
                    (17, 0): lambda: struct.pack('>3H', 7, 0, 101),
                    (17, 1): lambda: struct.pack('>3H', 4, 1, 18),
                    (17, 3): lambda: bytes([1]),
                    (17, 6): lambda: b'0123456789AB',
                    (17, 19): lambda: b'\0\1',
                    (17, 31): lambda: b'SIM\0',
                    (17, 40): lambda: b'D2R',
                    (19, 3): lambda: (770 if self.model is BB9E else 385).to_bytes(2, 'big'),
                    (19, 4): lambda: bytes([self.battery_state]),
                    (19, 23): lambda: bytes([1]),
                    (23, 20): lambda: struct.pack('>f', self.head),
                    (23, 22): lambda: struct.pack('>f', 0.0),
                    (23, 37): lambda: bytes([0 if self.hide_leg else self.leg]),
                    (23, 46): lambda: bytes([self.trophy]),
                    (24, 1): lambda: struct.pack('>HBI', self.interval, 0, self.mask),
                    (24, 13): lambda: self.ext_mask.to_bytes(4, 'big'),
                    (25, 4): lambda: self.name + b'\0',
                    (26, 9): lambda: bytes([self.volume]),
                    (29, 13): lambda: b'\0',
                    (31, 19): lambda: b'\0\0\0\1',
                    (31, 39): lambda: b'\0\0\0\2',
                }[did, cid]()

    def _sensor_loop(self):
        """Move the droid according to its speed and stream the requested sensor values."""
        last = time.monotonic()
        while not self._closed.wait((self.interval or 100) / 1000):
            now = time.monotonic()
            step, last = self.speed / 255 * (now - last), now  # metres
            angle = math.radians(self.heading)
            vx, vy = self.speed / 255 * math.sin(angle), self.speed / 255 * math.cos(angle)
            self.x += step * math.sin(angle)
            self.y += step * math.cos(angle)
            if not self.interval:
                continue
            values = {
                'quaternion': {'w': 1.0}, 'accelerometer': {'z': 1.0}, 'accel_one': {'accel_one': 1.0},
                'attitude': {'yaw': float((self.heading + 180) % 360 - 180)},
                'locator': {'x': self.x, 'y': self.y}, 'velocity': {'x': vx, 'y': vy},
                'speed': {'speed': abs(self.speed) / 255}, 'core_time': {'core_time': now % 10000},
                'r2_head_angle': {'r2_head_angle': self.head},
            }
            floats = [values.get(name, {}).get(part, 0.0)
                      for group, mask in ((self.model.sensors, self.mask),
                                          (self.model.extended_sensors, self.ext_mask))
                      for name, parts in group.items()
                      for part, spec in parts.items() if spec.bit & mask]
            if floats:
                self.notify(24, 2, struct.pack(f'>{len(floats)}f', *floats))
