"""Runs the controller against the packet-level simulator: python -m unittest"""
import threading
import time
import unittest

from spherov2.commands.animatronic import R2LegActions
from spherov2.commands.power import BatteryStates
from spherov2.toy.bb9e import BB9E
from spherov2.toy.r2d2 import R2D2

from droidsapp.droid import Droid, estimate_battery, toy_commands
from droidsapp.simulator import R2_ONLY, SimTransport


class SimulatedDroid:
    model = None

    def setUp(self):
        self.events = []
        self.transport = SimTransport()
        self.droid = Droid(lambda kind, payload: self.events.append((kind, payload)), self.transport)
        self.droid.scan(.1)
        self.wait(lambda: self.of('toys'))
        self.found = next(t for t in self.of('toys')[0] if type(t) is self.model)
        self.droid.connect(self.found)
        self.wait(lambda: ('state', 'connected') in self.events)
        self.link = self.transport.link

    def tearDown(self):
        self.assertTrue(self.droid.shutdown())

    def of(self, kind):
        return [p for k, p in list(self.events) if k == kind]

    def wait(self, condition, timeout=6):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, f'timed out; log: {self.of("log")}')
            time.sleep(.02)

    def drives(self):
        return [tuple(d) for did, cid, d in self.link.log if (did, cid) == (22, 7)]


class R2D2Test(SimulatedDroid, unittest.TestCase):
    model = R2D2

    def test_connects_cleanly(self):
        self.wait(lambda: self.of('volume'))
        self.assertEqual(self.of('log'), ['Connected to D2-SIM0'])
        self.assertEqual(self.of('volume'), [128])

    def test_lowers_leg_then_drives_and_keeps_driving(self):
        self.droid.drive(100, 90)
        self.wait(lambda: self.link.speed == 100)
        self.assertEqual((self.link.heading, self.link.leg), (90, R2LegActions.THREE_LEGS))
        self.wait(lambda: len(self.drives()) >= 3)  # refreshed before the firmware timeout
        self.droid.halt()
        self.wait(lambda: self.link.speed == 0)
        count = len(self.drives())
        time.sleep(1.2)
        self.assertEqual(len(self.drives()), count)

    def test_drives_when_leg_state_is_unknown(self):
        self.link.hide_leg = True
        self.droid.drive(100, 0)
        self.wait(lambda: self.link.speed == 100)

    def test_stop_retries_while_busy(self):
        self.droid.drive(100, 0)
        self.wait(lambda: self.link.speed == 100)
        self.link.busy = 3
        self.droid.halt()
        self.wait(lambda: self.link.speed == 0, 2)

    def test_reverse_and_turbo_flags(self):
        self.droid.drive(-50, 0, turbo=True)
        self.wait(self.drives)
        self.assertEqual(self.drives()[0], (50, 0, 0, 3))

    def test_reverse_keeps_facing_the_same_way(self):
        self.droid.drive(100, 90)
        self.wait(lambda: self.link.speed == 100)
        self.droid.drive(-100, 90)
        self.wait(lambda: self.link.speed == -100)
        self.droid.halt()
        self.wait(lambda: self.link.speed == 0)
        self.assertEqual({d[1:3] for d in self.drives()}, {(0, 90)})

    def test_timed_roll_stops(self):
        self.droid.drive(80, 0, duration=.5)
        self.wait(lambda: self.link.speed == 80)
        self.wait(lambda: self.link.speed == 0, 2)

    def test_emergency_stop_drops_queue(self):
        for sound in list(R2D2.Audio)[:20]:
            self.droid.play_sound(sound)
        self.droid.drive(200, 0)
        self.droid.emergency_stop()
        time.sleep(1.5)
        self.assertEqual(self.link.speed, 0)
        self.assertLess(sum(c[:2] == (26, 7) for c in self.link.log), 3)
        self.assertIn((23, 43, b''), self.link.log)

    def test_slider_updates_coalesce(self):
        for angle in range(100):
            self.droid.set_dome(angle)
            self.droid.set_leds(FRONT_RED=angle, HOLO_PROJECTOR=angle)
        self.wait(lambda: self.link.head == 99 and self.link.leds[0] == 99 and self.link.leds[7] == 99)
        self.assertLess(sum(c[:2] == (23, 15) for c in self.link.log), 5)

    def test_waddle_stops(self):
        self.droid.leg_action(R2LegActions.WADDLE)
        self.wait(lambda: self.link.leg == R2LegActions.WADDLE)
        self.wait(lambda: self.droid._stance is not None)
        self.droid.emergency_stop()
        self.wait(lambda: (23, 13, bytes([R2LegActions.STOP])) in self.link.log)

    def test_sensors_and_events(self):
        self.droid.set_streaming(True)
        self.wait(lambda: self.of('sensors'))
        self.assertEqual(set(self.of('sensors')[0]), {*R2D2.sensors, *R2D2.extended_sensors})
        self.droid.set_dome(45)
        self.wait(lambda: self.of('sensors')[-1]['r2_head_angle']['r2_head_angle'] == 45)
        self.link.notify(24, 18, bytes(18))
        self.link.notify(23, 38)
        self.link.notify(19, 28, bytes([2]))
        self.wait(lambda: {'Collision', 'Leg movement complete', 'Battery level'} <= {e[0] for e in self.of('event')})

    def test_keeps_awake(self):
        self.link.notify(19, 25)
        self.wait(lambda: (16, 0, b'') in self.link.log)

    def test_info(self):
        self.droid.read_info()
        self.wait(lambda: self.of('info') and 'Trophy mode' in self.of('info')[-1], 15)
        info = self.of('info')[-1]
        self.assertFalse([v for v in info.values() if 'not available' in v])
        self.assertEqual((info['Secondary firmware'], info['Battery voltage']), ('7.0.99', '3.85 V'))

    def test_any_command_and_rejections(self):
        self.assertIn('generic_raw_motor', toy_commands(R2D2))
        self.droid.call('get_audio_volume', ())
        self.wait(lambda: 'get_audio_volume() -> 128' in self.of('log'))
        self.droid._command(lambda toy: toy._execute(toy._packet_manager.new_packet(99, 1)))
        self.wait(lambda: 'Droid rejected the command: bad_command_id' in self.of('log'))

    def test_battery_estimate(self):
        self.droid.read_battery()
        self.wait(lambda: self.of('battery') == [(3.85, 'OK', 55)])
        self.link.battery_state = 1
        self.droid.read_battery()
        self.wait(lambda: self.of('battery')[-1] == (3.85, 'CHARGING', None))
        curve = [estimate_battery(R2D2, v / 100, BatteryStates.OK) for v in range(300, 450)]
        self.assertEqual(curve, sorted(curve))
        self.assertEqual((curve[0], curve[-1]), (0, 100))

    def test_rename_needs_prefix(self):
        with self.assertRaises(ValueError):
            self.droid.rename('Artoo')
        self.droid.rename('D2-ABCD')
        self.wait(lambda: self.link.name == b'D2-ABCD')

    def test_link_loss_and_reconnect(self):
        self.link.lost = True
        self.droid.set_dome(10)
        self.wait(lambda: ('state', 'disconnected') in self.events)
        self.assertIn('Bluetooth connection lost', self.of('log'))
        self.droid.connect(self.found)
        self.wait(lambda: self.of('state').count('connected') == 2)

    def test_disconnect_sleeps_and_leaves_no_threads(self):
        self.droid.disconnect()
        self.wait(lambda: not self.droid.connected and ('state', 'disconnected') in self.events)
        self.assertEqual(self.link.log[-1][:2], (19, 1))
        self.assertFalse([t for t in threading.enumerate() if 'process_packet' in t.name])


