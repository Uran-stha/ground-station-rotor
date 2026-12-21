# Antenna Rotor – satellite ground station

Software for a home satellite ground station on Windows. **Peltrack** drives a Pelco-D pan/tilt rotor over a USB-RS485 (CH340) adapter and listens on port 4533. **rotor-tools** is a control panel in your browser (http://localhost:8080): start the rotor, jog, park, track a satellite, auto station, sun calibration, satellite status and PDF pass reports.

## What you need

- Pivot pan/tilt rotor, model 3055 (Pelco-D over RS-485)
- 12 V DC power supply, at least 3 A
- USB to RS-485 adapter (CH340). Its driver (CH341SER) comes from WCH and is not included here.
- A Windows PC with Python 3.14

## Install (Windows)

1. Install **Python 3.14** from python.org. Tick **"Add python.exe to PATH"**.
2. Install the **CH340 USB-RS485 driver** (CH341SER from wch-ic.com) and plug in the adapter.
3. On GitHub press **Code → Download ZIP**. Extract it so you get
   `D:\Antarikchya\Antennas\rotor\Peltrack-main` and `D:\Antarikchya\Antennas\rotor\rotor-tools`.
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
7. Switch on the rotor (12 V). Double-click `rotor-tools\0-panel.bat`, open **http://localhost:8080** and press **Start rotor (Peltrack)**. The USB adapter is found by itself.

## Set up for your site

- Put your own latitude, longitude and altitude in `rotor-tools\station.json` (the values there are only a sample).
- `AZ_OFFSET_DEG` (North offset) in `Peltrack-main\config.json` and the park position are calibration for the original rotor. Redo the North calibration with the sun (**Sun calibration** in the panel's Settings) and save your own park position.

## Manual

`docs\Antenna_Rotor_Manual.pdf` = hardware + software step-by-step manual.

## Note

Some scripts expect the folder `D:\Antarikchya\Antennas\rotor`. If you put it somewhere else, change the paths in
`rotor-tools\_env.bat`, `rotor-tools\sat_track.py` (PELTRACK_CONFIG, PELTRACK_LIMITS) and `rotor-tools\auto_station.py` (PELTRACK_LOG).
The Pluto+ SDR button also needs libiio installed.
