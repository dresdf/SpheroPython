# DroidsApp

Desktop app for driving a Sphero R2-D2, R2-Q5 or BB-9E over Bluetooth with [spherov2](https://pypi.org/project/spherov2/).

## Run

```powershell
py -m venv .venv                                   # first time only
.venv\Scripts\python -m pip install -r requirements.txt   # first time only
.venv\Scripts\python -m droidsapp                    # real droid
.venv\Scripts\python -m droidsapp --sim              # simulated droids, no hardware needed
```

The app scans when it starts. Choose a droid from the list and click **Connect**; **Disconnect** returns to the list.
The control screen shows only what the connected model supports. Don't pair it in Windows settings, and close the Sphero phone
app first: the droid accepts one connection at a time.

## Standalone app

`build.bat` creates `dist\DroidsApp.exe`, a single file that needs neither Python nor this folder. Run it again after
changing the code. To use the app on another PC, copy only `DroidsApp.exe`.

- The PC needs 64-bit Windows 10 or 11 and Bluetooth 4.0 (Low Energy) or newer.
- The app is not signed, so Windows may warn about an unknown publisher. Choose **More info**, then **Run anyway**.
- It takes a few seconds to open, because it unpacks itself each time.
- `DroidsApp.exe --sim` opens it with simulated droids.

## Driving

- Drag the joystick (direction is the heading, distance is the speed) or use W/A/S/D or the arrow keys.
- **Esc** or the red button stops everything. Releasing the controls or leaving the window stops driving.
- To aim, turn the droid until it faces away from you (on BB-9E, switch on the aiming light to see its back), then click **Set current direction as 0°**.
- R2-D2 tips over if it drives on two legs, so the app lowers the third leg first.

The battery percentage is an estimate from the voltage, because the droids don't report one. It is hidden while
charging and can read low while driving.

The *All commands* tab runs any spherov2 command with no safety checks. R2-D2 head and leg motors started there with
`generic_raw_motor` are not covered by the stop button; stop them with mode 0.

## Xbox controller

Any controller that Windows sees as an Xbox controller works, on every tab, while the app window is in front.

| Control | Action |
| --- | --- |
| Left stick | Drive: up and down for forward and reverse, left and right to turn |
| Right stick | Turn R2-D2's dome |
| Right trigger | Turbo while held |
| B | Emergency stop, even when another window is in front |
| A | Random sound on R2-D2, random animation on BB-9E |
| X | Next light color |
| Y | Random animation |
| D-pad left / right | Lower / raise the maximum speed |
| D-pad up / down | R2-D2 on two / three legs |
| Start | Set the current direction as 0° |

After a stop or an animation, let the sticks return to the center before driving again.

## Code

| File | Purpose |
| --- | --- |
| `droidsapp/droid.py` | Controller; usable from scripts without the GUI |
| `droidsapp/gui.py` | Tkinter window |
| `droidsapp/gamepad.py` | Xbox controller input |
| `droidsapp/transport.py` | Bluetooth link with disconnect detection |
| `droidsapp/simulator.py` | Fake R2-D2 and BB-9E that speak the real packet protocol |

Run the tests with `.venv\Scripts\python -m unittest`.
