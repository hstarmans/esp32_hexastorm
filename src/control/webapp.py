import asyncio
import binascii
import hashlib
import logging
import os
import re
import sys

import machine
from microdot import Microdot, Request, Response, redirect, send_file
from microdot.session import Session, with_session
from microdot.sse import with_sse
from microdot.utemplate import Template

from . import bootlib, constants
from .calibration import (
    CalibrationCancelled,
    capture_jpeg_with_preview,
    finish_calibration_status,
    get_calibration_status,
    get_preview_facet,
    is_bounds_active,
    is_calibration_running,
    request_cancel_calibration,
    run_facet_calibration,
    run_focus_sweep,
    run_pattern_error,
    run_scan_visibility,
    set_bounds_preview,
    start_calibration_status,
    update_custom_facets,
)

# Initialize laserhead (ESP32Host I2C0 on pins 17/18) before camera so CameraController shares I2C0 via SCCB_Use_Port(0).
from .constants import CONFIG, CONFIG_FILE, NVS_FILE, update_config
from .laserhead import laserhead
from .laserhead.base import read_pat_info
from .camera import camera

logger = logging.getLogger(__name__)

# Ensure workspace root is in sys.path when running as entry point (e.g. uv run webapp)
try:
    from pathlib import Path

    workspace_root = str(Path(__file__).resolve().parent.parent.parent)
    if workspace_root not in sys.path:
        sys.path.insert(0, workspace_root)
except ImportError:
    pass

# Template & static paths
if not constants.ESP32:
    static_dir = "src/root/static"
    temp_dir = "src/root/templates"
    Template.initialize(temp_dir)
else:
    static_dir = "static/"


def is_authorized(session):
    """
    Check whether a Microdot session is authorized.

    A session is considered authorized if it contains a ``"password"`` key,
    whose value—after hashing via :func:`pass_to_sha`—matches the configured
    password hash.

    :param dict session: Microdot session object (dict-like).
    :return bool: ``True`` if the session is authorized, otherwise ``False``.
    """
    if not session:
        return False
    pwd = session.get("password")
    return pass_to_sha(pwd) == CONFIG["webserver"]["password"]


def pass_to_sha(password):
    """
    Return the salted SHA-256 hash of a password.

    The password is hashed together with the configured salt using SHA-256.
    If ``password`` is ``None`` or an empty string, an empty string is returned.

    :param str password: Plain-text password to hash.
    :return str: Hex-encoded salted SHA-256 hash.
    """
    if not password:
        return ""
    h = hashlib.sha256()
    h.update(CONFIG["webserver"]["salt"].encode())
    h.update(password.encode())
    return binascii.hexlify(h.digest()).decode()


def _default_lanes() -> dict:
    """Return default lane/scale calibration values."""
    return {
        "scan_scale": 1.0,
        "step_scale": 1.0,
        "seam_offset_mm": 0.0,
        "bidir_v_offset_mm": 0.0,
        "tilt_deg": 90.0,
    }


def _get_camera_position_axes():
    """Return active axis mask [x, y, z] for camera moves (default: X & Z active)."""
    raw = CONFIG.get("calibration", {}).get("camera_position_axes")
    if isinstance(raw, list) and len(raw) >= 3:
        return [bool(raw[0]), bool(raw[1]), bool(raw[2])]
    return [True, False, True]


def _get_normalized_tools() -> dict:
    """Return validated tools configuration including active tool and 3-axis laser offset."""
    tools_cfg = CONFIG.get("tools", {})
    active = tools_cfg.get("active", "laser")
    if active not in ("laser", "spindle"):
        active = "laser"
    laser_cfg = tools_cfg.get("laser", {})
    return {
        "active": active,
        "linked": bool(tools_cfg.get("linked", True)),
        "laser": {
            "offset_x": float(laser_cfg.get("offset_x", 0.0)),
            "offset_y": float(laser_cfg.get("offset_y", 0.0)),
            "offset_z": float(laser_cfg.get("offset_z", 0.0)),
        },
    }


class DeviceState:
    """Aggregates the total state of the machine for the UI."""

    def __init__(self, laserhead):
        self.laserhead = laserhead
        self._data = {}
        self.update()

    def laserhead_update(self):
        self._data.update(self.laserhead.state)

    @property
    def data(self):
        self.laserhead_update()
        return self._data

    def update(self):
        """
        Updates wifi, file list and laserhead state information.
        """
        self.laserhead_update()
        try:
            files = sorted(os.listdir(CONFIG["webserver"]["job_folder"]))
        except OSError:
            files = []

        calib_dict = dict(CONFIG["calibration"])
        lanes_raw = calib_dict.get("lanes")
        merged_lanes = _default_lanes()
        if isinstance(lanes_raw, dict):
            merged_lanes.update(lanes_raw)
        calib_dict["lanes"] = merged_lanes
        calib_dict.setdefault(
            "camera_frame",
            {
                "rotation_deg": 0.0,
                "orth_sign": 1,
                "measured_scale_um_px": None,
                "orthogonality_deg": None,
                "calibrated": False,
            },
        )
        calib_dict["camera_position_axes"] = _get_camera_position_axes()
        calib_dict["bounds_active"] = is_bounds_active()
        calib_dict["preview_facet"] = get_preview_facet()
        calib_dict["task"] = get_calibration_status()

        dct = {
            "files": files,
            "asset_version": constants.get_asset_version(),
            "wifi": {
                "connected": bootlib.is_connected(),
                "ssid": CONFIG["wifi_login"]["ssid"],
                "password": CONFIG["wifi_login"]["password"],
            },
            "tools": _get_normalized_tools(),
            "calibration": calib_dict,
        }
        self._data.update(dct)


# Configure Microdot
app = Microdot()
Session(app, secret_key=CONFIG["webserver"]["salt"])
Response.default_content_type = "text/html"
Request.max_content_length = CONFIG["webserver"]["max_content_length"] * 1024 * 1024
devicestate = DeviceState(laserhead)

# --- AUTHENTICATION MIDDLEWARE ---


API_PATHS = (
    "/api/",
    "/control/",
    "/print/",
    "/state",
    "/gotopoint",
    "/home",
    "/setworkspacezero",
    "/upload",
    "/deletefile",
    "/reset",
    "/clearerror",
)


@app.before_request
@with_session
async def authenticate(request, session):
    """
    Global authentication check before processing any request.
    """
    # 1. Sta toegang toe tot de login pagina en statische bestanden
    if request.path == "/" or request.path.startswith("/static/"):
        return

    # 2. Check autorisatie
    if not is_authorized(session):
        # Voor AJAX/Fetch/SSE calls sturen we een 401 (Unauthorized)
        # Voor gewone pagina navigatie (zoals /logout) redirecten we naar de login
        if request.path.startswith(API_PATHS):
            return {"error": "Unauthorized"}, 401

        return redirect("/")


