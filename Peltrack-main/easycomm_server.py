"""EasyComm TCP Server for Peltrack Rotor Control

Implements a TCP server to receive EasyComm commands (AZ/EL control)
and forward them to a Pelco-D antenna rotator.
"""

import json
import socket
import threading
import logging
from typing import Optional, Tuple

from state import get_position, get_config
import pelco_commands
from pelco_commands import send_command, stop as pelco_stop, el_user_to_phys, el_phys_to_user


# --- Antenna mount offsets ---------------------------------------------------
# The Pivot tilt axis only moves about -32..+23 deg. To point the antenna
# higher, the antenna is mounted on a wedge. EL_MOUNT_OFFSET_DEG is that wedge
# angle: antenna elevation = rotor tilt + EL_MOUNT_OFFSET_DEG.
# Clients (rotctl, EasyComm) always talk in *antenna* (sky) elevation; this
# server converts to rotor tilt before moving, and back when reporting.
# AZ_OFFSET_DEG: rotor az 0 points this many degrees east of true north
# (antenna az = rotor az + AZ_OFFSET_DEG). Leave 0 if rotor 0 is aligned to North.

def _cfg_float(key: str) -> float:
    try:
        return float(get_config(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def antenna_to_rotor(az: float, el: float) -> Tuple[float, float]:
    """Sky (antenna) az/el -> rotor az / rotor tilt (horizon-referenced)."""
    rot_az = (az - _cfg_float("AZ_OFFSET_DEG")) % 360.0
    rot_el = el - _cfg_float("EL_MOUNT_OFFSET_DEG")
    return rot_az, rot_el


def rotor_to_antenna(rot_az: float, rot_el: float) -> Tuple[float, float]:
    """Rotor az / rotor tilt (horizon-referenced) -> sky (antenna) az/el."""
    az = (rot_az + _cfg_float("AZ_OFFSET_DEG")) % 360.0
    el = rot_el + _cfg_float("EL_MOUNT_OFFSET_DEG")
    return az, el


def antenna_position() -> Tuple[float, float]:
    """Current position in antenna (sky) coordinates."""
    az, el_phys = get_position()
    return rotor_to_antenna(az, el_phys_to_user(el_phys))


def dump_state_text() -> str:
    """Hamlib rotctld '\\dump_state' reply, limits in antenna coordinates."""
    off_az = _cfg_float("AZ_OFFSET_DEG")
    off_el = _cfg_float("EL_MOUNT_OFFSET_DEG")
    min_az = pelco_commands.AZ_MIN + off_az
    max_az = pelco_commands.AZ_MAX + off_az
    if off_az % 360.0 != 0.0:
        # Rotor range shifted by the north offset wraps past 360; let clients
        # send any 0..360 bearing (we convert and clamp to the rotor range).
        min_az, max_az = 0.0, 360.0
    min_el = el_phys_to_user(pelco_commands.ELEVATION_MIN) + off_el
    max_el = el_phys_to_user(pelco_commands.ELEVATION_MAX) + off_el
    return (
        "1\n2\n"
        f"min_az={min_az:.6f}\nmax_az={max_az:.6f}\n"
        f"min_el={min_el:.6f}\nmax_el={max_el:.6f}\n"
        "south_zero=0\nrot_type=AzEl\ndone"
    )


class EasyCommServer:
    """Threaded TCP server that accepts EasyComm II / simple Hamlib commands
    and updates rotor position.

    Protocols supported (basic):
      - EasyComm II set:  "AZ<deg> EL<deg>" (e.g., "AZ180.0 EL90.0")
      - Query current:    "GET"  -> responds "AZ<deg> EL<deg>\n"
      - Hamlib-like set:  "P <az> <el>" (e.g., "P 180.0 90.0")
      - Stop (optional):  "STOP" -> immediate stop (best-effort), responds "OK\n"

    Notes:
      * Each command should be terminated by a newline ("\n") or semicolon (';').
        Multiple commands per TCP packet are supported. Whitespace is ignored.
      * Motion commands are executed asynchronously and serialized with a lock
        so they don't overlap. We immediately reply "OK\n" to the client.
    """

    def __init__(self, host: str = "0.0.0.0", port: int = 4533, update_callback=None):
        self.host = host
        self.port = port
        self.update_callback = update_callback
        self._server_socket: Optional[socket.socket] = None
        self._server_thread: Optional[threading.Thread] = None
        self._running = False
        self._move_lock = threading.Lock()
        self._move_seq = 0

    # ------------------ Parsing ------------------
    def _parse_easycomm_command(self, command: str) -> Optional[Tuple[float, float]]:
        """Parse EasyComm (AZxxx ELxxx) or Hamlib-like (P az el) commands.

        Returns (az, el) for set-position commands, otherwise None.
        """
        cmd = command.strip().upper()

        # EasyComm format: AZ<deg> EL<deg>
        if cmd.startswith("AZ") and "EL" in cmd:
            try:
                az_index = cmd.index("AZ") + 2
                el_index = cmd.index("EL")
                az_str = cmd[az_index:el_index].strip()
                el_str = cmd[el_index + 2 :].strip()
                az = float(az_str)
                el = float(el_str)
                return az, el
            except (ValueError, IndexError) as err:
                logging.warning(
                    "Failed to parse EasyComm command '%s': %s", command, err
                )
                return None

        # Hamlib-like format: P <az> <el>
        if cmd.startswith("P "):
            try:
                parts = cmd[1:].strip().split()
                if len(parts) >= 2:
                    az = float(parts[0])
                    el = float(parts[1])
                    return az, el
            except ValueError as err:
                logging.warning(
                    "Failed to parse Hamlib command '%s': %s", command, err
                )
                return None

        return None

    # ------------------ START / cable commands (used by the control panel) ------------------
    def _panel_command(self, line: str) -> Optional[str]:
        """Our own commands. Returns the reply (one line), or None if it is not one of them."""
        parts = line.split()
        cb = self.update_callback
        if parts[0] == "\\state":
            return json.dumps(pelco_commands.rotor_status())
        if parts[0] == "\\start":              # "\\start cable_ok" = the user looked at the cable
            ok, msg = pelco_commands.start_rotor("cable_ok" in parts[1:], cb)
            return ("OK " if ok else "NO ") + msg
        if parts[0] == "\\cable_wound":
            return "OK " + pelco_commands.mark_cable_wound()
        if parts[0] == "\\unwind":
            try:
                return "OK " + pelco_commands.unwind_cable(float(parts[1]), cb)
            except (IndexError, ValueError):
                return "NO use: \\unwind <degrees>"
        if parts[0] == "\\selftest" and parts[1:] in (["on"], ["off"]):
            return "OK " + pelco_commands.set_self_test(parts[1] == "on")
        return None

    # ------------------ Networking ------------------
    def _sendline(self, sock: socket.socket, text: str) -> None:
        try:
            payload = text if text.endswith("\n") else text + "\n"
            sock.sendall(payload.encode("utf-8"))
        except OSError as err:
            logging.debug("Client send failed: %s", err)

    def _move_async(self, az: float, el: float, seq: int, stops: int) -> None:
        """Run motion under a lock so commands don't overlap. stops = stop_count() when it was asked."""
        try:
            with self._move_lock:
                # Latest target wins: while the rotor was silent (power-on self-test) the
                # tracker may have sent several P's; skip the stale ones.
                if stops != pelco_commands.stop_count():
                    logging.info("Dropping goto (AZ=%.1f EL=%.1f): STOP was pressed after it", az, el)
                    return
                if seq and seq != self._move_seq:
                    logging.info("Skipping old goto (AZ=%.1f EL=%.1f), a newer one arrived", az, el)
                    return
                # Clients send antenna (sky) az/el. Remove the mount offsets to
                # get rotor az / tilt, then convert tilt to Peltrack's physical
                # elevation (HORIZONTAL mode: +90). send_command clamps to limits.
                rot_az, rot_el = antenna_to_rotor(az, el)
                logging.info("Goto antenna AZ=%.1f EL=%.1f -> rotor AZ=%.1f tilt=%.1f",
                             az, el, rot_az, rot_el)
                send_command(rot_az, el_user_to_phys(rot_el), update_callback=self.update_callback)
        except (RuntimeError, ValueError, OSError) as err:
            logging.exception("Motion error for AZ=%.1f EL=%.1f: %s", az, el, err)

    def _handle_client(self, client_socket: socket.socket) -> None:
        """Handle an individual TCP client (line/; terminated)."""
        with client_socket:
            client_socket.settimeout(3600)  # idle timeout (long, so an idle rotctl prompt is not dropped)
            buffer = ""
            losses = pelco_commands.loss_count()   # power losses this client knows about
            while True:
                try:
                    data = client_socket.recv(1024)
                    if not data:
                        break
                    try:
                        chunk = data.decode("utf-8")
                    except UnicodeDecodeError:
                        self._sendline(client_socket, "ERR")
                        continue

                    # Normalize separators: treat ';' as end-of-command as well
                    buffer += chunk.replace("\r", "\n").replace(";", "\n")
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        if not line:
                            continue

                        cmd_u = line.upper()
                        # position queries come every 1-2 s (tracker, panel): keep them out of the log
                        (logging.debug if line in ("p", "\\get_pos", "\\state") else logging.info)("EasyComm: '%s'", line)

                        if line.startswith("\\"):
                            reply = self._panel_command(line)
                            if reply is not None:
                                self._sendline(client_socket, reply)
                                continue
                        is_move = (line.startswith(("P ", "\\set_pos"))
                                   or (cmd_u.startswith("AZ") and "EL" in cmd_u))
                        if is_move and (not pelco_commands.is_started()
                                        or losses != pelco_commands.loss_count()):
                            # Not started, or the rotor lost power since this client last asked:
                            # refuse once, so a tracker drops its pass and the antenna stays parked.
                            losses = pelco_commands.loss_count()
                            logging.info("Move refused: not started (or power was lost).")
                            self._sendline(client_socket, "ERR" if cmd_u.startswith("AZ") else "RPRT -9")
                            continue

                        # --- Hamlib rotctld protocol (what Gpredict speaks) ---
                        if line in ("p", "\\get_pos"):
                            az, el = antenna_position()
                            self._sendline(client_socket, f"{az:.2f}\n{el:.2f}")
                            continue
                        if line in ("\\dump_state", "\\dump_caps"):
                            # Hamlib rotctl -m 2 asks for this when it connects.
                            self._sendline(client_socket, dump_state_text())
                            continue
                        if line in ("_", "\\get_info"):
                            self._sendline(client_socket, "Peltrack Pelco-D")
                            continue
                        if line.startswith("P ") or line.startswith("\\set_pos"):
                            parts = line.split()
                            try:
                                az, el = float(parts[1]), float(parts[2])
                            except (IndexError, ValueError):
                                self._sendline(client_socket, "RPRT -1")
                                continue
                            self._move_seq += 1
                            threading.Thread(
                                target=self._move_async, args=(az, el, self._move_seq, pelco_commands.stop_count()), daemon=True
                            ).start()
                            self._sendline(client_socket, "RPRT 0")
                            continue
                        if line in ("S", "\\stop"):
                            try:
                                pelco_stop()
                                self._sendline(client_socket, "RPRT 0")
                            except (OSError, RuntimeError, ValueError):
                                self._sendline(client_socket, "RPRT -1")
                            continue
                        if line in ("q", "Q"):
                            continue  # client is closing; recv() will return b"" next

                        if cmd_u == "GET":
                            az, el = antenna_position()
                            self._sendline(client_socket, f"AZ{az:.1f} EL{el:.1f}")
                            continue

                        if cmd_u == "STOP":
                            try:
                                pelco_stop()
                                self._sendline(client_socket, "OK")
                            except (OSError, RuntimeError, ValueError) as err:
                                logging.warning("Stop failed: %s", err)
                                self._sendline(client_socket, "ERR")
                            continue

                        result = self._parse_easycomm_command(line)
                        if result is not None:
                            az, el = result
                            # run motion asynchronously but serialized
                            threading.Thread(
                                target=self._move_async,
                                args=(az, el, 0, pelco_commands.stop_count()),
                                daemon=True,
                            ).start()
                            self._sendline(client_socket, "OK")
                        else:
                            self._sendline(client_socket, "ERR")

                except socket.timeout:
                    logging.info("Client timed out; closing connection")
                    break
                except (ConnectionResetError, OSError) as err:
                    logging.warning("Socket error: %s", err)
                    break

    def _run(self) -> None:
        """Main server loop."""
        self._server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._server_socket.bind((self.host, self.port))
            self._server_socket.listen(5)
        except OSError as err:
            logging.error(
                "Failed to start EasyComm server on %s:%d: %s",
                self.host,
                self.port,
                err,
            )
            return

        self._running = True
        logging.info("EasyComm TCP server running on %s:%d", self.host, self.port)

        while self._running:
            try:
                client, addr = self._server_socket.accept()
                logging.debug("Client connected from %s", addr)   # panel/tracker connect every 2 s
                thread = threading.Thread(
                    target=self._handle_client,
                    args=(client,),
                    daemon=True,
                )
                thread.start()
            except OSError as err:
                if self._running:
                    logging.warning("Socket error in server loop: %s", err)
                break

    def start(self) -> None:
        """Start the server thread."""
        if self._server_thread and self._server_thread.is_alive():
            logging.info("EasyComm server already running.")
            return
        self._server_thread = threading.Thread(target=self._run, daemon=True)
        self._server_thread.start()

    def stop(self) -> None:
        """Stop the server and close the socket."""
        self._running = False
        if self._server_socket:
            try:
                self._server_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self._server_socket.close()
            except OSError:
                pass
        logging.info("EasyComm server stopped.")


class EasyCommServerManager:
    """Manages a singleton instance of EasyCommServer."""
    _instance: Optional[EasyCommServer] = None

    @classmethod
    def start(cls, update_callback=None, port: int = 4533) -> None:
        """Start the EasyComm server in a background thread."""
        if not isinstance(cls._instance, EasyCommServer):
            cls._instance = EasyCommServer(port=port, update_callback=update_callback)
        cls._instance.start()

    @classmethod
    def stop(cls) -> None:
        """Stop the EasyComm server if it is running."""
        if isinstance(cls._instance, EasyCommServer):
            cls._instance.stop()
            cls._instance = None

    @classmethod
    def get_instance(cls) -> Optional[EasyCommServer]:
        """Get the singleton instance of EasyCommServer."""
        return cls._instance
