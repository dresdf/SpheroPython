"""Reads an Xbox controller through XInput, which is part of Windows."""
import ctypes
import time
from dataclasses import dataclass

# Button bits, as XInput reports them
UP, DOWN, LEFT, RIGHT, START = 0x1, 0x2, 0x4, 0x8, 0x10
A, B, X, Y = 0x1000, 0x2000, 0x4000, 0x8000

DEADZONE = 8000  # out of 32767; sticks rarely rest exactly at the center
RETRY_SECONDS = 2  # asking for a missing controller is slow, so don't do it on every poll


class _State(ctypes.Structure):
    """XINPUT_STATE from the Windows API, with the nested gamepad struct written out."""

    _fields_ = [('packet', ctypes.c_uint32), ('buttons', ctypes.c_uint16),
                ('left_trigger', ctypes.c_uint8), ('right_trigger', ctypes.c_uint8),
                ('left_x', ctypes.c_int16), ('left_y', ctypes.c_int16),
                ('right_x', ctypes.c_int16), ('right_y', ctypes.c_int16)]


@dataclass
class PadState:
    """One reading: stick positions from -1 to 1 (right and up are positive) and pressed buttons."""

    drive: float = 0.0  # left stick, up and down
    turn: float = 0.0  # left stick, left and right
    dome: float = 0.0  # right stick, left and right
    turbo: bool = False  # right trigger
    buttons: int = 0


def stick(value):
    """Convert a raw stick value to -1..1, with 0 inside the dead zone."""
    amount = max(0, abs(value) - DEADZONE) / (32767 - DEADZONE)
    return min(1.0, amount) * (1 if value > 0 else -1)


class Gamepad:
    """The first connected Xbox controller."""

    def __init__(self):
        """Load XInput; without it (not on Windows) no controller is ever found."""
        self._index = None
        self._retry_at = 0.0
        try:
            self._get_state = ctypes.WinDLL('xinput1_4').XInputGetState
        except (AttributeError, OSError):
            self._get_state = None

    def _read(self, index):
        """Return the raw state of controller 0-3, or None if it is not connected."""
        state = _State()
        return state if self._get_state(index, ctypes.byref(state)) == 0 else None

    def poll(self):
        """Return the current PadState, or None if no controller is connected."""
        if not self._get_state:
            return None
        raw = self._read(self._index) if self._index is not None else None
        if raw is None:
            self._index = None
            if time.monotonic() < self._retry_at:
                return None
            self._retry_at = time.monotonic() + RETRY_SECONDS
            for index in range(4):
                if raw := self._read(index):
                    self._index = index
                    break
            else:
                return None
        return PadState(stick(raw.left_y), stick(raw.left_x), stick(raw.right_x), raw.right_trigger > 60, raw.buttons)