class BB9ETest(SimulatedDroid, unittest.TestCase):
    model = BB9E

    def stabilization(self):
        return [d[0] for did, cid, d in self.link.log if (did, cid) == (22, 12)]

    def test_session_never_sends_an_unsupported_command(self):
        self.droid.drive(100, 90)
        self.wait(lambda: self.link.speed == 100)
        self.droid.emergency_stop()
        self.wait(lambda: self.link.speed == 0)
        self.droid.set_leds(BODY_RED=255, HEAD=200, AIMING=100)
        self.wait(lambda: self.link.leds[:5] == [255, 0, 0, 100, 200])
        self.droid.play_animation(BB9E.Animations.EYE_1)
        self.droid.set_streaming(True)
        self.wait(lambda: self.of('sensors'))
        self.assertEqual(set(self.of('sensors')[0]), {*BB9E.sensors, *BB9E.extended_sensors})
        self.droid.read_info()
        self.wait(lambda: self.of('info') and 'Trophy mode' in self.of('info')[-1], 15)
        self.assertFalse([v for v in self.of('info')[-1].values() if 'not available' in v])
        self.droid.disconnect()
        self.wait(lambda: ('state', 'disconnected') in self.events)
        self.assertEqual(self.of('log'), ['Connected to GB-SIM0'])
        self.assertFalse({c[:2] for c in self.link.log} & R2_ONLY)

    def test_direct_motor_power_restores_balance(self):
        self.droid.raw_motors(80, 80, .3)
        self.wait(lambda: self.stabilization() == [1, 0, 1])
        self.wait(lambda: self.drives())
        raw = [c[2] for c in self.link.log if c[:2] == (22, 1)]
        self.assertEqual(raw, [bytes([1, 80, 1, 80]), bytes(4)])

    def test_battery_estimate_uses_two_cells(self):
        self.droid.read_battery()
        self.wait(lambda: self.of('battery') == [(7.7, 'OK', 55)])

    def test_rename_keeps_prefix(self):
        with self.assertRaises(ValueError):
            self.droid.rename('D2-ABCD')


if __name__ == '__main__':
    unittest.main()