@app.errorhandler(Exception)
async def handle_unhandled_error(request, exc):
    """Return structured error responses instead of silent/bare 500 crashes."""
    logger.error(f"Unhandled error on {request.path}: {exc}")
    msg = f"System error: {exc}"
    if request.path.startswith(API_PATHS):
        return {"error": msg}, 500
    return Response(msg, status_code=500, headers={"Content-Type": "text/plain"})


# --- ROUTES ---


@app.route("/", methods=["GET", "POST"])
@with_session
async def index(req, session):
    if req.method == "POST":
        session["password"] = req.form.get("password")
        if is_authorized(session):
            session.save()
        return redirect("/")

    if is_authorized(session):
        logger.info("User logged in")
        devicestate.update()
        return Template("home.html").generate_async(state=devicestate.data)
    else:
        login_fail = "password" in session
        return Template("login.html").generate_async(login_fail=login_fail)


SAFE_FILENAME_PATTERN = re.compile(r"[^a-zA-Z0-9_.-]")


@app.post("/upload")
@with_session
async def upload(request, session):
    folder = CONFIG["webserver"]["job_folder"]

    # We check if we can stat the folder; if not, we create it.
    try:
        os.stat(folder)
    except OSError:
        try:
            os.mkdir(folder)
            logger.info(f"Created job folder: {folder}")
        except Exception as e:  # noqa: BLE001
            # If we can't create the folder, we really can't proceed
            logger.error(f"Failed to create folder: {e}")
            return {"error": "Cannot create upload folder"}, 500

    # Header Parsing: Safely get Content-Length
    try:
        content_len = int(request.headers.get("Content-Length", 0))
    except ValueError:
        return {"error": "Invalid Content-Length"}, 400

    if content_len == 0:
        return {"error": "Empty file"}, 400

    # Note: iterating os.stat is still slow, but unavoidable without a cached counter.
    try:
        files = os.listdir(folder)
        current_usage_mb = sum(os.stat(f"{folder}/{f}")[6] for f in files) / (
            1024 * 1024
        )

        # Check if adding this file exceeds the limit
        if (current_usage_mb + (content_len / 1024 / 1024)) > CONFIG["webserver"][
            "max_content_length"
        ]:
            return {"error": "Storage quota exceeded"}, 413
    except OSError:
        # Handle case where folder doesn't exist
        return {"error": "Upload folder missing"}, 500

    # Try to extract filename, fallback to a default if parsing fails
    disposition = request.headers.get("Content-Disposition", "")
    match = re.search(r'filename="?([^";]+)"?', disposition)
    if match:
        filename = match.group(1)
        # Strip any path info (keep only basename)
        filename = filename.split("/")[-1].split("\\")[-1]
        # Remove unsafe characters
        filename = SAFE_FILENAME_PATTERN.sub("_", filename)
    else:
        return {"error": "Missing filename in Content-Disposition"}, 400

    filepath = laserhead.get_job_path(filename)

    try:
        with open(filepath, "wb") as f:  # noqa: ASYNC230, fine in micropython
            bytes_remaining = content_len
            chunk_size = 4096

            while bytes_remaining > 0:
                chunk = await request.stream.read(min(bytes_remaining, chunk_size))

                if not chunk:
                    raise OSError("Incomplete upload / Connection closed")

                f.write(chunk)
                bytes_remaining -= len(chunk)

        logger.info(f"Upload complete: {filename} ({content_len} bytes)")

    except Exception as e:  # noqa: BLE001, capture everything just to be safe
        logger.error(f"Upload failed: {e}")
        # Clean up: delete the partial file so it doesn't waste space
        try:
            os.remove(filepath)
        except Exception as remove_err:  # noqa: BLE001, capture everything just to be safe
            logger.error(f"Removal failed: {remove_err}")

        return {"error": "Upload failed", "details": str(e)}, 500

    devicestate.update()
    await laserhead.notify_listeners()
    return {"success": "upload succeeded", "files": devicestate.data["files"]}, 200


@app.post("/deletefile")
@with_session
async def delete_file(request, session):
    try:
        jsondata = request.json
        if not jsondata or "file" not in jsondata:
            return {"error": "Missing 'file' parameter"}, 400

        raw_filename = jsondata["file"]

        # This turns "bad/path/../file.gcode" into "bad_path_.._file.gcode"
        # forcing it to stay in the job folder.
        filename = SAFE_FILENAME_PATTERN.sub("_", raw_filename)

        # Extra safety: ensure we strip any remaining path separators just in case
        filename = filename.split("/")[-1].split("\\")[-1]

        if not filename:
            return {"error": "Invalid filename"}, 400

        filepath = laserhead.get_job_path(filename)

        # We use os.stat to check existence first, or just try remove
        try:
            os.remove(filepath)
            logger.info(f"Deleted file: {filename}")
        except OSError:
            # Error 2 usually means No Such File
            return {"error": "File not found"}, 404

        # Updates the file list for all connected clients
        devicestate.update()
        await laserhead.notify_listeners()

        return {"success": "File deleted", "files": devicestate.data["files"]}, 200

    except Exception as e:  # noqa: BLE001, capture everything just to be safe
        logger.error(f"Delete failed: {e}")
        return {"error": "Server error processing delete"}, 500


