import asyncio
import json
import logging
import math
import struct
from random import randint
from time import time

import deflate

try:
    from typing import TYPE_CHECKING
except ImportError:
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing import Any

try:
    import numpy as np

    NP_FLOAT = float
except ImportError:
    from ulab import numpy as np

    NP_FLOAT = getattr(np, "float", float)

from hexastorm import ulabext
from hexastorm.config import PlatformConfig, Spi
from hexastorm.fpga_host.interface import BaseHost

from .. import constants
from ..constants import CONFIG, NVS_STORE

logger = logging.getLogger(__name__)


def read_pat_info(filepath):
    """Read optional ``HXP2`` metadata + PNG preview offsets from a ``.pat`` file.

    Returns ``(meta_dict_or_none, png_offset, png_len, payload_offset)``.
    Legacy raw-zlib ``.pat`` files return ``(None, 0, 0, 0)``.
    """
    with open(filepath, "rb") as f:
        if f.read(4) != b"HXP2":
            return None, 0, 0, 0
        sizes = f.read(8)
        if len(sizes) < 8:
            raise ValueError("Truncated HXP2 header")
        meta_len, png_len = struct.unpack("<II", sizes)
        meta_bytes = f.read(meta_len)
        if len(meta_bytes) != meta_len:
            raise ValueError("Truncated HXP2 metadata")
        meta = json.loads(meta_bytes.decode("utf-8"))
        png_offset = 12 + meta_len
        return meta, png_offset, png_len, png_offset + png_len


def _parse_gcode_words(raw_line: str) -> "list[tuple[str, float]]":
    """Parse one G-code line into (letter, value) words, ignoring comments."""
    cleaned_chars = []
    paren_depth = 0
    for ch in raw_line:
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
        elif ch == ";" and paren_depth == 0:
            break
        elif paren_depth == 0:
            cleaned_chars.append(ch)
    cleaned = "".join(cleaned_chars).strip().upper()
    if not cleaned:
        return []

    words = []
    idx = 0
    n = len(cleaned)
    while idx < n:
        ch = cleaned[idx]
        if ch.isalpha():
            j = idx + 1
            while j < n and cleaned[j].isspace():
                j += 1
            start = j
            while (
                j < n
                and not cleaned[j].isalpha()
                and not cleaned[j].isspace()
                and cleaned[j] != "%"
            ):
                j += 1
            if ch != "N" and j > start:
                try:
                    words.append((ch, float(cleaned[start:j])))
                except ValueError:
                    pass
            idx = j
        else:
            idx += 1
    return words


def _linearize_arc_xy(
    x0: float,
    y0: float,
    z0: float,
    x1: float,
    y1: float,
    z1: float,
    is_ccw: bool,
    i_off: "float | None" = None,
    j_off: "float | None" = None,
    radius: "float | None" = None,
    chord_tol_mm: float = 0.02,
    max_seg_mm: float = 0.5,
) -> "list[list[float]]":
    """Convert an XY G2/G3 arc (with helical Z) into linear XYZ waypoints."""
    dx = x1 - x0
    dy = y1 - y0
    chord = math.sqrt(dx * dx + dy * dy)

    if i_off is not None or j_off is not None:
        cx = x0 + (0.0 if i_off is None else i_off)
        cy = y0 + (0.0 if j_off is None else j_off)
        r = math.sqrt((x0 - cx) * (x0 - cx) + (y0 - cy) * (y0 - cy))
        if r <= 1e-9:
            raise ValueError("Invalid G2/G3 arc: zero radius")
        r_end = math.sqrt((x1 - cx) * (x1 - cx) + (y1 - cy) * (y1 - cy))
        if abs(r_end - r) > max(0.05, 0.05 * r):
            raise ValueError(
                f"Invalid G2/G3 arc: start radius ({r:.3f} mm) != end radius ({r_end:.3f} mm)"
            )
    elif radius is not None:
        if chord < 1e-6:
            raise ValueError("Full-circle G2/G3 arc requires I/J center offsets")
        r = abs(radius)
        half_chord = 0.5 * chord
        if half_chord > r + 1e-4:
            raise ValueError(
                f"Invalid G2/G3 arc: chord ({chord:.3f} mm) exceeds diameter ({2.0 * r:.3f} mm)"
            )
        h = math.sqrt(max(0.0, r * r - half_chord * half_chord))
        mx = 0.5 * (x0 + x1)
        my = 0.5 * (y0 + y1)
        nx = -dy / chord
        ny = dx / chord
        side = 1.0 if ((is_ccw and radius > 0.0) or (not is_ccw and radius < 0.0)) else -1.0
        cx = mx + side * h * nx
        cy = my + side * h * ny
    else:
        raise ValueError("G2/G3 arc requires I/J offsets or R radius")

    a0 = math.atan2(y0 - cy, x0 - cx)
    if chord < 1e-6:
        da = 2.0 * math.pi if is_ccw else -2.0 * math.pi
    else:
        a1 = math.atan2(y1 - cy, x1 - cx)
        da = a1 - a0
        if is_ccw:
            while da <= 0.0:
                da += 2.0 * math.pi
        else:
            while da >= 0.0:
                da -= 2.0 * math.pi

    if r > chord_tol_mm:
        ratio = max(-1.0, min(1.0, 1.0 - (chord_tol_mm / r)))
        dtheta_max = 2.0 * math.acos(ratio)
    else:
        dtheta_max = 0.5 * math.pi
    n_chord = math.ceil(abs(da) / max(dtheta_max, 1e-4))
    n_len = math.ceil((r * abs(da)) / max_seg_mm)
    min_segs = 4 if abs(da) > 0.2 else 1
    n_segs = max(min_segs, min(128, max(n_chord, n_len)))

    points = []
    for step in range(1, n_segs):
        frac = step / n_segs
        ang = a0 + da * frac
        points.append(
            [
                cx + r * math.cos(ang),
                cy + r * math.sin(ang),
                z0 + (z1 - z0) * frac,
            ]
        )
    points.append([x1, y1, z1])
    return points


