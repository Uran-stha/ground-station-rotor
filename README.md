# Antenna Rotor – satellite ground station

Software for a home satellite ground station on Windows. You use one thing: a **control panel in your browser**. From it you start the rotor, move it by hand, park it, track a satellite, run the Auto station all day, calibrate North with the sun, check which satellites work and make PDF pass reports.

The rotor is a Pelco-D pan/tilt head on a USB-RS485 (CH340) adapter. The program that talks to it (`Peltrack-main`, based on [Peltrack](https://github.com/genepool99/Peltrack)) starts in the background when you press **Connect rotor**. You do not open it.

## What you need

- Pivot pan/tilt rotor, model 3055 (Pelco-D over RS-485)
- 12 V DC power supply, set to 12 V, 2 A
- USB to RS-485 adapter (CH340). Its driver (CH341SER) comes from WCH and is not included here.
- A Windows PC with Python 3.14

## Install (Windows)

1. Install **Python 3.14** from python.org. Tick **"Add python.exe to PATH"**.
2. Install the **CH340 USB-RS485 driver** (CH341SER from wch-ic.com) and plug in the adapter.
3. On GitHub press **Code → Download ZIP** and extract it anywhere (any folder works, also one with spaces in its name). Keep `Peltrack-main` and `rotor-tools` next to each other.
4. Install the software, only once. Open a terminal in the extracted folder (the one that contains `rotor-tools`) and run:
   ```
   python -m venv Peltrack-main\venv
   Peltrack-main\venv\Scripts\python -m pip install -r Peltrack-main\requirements.txt
   python -m venv rotor-tools\venv-sat
   rotor-tools\venv-sat\Scripts\python -m pip install -r rotor-tools\requirements.txt
   ```
5. Put your own latitude, longitude and altitude in `rotor-tools\station.json` (see "Set up for your site").
6. Switch on the rotor (12 V). Double-click `rotor-tools\0-panel.bat`. It finds a free port and opens the panel in your browser. Press **Connect rotor**. The USB adapter is found by itself. The rotor stays still until you press **START + park** (see "START, power cuts and the cable").

## START, power cuts and the cable

- Nothing moves until you press **START + park**. The antenna then goes to its park position by itself. After a power cut it stays still again until you press START. (The rotor's own self-test at power-on is part of the rotor and can still turn it.)
- The last AZ/EL, the cable turn and a short history are kept in `Peltrack-main\rotor_state.db`. The file is made on your PC and is not part of this repository.
- The software counts how far the cable is turned and stops at about 180 degrees from straight. If it is not sure, the panel asks you to look at the cable; **Unwind left / right 90°** turns it back.
- **Settings > Self-test OFF** keeps the rotor still at power-on, so it does not wind the cable. The rotor then takes the place where it was switched on as its EL 0 and cannot tilt lower than that, so press **Lower to EL 0** on Home and wait for "you can switch the 12 V off now" before you switch it off. The software uses the last saved AZ/EL after that. If the power failed at a higher EL, START is refused until one self-test has run: Self-test ON, 12 V off, 10 s, on. Then you can switch it OFF again. Never turn the rotor by hand while it is off. With EL 0 as the park position the antenna is always ready for it.
- If AZ or EL gets stuck twice at the same place, the software stops pushing. Look at the rotor, then press STOP to try again.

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
| [docs/Rotor_Hardware_Setup_Manual.docx](docs/Rotor_Hardware_Setup_Manual.docx) | Parts, tilt range, mast and antenna setup, daily use, troubleshooting |
| [docs/Rooftop_Tracking_Test.docx](docs/Rooftop_Tracking_Test.docx) | Checklist to print for a rooftop test with the antenna, one satellite pass |
| [rotor-tools/AUTOMATION-GUIDE.md](rotor-tools/AUTOMATION-GUIDE.md) | Auto station: many satellites, recording, alerts |

## Changes in December 2026

- **27 Dec:** notifications in the panel, the PC stays awake while a tracker runs.
- **24 Dec:** new panel design with one STOP on every page. The rotor stays still until START. Last AZ/EL and cable turn are remembered. Self-test on/off. Only one tracker at a time.
- **23 Dec:** free ports are found automatically.

## Note

The Pluto+ SDR button also needs libiio installed.

Other rotor software (Gpredict, Hamlib) can connect to port 4533, or the next free port.
