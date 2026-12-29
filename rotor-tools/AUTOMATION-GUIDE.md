# Auto station guide

Auto station tracks many satellites by itself, all day. It is started from the control panel (`0-panel.bat`). For the first installation read `docs\Rotor_Setup_Guide.docx`.

## Start of the day

1. Look at the cable. Switch the 12 V on (12 V, 2 A). If the rotor's self-test is on, it turns by itself for 2 to 5 minutes. Wait until it stands still.
2. In the panel, on **Home**: press **Connect rotor**, then **START + park**. Nothing moves before START.
3. On **Auto station**: press **Start Auto station**. All day long it will:
   - update the TLEs from Celestrak (every 12 hours)
   - choose the passes (by priority, then by the highest elevation)
   - turn the antenna to the start of a pass 2 minutes before it begins, track the pass, then park
   - correct Doppler, record and decode, if a radio is set up (see below)
   - write an alert if something goes wrong
4. To stop: press **End Auto station**, or the red **STOP**.

Keep the black panel window open. The PC stays awake while Auto station runs, but do not close the laptop lid.

At the end of the day, on **Home**: press **Lower to EL 0** if you see it, wait for "You can switch the 12 V off now", switch the 12 V off, then press **Disconnect rotor**.

## Try it without moving the rotor

| What | In the panel | In a terminal in `rotor-tools` |
|---|---|---|
| Plan for the next 24 hours | **Show the 24 h plan** | `venv-sat\Scripts\python auto_station.py --plan` |
| Real time, rotor still | **Test, rotor still** | `venv-sat\Scripts\python auto_station.py --dry` |
| First pass at 30x speed, rotor still | | `venv-sat\Scripts\python auto_station.py --sim` |

## Files (all in `rotor-tools`)

| File | What it is |
|---|---|
| `auto.json` | satellites, radio, recorder, decoder and alert settings. Open it with Notepad. |
| `station.json` | your location, park position, lowest elevation |
| `my-tles.txt` | TLEs you add yourself |
| `logs\station-YYYYMMDD.log` | full log of each day |
| `logs\alerts.log` | problems only (no feedback, adapter lost, antenna stuck, rotor program closed) |
| `recordings\` | the recordings of each pass |
| `status\` | lists made by **Check satellite status** |

## Add a satellite

Add a line to `satellites` in `auto.json`:

```json
{"name": "SO-50", "priority": 1, "downlink_hz": 436795000, "mode": "FM", "enabled": true}
```

- `name`: the NORAD number (most exact) or the name.
- `priority`: 1 is the most important. If two passes overlap, the lower number wins.
- `downlink_hz`: used for Doppler and recording. **Check the frequency** on AMSAT or SatNOGS DB.
- A 437 MHz Yagi hears satellites with a downlink of 435 to 438 MHz.
- Passes that stay below `min_max_el` (15°) are skipped.

You do not know the number? Search by part of the name:

```
venv-sat\Scripts\python sat_track.py find SAUDISAT
```

### Many satellites at once

In `auto.json`, in `groups`, set `"enabled": true`. Values for `group`:

- `amateur`: all amateur satellites on Celestrak (about 90). Other Celestrak groups work too: `cubesat`, `weather`, `noaa`.
- `uhf-alive`: only working satellites on 435 to 438 MHz. Press **Check satellite status** first, it makes this list.
- `my-tles`: everything in `my-tles.txt`.

Group satellites are tracked but not recorded, because they have no frequency. With a group on, the plan takes about a minute.

## Where the TLEs come from

A TLE is two lines of numbers that say where a satellite is. It gets old, so it is refreshed every 12 hours. The program uses the first one it finds:

1. `my-tles.txt`: press **Add my own TLE** on the **Track satellite** page and paste 3 lines (name, line 1, line 2). Use it for a new satellite that is not on Celestrak yet.
2. Celestrak: almost every satellite.
3. SatNOGS DB: when Celestrak does not have that number.

Downloads are kept in `tle-cache\`, so tracking also works without internet, with the last TLE.

## Which satellites work

**Check satellite status** reads SatNOGS DB. The rotor does not move. It shows which satellites are alive, dead or burned up, and if the satellites in `auto.json` are alive. The full lists are in `status\` (open the .csv files with Excel).

## Receive with a Pluto+ SDR (optional)

`pluto_rec.py` stays on the downlink frequency and removes the Doppler shift in software. Each pass makes 2 files in `recordings\`:

- `YYYYMMDD_HHMMSS_SAT_audio.wav`: FM audio
- `YYYYMMDD_HHMMSS_SAT_iq.wav`: 48 kHz I/Q for later work

Install once:

1. Install the PlutoSDR-M2k USB driver: github.com/analogdevicesinc/plutosdr-m2k-drivers-win, Releases.
2. Install libiio: github.com/analogdevicesinc/libiio, Releases, Windows setup. Tick "add to PATH".
3. Connect the Pluto+ by USB. In a terminal, `iio_info -s` must list it. If it has another IP address, change `--uri ip:<IP>` in the recorder command in `auto.json`.
4. Test: **Settings**, **Radio test (Pluto+ SDR)**, type a frequency, press **Record 20 s**. Then listen to the file in `recordings\`.
5. If it sounds good, set `"enabled": true` in `recorder` in `auto.json`.

The gain is automatic. For a weak signal add `--gain 60` (0 to 73 dB) to the command. Connect the Yagi to the RX port. A 437 MHz LNA close to the antenna helps a lot.

## Another radio (optional)

**Doppler:** install Hamlib and run `rigctld` for your radio:

```
rigctld.exe -m <MODEL> -r COMx -t 4532
```

`rigctl -l` lists the model numbers. Then set `"enabled": true` in `rig` in `auto.json`.

**Recorder:** for example with an RTL-SDR (needs rtl_fm and sox):

```
"command": "cmd /c rtl_fm -f {freq} -M fm -s 48k - | sox -t raw -r 48k -e s -b 16 -c 1 - {file}.wav"
```

`{file}` is the file name without its ending, `{freq}` the frequency in Hz, `{sat}` the satellite name.

**Decoder:** the command in `decode` runs after each recording. With the Pluto+ the audio file is `{file}_audio.wav`.

## Alerts on your phone (optional)

Set `"webhook_url": "https://ntfy.sh/<your-topic>"` in `alert` in `auto.json` and subscribe to the same topic in the ntfy app. Anyone who knows the topic name can read it, so choose a name that is hard to guess.

## If the power fails during a pass

- When the power returns, the rotor stays still until you press START. (Its own self-test can still turn it, if it is on.)
- Look at the cable, then press **START + park**.
- The interrupted pass is dropped. If Auto station is still running, it goes on with the next pass.
- START is refused? The power failed above EL 0 with the self-test off. Press **Settings**, **Turn self-test on**, switch the 12 V off, wait 10 s, switch it on, wait 2 to 5 minutes, then press START.
