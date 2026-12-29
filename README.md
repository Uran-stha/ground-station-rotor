# Antenna Rotor – satellite ground station

Software for a home satellite ground station on Windows. **Peltrack** drives a Pelco-D pan/tilt rotor over a USB-RS485 (CH340) adapter and listens on port 4533 (or the next free port; it is shown in the Peltrack window, for Gpredict/Hamlib). **rotor-tools** is a control panel in your browser (http://localhost:8080, or the next free port if 8080 is in use): start the rotor, jog, park, track a satellite, auto station, sun calibration, satellite status and PDF pass reports.

## What you need

- Pivot pan/tilt rotor, model 3055 (Pelco-D over RS-485)
- 12 V DC power supply, at least 3 A
- USB to RS-485 adapter (CH340). Its driver (CH341SER) comes from WCH and is not included here.
- A Windows PC with Python 3.14

## Install (Windows)

1. Install **Python 3.14** from python.org. Tick **"Add python.exe to PATH"**.
2. Install the **CH340 USB-RS485 driver** (CH341SER from wch-ic.com) and plug in the adapter.
3. On GitHub press **Code → Download ZIP** and extract it anywhere (any folder works, also one with spaces in its name). Keep `Peltrack-main` and `rotor-tools` next to each other.
4. Open a terminal in `Peltrack-main` and run:
   ```
   python -m venv venv
   venv\Scripts\python -m pip install -r requirements.txt
   ```
5. Open a terminal in `rotor-tools` and run:
   ```
   python -m venv venv-sat
   venv-sat\Scripts\python -m pip install -r requirements.txt
   ```
6. Put your own latitude, longitude and altitude in `rotor-tools\station.json` (see "Set up for your site").
7. Switch on the rotor (12 V). Double-click `rotor-tools\0-panel.bat`. It finds a free port and opens the panel in your browser. Press **Connect rotor**. The USB adapter is found by itself. The rotor stays still until you press **START + park** (see "START, power cuts and the cable"). Peltrack runs in the background and the panel does not show it. Its own page is still there at `/peltrack/` on the panel's port.

## START, power cuts and the cable

- Peltrack moves nothing until you press **START + park**. The antenna then goes to its park position by itself. After a power cut it stays still again until you press START. (The rotor's own self-test at power-on is part of the rotor and can still turn it.)
- The last AZ/EL, the cable turn and a short history are kept in `Peltrack-main\rotor_state.db`. The file is made on your PC and is not part of this repository.
- Peltrack counts how far the cable is turned and stops at about 180 degrees from straight. If it is not sure, the panel asks you to look at the cable; **Unwind left / right 90°** turns it back.
- **Settings > Self-test OFF** keeps the rotor still at power-on, so it does not wind the cable. The rotor then takes the place where it was switched on as its EL 0 and cannot tilt lower than that, so press **Lower to EL 0** on Home and wait for "you can switch the 12 V off now" before you switch it off. Peltrack uses the last saved AZ/EL after that. If the power failed at a higher EL, START is refused until one self-test has run: Self-test ON, 12 V off, 10 s, on. Then you can switch it OFF again. Never turn the rotor by hand while it is off. With EL 0 as the park position the antenna is always ready for it.
- If AZ or EL gets stuck twice at the same place, Peltrack stops pushing. Look at the rotor, then press STOP to try again.

## Only one tracker at a time

Only one program may drive the rotor (Auto station or Track). A second one refuses to start and says which one is running. If the running one was started outside this panel, for example by a panel window that was closed, the panel's Home page shows it under **Running now** with an **End it** button. The park position is read from Settings each time the antenna parks.

The red **STOP** stops the rotor and also ends the running Tracker or Auto station, so it cannot send the rotor on again. **End Auto station** on the Auto station page does the same, and also ends a test run.

## Notifications and sleep

- Small boxes at the bottom right of the panel say what happened: a command was done, STOP was pressed, a pass or tracker started or ended, the rotor was connected or does not answer.
- Windows does not go to sleep by itself while a tracker or Auto station runs. Closing the laptop lid or pressing Sleep still stops the tracking.

## Set up for your site

- Put your own latitude, longitude and altitude in `rotor-tools\station.json` (the values there are only a sample).
- `AZ_OFFSET_DEG` (North offset) in `Peltrack-main\config.json` and the park position are calibration for the original rotor. Redo the North calibration with the sun (**Sun calibration** in the panel's Settings) and save your own park position.

## Documents

| File | Use it for |
|---|---|
| [docs/Rotor_Setup_Guide.docx](docs/Rotor_Setup_Guide.docx) | **Start here.** Software and hardware setup, step by step with pictures, and the first run |
| [docs/Rotor_Assembly_Manual.docx](docs/Rotor_Assembly_Manual.docx) | Parts, tilt range, mast and antenna assembly, daily use, troubleshooting |
| [docs/Rooftop_Tracking_Test.docx](docs/Rooftop_Tracking_Test.docx) | Checklist to print for a first test outside |
| [rotor-tools/AUTOMATION-GUIDE.md](rotor-tools/AUTOMATION-GUIDE.md) | Auto station: many satellites, recording, alerts |

## Changes in December 2026

- **27 Dec:** notifications in the panel, the PC stays awake while a tracker runs, Peltrack runs in the background.
- **24 Dec:** new panel design with one STOP on every page. The rotor stays still until START. Last AZ/EL and cable turn are remembered. Self-test on/off. Only one tracker at a time.
- **23 Dec:** free ports are found automatically.

## Note

The Pluto+ SDR button also needs libiio installed.