class BaseLaserhead:
    def __init__(self):
        self.cfg = PlatformConfig(test=False)  # overwritten by derived classes

        self._stop = asyncio.Event()
        self._pause = asyncio.Event()
        self._start = asyncio.Event()
        self.statechange = asyncio.Event()
        self._state_version = 0
        self._debug = False
        self._laser_current = 0
        self._enable_steppers = False

        # Load coodinates from NVS flash database

        self._position = np.array(
            [
                NVS_STORE.get_int("mpos_x", 0) / 1000.0,
                NVS_STORE.get_int("mpos_y", 0) / 1000.0,
                NVS_STORE.get_int("mpos_z", 0) / 1000.0,
            ],
            dtype=NP_FLOAT,
        )

        self._work_offset = np.array(
            [
                NVS_STORE.get_int("woff_x", 0) / 1000.0,
                NVS_STORE.get_int("woff_y", 0) / 1000.0,
                NVS_STORE.get_int("woff_z", 0) / 1000.0,
            ],
            dtype=NP_FLOAT,
        )

        self.apply_motor_settings()
        self.reset_state()

    @property
    def laser_current(self):
        return getattr(self, "_laser_current", 0)

    @laser_current.setter
    def laser_current(self, val):
        self._laser_current = val
        logger.debug(f"Mock laser_current set to {val}")

    @property
    def enable_steppers(self):
        return getattr(self, "_enable_steppers", False)

    @enable_steppers.setter
    def enable_steppers(self, val):
        self._enable_steppers = bool(val)
        logger.debug(f"Mock enable_steppers set to {val}")

    def get_job_path(self, fname):
        """Returns the full path for a job file in the webserver job folder."""
        return f"{CONFIG['webserver']['job_folder']}/{fname}"

    def _save_position(self):
        """Saves the current machine coordinates and work offsets directly to NVS."""
        NVS_STORE.save_state(self.mpos, self._work_offset)

    def reset_state(self):
        job: "dict[str, Any]" = {
            "currentline": 0,
            "totallines": 0,
            "printingtime": 0,
            "line_spacing_um": 10.0,
            "singlefacet": False,
            "laserpower": 130,
            "filename": "no file name",
            "workspace_origin": [0.0, 0.0, 0.0],
        }
        job.update(CONFIG["defaultprint"])
        components: "dict[str, Any]" = {
            "laser": False,
            "diodetest": None,
            "rotating": False,
            "spindle": 0,  # spindle pwm [0-255]
            "fan": 0,  # fan pwm [0-255]
        }
        state: "dict[str, Any]" = {
            "printing": False,
            "paused": False,
            "estop": False,
            "error_message": None,
            "job": job,
            "components": components,
            "mpos": self.mpos,
            "wpos": self.wpos,
            "laser_wpos": self.laser_wpos,
            "active_tool": self.active_tool,
            "tools_linked": self.tools_linked,
        }
        self._state: "dict[str, Any]" = state

    async def set_error(self, msg: "str | None"):
        self.state["error_message"] = msg
        self.state["printing"] = False
        logger.error(msg)
        await self.notify_listeners()

    async def clear_error(self):
        self.state["error_message"] = None
        await self.notify_listeners()

    @property
    def mpos(self):
        """Get machine position. Supports both numpy arrays (hardware) and lists (mock)."""
        return self._position.tolist()

    @property
    def wpos(self):
        """Get workspace position (mpos - work_offset) for both numpy and list types."""
        return (self._position - self._work_offset).tolist()

    def get_laser_offset(self) -> list[float]:
        """Return [offset_x, offset_y, offset_z] in mm from CONFIG['tools']['laser']."""
        laser_tool = constants.CONFIG.get("tools", {}).get("laser", {})
        return [
            float(laser_tool.get("offset_x", 0.0)),
            float(laser_tool.get("offset_y", 0.0)),
            float(laser_tool.get("offset_z", 0.0)),
        ]

    @property
    def active_tool(self) -> str:
        """Return active coordinate tool: 'spindle' or 'laser'."""
        active = constants.CONFIG.get("tools", {}).get("active", "laser")
        return "spindle" if active == "spindle" else "laser"

    @property
    def tools_linked(self) -> bool:
        """Return whether Laser and Spindle work zeroes move together cleanly."""
        return bool(constants.CONFIG.get("tools", {}).get("linked", True))

    @property
    def laser_wpos(self):
        """Get workspace position in Laser coordinates (spindle wpos + laser_offset)."""
        offset_arr = np.array(self.get_laser_offset(), dtype=NP_FLOAT)
        return (self._position - self._work_offset + offset_arr).tolist()

    def resolve_tool_position(
        self, position, absolute=True, workspace=False, tool=None
    ) -> list[float]:
        """Convert tool workspace coordinates into spindle workspace coordinates if needed."""
        pos = [float(x) for x in position]
        if absolute and workspace and tool == "laser":
            offset = self.get_laser_offset()
            return [pos[i] - offset[i] for i in range(min(3, len(pos)))]
        return pos

    # --- SYNCHRONOUS COORDINATE HELPERS ---
    # These execute instant vector math and save to NVS, without blocking the hardware loop.

    def _update_coordinates(self, position, absolute=True, workspace=False):
        """Instant math execution for coordinate updates."""
        pos_array = np.array(position, dtype=NP_FLOAT)

        if absolute:
            if workspace:
                # WPOS to MPOS conversion: MPOS = WPOS + Offset
                self._position = pos_array + self._work_offset
            else:
                self._position = pos_array.copy()
        else:
            # Relative movement (Jogging)
            self._position += pos_array

        self._save_position()

    def _update_home_coordinates(self, axes):
        """Mock behavior: Resets machine coordinates to the offset_mm (pull-off distance)."""
        axis_names = ["x", "y", "z"]

        # Read the live offsets from our math dictionary
        offsets = [self.cfg.motor_cfg["offset_mm"].get(ax, 0.0) for ax in axis_names]

        for i in range(len(axes)):
            if axes[i] == 1:
                # The mock machine rests at the pull-off offset, exactly like the real one!
                self._position[i] = offsets[i]

        self._save_position()

    def _update_workspace_zero(self, axes=None, tool=None, linked=None):
        """Calculates and applies the new workspace offset based on current machine position."""
        if axes is None:
            axes = [1, 1, 1]

        is_linked = self.tools_linked if linked is None else bool(linked)
        laser_offset = self.get_laser_offset()

        if not is_linked and tool in ("laser", "spindle"):
            axis_keys = ("offset_x", "offset_y", "offset_z")
            tools_cfg = constants.CONFIG.setdefault("tools", {})
            laser_cfg = tools_cfg.setdefault("laser", {})
            offset_changed = False
            for i in range(min(3, len(axes))):
                if axes[i] == 1:
                    if tool == "laser":
                        # Keep Spindle Zero (_work_offset[i]) fixed; update tool offset so laser_wpos[i] == 0
                        laser_cfg[axis_keys[i]] = round(
                            float(self._work_offset[i] - self._position[i]), 3
                        )
                    else:
                        # Keep Laser Zero (_work_offset[i] - laser_offset[i]) fixed; move Spindle Zero to _position[i]
                        old_laser_zero = float(self._work_offset[i]) - laser_offset[i]
                        self._work_offset[i] = self._position[i]
                        laser_cfg[axis_keys[i]] = round(
                            float(self._work_offset[i]) - old_laser_zero, 3
                        )
                    offset_changed = True
            if offset_changed:
                constants.update_config()
            self._save_position()
            return

        for i in range(len(axes)):
            if axes[i] == 1:
                if tool == "laser":
                    # Make laser_wpos[i] == 0: _position[i] - _work_offset[i] + offset[i] == 0
                    self._work_offset[i] = self._position[i] + laser_offset[i]
                else:
                    # To make Spindle WPOS 0, the offset must equal the current MPOS
                    self._work_offset[i] = self._position[i]
        self._save_position()

    def teach_laser_offset(self) -> dict[str, float]:
        """Compute and persist laser offset (Spindle Zero - current Laser MPOS)."""
        offsets = [
            round(float(self._work_offset[i] - self._position[i]), 3) for i in range(3)
        ]
        tools_cfg = constants.CONFIG.setdefault("tools", {})
        laser_cfg = tools_cfg.setdefault("laser", {})
        laser_cfg["offset_x"] = offsets[0]
        laser_cfg["offset_y"] = offsets[1]
        laser_cfg["offset_z"] = offsets[2]
        constants.update_config()
        return {
            "offset_x": offsets[0],
            "offset_y": offsets[1],
            "offset_z": offsets[2],
        }

    def _validate_target_position(self, position, absolute=True, workspace=False):
        """Validate target position against axis min/max soft limits."""
        if self.state.get("estop", False):
            raise ValueError("Machine is locked in E-STOP state! Reset machine first.")
        pos_array = np.array(position, dtype=NP_FLOAT)
        if absolute:
            target_mpos = (
                (pos_array + self._work_offset) if workspace else pos_array.copy()
            )
        else:
            target_mpos = self._position + pos_array

        axis_names = ["x", "y", "z"]
        motors_cfg = CONFIG.get("motors", {})
        for idx, ax in enumerate(axis_names):
            if idx >= len(target_mpos):
                break
            ax_cfg = motors_cfg.get(ax, {})
            min_limit = ax_cfg.get("min_mm", None)
            max_limit = ax_cfg.get("max_mm", None)
            val = float(target_mpos[idx])
            if min_limit is not None and val < float(min_limit):
                raise ValueError(
                    f"Target {ax.upper()} position ({val:.2f} mm) is below min limit ({min_limit:.2f} mm)"
                )
            if max_limit is not None and val > float(max_limit):
                raise ValueError(
                    f"Target {ax.upper()} position ({val:.2f} mm) exceeds max limit ({max_limit:.2f} mm)"
                )

    # --- MOCK / PC ASYNC METHODS ---
    # These include simulated delays and call the synchronous helpers above.

    async def gotopoint(
        self,
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        """Simulates target movement and updates mock coordinates over time."""
        if validate_limits:
            self._validate_target_position(
                position, absolute=absolute, workspace=workspace
            )
        logger.info(f"Mock moving to {position} (abs={absolute}, wpos={workspace}).")

        # Simulate physical transit time (Great for UI testing!)
        await asyncio.sleep(0.3)

        self._update_coordinates(position, absolute, workspace)
        await self.notify_listeners()

    async def home_axes(self, axes, speed=None, displacement=200, pull_off=10):
        """Mock homing: simulates travel and rests at offset_mm."""
        axis_names = ["x", "y", "z"]
        homing_dirs = [
            self.cfg.motor_cfg["homing_dir"].get(ax, -1) for ax in axis_names
        ]
        offsets = [self.cfg.motor_cfg["offset_mm"].get(ax, 0.0) for ax in axis_names]

        logger.info(
            f"Mock homing axes {axes}. Directions: {homing_dirs}, Pull-off: {offsets}"
        )

        await asyncio.sleep(0.8)  # Simulate homing travel time

        self._update_home_coordinates(axes)
        await self.notify_listeners()

    async def set_workspace_zero(self, axes=None, tool=None, linked=None):
        """Mock workspace zero."""
        logger.info(
            f"Mock setting workspace zero for axes {axes} (tool={tool}, linked={linked})."
        )
        self._update_workspace_zero(axes, tool=tool, linked=linked)
        await self.notify_listeners()

    # --- SYSTEM CONTROL METHODS ---

    async def emergency_stop(self):
        """Emergency stop: signals cancellation, disables steppers, turns off laser."""
        logger.warning("EMERGENCY ABORT triggered!")
        self._stop.set()
        self.state["estop"] = True
        self.state["error_message"] = (
            "EMERGENCY ABORT! Machine locked in E-Stop state. Reset required."
        )
        self.state["components"]["laser"] = False
        self.state["components"]["spindle"] = 0
        self.state["components"]["fan"] = 0
        self.state["printing"] = False
        self.state["paused"] = False
        self.enable_steppers = False
        await self.notify_listeners()

    async def reset_estop(self):
        """Reset emergency stop state and clear errors."""
        logger.info("Resetting E-Stop state...")
        self.state["estop"] = False
        self.state["error_message"] = None
        await self.notify_listeners()

    async def stop_print(self):
        logger.info("Print is stopped.")
        self._stop.set()
        await self.notify_listeners()

    async def pause_print(self):
        logger.info("Print is paused.")
        if self._pause.is_set():
            self._pause.clear()
        else:
            self._pause.set()
        self.state["paused"] = self._pause.is_set()
        await self.notify_listeners()

    async def toggle_laser(self):
        laser = self.state["components"]["laser"]
        self.state["components"]["laser"] = laser = not laser
        logger.info(f"Laser on is {laser}")

    async def toggle_prism(self):
        prism = self.state["components"]["rotating"]
        self.state["components"]["rotating"] = prism = not prism
        logger.info(f"Change rotation state prism to {prism}.")

    async def set_spindle(self, value: "int | float"):
        value = max(0, min(255, int(value)))
        self.state["components"]["spindle"] = value
        logger.info(f"Spindle PWM set to {value}")

    async def set_fan(self, value: "int | float"):
        value = max(0, min(255, int(value)))
        self.state["components"]["fan"] = value
        logger.info(f"Fan PWM set to {value}")

    def apply_motor_settings(self):
        motors_config = CONFIG["motors"]
        non_tmc_keys = set(motors_config["non_tmc_keys"])

        # update hexastorm side
        for ax_name, settings in motors_config.items():
            if isinstance(settings, dict) and ax_name not in ["motor_globals"]:
                for key in non_tmc_keys:
                    if key in settings:
                        # Ensures the FPGA interpolator uses the UI's steps_mm and limits
                        target_cfg = self.cfg.motor_cfg.get(key)
                        if isinstance(target_cfg, dict):
                            target_cfg[ax_name] = settings[key]

        logger.info("Motor settings pushed to TMC and hexastorm layer.")

    @property
    def state(self):
        """Dynamically populates the current coordinates into the state dictionary."""
        self._state["mpos"] = self.mpos
        self._state["wpos"] = self.wpos
        self._state["laser_wpos"] = self.laser_wpos
        self._state["active_tool"] = self.active_tool
        self._state["tools_linked"] = self.tools_linked
        return self._state

    @property
    def debug(self):
        return self._debug

    @debug.setter
    def debug(self, value):
        self._debug = value
        if value:
            logger.setLevel(logging.DEBUG)
        else:
            logger.setLevel(logging.NOTSET)

    async def notify_listeners(self):
        self._state_version += 1
        self.statechange.set()
        # Yield CPU for 1 cycle to let all web clients wake up and process the 'set' state
        await asyncio.sleep(0)
        # Now clear it so they wait for the next one
        self.statechange.clear()

    async def test_diode(self):
        logger.debug("Starting diode test (Mock - Fixed Reports).")
        self.state["components"]["diodetest"] = None
        expected_rpm = 3000
        num_facets = 4

        # Calculate ideal timing
        exp_facet_ms = 60 / (expected_rpm * num_facets / 1000)

        await self.notify_listeners()

        # Fixed "Golden Unit" Pass Report
        pass_report = {
            "passed": True,
            "global_mean_ms": round(exp_facet_ms, 4),
            "global_deviation_perc": 0.02,
            "expected_rpm": expected_rpm,
            "measured_rpm": expected_rpm,
            "facets": {
                0: {
                    "passed": True,
                    "mean_ms": round(exp_facet_ms + 0.001, 4),
                    "jitter_perc": 0.0680,
                    "samples_used": 96,
                },
                1: {
                    "passed": True,
                    "mean_ms": round(exp_facet_ms + 0.002, 4),
                    "jitter_perc": 0.0025,
                    "samples_used": 96,
                },
                2: {
                    "passed": True,
                    "mean_ms": round(exp_facet_ms - 0.001, 4),
                    "jitter_perc": 0.0042,
                    "samples_used": 96,
                },
                3: {
                    "passed": True,
                    "mean_ms": round(exp_facet_ms - 0.002, 4),
                    "jitter_perc": 0.1361,
                    "samples_used": 96,
                },
            },
        }

        # Fixed Fail Report
        # If RPM is 10 higher, the actual mean_ms goes down slightly.
        fail_rpm = expected_rpm + 10
        fail_mean_ms = 60 / (fail_rpm * num_facets / 1000)

        fail_report = {
            "passed": False,
            "global_mean_ms": round(fail_mean_ms, 4),
            "global_deviation_perc": 0.04,
            "expected_rpm": expected_rpm,
            "measured_rpm": fail_rpm,
            "facets": {
                0: {
                    "passed": True,
                    "mean_ms": round(fail_mean_ms + 0.001, 4),
                    "jitter_perc": 0.0680,
                    "samples_used": 96,
                },
                1: {
                    "passed": True,
                    "mean_ms": round(fail_mean_ms + 0.002, 4),
                    "jitter_perc": 0.0025,
                    "samples_used": 96,
                },
                2: {
                    "passed": True,
                    "mean_ms": round(fail_mean_ms - 0.001, 4),
                    "jitter_perc": 0.0042,
                    "samples_used": 96,
                },
                3: {
                    "passed": False,
                    "mean_ms": round(fail_mean_ms - 0.004, 4),
                    "jitter_perc": 0.2161,  # Failed jitter
                    "samples_used": 96,
                },
            },
        }

        # 50/50 chance to serve the pass or fail report
        report = pass_report if randint(0, 1) == 1 else fail_report

        self.state["components"]["diodetest"] = report
        await self.notify_listeners()
        logger.debug(f"Diode test (Mock) finished. Passed: {report['passed']}")

    async def handle_pausing_and_stopping(self):
        if self._pause.is_set():
            while self._pause.is_set() and not self._stop.is_set():
                await asyncio.sleep(2)
                logger.debug("Printing paused")
            logger.debug("Printing resumed")
        return self._stop.is_set()

    # -------------------------------------------------------------------------
    # HARDWARE & FPGA STUBS (Mock for CPython; overridden by ESP32Host on HW)
    # -------------------------------------------------------------------------

    async def set_leds(self, blue=None, green=None, red=None):
        logger.debug(f"Mock set_leds: blue={blue}, green={green}, red={red}")

    async def execute_gcode(self, fname, spindle_spinup_s=1.0):
        """Parse and execute a G-code file in workspace coordinates for 2.5D PCB milling."""
        self._stop.clear()
        self._pause.clear()
        self.reset_state()
        self.state["printing"] = True
        self.state["paused"] = False
        self.state["job"]["filename"] = fname
        self.state["job"]["currentline"] = 0
        await self.notify_listeners()

        filepath = self.get_job_path(fname)
        try:
            with open(filepath) as f:  # noqa: ASYNC230
                total_lines = sum(1 for _ in f)
        except OSError as e:
            await self.set_error(f"G-code file not found: {fname} ({e})")
            return

        self.state["job"]["totallines"] = total_lines
        start_time = time()
        self.enable_steppers = True
        line_num = -1

        try:
            cfg_print = constants.CONFIG["defaultprint"]
            if cfg_print.get("home_before_print", False):
                logger.info("Homing X and Y axes before G-code execution.")
                await self.home_axes([1, 1, 0])

            custom_origin = cfg_print.get("workspace_origin")
            if cfg_print.get("use_custom_start", False) and custom_origin is not None:
                logger.info(
                    f"Overriding workspace origin for G-code to custom MPOS: {custom_origin}"
                )
                self._work_offset = np.array(custom_origin, dtype=NP_FLOAT)
                self._save_position()

            gcode_pos = list(self.wpos)
            is_absolute = True
            active_motion = None
            current_feedrate_mms = 10.0
            rapid_speed_mms = 20.0

            async def _sleep_interruptible(duration_s: float) -> bool:
                remaining = max(0.0, float(duration_s))
                while remaining > 0.0:
                    if await self.handle_pausing_and_stopping():
                        return True
                    step = min(0.1, remaining)
                    await asyncio.sleep(step)
                    remaining -= step
                return await self.handle_pausing_and_stopping()

            with open(filepath) as f:  # noqa: ASYNC230
                for line_num, raw_line in enumerate(f):
                    if await self.handle_pausing_and_stopping():
                        await self.set_error("G-code execution cancelled by user.")
                        break

                    words = _parse_gcode_words(raw_line)
                    if not words:
                        if line_num % 20 == 19:
                            self.state["job"]["currentline"] = line_num + 1
                            self.state["job"]["printingtime"] = round(
                                time() - start_time
                            )
                            await self.notify_listeners()
                        continue

                    g_codes = [round(val) for cmd, val in words if cmd == "G"]
                    m_codes = [round(val) for cmd, val in words if cmd == "M"]
                    params = {cmd: val for cmd, val in words if cmd in "XYZFIJPRS"}

                    abort_unsupported = False
                    for g_val in g_codes:
                        if g_val == 20:
                            await self.set_error(
                                "G20 (Inches) is not supported. Convert G-code to millimeters (G21)."
                            )
                            abort_unsupported = True
                            break
                        if g_val == 90:
                            is_absolute = True
                        elif g_val == 91:
                            is_absolute = False
                        elif g_val in (0, 1, 2, 3):
                            active_motion = g_val
                    if abort_unsupported:
                        break

                    if "F" in params and params["F"] > 0:
                        current_feedrate_mms = params["F"] / 60.0

                    if any(m in (3, 4) for m in m_codes):
                        prev_spindle = int(self.state["components"].get("spindle", 0))
                        spindle_speed = int(params.get("S", 255))
                        await self.set_spindle(spindle_speed)
                        if (
                            prev_spindle == 0
                            and int(self.state["components"].get("spindle", 0)) > 0
                            and spindle_spinup_s > 0
                        ) and await _sleep_interruptible(spindle_spinup_s):
                            await self.set_error("G-code execution cancelled by user.")
                            break

                    if 4 in g_codes:
                        dwell_s = params.get("S", params.get("P", 0.0))
                        if dwell_s > 0 and await _sleep_interruptible(dwell_s):
                            await self.set_error("G-code execution cancelled by user.")
                            break

                    did_move = False
                    has_motion_param = any(k in params for k in ("X", "Y", "Z", "I", "J", "R"))
                    if has_motion_param and active_motion is not None:
                        did_move = True
                        if active_motion in (0, 1):
                            move_speed = (
                                rapid_speed_mms
                                if active_motion == 0
                                else current_feedrate_mms
                            )
                            if is_absolute:
                                target_pos = [
                                    params.get("X", gcode_pos[0]),
                                    params.get("Y", gcode_pos[1]),
                                    params.get("Z", gcode_pos[2]),
                                ]
                                gcode_pos = list(target_pos)
                            else:
                                dx = params.get("X", 0.0)
                                dy = params.get("Y", 0.0)
                                dz = params.get("Z", 0.0)
                                target_pos = [dx, dy, dz]
                                gcode_pos[0] += dx
                                gcode_pos[1] += dy
                                gcode_pos[2] += dz

                            await self.gotopoint(
                                position=target_pos,
                                speed=move_speed,
                                absolute=is_absolute,
                                workspace=True,
                                check_sensors=False,
                            )
                        else:
                            x0, y0, z0 = gcode_pos
                            if is_absolute:
                                x1 = params.get("X", x0)
                                y1 = params.get("Y", y0)
                                z1 = params.get("Z", z0)
                            else:
                                x1 = x0 + params.get("X", 0.0)
                                y1 = y0 + params.get("Y", 0.0)
                                z1 = z0 + params.get("Z", 0.0)
                            waypoints = _linearize_arc_xy(
                                x0,
                                y0,
                                z0,
                                x1,
                                y1,
                                z1,
                                is_ccw=(active_motion == 3),
                                i_off=params.get("I"),
                                j_off=params.get("J"),
                                radius=params.get("R"),
                            )
                            arc_cancelled = False
                            for pt in waypoints:
                                if await self.handle_pausing_and_stopping():
                                    await self.set_error(
                                        "G-code execution cancelled by user."
                                    )
                                    arc_cancelled = True
                                    break
                                await self.gotopoint(
                                    position=pt,
                                    speed=current_feedrate_mms,
                                    absolute=True,
                                    workspace=True,
                                    check_sensors=False,
                                )
                            if arc_cancelled:
                                break
                            gcode_pos = [x1, y1, z1]

                    if 5 in m_codes:
                        await self.set_spindle(0)

                    if did_move or (line_num % 20 == 19) or (line_num + 1 == total_lines):
                        self.state["job"]["currentline"] = line_num + 1
                        self.state["job"]["printingtime"] = round(time() - start_time)
                        await self.notify_listeners()

                    if 2 in m_codes or 30 in m_codes:
                        self.state["job"]["currentline"] = line_num + 1
                        break

            self.state["job"]["printingtime"] = round(time() - start_time)
        except Exception as e:  # noqa: BLE001
            line_label = line_num + 1 if line_num >= 0 else 0
            await self.set_error(f"G-code error at line {line_label}: {e}")
        finally:
            await self.set_spindle(0)
            await self.wait_fifo_empty()
            self.enable_steppers = False
            self.state["printing"] = False
            self.state["paused"] = False
            await self.notify_listeners()
            logger.info("G-code execution finished.")

    async def synchronize(self, value=True) -> bool:
        logger.debug(f"Mock synchronize: {value}")
        return True

    async def remap(self, facet_id=0):
        num_facets = int(self.cfg.laser_timing.get("facets", 4))
        mapped = int(facet_id) % num_facets
        logger.debug(f"Mock remap: facet_id {facet_id} -> {mapped}")
        return mapped

    @staticmethod
    def _count_scanlines_in_command(command) -> int:
        bytes_command_word = Spi.command_bytes + Spi.word_bytes
        n_lines = 0
        idx = 0
        cmd_len = len(command)
        while idx + bytes_command_word <= cmd_len:
            if (
                command[idx] == Spi.Commands.write
                and command[idx + bytes_command_word - 1] == Spi.Instructions.scanline
            ):
                payload_int = int.from_bytes(
                    bytes(command[idx + 1 : idx + bytes_command_word - 1]),
                    "big",
                )
                event_words = (payload_int >> 1) & 0xFFFF
                n_lines += 1
                idx += (1 + event_words) * bytes_command_word
            else:
                idx += bytes_command_word
        return n_lines

    @staticmethod
    def _read_scanline_packet(d, half_period=None, direction=None) -> bytes:
        bytes_command_word = Spi.command_bytes + Spi.word_bytes
        hdr_pkt = d.read(bytes_command_word)
        if not hdr_pkt or len(hdr_pkt) < bytes_command_word:
            return b""
        orig_payload = int.from_bytes(hdr_pkt[1 : bytes_command_word - 1], "big")
        event_words = (orig_payload >> 1) & 0xFFFF
        ev_bytes = d.read(event_words * bytes_command_word) if event_words > 0 else b""
        if (
            half_period is not None
            and direction is not None
            and hdr_pkt[bytes_command_word - 1] == Spi.Instructions.scanline
        ):
            new_payload = (
                ((int(half_period) & ((1 << 39) - 1)) << 17)
                | ((event_words & 0xFFFF) << 1)
                | (int(direction) & 1)
            )
            hdr_pkt = (
                bytes([Spi.Commands.write])
                + new_payload.to_bytes(7, "big")
                + bytes([Spi.Instructions.scanline])
            )
        return hdr_pkt + ev_bytes

    async def send_command(self, command, timeout=0):
        if hasattr(command, "__len__") and len(command) > 0:
            n_lines = self._count_scanlines_in_command(command)
            if n_lines > 0:
                rpm = self.cfg.laser_timing["rpm"]
                facets = self.cfg.laser_timing["facets"]
                line_time = 60.0 / (
                    rpm * facets * 5
                )  # 5 is used to speed up sending the commands.
                duration = n_lines * line_time
                now = time()
                target_time = getattr(self, "_mock_target_time", 0)
                target_time = max(target_time, now)
                target_time += duration
                self._mock_target_time = target_time

                ahead = target_time - now
                if ahead > 0.02:
                    await asyncio.sleep(min(0.1, ahead))
        return bytearray(len(command) if hasattr(command, "__len__") else 0)

    async def _read_fpga_state(self, data=None):
        return {
            "parsing": False,
            "error": False,
            "mem_full": False,
            "mem_empty": True,
            "photodiode_trigger": False,
            "synchronized": True,
        }

    @property
    def fpga_state(self):
        return self._read_fpga_state()

    async def set_parsing(self, enabled):
        logger.debug(f"Mock set_parsing: {enabled}")

    async def write_events(
        self, events, steps_line=1, direction=0, repetitions=1, facet=None
    ):
        rpm = self.cfg.laser_timing["rpm"]
        facets = self.cfg.laser_timing["facets"]
        line_time = (60.0 / (rpm * facets)) * repetitions
        await asyncio.sleep(line_time)
        logger.debug(f"Mock write_events called (slept {line_time:.6f}s)")

    async def write_line(
        self, bit_lst, steps_line=1, direction=0, repetitions=1, facet=None
    ):
        rpm = self.cfg.laser_timing["rpm"]
        facets = self.cfg.laser_timing["facets"]
        line_time = (60.0 / (rpm * facets)) * repetitions
        await asyncio.sleep(line_time)
        logger.debug(f"Mock write_line called (slept {line_time:.6f}s)")

    async def wait_fifo_empty(
        self, poll_interval=0.01, check_sensors=False, timeout=5.0
    ):
        await asyncio.sleep(0)
        logger.debug("Mock wait_fifo_empty called")

    async def enable_comp(
        self,
        laser0=None,
        laser1=None,
        polygon=None,
        synchronize=None,
        singlefacet=None,
    ):
        """enable components"""
        logger.debug(f"laser0, laser1, polygon set to {laser0, laser1, polygon}")
        if laser0 is not None or laser1 is not None:
            self.state["components"]["laser"] = bool(laser0) or bool(laser1)
        if polygon is not None:
            self.state["components"]["rotating"] = polygon
        if singlefacet is not None:
            self.state["job"]["singlefacet"] = singlefacet

    async def flush_buffer(self):
        logger.info("Flushing buffer")

    def events_to_byte_list(self, events, steps_line=1, direction=0):
        host_self: "Any" = self
        return BaseHost.events_to_byte_list(host_self, events, steps_line, direction)

    def bit_to_byte_list(self, laser_bits, steps_line=1, direction=0):
        host_self: "Any" = self
        return BaseHost.bit_to_byte_list(host_self, laser_bits, steps_line, direction)

    def byte_to_cmd_list(self, byte_list):
        host_self: "Any" = self
        return BaseHost.byte_to_cmd_list(host_self, byte_list)

    async def print_loop_prep(self, fname):
        self._stop.clear()
        self._pause.clear()
        self._mock_target_time = 0
        self.reset_state()
        self.state["printing"] = True
        self.state["job"]["filename"] = fname
        self.state["job"]["laserpower"] = CONFIG["defaultprint"]["laserpower"]
        meta = None
        try:
            meta, _png_off, _png_len, _pay_off = read_pat_info(self.get_job_path(fname))
        except (OSError, ValueError):
            meta = None

        if meta is not None and meta.get("line_spacing_um") is not None:
            file_line_spacing_um = float(meta["line_spacing_um"])
            optical_correction = bool(
                meta.get("facet_correction", False) or meta.get("lane_correction", False)
            )
        else:
            file_line_spacing_um = float(
                CONFIG["defaultprint"].get("line_spacing_um", 10.0)
            )
            optical_correction = False
        if file_line_spacing_um <= 0.0:
            await self.set_error(
                f"Invalid line_spacing_um ({file_line_spacing_um}) in '{fname}'."
            )
            return False

        single_facet = self.state["job"]["singlefacet"] = CONFIG["defaultprint"][
            "singlefacet"
        ]
        if single_facet and optical_correction:
            await self.set_error(
                "Single facet engraving cannot be combined with optical correction."
            )
            return False

        self._file_line_spacing_um = file_line_spacing_um
        self.state["job"]["line_spacing_um"] = file_line_spacing_um

        basestring = (
            f"Printing '{fname}' with laserpower {self.state['job']['laserpower']}"
            f" and line_spacing {self.state['job']['line_spacing_um']:g} um, "
        )
        if self.state["job"]["singlefacet"]:
            basestring += "using a single facet."
        else:
            basestring += "without using a single facet."
        logger.info(basestring)
        return True

    async def print_loop(self, fname):
        # Light weight reset: Flushes FIFO & resets FPGA fsm state
        await self.flush_buffer()
        success = await self.print_loop_prep(fname)
        if not success:
            return
        await self.notify_listeners()
        await asyncio.sleep(0)
        file_line_spacing_um = float(
            getattr(self, "_file_line_spacing_um", 10.0)
        )
        scanline_ticks = int(self.cfg.laser_timing["scanline_ticks"])

        sweep_events = []
        with open(self.get_job_path(fname), "rb") as f:  # noqa: SIM117, ASYNC230, in micropython this should be done
            if f.read(4) == b"HXP2":
                sizes = f.read(8)
                meta_len, png_len = struct.unpack("<II", sizes)
                if meta_len > 0:
                    try:
                        meta = json.loads(f.read(meta_len).decode("utf-8"))
                        raw_events = meta.get("sweep_events")
                        if isinstance(raw_events, list):
                            sweep_events = sorted(
                                [e for e in raw_events if isinstance(e, dict)],
                                key=lambda e: (
                                    int(e.get("lane", 0)),
                                    float(e.get("pos_mm", 0.0)),
                                ),
                            )
                    except (ValueError, TypeError, KeyError) as exc:
                        logger.warning(f"Ignoring invalid sweep_events metadata: {exc}")
                f.seek(12 + meta_len + png_len)
            else:
                f.seek(0)
            with deflate.DeflateIO(f, deflate.ZLIB) as d:
                # Header
                correction = float(
                    constants.CONFIG["defaultprint"].get("lanewidth_correction", 0.0)
                )
                logger.info(f"Lanewidth correction {correction}.")
                lane_width = struct.unpack("<f", d.read(4))[0] + correction
                facets_lane = struct.unpack("<I", d.read(4))[0]
                lanes = struct.unpack("<I", d.read(4))[0]
                self.state["job"]["totallines"] = int(facets_lane * lanes)
                start_time = time()
                await self.notify_listeners()
                # z is not homed as it should be already in
                # position so laser is in focus
                self.enable_steppers = True
                laserpower = self.state["job"]["laserpower"]
                try:
                    self.laser_current = laserpower
                except OSError as e:
                    logger.error(f"Aborting print: {e}")
                    await self.enable_comp(synchronize=False)
                    self.enable_steppers = False
                    self.state["printing"] = False
                    await self.notify_listeners()
                    return

                # homing logic

                cfg_print = constants.CONFIG["defaultprint"]
                # Homing logic
                if cfg_print["home_before_print"]:
                    logger.info("Homing X- and Y-axis.")
                    await self.home_axes([1, 1, 0])
                else:
                    logger.info("Skipping homing before print per operator settings.")
                # Deciding start position (always Laser Work Zero)
                offset_x, offset_y, offset_z = self.get_laser_offset()
                custom_origin = cfg_print["workspace_origin"]
                if cfg_print["use_custom_start"] and custom_origin is not None:
                    logger.info(
                        f"Overriding Laser Work Zero to custom MPOS: {custom_origin[:2]}"
                    )
                    self._work_offset[0] = float(custom_origin[0]) + offset_x
                    self._work_offset[1] = float(custom_origin[1]) + offset_y
                    self._save_position()

                start_x = -offset_x
                start_y = -offset_y
                current_wpos_z = float(self.wpos[2])
                start_z = current_wpos_z
                if float(self._work_offset[2]) != 0.0 or offset_z != 0.0:
                    start_z = -offset_z
                logger.info(
                    f"Moving laser head to Laser Zero (tool offset ({offset_x}, {offset_y}, {offset_z}) mm -> "
                    f"WPOS ({start_x}, {start_y}, {start_z}))."
                )
                try:
                    await self.gotopoint(
                        [start_x, start_y, start_z],
                        absolute=True,
                        workspace=True,
                        check_sensors=False,
                    )
                except Exception as e:  # noqa: BLE001
                    self.enable_steppers = False
                    await self.set_error(f"Failed moving to laser start position: {e}")
                    return

                # Ensure FPGA parsing is enabled so component commands take effect
                await self.set_parsing(True)

                # enable scanhead components including polygon motor
                await self.enable_comp(
                    singlefacet=self.state["job"]["singlefacet"],
                )
                await asyncio.sleep(2)  # wait for stabilization

                # Synchronize and update facet means
                sync_success = await self.synchronize(True)
                if not sync_success:
                    await self.synchronize(False)
                    self.enable_steppers = False
                    await self.set_error(
                        "Laser synchronization failed: photodiode lock could not be established. Aborting print job."
                    )
                    return

                # Ensure facet 0 is aligned at the start of every lane
                offset_0 = await self.remap(facet_id=0)
                if offset_0 != 0:
                    logger.info(
                        f"Rotational offset detected: shifting each lane start by {offset_0} lines."
                    )
                scan_axis = self.cfg.motor_cfg["orth2lsrline"]
                axis_idx = ["x", "y", "z"].index(scan_axis)
                steps_per_mm = float(self.cfg.motor_cfg["steps_mm"][scan_axis])
                mm_per_file_line = file_line_spacing_um / 1000.0
                active_line_spacing_um = file_line_spacing_um
                active_half_period = ulabext.calc_step_half_period(
                    mm_per_file_line * steps_per_mm, scanline_ticks
                )
                bytes_per_word = Spi.command_bytes + Spi.word_bytes
                fifo_margin_words = int(
                    getattr(self.cfg.hdl_cfg, "fifo_margin_words", 600)
                )
                max_chunk_bytes = max(1, fifo_margin_words // 2) * bytes_per_word
                cur_lane = 0
                cur_facet = 0
                cancelled = False
                z_modified = False

                # Precompute per-lane sweep event triggers keyed by facet index.
                sweep_by_lane = {}
                has_spacing_sweep = False
                if sweep_events:
                    for ev in sweep_events:
                        if ev.get("line_spacing_um") is not None:
                            has_spacing_sweep = True
                        ev_lane = int(ev.get("lane", 0))
                        ev_pos_mm = float(ev.get("pos_mm", 0.0))
                        ev_facet = max(0, int(round(ev_pos_mm / mm_per_file_line)))
                        sweep_by_lane.setdefault(ev_lane, []).append((ev_facet, ev))
                    for ev_list in sweep_by_lane.values():
                        ev_list.sort(key=lambda item: item[0])
                    logger.info(
                        f"Loaded {len(sweep_events)} sweep_events across {len(sweep_by_lane)} lane(s)."
                    )

                async def _apply_sweep_event(ev):
                    nonlocal z_modified, active_line_spacing_um, active_half_period
                    if await self.handle_pausing_and_stopping():
                        return False
                    await self.wait_fifo_empty(timeout=15.0)
                    if await self.handle_pausing_and_stopping():
                        return False
                    z_moved = False
                    if "z_offset_mm" in ev and ev["z_offset_mm"] is not None:
                        target_z = start_z + float(ev["z_offset_mm"])
                        dz = target_z - float(self.wpos[2])
                        if abs(dz) > 1e-6:
                            logger.info(
                                f"Sweep Z move: offset={ev['z_offset_mm']} mm (dz={dz:.4f} mm)"
                            )
                            await self.gotopoint(
                                [0, 0, dz], absolute=False, check_sensors=False
                            )
                            z_modified = True
                            z_moved = True
                    if "laserpower" in ev and ev["laserpower"] is not None:
                        new_power = int(ev["laserpower"])
                        if new_power != int(self.state["job"].get("laserpower", -1)):
                            logger.info(f"Sweep laserpower change: {new_power}")
                            self.laser_current = new_power
                            self.state["job"]["laserpower"] = new_power
                    if "line_spacing_um" in ev and ev["line_spacing_um"] is not None:
                        new_spacing_um = float(ev["line_spacing_um"])
                        if new_spacing_um <= 0.0:
                            raise ValueError(
                                f"Sweep line_spacing_um must be positive, got {new_spacing_um}"
                            )
                        active_line_spacing_um = new_spacing_um
                        active_half_period = ulabext.calc_step_half_period(
                            (new_spacing_um / 1000.0) * steps_per_mm, scanline_ticks
                        )
                        self.state["job"]["line_spacing_um"] = new_spacing_um
                        logger.info(
                            f"Sweep line_spacing change: {new_spacing_um:g} um (half_period={active_half_period})"
                        )
                    if z_moved:
                        await self.wait_fifo_empty(timeout=15.0)
                        st = await self.fpga_state
                        if not st.get("synchronized", True) or st.get("error", False):
                            logger.warning(
                                f"FPGA lost sync/error after sweep Z move (state={st}); re-synchronizing..."
                            )
                            await self.flush_buffer()
                            await self.set_parsing(True)
                            if not await self.synchronize(True):
                                raise RuntimeError(
                                    "Re-synchronization failed after sweep Z move"
                                )
                    return True

                try:
                    for lane in range(lanes):
                        cur_lane = lane + 1
                        cur_facet = 0
                        if await self.handle_pausing_and_stopping():
                            await self.write_line([])
                            break
                        if lane > 0:
                            await self.wait_fifo_empty(timeout=60.0)
                            logger.info("Moving in y-direction for next lane.")
                            await self.gotopoint(
                                [0, lane_width, 0], absolute=False, check_sensors=False
                            )
                        self.state["job"]["currentline"] = int(lane * facets_lane)
                        self.state["job"]["printingtime"] = round(time() - start_time)
                        await self.notify_listeners()
                        logger.info(f"Exposing lane {lane + 1} from {lanes}.")
                        # Re-align FPGA linecnt to calibrated facet 0 for every lane
                        # (last_scanline at the end of the previous lane resets linecnt to 0).
                        if offset_0 != 0 and not self.state["job"]["singlefacet"]:
                            for _ in range(offset_0):
                                await self.write_events([], steps_line=0)
                        lane_start_x = float(self._position[axis_idx])
                        direction_sign = 1 if (lane % 2 == 0) else -1
                        if lane % 2 == 1:
                            logger.info("Start exposing backward lane.")
                        else:
                            logger.info("Start exposing forward lane.")

                        lane_sweep = sweep_by_lane.get(lane, [])
                        sweep_idx = 0

                        if not has_spacing_sweep:
                            lines_chunk = self.cfg.hdl_cfg.lines_chunk
                            facet = 0
                            while facet < facets_lane:
                                cur_facet = facet
                                while (
                                    sweep_idx < len(lane_sweep)
                                    and lane_sweep[sweep_idx][0] <= facet
                                ):
                                    if not await _apply_sweep_event(
                                        lane_sweep[sweep_idx][1]
                                    ):
                                        cancelled = True
                                        break
                                    sweep_idx += 1
                                if facet % 1000 == 0:
                                    self._position[axis_idx] = lane_start_x + (
                                        direction_sign * facet * mm_per_file_line
                                    )
                                    self._save_position()
                                    self.state["job"]["currentline"] = (
                                        int(lane * facets_lane) + facet
                                    )
                                    self.state["job"]["printingtime"] = round(
                                        time() - start_time
                                    )
                                    await self.notify_listeners()
                                    if await self.handle_pausing_and_stopping():
                                        await self.set_error(
                                            "Print job cancelled by user."
                                        )
                                        await self.write_line([])
                                        cancelled = True
                                        break
                                last_facet = min(facet + lines_chunk, facets_lane)
                                if sweep_idx < len(lane_sweep):
                                    next_ev_facet = lane_sweep[sweep_idx][0]
                                    if next_ev_facet < last_facet:
                                        last_facet = next_ev_facet
                                to_read = last_facet - facet
                                line_data = bytearray()
                                for _ in range(to_read):
                                    pkt = self._read_scanline_packet(d)
                                    if not pkt:
                                        break
                                    if (
                                        line_data
                                        and len(line_data) + len(pkt) > max_chunk_bytes
                                    ):
                                        await self.send_command(
                                            line_data,
                                            timeout=True,
                                        )
                                        line_data = bytearray()
                                    line_data.extend(pkt)
                                if line_data:
                                    await self.send_command(
                                        line_data,
                                        timeout=True,
                                    )
                                facet = last_facet
                        else:
                            for facet in range(facets_lane):
                                cur_facet = facet
                                while (
                                    sweep_idx < len(lane_sweep)
                                    and lane_sweep[sweep_idx][0] <= facet
                                ):
                                    if not await _apply_sweep_event(
                                        lane_sweep[sweep_idx][1]
                                    ):
                                        cancelled = True
                                        break
                                    sweep_idx += 1
                                if facet % 1000 == 0:
                                    self._position[axis_idx] = lane_start_x + (
                                        direction_sign * facet * mm_per_file_line
                                    )
                                    self._save_position()
                                    self.state["job"]["currentline"] = (
                                        int(lane * facets_lane) + facet
                                    )
                                    self.state["job"]["printingtime"] = round(
                                        time() - start_time
                                    )
                                    await self.notify_listeners()
                                    if await self.handle_pausing_and_stopping():
                                        await self.set_error(
                                            "Print job cancelled by user."
                                        )
                                        await self.write_line([])
                                        cancelled = True
                                        break
                                direction = 0 if (lane % 2 == 1) else 1
                                line_pkt = self._read_scanline_packet(
                                    d,
                                    half_period=active_half_period,
                                    direction=direction,
                                )
                                if line_pkt:
                                    await self.send_command(line_pkt, timeout=True)
                        if cancelled:
                            break
                        self._position[axis_idx] = lane_start_x + (
                            direction_sign * facets_lane * mm_per_file_line
                        )
                        self._save_position()
                        await self.write_line([])
                except Exception as e:
                    fpga_info = None
                    try:
                        fpga_info = await self.fpga_state
                    except Exception:  # noqa: BLE001, S110
                        pass
                    try:
                        await self.synchronize(False)
                    except Exception:  # noqa: BLE001, S110
                        pass
                    self.enable_steppers = False
                    self.state["printing"] = False
                    if isinstance(e, asyncio.TimeoutError):
                        raise RuntimeError(
                            f"FPGA FIFO timeout on lane {cur_lane}/{lanes}, "
                            f"facet {cur_facet}/{facets_lane} "
                            f"(mem_full={getattr(self, 'mem_full', None)}, fpga_state={fpga_info})"
                        ) from e
                    raise

        # disable scanhead
        await self.notify_listeners()
        logger.info("Waiting for stopline to execute.")
        await self.wait_fifo_empty(timeout=60.0)
        await self.synchronize(False)
        return_z = start_z if z_modified else float(self.wpos[2])
        logger.info(
            f"Returning laser head to Laser Zero (WPOS {start_x}, {start_y}, {return_z})."
        )
        await self.gotopoint(
            [start_x, start_y, return_z],
            absolute=True,
            workspace=True,
            check_sensors=False,
        )
        await self.wait_fifo_empty(timeout=30.0)
        self.enable_steppers = False
        if (await self.fpga_state)["error"]:
            logger.info("Error detected during printing")
        logger.info(
            f"Finished exposure of '{fname}'. Total printing time {self.state['job']['printingtime']}s"
        )
        self.state["printing"] = False
        await self.notify_listeners()
