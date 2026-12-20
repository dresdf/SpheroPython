"""Drives the real window with a fake controller and simulated droids."""
import time
import unittest

from spherov2.commands.animatronic import R2LegActions

from droidsapp import gamepad
from droidsapp.gamepad import PadState
from droidsapp.gui import App
from droidsapp.simulator import SimTransport


class FakePad:
    state = None

    def poll(self):
        return self.state


class GamepadTest(unittest.TestCase):
    def start(self, name):
        self.transport, self.pad = SimTransport(), FakePad()
        self.app = App(self.transport, True, self.pad)
        self.addCleanup(self.app._close)
        self.focused = True
        self.app._has_focus = lambda: self.focused
        self.wait(lambda: self.app.toys)
        row = next(str(i) for i, toy in enumerate(self.app.toys) if toy.name.startswith(name))
        self.app._connect(row)
        self.wait(lambda: self.app.control)
        self.link = self.transport.link
        self.pad.state = PadState()
        self.wait(lambda: self.app.pad_ready)

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.app.update()
            time.sleep(.005)

    def wait(self, condition, timeout=6):
        end = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), end, self.app.log_box.get('1.0', 'end'))
            self.pump(.02)

    def press(self, button):
        self.pad.state = PadState(buttons=button)
        self.pump(.1)
        self.pad.state = PadState()
        self.pump(.1)

    def sent(self, did, cid):
        return [d for *key, d in self.link.log if key == [did, cid]]

    def test_stick_drives_and_release_stops(self):
        self.start('D2')
        self.pad.state = PadState(drive=.5, turbo=True)
        self.wait(lambda: self.link.speed == 50)
        self.assertEqual(self.sent(22, 7)[-1][3], 2)
        self.pad.state = PadState(drive=-1)
        self.wait(lambda: self.link.speed == -100)
        self.pad.state = PadState(turn=1)
        self.wait(lambda: self.link.heading > 20)
        self.pad.state = PadState()
        self.wait(lambda: self.link.speed == 0 and not self.app.pad_driving)

    def assert_stops_until_centered(self, stop, resume):
        self.pad.state = PadState(drive=1)
        self.wait(lambda: self.link.speed == 100)
        stop()
        self.wait(lambda: self.link.speed == 0)
        resume()
        self.pad.state = PadState(drive=1)
        self.pump(.6)
        self.assertEqual(self.link.speed, 0)
        self.pad.state = PadState()
        self.pump(.1)
        self.pad.state = PadState(drive=1)
        self.wait(lambda: self.link.speed == 100)

    def test_every_stop_holds_until_the_stick_is_centered(self):
        self.start('GB')
        for stop, resume in (
                (lambda: setattr(self.pad, 'state', PadState(drive=1, buttons=gamepad.B)), lambda: None),
                (lambda: setattr(self.pad, 'state', None), lambda: None),
                (lambda: setattr(self, 'focused', False), lambda: setattr(self, 'focused', True)),
                (self.app._stop, lambda: None)):
            self.assert_stops_until_centered(stop, resume)

    def test_r2_buttons(self):
        self.start('D2')
        self.pad.state = PadState(dome=1)
        self.wait(lambda: self.link.head > 20)
        self.press(gamepad.A)
        self.wait(lambda: self.sent(26, 7))
        self.press(gamepad.X)
        self.wait(lambda: self.link.leds[:3] == [255, 0, 0])
        self.press(gamepad.Y)
        self.wait(lambda: self.sent(23, 5))
        self.press(gamepad.RIGHT)
        self.assertEqual(self.app.max_speed.get(), 115)
        self.press(gamepad.DOWN)
        self.wait(lambda: self.link.leg == R2LegActions.THREE_LEGS)
        self.press(gamepad.UP)
        self.wait(lambda: self.link.leg == R2LegActions.TWO_LEGS)
        resets = len(self.sent(22, 6))
        self.press(gamepad.START)
        self.wait(lambda: len(self.sent(22, 6)) == resets + 1)

    def test_bb9e_ignores_r2_controls(self):
        self.start('GB')
        self.press(gamepad.UP)
        self.pad.state = PadState(dome=1)
        self.pump(.3)
        self.press(gamepad.A)
        self.wait(lambda: self.sent(23, 5))
        self.assertNotIn('rejected', self.app.log_box.get('1.0', 'end'))

    def test_dead_zone(self):
        self.assertEqual([gamepad.stick(v) for v in (4137, -7999, 32767, -32768)], [0, 0, 1, -1])


if __name__ == '__main__':
    unittest.main()