def _resolve_existing_job_file(filename):
    """Validate a job filename against traversal and return its full path if present."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    filepath = laserhead.get_job_path(filename)
    try:
        os.stat(filepath)
    except OSError:
        return ""
    return filepath


@app.get("/api/files/meta")
@with_session
async def get_job_file_meta(request, session):
    """Return embedded HXP2 metadata + preview availability (or legacy suffix fallback)."""
    filename = request.args.get("file", "")
    filepath = _resolve_existing_job_file(filename)
    if filepath is None:
        return {"error": "Invalid filename"}, 400
    if filepath == "":
        return {"error": "File not found"}, 404

    lower = filename.lower()
    if lower.endswith((".gcode", ".nc", ".tap")):
        return {
            "filename": filename,
            "type": "gcode",
            "format": "gcode",
            "has_preview": False,
            "meta": None,
        }

    try:
        meta, _png_off, png_len, _pay_off = read_pat_info(filepath)
    except (OSError, ValueError) as exc:
        logger.warning(f"Failed reading HXP2 header from {filename}: {exc}")
        meta = None
        png_len = 0

    if meta is not None:
        return {
            "filename": filename,
            "type": "pat",
            "format": "hxp2",
            "has_preview": png_len > 0,
            "meta": meta,
        }

    return {
        "filename": filename,
        "type": "pat",
        "format": "legacy",
        "has_preview": False,
        "meta": {
            "line_spacing_um": float(
                CONFIG["defaultprint"].get("line_spacing_um", 10.0)
            ),
            "facet_correction": False,
            "lane_correction": False,
            "tagged": False,
        },
    }


@app.get("/api/files/preview")
@with_session
async def get_job_file_preview(request, session):
    """Serve the embedded PNG thumbnail directly from an HXP2 ``.pat`` job file."""
    filename = request.args.get("file", "")
    filepath = _resolve_existing_job_file(filename)
    if filepath is None:
        return {"error": "Invalid filename"}, 400
    if filepath == "":
        return {"error": "File not found"}, 404

    try:
        meta, png_off, png_len, _pay_off = read_pat_info(filepath)
    except (OSError, ValueError):
        meta = None
        png_off = 0
        png_len = 0

    if meta is None or png_len <= 0:
        return {"error": "No preview available"}, 404

    with open(filepath, "rb") as f:  # noqa: ASYNC230, fine in micropython
        f.seek(png_off)
        png_bytes = f.read(png_len)

    return Response(
        body=png_bytes,
        headers={"Content-Type": "image/png", "Cache-Control": "no-store"},
    )


@app.get("/logout")
@with_session
async def logout(req, session):
    session.delete()
    return redirect("/")


@app.post("/reset")
@with_session
async def reset(req, session):
    logger.debug("Scheduling reset...")

    async def delayed_reset():
        await asyncio.sleep(1)

        logger.info("Rebooting ESP32S3")
        machine.reset()

    asyncio.create_task(delayed_reset())

    return {"status": "success", "message": "Rebooting in 1s..."}


@app.post("/gotopoint")
@with_session
async def api_gotopoint(request, session):
    data = request.json or {}

    position = [float(x) for x in data.get("position", [0, 0, 0])]
    absolute = data["absolute"]
    workspace = data["workspace"]
    tool = data.get("tool")
    if tool is not None and tool not in ("laser", "spindle"):
        return {"error": "Invalid tool; expected 'laser' or 'spindle'"}, 400
    target_position = laserhead.resolve_tool_position(
        position, absolute=absolute, workspace=workspace, tool=tool
    )
    state = laserhead.enable_steppers
    laserhead.enable_steppers = True
    try:
        await laserhead.gotopoint(
            position=target_position, absolute=absolute, workspace=workspace
        )
    except ValueError as ve:
        if state is False:
            laserhead.enable_steppers = False
        await laserhead.set_error(str(ve))
        return {"error": str(ve)}, 400

    if state is False:
        await laserhead.wait_fifo_empty()
        laserhead.enable_steppers = False
    return devicestate.data


@app.post("/control/abort")
@with_session
async def api_abort(request, session):
    request_cancel_calibration()
    await laserhead.emergency_stop()
    return devicestate.data


@app.post("/control/reset")
@with_session
async def api_reset(request, session):
    await laserhead.reset_estop()
    return devicestate.data


@app.post("/setworkspacezero")
@with_session
async def setworkspacezero(request, session):
    data = request.json or {}
    axes = data["axes"]
    tool = data.get("tool")
    if tool is not None and tool not in ("laser", "spindle"):
        return {"error": "Invalid tool; expected 'laser' or 'spindle'"}, 400
    linked = data.get("linked")
    if linked is not None and not isinstance(linked, bool):
        return {"error": "Invalid 'linked' flag; expected boolean"}, 400

    await laserhead.set_workspace_zero(axes=axes, tool=tool, linked=linked)
    devicestate.update()
    await laserhead.notify_listeners()
    return devicestate.data


@app.post("/api/tools/linked")
@with_session
async def set_tools_linked(request, session):
    """Set whether Laser and Spindle work zeroes stay linked when zeroing."""
    data = request.json or {}
    linked = data.get("linked")
    if not isinstance(linked, bool):
        return {"error": "Invalid 'linked' flag; expected boolean"}, 400

    tools_cfg = CONFIG.setdefault("tools", {})
    tools_cfg["linked"] = linked
    update_config()
    devicestate.update()
    await laserhead.notify_listeners()
    return devicestate.data


@app.post("/api/tools/active")
@with_session
async def set_active_tool(request, session):
    """Switch active workspace tool between 'laser' and 'spindle'."""
    data = request.json or {}
    tool = data.get("tool")
    if tool not in ("laser", "spindle"):
        return {"error": "Invalid tool; expected 'laser' or 'spindle'"}, 400

    tools_cfg = CONFIG.setdefault("tools", {})
    tools_cfg["active"] = tool
    update_config()
    devicestate.update()
    await laserhead.notify_listeners()
    return devicestate.data


@app.post("/api/tools/teach_laser_offset")
@with_session
async def teach_laser_offset_endpoint(request, session):
    """Measure and store laser X/Y/Z tool offsets from current Laser MPOS relative to Spindle Zero."""
    if laserhead.state.get("printing"):
        return {"error": "Busy printing"}, 409

    laserhead.teach_laser_offset()
    devicestate.update()
    await laserhead.notify_listeners()
    return devicestate.data


@app.post("/control/spindle")
@with_session
async def control_spindle(request, session):
    data = request.json or {}
    value = data["value"]

    await laserhead.set_spindle(value)
    return devicestate.data


@app.post("/control/fan")
@with_session
async def control_fan(request, session):
    data = request.json
    value = data["value"]

    await laserhead.set_fan(value)
    return devicestate.data


@app.post("/home")
@with_session
async def home(request, session):
    data = request.json
    axes = [int(x) for x in data.get("axes", [0, 0, 0])]
    state = laserhead.enable_steppers
    laserhead.enable_steppers = True
    try:
        await laserhead.home_axes(axes)
    except ValueError as ve:
        if state is False:
            laserhead.enable_steppers = False
        await laserhead.set_error(str(ve))
        return {"error": str(ve)}, 400
    if state is False:
        await laserhead.wait_fifo_empty()
        laserhead.enable_steppers = False
    return devicestate.data


async def _prepare_manual_toggle(label: str):
    """Guard manual laser/prism toggles and leave Preview Dots mode cleanly."""
    if laserhead.state["printing"]:
        return {"error": f"Cannot toggle {label} while printing"}, 409
    if is_calibration_running():
        return {"error": f"Cannot toggle {label} while calibrating"}, 409
    if is_bounds_active():
        set_bounds_preview(laserhead=laserhead, enabled=False)
        devicestate.update()
        await laserhead.notify_listeners()
    return None


@app.post("/control/laser")
@with_session
async def toggle_laser(request, session):
    err = await _prepare_manual_toggle("laser")
    if err is not None:
        return err
    await laserhead.toggle_laser()
    devicestate.update()
    await laserhead.notify_listeners()
    # Return the new state immediately so the button updates color instantly
    return devicestate.data


@app.post("/control/prism")
@with_session
async def toggle_prism(request, session):
    err = await _prepare_manual_toggle("prism")
    if err is not None:
        return err
    await laserhead.toggle_prism()
    devicestate.update()
    await laserhead.notify_listeners()
    return devicestate.data


@app.post("/control/diodetest")
@with_session
async def diode_test(request, session):
    if laserhead.state["printing"]:
        return {"error": "Busy printing"}, 409

    async def run_test_background():
        await laserhead.test_diode()

    asyncio.create_task(run_test_background())
    return {"status": "started"}


@app.post("/control/save_facet_means")
@with_session
async def save_facet_means(request, session):
    """Saves the last measured diode test facet means as the new baseline reference in config.json."""
    if laserhead.state["printing"]:
        return {"error": "Busy printing"}, 409

    diodetest = laserhead.state["components"].get("diodetest")
    if not diodetest or not isinstance(diodetest, dict) or "facets" not in diodetest:
        return {"error": "No valid diode test data available"}, 400

    facets = diodetest["facets"]
    # Safely parse integer or string keys from JSON/Dict
    facet_dict = {int(k): v for k, v in facets.items()}
    sorted_ids = sorted(facet_dict.keys())
    new_means = [float(facet_dict[i]["mean_ms"]) for i in sorted_ids]

    if not new_means:
        return {"error": "No facet timing data to save"}, 400

    if "laserhead" not in CONFIG:
        CONFIG["laserhead"] = {}
    CONFIG["laserhead"]["facetmeans"] = new_means
    update_config()

    # Update current diodetest report ref values so UI reflects the new reference instantly
    for facet_data in facets.values():
        facet_data["ref_mean_ms"] = round(float(facet_data["mean_ms"]), 4)
        facet_data["delta_mean_ms"] = 0.0000

    await laserhead.notify_listeners()
    logger.info(f"Saved new calibration reference facet means: {new_means}")
    return laserhead.state


@app.post("/print/control")
@with_session
async def print_control(request, session):
    # Let it raise a KeyError if request.json is missing or None
    data = request.json
    action = data["action"]

    if action == "start":
        if laserhead.state["printing"]:
            return {"error": "Already printing"}, 409

        # Reset any previous error state
        laserhead.state["error_message"] = None

        # Let it raise a KeyError if "file" is missing
        filename = data["file"].replace("/", "_")

        # Determine job type based on file extension
        is_gcode = filename.lower().endswith((".gcode", ".nc", ".tap"))

        cfg_print = CONFIG["defaultprint"]
        if not is_gcode:
            cfg_print["laserpower"] = int(data["laserpower"])
            if "line_spacing_um" in data:
                cfg_print["line_spacing_um"] = float(data["line_spacing_um"])
            cfg_print["singlefacet"] = bool(data["singlefacet"])
            if "lanewidth_correction" in data:
                cfg_print["lanewidth_correction"] = float(data["lanewidth_correction"])

        # Shared settings
        cfg_print["workspace_origin"] = data["workspace_origin"]
        cfg_print["home_before_print"] = bool(data["home_before_print"])
        cfg_print["use_custom_start"] = bool(data["use_custom_start"])

        update_config()

        # Start background task
        async def run_job():
            try:
                if is_gcode:
                    await laserhead.execute_gcode(filename)
                else:
                    await laserhead.print_loop(filename)
            except Exception as e:  # noqa: BLE001, just for certainty
                err_detail = str(e).strip()
                err_msg = (
                    f"{type(e).__name__}: {err_detail}"
                    if err_detail
                    else type(e).__name__
                )
                logger.error(f"Print job failed with exception: {err_msg}")
                await laserhead.set_error(err_msg)
                await laserhead.notify_listeners()
            finally:
                devicestate.laserhead_update()

        asyncio.create_task(run_job())

    elif action == "stop":
        await laserhead.stop_print()
        devicestate.laserhead_update()
    elif action == "pause":
        await laserhead.pause_print()
        devicestate.laserhead_update()

    return devicestate.data


@app.post("/clearerror")
@with_session
async def clear_error_route(request, session):
    logger.info("Clearing error state.")
    await laserhead.clear_error()
    devicestate.laserhead_update()
    return devicestate.data


async def _push_sse_logs(sse, since_seq: int) -> int:
    """Send buffered log lines newer than ``since_seq`` over an open SSE stream."""
    entries, cur_seq = bootlib.get_log_entries(since_seq)
    if entries:
        await sse.send(
            {
                "seq": cur_seq,
                "lines": [{"seq": s, "text": t} for s, t in entries],
            },
            event="logs",
        )
    return cur_seq


@app.route("/state")
@with_sse
@with_session
async def state(request, session, sse):
    # Send initial state immediately upon connection
    last_ver = getattr(laserhead, "_state_version", 0)
    _, last_log_seq = bootlib.get_log_entries(0)
    await sse.send(devicestate.data)

    while True:
        try:
            cur_ver = getattr(laserhead, "_state_version", 0)
            if cur_ver == last_ver:
                try:
                    await asyncio.wait_for(laserhead.statechange.wait(), 5)
                except asyncio.TimeoutError:
                    last_log_seq = await _push_sse_logs(sse, last_log_seq)
                    await sse.send("ping")
                    continue
                cur_ver = getattr(laserhead, "_state_version", 0)
            last_ver = cur_ver
            devicestate.laserhead_update()
            # We woke up (or saw a newer _state_version)! Send the data.
            await sse.send(devicestate.data, event="message")
            last_log_seq = await _push_sse_logs(sse, last_log_seq)
            # YIELD to ensure the data actually goes out before we wait again
            await asyncio.sleep(0)
        except Exception as e:  # noqa: BLE001
            logger.error(f"State update failed: {e}")
            break


@app.get("/api/logs")
@with_session
async def api_get_logs(request, session):
    """Return buffered firmware log lines strictly newer than ``since``."""
    raw_since = request.args.get("since", "0") or "0"
    try:
        since = max(0, int(raw_since))
    except ValueError:
        since = 0
    entries, seq = bootlib.get_log_entries(since)
    return {
        "seq": seq,
        "lines": [{"seq": s, "text": t} for s, t in entries],
    }


@app.post("/api/logs/clear")
@with_session
async def api_clear_logs(request, session):
    """Clear the in-memory firmware log ring buffer."""
    seq = bootlib.clear_log_buffer()
    return {"status": "ok", "seq": seq}


_debug_ns = None
_DEBUG_OUTPUT_MAX = 8192
_DEBUG_FILE_MAX = 65536


def _get_debug_ns() -> dict:
    """Return persistent namespace dict for the live developer console."""
    global _debug_ns
    if _debug_ns is None:
        import gc

        from . import calibration

        _debug_ns = {
            "lh": laserhead,
            "laserhead": laserhead,
            "cam": camera,
            "camera": camera,
            "calibration": calibration,
            "CONFIG": CONFIG,
            "constants": constants,
            "bootlib": bootlib,
            "app": app,
            "os": os,
            "sys": sys,
            "gc": gc,
            "asyncio": asyncio,
            "machine": machine,
        }
    return _debug_ns


def _normalize_debug_parts(raw_path: str):
    """Return normalized path segments or None if traversal is attempted."""
    parts = []
    for seg in (raw_path or "").replace("\\", "/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            return None
        parts.append(seg)
    return parts


def _resolve_debug_path(raw_path: str):
    """Resolve user-supplied virtual path to local filesystem path, or None on '..'."""
    parts = _normalize_debug_parts(raw_path)
    if parts is None:
        return None
    root = "/" if constants.ESP32 else "src/root"
    if not parts:
        return root
    prefix = "" if root == "/" else root
    return f"{prefix}/{'/'.join(parts)}"


def _format_debug_exc(exc: BaseException) -> str:
    """Format an exception identically on MicroPython and CPython."""
    if hasattr(sys, "print_exception"):
        import io

        buf = io.StringIO()
        sys.print_exception(exc, buf)  # type: ignore[attr-defined]
        return buf.getvalue().rstrip()
    import traceback

    return "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    ).rstrip()


@app.post("/api/debug/exec")
@with_session
async def api_debug_exec(request, session):
    """Execute a synchronous or awaitable Python snippet inside the live server."""
    if laserhead.state["printing"]:
        return {"error": "Refusing console execution while printing"}, 409

    data = request.json or {}
    code = (data.get("code") or "").rstrip()
    if not code.strip():
        return {"error": "Empty command"}, 400

    ns = _get_debug_ns()
    chunks = []
    total_len = 0
    truncated_out = False

    def _dbg_print(*args, sep=" ", end="\n", file=None):
        nonlocal total_len, truncated_out
        if file is not None:
            print(*args, sep=sep, end=end, file=file)
            return
        text = sep.join(str(a) for a in args) + end
        if total_len < _DEBUG_OUTPUT_MAX:
            rem = _DEBUG_OUTPUT_MAX - total_len
            if len(text) > rem:
                chunks.append(text[:rem])
                truncated_out = True
                total_len = _DEBUG_OUTPUT_MAX
            else:
                chunks.append(text)
                total_len += len(text)
        else:
            truncated_out = True

    orig_print = ns.get("print")
    ns["print"] = _dbg_print
    result_repr = None
    error_text = None

    try:
        if "await" in code:
            indented = "\n".join("    " + ln for ln in code.splitlines())
            try:
                exec(
                    "async def __dbg_fn__():\n    return (\n" + indented + "\n    )", ns
                )
            except SyntaxError:
                exec("async def __dbg_fn__():\n" + indented, ns)
            dbg_fn = ns["__dbg_fn__"]
            val = await dbg_fn() if callable(dbg_fn) else None
            if val is not None:
                result_repr = repr(val)
        else:
            try:
                val = eval(code, ns)
                if val is not None:
                    result_repr = repr(val)
            except SyntaxError:
                exec(code, ns)
    except Exception as exc:
        error_text = _format_debug_exc(exc)
    finally:
        ns.pop("__dbg_fn__", None)
        if orig_print is None:
            ns.pop("print", None)
        else:
            ns["print"] = orig_print

    if result_repr is not None and len(result_repr) > _DEBUG_OUTPUT_MAX:
        result_repr = result_repr[:_DEBUG_OUTPUT_MAX] + "\n... [truncated]"

    output = "".join(chunks)
    if truncated_out:
        output += "\n... [truncated]"

    return {
        "ok": error_text is None,
        "output": output,
        "result": result_repr,
        "error": error_text,
    }


@app.get("/api/debug/files")
@with_session
async def api_debug_files(request, session):
    """List files and directories under flash/root for developer inspection."""
    raw_path = request.args.get("path", "/") or "/"
    parts = _normalize_debug_parts(raw_path)
    full_path = _resolve_debug_path(raw_path)
    if parts is None or full_path is None:
        return {"error": "Invalid path"}, 400

    norm_path = "/" + "/".join(parts)
    try:
        names = os.listdir(full_path)
    except OSError as exc:
        return {"error": str(exc)}, 404

    entries = []
    base_full = "" if full_path == "/" else full_path
    base_rel = "" if norm_path == "/" else norm_path
    for name in names:
        child_full = f"{base_full}/{name}"
        child_rel = f"{base_rel}/{name}"
        try:
            st = os.stat(child_full)
            is_dir = bool(st[0] & 0x4000)
            size = 0 if is_dir else st[6]
        except OSError:
            is_dir = False
            size = 0
        entries.append(
            {
                "name": name,
                "path": child_rel,
                "is_dir": is_dir,
                "size": size,
            }
        )

    entries.sort(key=lambda e: (not e["is_dir"], str(e["name"]).lower()))
    return {"path": norm_path, "entries": entries}


@app.get("/api/debug/file")
@with_session
async def api_debug_file(request, session):
    """Read or download a single file under flash/root."""
    raw_path = request.args.get("path", "") or ""
    parts = _normalize_debug_parts(raw_path)
    full_path = _resolve_debug_path(raw_path)
    if parts is None or full_path is None or not parts:
        return {"error": "Invalid file path"}, 400

    norm_path = "/" + "/".join(parts)
    try:
        st = os.stat(full_path)
    except OSError as exc:
        return {"error": str(exc)}, 404

    if st[0] & 0x4000:
        return {"error": "Path is a directory"}, 400

    download = (request.args.get("download", "") or "").lower() in ("1", "true")
    if download:
        return send_file(full_path, max_age=0)

    size = st[6]
    try:
        with open(full_path, "rb") as f:
            raw = f.read(_DEBUG_FILE_MAX + 1)
    except OSError as exc:
        return {"error": str(exc)}, 404

    truncated = len(raw) > _DEBUG_FILE_MAX
    if truncated:
        raw = raw[:_DEBUG_FILE_MAX]

    try:
        content = raw.decode("utf-8")
        binary = False
    except UnicodeError:
        content = ""
        binary = True

    return {
        "path": norm_path,
        "size": size,
        "truncated": truncated,
        "binary": binary,
        "content": content,
    }


@app.get("/api/settings")
@with_session
async def get_settings(request, session):
    """
    Exposes the active machine, network, and tool settings to the frontend.
    """
    calib = dict(CONFIG["calibration"])
    lanes_raw = calib.get("lanes")
    merged_lanes = _default_lanes()
    if isinstance(lanes_raw, dict):
        merged_lanes.update(lanes_raw)
    calib["lanes"] = merged_lanes
    return {
        "wifi_login": CONFIG["wifi_login"],
        "motors": CONFIG["motors"],
        "tools": _get_normalized_tools(),
        "defaultprint": CONFIG["defaultprint"],
        "calibration": calib,
    }


@app.post("/api/settings")
@with_session
async def save_settings(request, session):
    """
    Receives modified settings from the UI and commits them to config.json.
    """
    data = request.json or {}

    for key in ("wifi_login", "motors", "defaultprint", "calibration"):
        if key in data:
            CONFIG[key] = data[key]

    if "tools" in data and isinstance(data["tools"], dict):
        incoming_tools = data["tools"]
        cur_active = CONFIG.get("tools", {}).get("active", "laser")
        active = incoming_tools.get("active", cur_active)
        if active not in ("laser", "spindle"):
            active = cur_active if cur_active in ("laser", "spindle") else "laser"
        incoming_laser = incoming_tools.get("laser", {})
        cur_laser = CONFIG.get("tools", {}).get("laser", {})
        cur_linked = bool(CONFIG.get("tools", {}).get("linked", True))
        incoming_linked = incoming_tools.get("linked", cur_linked)
        CONFIG["tools"] = {
            "active": active,
            "linked": incoming_linked
            if isinstance(incoming_linked, bool)
            else cur_linked,
            "laser": {
                "offset_x": float(
                    incoming_laser.get("offset_x", cur_laser.get("offset_x", 0.0))
                ),
                "offset_y": float(
                    incoming_laser.get("offset_y", cur_laser.get("offset_y", 0.0))
                ),
                "offset_z": float(
                    incoming_laser.get("offset_z", cur_laser.get("offset_z", 0.0))
                ),
            },
        }

    update_config()
    laserhead.apply_motor_settings()
    devicestate.update()
    await laserhead.notify_listeners()

    logger.info("Configuration updated successfully.")
    if laserhead.state.get("estop", False):
        return {
            "status": "success",
            "message": "Settings saved. Motor driver settings will be applied after UNLOCK.",
        }
    return {"status": "success", "message": "Settings saved"}


@app.get("/api/system/update/check")
@with_session
async def api_check_update(request, session):
    """
    Checks the GitHub API for a newer release tag.
    """
    logger.info("Checking GitHub for firmware updates...")

    current_version = constants.get_firmware_version()

    # get_firmware_dct returns {} if no new update is found
    release_dct = bootlib.get_firmware_dct(require_new=True)

    if release_dct:
        latest_version = release_dct.get("tag_name", "unknown")
        return {
            "update_available": True,
            "current_version": current_version,
            "latest_version": latest_version,
        }
    else:
        return {
            "update_available": False,
            "current_version": current_version,
            "latest_version": current_version,
        }


@app.post("/api/system/update/apply")
@with_session
async def api_apply_update(request, session):
    """
    Triggers the OTA update process in the background.
    """
    logger.warning("OTA Firmware update triggered via web interface!")

    # Check if the UI sent {"force": true}
    payload = request.json if request.json else {}
    force_update = payload.get("force", False)

    async def background_update():
        # Give the web server 1 second to return the JSON response to the browser
        await asyncio.sleep(1)

        # (Optional) If you have a global state dict for SSE, you could flag it here:
        # machine_state["system_status"] = "Updating Firmware..."

        success = await bootlib.update_firmware(force=force_update)

        if not success:
            logger.error("Background OTA update failed.")
            # machine_state["system_status"] = "Update Failed"

    # Dispatch the update task to the asyncio event loop
    asyncio.create_task(background_update())

    return {
        "status": "success",
        "message": "Firmware download started. The system will flash and reboot automatically.",
    }


@app.post("/api/system/update/upload")
@with_session
async def api_upload_update(request, session):
    """Stream a locally built ``micropython.bin`` directly to the OTA partition."""
    logger.warning("Local OTA firmware upload triggered via web interface!")
    expected_size = int(request.headers.get("Content-Length", "0") or "0")
    ok = await bootlib.flash_firmware_stream(
        request.stream, expected_size=expected_size
    )
    if not ok:
        return {
            "status": "error",
            "message": "Invalid or incomplete firmware binary.",
        }, 400
    return {
        "status": "success",
        "message": "Firmware flashed. Rebooting into new firmware...",
    }


@app.post("/api/settings/reset")
@with_session
async def api_factory_reset(request, session):
    """
    Wipes the active configuration files and triggers a hard reboot.
    On restart, the system will redeploy factory defaults.
    """
    logger.warning("FACTORY RESET TARGETED! Wiping configuration...")

    # Delete active mutable configuration JSONs
    for file_path in (CONFIG_FILE, NVS_FILE):
        try:
            os.remove(file_path)
            logger.info(f"Deleted {file_path}")
        except OSError:
            pass  # File didn't exist

    # Trigger asynchronous reboot sequence
    async def delayed_reset():
        await asyncio.sleep(1)

        machine.reset()  # On ESP32 reboots hardware. On PC, triggers os._exit(0).

    asyncio.create_task(delayed_reset())
    return {"status": "success", "message": "Factory reset initiated, rebooting..."}


@app.get("/api/camera/snapshot")
@with_session
async def camera_snapshot(request, session):
    """
    Return a single JPEG snapshot from the camera.
    Uses OV2640 hardware JPEG on ESP32 or simulated mock on PC.
    """
    if is_calibration_running():
        return Response(
            "Camera busy: calibration in progress",
            status_code=409,
            headers={"Content-Type": "text/plain"},
        )

    try:
        if request.args.get("dark") in ("1", "true", "yes"):
            if hasattr(camera, "discard_frame"):
                camera.discard_frame()
            jpeg_data = camera.capture()
        else:
            jpeg_data = await capture_jpeg_with_preview(laserhead, camera)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Camera snapshot failed: {exc}")
        if is_bounds_active():
            set_bounds_preview(laserhead=laserhead, enabled=False)
            devicestate.update()
            await laserhead.notify_listeners()
        return Response(
            str(exc) or "Camera hardware capture failed",
            status_code=500,
            headers={"Content-Type": "text/plain"},
        )
    if not jpeg_data:
        err_msg = camera.last_error or "Camera hardware capture failed"
        return Response(
            err_msg, status_code=500, headers={"Content-Type": "text/plain"}
        )

    return Response(
        body=jpeg_data,
        headers={
            "Content-Type": "image/jpeg",
            "Cache-Control": "no-cache, no-store, must-revalidate",
        },
    )


@app.post("/api/camera/settings")
@with_session
async def api_camera_settings(request, session):
    """Update camera exposure and optical settings."""
    data = request.json
    exp_ms = max(1, int(data["exposure_ms"]))
    CONFIG["calibration"]["camera_exposure_ms"] = exp_ms
    update_config()
    devicestate.update()

    return devicestate.data


@app.post("/api/calibration/save_camera_pos")
@with_session
async def api_save_camera_pos(request, session):
    """Save camera calibration target position and/or active axis mask [x, y, z]."""
    data = request.json or {}
    calib = CONFIG["calibration"]
    pos = data.get("position")
    if pos is not None:
        calib["camera_position"] = [round(float(x), 2) for x in pos[:3]]
    axes = data.get("axes")
    if axes is not None:
        calib["camera_position_axes"] = [bool(a) for a in axes[:3]]
    else:
        calib.setdefault("camera_position_axes", [True, False, True])

    update_config()
    devicestate.update()
    return devicestate.data


@app.post("/api/calibration/move_to_camera")
@with_session
async def api_move_to_camera(request, session):
    """Move laser head to saved camera calibration position on enabled axes only."""
    saved = CONFIG["calibration"]["camera_position"]
    axes = _get_camera_position_axes()
    if not any(axes):
        return devicestate.data

    current = laserhead.mpos
    target = [float(saved[i]) if axes[i] else float(current[i]) for i in range(3)]

    state = laserhead.enable_steppers
    laserhead.enable_steppers = True
    try:
        await laserhead.gotopoint(position=target, absolute=True, workspace=False)
    except ValueError as ve:
        if state is False:
            laserhead.enable_steppers = False
        await laserhead.set_error(str(ve))
        return {"error": str(ve)}, 400

    if state is False:
        await laserhead.wait_fifo_empty()
        laserhead.enable_steppers = False
    return devicestate.data


_calib_bg_task = None


async def _run_calibration_managed(task_name: str, coro_factory):
    """Run calibration task, updating calibration status & SSE listeners on every step."""

    async def _progress_cb(_pct, _detail):
        devicestate.update()
        await laserhead.notify_listeners()
        await asyncio.sleep(0.02 if constants.ESP32 else 0)

    start_calibration_status(task_name, f"Starting {task_name}...")
    devicestate.update()
    await laserhead.notify_listeners()
    try:
        result = await coro_factory(_progress_cb)
        timing = result.get("timing") or {}
        elapsed_s = float(timing.get("total_ms", 0)) / 1000.0
        captures = int(timing.get("captures", 0))
        if task_name == "scan_visibility":
            bounds = result.get("visible_pixels")
            msg = (
                f"Visible px {bounds[0]}..{bounds[1]} ({result.get('percentage', 0)}%, {captures} frames in {elapsed_s:.1f}s)"
                if bounds
                else f"No signal in FOV ({captures} frames in {elapsed_s:.1f}s)"
            )
        elif task_name == "pattern_error":
            verdict = "PASS" if result.get("passed") else "FAIL"
            msg = f"2D Verified ({verdict}: {result.get('max_error_after_um')} um, {captures} frames in {elapsed_s:.1f}s)"
        elif task_name == "focus_sweep":
            msg = result.get("message") or (
                f"Focus sweep complete ({captures} frames in {elapsed_s:.1f}s)"
            )
            if result.get("status") == "error":
                finish_calibration_status("error", msg, msg)
                devicestate.update()
                await laserhead.notify_listeners()
                return result
        else:
            msg = f"Calibration complete ({captures} frames in {elapsed_s:.1f}s)"
        finish_calibration_status("done", msg)
        devicestate.update()
        await laserhead.notify_listeners()
        return result
    except CalibrationCancelled as exc:
        finish_calibration_status("cancelled", str(exc))
        devicestate.update()
        await laserhead.notify_listeners()
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Calibration task {task_name} failed: {exc}")
        finish_calibration_status("error", f"{task_name} failed: {exc}", str(exc))
        devicestate.update()
        await laserhead.notify_listeners()
        raise


def _execute_calibration(task_name: str, coro_factory, background: bool):
    """Guard busy state and run calibration either as background task (202) or inline."""
    global _calib_bg_task
    if laserhead.state["printing"] or is_calibration_running():
        return {"error": "Busy printing or calibrating"}, 409

    if background:

        async def _bg_runner():
            try:
                await _run_calibration_managed(task_name, coro_factory)
            except CalibrationCancelled:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Background calibration {task_name} failed: {exc}")

        start_calibration_status(task_name, f"Starting {task_name}...")
        devicestate.update()
        _calib_bg_task = asyncio.create_task(_bg_runner())
        return (
            {
                "status": "started",
                "task": task_name,
                "calibration_status": get_calibration_status(),
            },
            202,
        )

    return None


@app.get("/api/calibration/status")
@with_session
async def api_calibration_status(request, session):
    """Return live calibration task progress, timing telemetry, and error info."""
    return get_calibration_status()


@app.post("/api/calibration/cancel")
@with_session
async def api_calibration_cancel(request, session):
    """Request cancellation of any active calibration workflow."""
    cancelled = request_cancel_calibration()
    devicestate.update()
    await laserhead.notify_listeners()
    return {
        "status": "cancelling" if cancelled else "idle",
        "calibration_status": get_calibration_status(),
    }


@app.post("/api/calibration/scan_visibility")
@with_session
async def api_scan_visibility(request, session):
    """Run optical scan visibility calibration across scanline length."""
    data = request.json or {}
    facet = int(data["facet"])
    step = max(1, int(data["step"]))
    fast = bool(data.get("fast", True))
    background = bool(data.get("background", False))

    def _run(cb):
        return run_scan_visibility(
            laserhead=laserhead,
            camera=camera,
            facet=facet,
            step=step,
            fast=fast,
            progress_callback=cb,
        )

    bg_resp = _execute_calibration("scan_visibility", _run, background=background)
    if bg_resp is not None:
        await laserhead.notify_listeners()
        return bg_resp

    try:
        return await _run_calibration_managed("scan_visibility", _run)
    except CalibrationCancelled as exc:
        return {"error": str(exc)}, 409
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}, 500


@app.post("/api/calibration/show_bounds")
@with_session
async def api_show_bounds(request, session):
    """Toggle or configure projection of calibration dots (1 facet or all facets)."""
    data = request.json
    enabled = data["enabled"]
    facet = data["facet"]
    if enabled and is_calibration_running():
        return {"error": "Busy calibrating"}, 409
    if enabled and (
        laserhead.state["components"].get("laser")
        or laserhead.state["components"].get("rotating")
    ):
        await laserhead.enable_comp(laser0=False, laser1=False, polygon=False)
    active = set_bounds_preview(laserhead=laserhead, enabled=enabled, facet=facet)

    devicestate.update()
    await laserhead.notify_listeners()
    return {
        "status": "success",
        "bounds_active": active,
        "preview_facet": get_preview_facet(),
        "visible_pixels": CONFIG["calibration"]["visible_pixels"],
    }


@app.post("/api/calibration/calibrate")
@with_session
async def api_calibrate_facets(request, session):
    """Run multi-facet dot calibration on-board."""
    data = request.json or {}
    iterations = max(1, int(data["iterations"]))
    num_dots = max(2, int(data["num_dots"]))
    background = bool(data.get("background", False))

    def _run(cb):
        return run_facet_calibration(
            laserhead=laserhead,
            camera=camera,
            iterations=iterations,
            num_dots=num_dots,
            progress_callback=cb,
        )

    bg_resp = _execute_calibration("calibrate", _run, background=background)
    if bg_resp is not None:
        await laserhead.notify_listeners()
        return bg_resp

    try:
        return await _run_calibration_managed("calibrate", _run)
    except CalibrationCancelled as exc:
        return {"error": str(exc)}, 409
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}, 500


@app.post("/api/calibration/focus_sweep")
@with_session
async def api_focus_sweep(request, session):
    """Run a camera Z-axis focus sweep to measure beam waist curve."""
    data = request.json or {}
    facet = int(data.get("facet", 0))
    z_range_mm = float(data.get("z_range_mm", 0.8))
    z_step_mm = float(data.get("z_step_mm", 0.2))
    dot_width_mm = float(data.get("dot_width_mm", 0.04))
    coarse_range_mm = float(data.get("coarse_range_mm", 0.0))
    background = bool(data.get("background", False))

    def _run(cb):
        return run_focus_sweep(
            laserhead=laserhead,
            camera=camera,
            facet=facet,
            z_range_mm=z_range_mm,
            z_step_mm=z_step_mm,
            dot_width_mm=dot_width_mm,
            coarse_range_mm=coarse_range_mm,
            progress_callback=cb,
        )

    bg_resp = _execute_calibration("focus_sweep", _run, background=background)
    if bg_resp is not None:
        await laserhead.notify_listeners()
        return bg_resp

    try:
        return await _run_calibration_managed("focus_sweep", _run)
    except CalibrationCancelled as exc:
        return {"error": str(exc)}, 409
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}, 500


@app.post("/api/calibration/pattern_error")
@with_session
async def api_pattern_error(request, session):
    """Run Verified Calibration (pattern_error) comparing Before vs After 2D errors."""
    data = request.json or {}
    num_dots = max(2, int(data["num_dots"]))
    calibrate_first = bool(data["calibrate_first"])
    exposures_2d = max(1, int(data.get("exposures_2d", 2)))
    verify_before_2d = bool(data.get("verify_before_2d", False))
    slicer = str(data.get("slicer", "analytical"))
    full = bool(data.get("full", False))
    calibrate_frame = data.get("calibrate_frame", None)
    background = bool(data.get("background", False))

    def _run(cb):
        return run_pattern_error(
            laserhead=laserhead,
            camera=camera,
            num_dots=num_dots,
            calibrate_first=calibrate_first,
            exposures_2d=exposures_2d,
            verify_before_2d=verify_before_2d,
            slicer=slicer,
            full=full,
            calibrate_frame=calibrate_frame,
            progress_callback=cb,
        )

    bg_resp = _execute_calibration("pattern_error", _run, background=background)
    if bg_resp is not None:
        await laserhead.notify_listeners()
        return bg_resp

    try:
        return await _run_calibration_managed("pattern_error", _run)
    except CalibrationCancelled as exc:
        return {"error": str(exc)}, 409
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}, 500


@app.post("/api/calibration/update_facets")
@with_session
async def api_update_facets(request, session):
    """Save custom per-facet (Scan / Orth) calibration offsets and/or toggle apply_correction."""
    data = request.json
    facets_override = data["facets"]
    apply_correction = data["apply_correction"]

    result = update_custom_facets(
        facets_override=facets_override,
        apply_correction=apply_correction,
    )
    devicestate.update()
    await laserhead.notify_listeners()
    return result


@app.route("/static/<path:path>")
async def static(request, path):
    if ".." in path:
        # directory traversal is not allowed
        return "Not found", 404
    cache_age = 86400 if constants.ESP32 else 0
    # Vendored file names carry a version or content hash, so they never change.
    immutable = constants.ESP32 and path.startswith("vendor/")
    if immutable:
        cache_age = 31536000
    full_path = f"{static_dir}/" + path
    content_type = "font/woff2" if path.endswith(".woff2") else None
    try:
        # Vendored libraries are stored pre-gzipped to save flash.
        os.stat(full_path + ".gz")
    except OSError:
        res = send_file(full_path, max_age=cache_age, content_type=content_type)
    else:
        res = send_file(
            full_path,
            max_age=cache_age,
            content_type=content_type,
            compressed=True,
            file_extension=".gz",
        )
    if immutable:
        res.headers["Cache-Control"] += ", immutable"
    return res


def main():
    from control.bootlib import set_log_level

    laserhead.debug = True
    set_log_level(logging.DEBUG)
    logger.info("Started logging")

    python_files = [f for f in os.listdir(temp_dir) if ".py" in f]
    for f in python_files:
        os.remove(temp_dir + "/" + f)

    asyncio.run(app.start_server(port=5000, debug=True))


if __name__ == "__main__":
    main()
