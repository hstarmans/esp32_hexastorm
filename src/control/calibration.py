"""Hexastorm optical calibration controller running on ESP32-S3 and CPython mock.

All shared DSP, 2D centroiding, global rotation rectification, spatial-median shift
computation, 24 MHz dot-grid slicing, and virtual 2D stacking live in
``hexastorm.calibration.core`` (and ``hexastorm.calibration.vector_lite`` for the
optional C99 ``_vector_core`` slicer). This module orchestrates the OV2640 camera
capture, FPGA SPI locking, adaptive exposure timing, task cancellation/progress
status, configuration persistence, and Web UI endpoints.
"""

import asyncio
import gc
import logging
import math
import time

try:
    from typing import TYPE_CHECKING
except ImportError:
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing import Any

from camera import Camera, FrameSize, PixelFormat
from hexastorm import ulabext
from hexastorm.calibration.core import (
    PrismCurveLite,
    VirtualStackerUlab,
    analyze_facets_ulab,
    calculate_facet_shifts_ulab,
    compute_angle_ulab,
    get_dots_ulab,
    make_dot_centers_mm,
    make_tick_dot_events,
    resolve_camera_frame_from_vectors,
    rotate_dots_ulab,
    slice_dot_grid_events,
    subtract_dark_frame_u8,
    summarize_facet_dots_ulab,
)
from hexastorm.calibration.vector_lite import slice_dot_grid_vector_core

from . import constants
from .constants import (
    CALIBRATION_TOLERANCE_UM,
    CONFIG,
    MAX_CALIBRATION_EXPOSURE_MS,
    MIN_CALIBRATION_EXPOSURE_MS,
    SVGA_PIXEL_SIZE_UM,
    update_config,
)

calibration_ulab = analyze_facets_ulab

__all__ = [
    "CalibrationCancelled",
    "PrismCurveLite",
    "VirtualStackerUlab",
    "analyze_facets_ulab",
    "calculate_facet_shifts_ulab",
    "calibration_ulab",
    "capture_jpeg_with_preview",
    "compute_angle_ulab",
    "finish_calibration_status",
    "get_calibration_status",
    "get_dots_ulab",
    "get_preview_facet",
    "is_bounds_active",
    "is_calibration_running",
    "make_dot_centers_mm",
    "make_tick_dot_events",
    "request_cancel_calibration",
    "rotate_dots_ulab",
    "run_facet_calibration",
    "run_focus_sweep",
    "run_pattern_error",
    "run_scan_visibility",
    "set_bounds_preview",
    "slice_dot_grid_events",
    "slice_dot_grid_vector_core",
    "start_calibration_status",
    "subtract_dark_frame_u8",
    "update_calibration_status",
    "update_custom_facets",
]

logger = logging.getLogger(__name__)


class CalibrationCancelled(Exception):
    """Raised when an operator cancels an active calibration task."""


# Thresholds tuned on live OV2640 SVGA grayscale captures to reject 2x2 sensor hotpixel noise (~9.9 um, peak ~30..49)
VISIBILITY_MIN_PEAK = 55
CALIBRATION_MIN_DIAMETER_UM = 12.0
VISIBILITY_MIN_DIAMETER_UM = CALIBRATION_MIN_DIAMETER_UM
VISIBILITY_PROBE_HALF_WIDTH_PX = 1

# Global state for "Preview Dots" / "Show Bounds" preview
_bounds_active = False
_preview_facet = None  # Default to all 4 facets (None), or int 0..3 for single facet
_fpga_calib_lock = asyncio.Lock()

# Global state for non-blocking calibration observability & cancellation
_calib_cancel_requested = False
_calib_start_ms = 0
_calib_status: "dict[str, Any]" = {
    "running": False,
    "task": None,
    "state": "idle",
    "phase": "",
    "progress_pct": 0,
    "step_current": 0,
    "step_total": 0,
    "message": "",
    "last_capture_ms": 0,
    "avg_capture_ms": 0,
    "elapsed_ms": 0,
    "error": None,
}


def _ticks_ms() -> int:
    """Monotonic millisecond timestamp compatible with both MicroPython and CPython."""
    ticks_fn = getattr(time, "ticks_ms", None)
    if ticks_fn is not None:
        return int(ticks_fn())
    return int(time.monotonic() * 1000)


def _ticks_diff(end_ms: int, start_ms: int) -> int:
    """Elapsed milliseconds between two monotonic ``_ticks_ms`` timestamps."""
    diff_fn = getattr(time, "ticks_diff", None)
    if diff_fn is not None:
        return int(diff_fn(end_ms, start_ms))
    return end_ms - start_ms


def get_calibration_status() -> dict:
    """Return a JSON-safe snapshot of current or most recent calibration task state."""
    snapshot = dict(_calib_status)
    if snapshot["running"] and _calib_start_ms > 0:
        snapshot["elapsed_ms"] = max(0, _ticks_diff(_ticks_ms(), _calib_start_ms))
    return snapshot


def is_calibration_running() -> bool:
    """Return True while a calibration task is actively executing."""
    return bool(_calib_status["running"])


def start_calibration_status(task_name: str, message: str = "") -> None:
    """Mark calibration task state as active and clear any stale cancel request."""
    global _calib_cancel_requested, _calib_start_ms
    _calib_cancel_requested = False
    _calib_start_ms = _ticks_ms()
    _calib_status.update(
        {
            "running": True,
            "task": task_name,
            "state": "running",
            "phase": "starting",
            "progress_pct": 0,
            "step_current": 0,
            "step_total": 0,
            "message": message or f"Starting {task_name}...",
            "last_capture_ms": 0,
            "avg_capture_ms": 0,
            "elapsed_ms": 0,
            "error": None,
        }
    )


def update_calibration_status(**fields) -> None:
    """Update partial calibration status fields and refresh elapsed time."""
    for key, val in fields.items():
        if key == "progress_pct" and val is not None:
            _calib_status[key] = max(0, min(100, int(val)))
        elif key in _calib_status:
            _calib_status[key] = val
    if _calib_start_ms > 0:
        _calib_status["elapsed_ms"] = max(0, _ticks_diff(_ticks_ms(), _calib_start_ms))


def finish_calibration_status(
    state: str, message: str = "", error: "str | None" = None
) -> None:
    """Finalize calibration task status ('done', 'cancelled', or 'error')."""
    global _calib_cancel_requested
    _calib_cancel_requested = False
    elapsed_ms = (
        max(0, _ticks_diff(_ticks_ms(), _calib_start_ms))
        if _calib_start_ms > 0
        else int(_calib_status.get("elapsed_ms", 0))
    )
    _calib_status.update(
        {
            "running": False,
            "state": state,
            "phase": state,
            "progress_pct": 100 if state == "done" else _calib_status["progress_pct"],
            "message": message or _calib_status["message"],
            "elapsed_ms": elapsed_ms,
            "error": error,
        }
    )


def request_cancel_calibration() -> bool:
    """Request graceful cancellation of the currently running calibration task."""
    global _calib_cancel_requested
    if not _calib_status["running"]:
        return False
    _calib_cancel_requested = True
    _calib_status["phase"] = "cancelling"
    _calib_status["message"] = "Cancelling calibration..."
    logger.warning("Calibration cancellation requested by operator.")
    return True


def _begin_calibration_scope(task_name: str, message: str) -> bool:
    """Acquire internal status tracking unless already owned by outer caller."""
    if _calib_status["running"]:
        return False
    start_calibration_status(task_name, message)
    return True


def _check_cancelled() -> None:
    if _calib_cancel_requested:
        raise CalibrationCancelled("Calibration cancelled by user")


def _set_mock_camera(**attrs) -> None:
    """Update CPython mock Camera class attributes; no-op on ESP32 C-type Camera."""
    if constants.ESP32:
        return
    for key, val in attrs.items():
        if hasattr(Camera, key):
            setattr(Camera, key, val)


# Initialize mock camera calibration state from persisted CONFIG
_set_mock_camera(
    mock_calibrated_facets=dict(CONFIG["calibration"]["facets"]),
    mock_apply_correction=bool(CONFIG["calibration"]["apply_correction"]),
)


def _get_optical_context(laserhead) -> "tuple[dict, PrismCurveLite, int]":
    """Extract optical params, PrismCurveLite, and software scan length from laserhead."""
    if hasattr(laserhead.cfg, "get_optical_params"):
        params = laserhead.cfg.get_optical_params(
            correction=False, line_spacing_um=10.0
        )
        scan_len = int(params["bitsinscanline"])
    else:
        laz = laserhead.cfg.laser_timing
        scan_len = int(laz.get("bitsinscanline", laz["scanline_ticks"]))
        params = dict(laz)
        params.setdefault("start_frac", 0.35)
        params.setdefault("end_frac", 0.70)
        params.setdefault("inradius", 15.0)
        params.setdefault("n", 1.49)
        params.setdefault("tiltangle", math.pi * 0.5)
        params.setdefault("f0_scan", 0.0)
    curve = PrismCurveLite(params, invert_hw_scan_dir=True)
    return params, curve, scan_len


def _bounds_to_u_range(
    bounds: "list[int] | None", scan_len: int, curve: PrismCurveLite
) -> "tuple[float, float]":
    """Map [lower_px, upper_px] visibility indices into physical [u_min_mm, u_max_mm]."""
    if not bounds or len(bounds) != 2:
        return curve.lanewidth * 0.25, curve.lanewidth * 0.75
    lower, upper = bounds[0], bounds[1]
    t0 = (lower * curve.total_ticks) / max(1, scan_len)
    t1 = ((upper + 1) * curve.total_ticks) / max(1, scan_len)
    u0 = curve.tick_to_u(t0)
    u1 = curve.tick_to_u(t1)
    return min(u0, u1), max(u0, u1)


def _get_orth_steps_mm(laserhead) -> float:
    """Return physical motor steps/mm on the orthogonal stage axis."""
    mtr = getattr(laserhead.cfg, "motor_cfg", None)
    if mtr and "orth2lsrline" in mtr and "steps_mm" in mtr:
        return float(mtr["steps_mm"][mtr["orth2lsrline"]])
    return float(CONFIG["motors"]["x"]["steps_mm"])


def _calc_exposure_reps(laserhead, measured_capture_ms: "float | None" = None) -> int:
    """Calculate safe FPGA scanline repeat count covering sensor exposure & readout."""
    rpm = float(laserhead.cfg.laser_timing["rpm"])
    rev_time_ms = 60000.0 / max(600.0, rpm)
    raw_exposure_ms = float(CONFIG["calibration"]["camera_exposure_ms"])
    exposure_ms = min(
        float(MAX_CALIBRATION_EXPOSURE_MS),
        max(float(MIN_CALIBRATION_EXPOSURE_MS), raw_exposure_ms),
    )
    target_ms = max(exposure_ms * 2.0, float(measured_capture_ms or 0.0)) + 120.0
    return max(12, min(80, math.ceil(target_ms / rev_time_ms)))


async def _send_events(laserhead, events, steps_line=0, repetitions=1, facet=None):
    """Send 24 MHz events using write_events if available, else write_line fallback."""
    if hasattr(laserhead, "write_events"):
        await laserhead.write_events(
            events, steps_line=steps_line, repetitions=repetitions, facet=facet
        )
    else:
        _params, curve, scan_len = _get_optical_context(laserhead)
        bits = (
            ulabext.events_to_bits(events, scan_len, curve.total_ticks)
            if events
            else []
        )
        await laserhead.write_line(
            bits, steps_line=steps_line, repetitions=repetitions, facet=facet
        )


def _median_list(values: "list[float]") -> float:
    s = sorted(values)
    n = len(s)
    mid = n // 2
    return float(s[mid]) if n % 2 == 1 else 0.5 * (float(s[mid - 1]) + float(s[mid]))


async def _start_scanhead_sync(laserhead) -> None:
    """Spin up polygon motor and establish FPGA photodiode synchronization."""
    if not constants.ESP32:
        return
    synced = await laserhead.synchronize(True)
    if synced is False:
        raise RuntimeError(
            "Laser synchronization failed: photodiode lock could not be established."
        )
    await laserhead.enable_comp(
        laser0=False, laser1=False, polygon=False, synchronize=True
    )


async def _stop_scanhead(laserhead, flush_fifo: bool = False) -> None:
    """Disable photodiode synchronization, lasers, and polygon motor on ESP32."""
    if not constants.ESP32:
        return
    try:
        if flush_fifo and hasattr(laserhead, "flush"):
            try:
                laserhead.flush()
            except Exception:  # noqa: BLE001, S110
                pass
        await laserhead.synchronize(False)
        await laserhead.enable_comp(
            laser0=False, laser1=False, polygon=False, synchronize=False
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Failed to stop scanhead cleanly: {exc}")
        if hasattr(laserhead, "flush"):
            try:
                laserhead.flush()
            except Exception:  # noqa: BLE001, S110
                pass


def _longest_contiguous_run(
    ordered_pixels: "list[int]", probed: "dict[int, bool]"
) -> "list[int]":
    """Return the longest contiguous run of True entries along ``ordered_pixels``."""
    best: "list[int]" = []
    cur: "list[int]" = []
    for px in ordered_pixels:
        if probed.get(px):
            cur.append(px)
            if len(cur) > len(best):
                best = list(cur)
        else:
            cur = []
    return best


def _capture_dark_frame(camera) -> "tuple[Any, int]":
    """Capture a baseline dark frame and measure sensor acquisition duration in ms."""
    if constants.ESP32:
        try:
            from ulab import numpy as np
        except ImportError:
            import numpy as np

        # Discard an extra settle frame right after SVGA/GRAYSCALE mode switch.
        camera.discard_frame()
        t0 = _ticks_ms()
        camera.discard_frame()
        d1 = camera.capture_grayscale_array()
        capture_ms = max(0, _ticks_diff(_ticks_ms(), t0))
        d2 = camera.capture_grayscale_array()
        frame = np.maximum(d1, d2)
        del d1, d2
        gc.collect()
        return frame, capture_ms

    t0 = _ticks_ms()
    frame = camera.capture_grayscale_array()
    capture_ms = max(0, _ticks_diff(_ticks_ms(), t0))
    return frame, capture_ms


async def _yield_web(ms: int = 20) -> None:
    """Give Microdot/lwIP a brief scheduling window between blocking camera/ulab calls."""
    if constants.ESP32:
        await asyncio.sleep(ms / 1000.0)
    else:
        await asyncio.sleep(0)


def _get_saved_camera_frame() -> dict:
    """Return normalized saved camera_frame dictionary from CONFIG."""
    raw = CONFIG.get("calibration", {}).get("camera_frame") or {}
    orth_raw = raw.get("orth_sign", 1)
    orth_sign = -1 if int(orth_raw) < 0 else 1
    return {
        "rotation_deg": float(raw.get("rotation_deg", 0.0) or 0.0),
        "orth_sign": orth_sign,
        "measured_scale_um_px": raw.get("measured_scale_um_px", None),
        "orthogonality_deg": raw.get("orthogonality_deg", None),
        "calibrated": bool(raw.get("calibrated", False)),
    }


def _get_saved_orth_sign() -> int:
    """Return persisted camera orthogonal handedness (+1 or -1)."""
    return int(_get_saved_camera_frame()["orth_sign"])


async def project_and_capture_facet(
    laserhead,
    camera,
    events: "list[tuple[int, int]] | None" = None,
    line: "list[int] | None" = None,
    facet: int = 0,
    measured_capture_ms: "float | None" = None,
    timing_out: "dict[str, float | int] | None" = None,
    v_stage_mm: float = 0.0,
):
    """Project 24 MHz events (or 1D binary list) on one facet and capture a frame."""
    _check_cancelled()
    if events is None and line is not None:
        total_ticks = int(laserhead.cfg.laser_timing["scanline_ticks"])
        events = ulabext.bits_to_events(line, total_ticks)
    events = events or []

    async with _fpga_calib_lock:
        true_facet = await laserhead.remap(facet)

        _set_mock_camera(
            mock_laser_events=events,
            mock_laser_pattern=None,
            mock_active_facet=facet,
            mock_v_stage_mm=float(v_stage_mm),
        )

        if constants.ESP32:
            reps = _calc_exposure_reps(
                laserhead, measured_capture_ms=measured_capture_ms
            )
            try:
                await _send_events(
                    laserhead, events, steps_line=0, repetitions=reps, facet=true_facet
                )
                t0 = _ticks_ms()
                camera.discard_frame()
                frame = camera.capture_grayscale_array()
                capture_ms = max(0, _ticks_diff(_ticks_ms(), t0))
                await _send_events(laserhead, None)
                await laserhead.wait_fifo_empty()
                # Clear any trailing frame exposed while the FIFO finished draining.
                camera.discard_frame()
            except Exception:
                if hasattr(laserhead, "flush"):
                    try:
                        laserhead.flush()
                    except Exception:  # noqa: BLE001, S110
                        pass
                raise
        else:
            reps = 3
            await _send_events(
                laserhead, events, steps_line=0, repetitions=reps, facet=true_facet
            )
            t0 = _ticks_ms()
            frame = camera.capture_grayscale_array()
            capture_ms = max(0, _ticks_diff(_ticks_ms(), t0))

        if timing_out is not None:
            timing_out["capture_ms"] = capture_ms
            timing_out["reps"] = reps

    await _yield_web()
    return frame


async def _disable_preview_if_active(laserhead) -> None:
    """Stop Preview Dots cleanly before starting exclusive camera/FPGA calibration."""
    if _bounds_active:
        set_bounds_preview(laserhead, enabled=False)
        await asyncio.sleep(0)


async def _probe_visibility_in_session(
    laserhead,
    camera,
    curve: PrismCurveLite,
    scan_len: int,
    dark_frame,
    avg_capture_ms: float,
    facet: int = 0,
    step: int = 20,
    fast: bool = True,
    progress_base: int = 0,
    progress_span: int = 100,
    progress_callback=None,
) -> "tuple[list[int] | None, int, int, float]":
    """Probe scanline FOV visibility inside an active analysis_mode + sync session."""
    step = max(1, step)
    use_fast = fast and step >= 10 and scan_len > step * 4
    captures = 0
    capture_ms_sum = 0
    probed: "dict[int, bool]" = {}
    coarse_pixels: "list[int]" = []
    linear_pixels: "list[int]" = []

    if use_fast:
        coarse_step = max(step * 2, 50)
        coarse_pixels = list(range(0, scan_len, coarse_step))
        if (scan_len - 1) not in coarse_pixels:
            coarse_pixels.append(scan_len - 1)
        est_total = len(coarse_pixels) + 8
    else:
        linear_pixels = list(range(0, scan_len, step))
        if (scan_len - 1) not in linear_pixels:
            linear_pixels.append(scan_len - 1)
        est_total = max(1, len(linear_pixels))

    logger.info(
        f"Starting Scan Visibility: len={scan_len}, step={step}, "
        f"fast={use_fast}, facet={facet}, est_captures={est_total}"
    )

    async def _probe_px(px: int, phase_label: str) -> bool:
        nonlocal captures, capture_ms_sum, avg_capture_ms
        if px in probed:
            return probed[px]
        _check_cancelled()
        px_lo = max(0, px - VISIBILITY_PROBE_HALF_WIDTH_PX)
        px_hi = min(scan_len - 1, px + VISIBILITY_PROBE_HALF_WIDTH_PX)
        t_start = (px_lo * curve.total_ticks) // max(1, scan_len)
        t_end = min(
            curve.total_ticks,
            ((px_hi + 1) * curve.total_ticks) // max(1, scan_len),
        )
        events = [(t_start, 255)]
        if t_end < curve.total_ticks:
            events.append((max(t_start + 1, t_end), 0))

        t_info: "dict[str, float | int]" = {}
        frame = await project_and_capture_facet(
            laserhead,
            camera,
            events=events,
            facet=facet,
            measured_capture_ms=avg_capture_ms,
            timing_out=t_info,
        )
        dots, metrics = get_dots_ulab(
            frame,
            dark_frame=dark_frame,
            min_diameter_um=VISIBILITY_MIN_DIAMETER_UM,
        )
        peak = int(metrics["peak_intensity"])
        is_vis = peak >= VISIBILITY_MIN_PEAK and (
            dots.shape[0] > 0 or peak >= 80
        )
        probed[px] = is_vis

        cap_ms = int(t_info.get("capture_ms", 0))
        captures += 1
        capture_ms_sum += cap_ms
        avg_capture_ms = capture_ms_sum / captures
        logger.info(
            f"Scan Visibility px={px}: vis={is_vis}, dots={dots.shape[0]}, "
            f"peak={peak}, size_um={metrics['mean_spot_size_um']:.1f}, cap_ms={cap_ms}"
        )
        del frame
        gc.collect()

        frac = min(0.99, captures / max(1, est_total))
        pct = min(
            99,
            max(progress_base + 1, progress_base + int(frac * progress_span)),
        )
        update_calibration_status(
            phase=phase_label,
            progress_pct=pct,
            step_current=captures,
            step_total=max(captures, est_total),
            last_capture_ms=cap_ms,
            avg_capture_ms=round(avg_capture_ms, 1),
            message=(
                f"Scan px {px}/{scan_len - 1} "
                f"({'hit' if is_vis else 'dark'}, {cap_ms} ms/frame)"
            ),
        )
        if progress_callback:
            await progress_callback(pct, px)
        return is_vis

    bounds = None
    if use_fast:
        for px in coarse_pixels:
            await _probe_px(px, "coarse_scan")

        vis_run = _longest_contiguous_run(coarse_pixels, probed)
        refine_tol = max(4, step // 2)
        if vis_run:
            first_vis = vis_run[0]
            last_vis = vis_run[-1]
            refined_left = first_vis
            refined_right = last_vis

            dark_left = [
                px
                for px in coarse_pixels
                if px < first_vis and not probed.get(px)
            ]
            if dark_left:
                lo = max(dark_left)
                hi = first_vis
                while (hi - lo) > refine_tol:
                    mid = (lo + hi) // 2
                    if mid == lo or mid == hi:
                        break
                    if await _probe_px(mid, "refine_left"):
                        hi = mid
                    else:
                        lo = mid
                refined_left = hi

            dark_right = [
                px
                for px in coarse_pixels
                if px > last_vis and not probed.get(px)
            ]
            if dark_right:
                lo = last_vis
                hi = min(dark_right)
                while (hi - lo) > refine_tol:
                    mid = (lo + hi) // 2
                    if mid == lo or mid == hi:
                        break
                    if await _probe_px(mid, "refine_right"):
                        lo = mid
                    else:
                        hi = mid
                refined_right = lo

            bounds = [refined_left, refined_right]
    else:
        for px in linear_pixels:
            await _probe_px(px, "linear_scan")
        vis_run = _longest_contiguous_run(linear_pixels, probed)
        if vis_run:
            bounds = [vis_run[0], vis_run[-1]]

    return bounds, captures, capture_ms_sum, avg_capture_ms


def _build_focus_sweep_offsets(
    start_z: float,
    z_range_mm: float,
    z_step_mm: float,
    z_min: float,
    z_max: float,
) -> "tuple[list[float], bool, bool, bool]":
    """Build Z offsets around ``start_z`` clamped to ``[z_min, z_max]``.

    When one side hits a travel limit, extends the opposite side (still within
    ``[z_min, z_max]``) so we preserve as many samples as possible for fitting.
    Returns ``(z_offsets, truncated_low, truncated_high, shifted)``.
    """
    n_half = max(1, int(round(z_range_mm / z_step_mm)))
    desired_count = 2 * n_half + 1
    tol = 1e-6

    indices: "list[int]" = []
    truncated_low = False
    truncated_high = False
    for i in range(-n_half, n_half + 1):
        target_z = start_z + i * z_step_mm
        if target_z < z_min - tol:
            truncated_low = True
        elif target_z > z_max + tol:
            truncated_high = True
        else:
            indices.append(i)

    shifted = False
    if len(indices) < desired_count:
        next_up = n_half + 1
        next_down = -n_half - 1
        can_up = True
        can_down = True
        while len(indices) < desired_count and (can_up or can_down):
            added = False
            if truncated_low and can_up:
                if start_z + next_up * z_step_mm <= z_max + tol:
                    indices.append(next_up)
                    next_up += 1
                    shifted = True
                    added = True
                else:
                    can_up = False
            if len(indices) >= desired_count:
                break
            if truncated_high and can_down:
                if start_z + next_down * z_step_mm >= z_min - tol:
                    indices.append(next_down)
                    next_down -= 1
                    shifted = True
                    added = True
                else:
                    can_down = False
            if not added:
                break

    indices.sort()
    offsets = [round(i * z_step_mm, 4) for i in indices]
    return offsets, truncated_low, truncated_high, shifted


def _fit_beam_waist_parabola(
    z_vals: "list[float]",
    w_vals: "list[float]",
    wavelength_nm: "float | None" = None,
) -> "dict | None":
    """Fit ``w(z)^2 = c2*z^2 + c1*z + c0`` via 3x3 least squares.

    Returns ``best_z_mm``, ``min_w_um``, ``rayleigh_mm``, ``divergence_mrad``,
    ``r2``, ``rmse_um``, optional ``m2``, and parabola coefficients when a valid
    upward-opening parabola (``c2 > 0``) is found, or ``None`` otherwise.
    """
    n = len(z_vals)
    if n < 3 or n != len(w_vals):
        return None
    s0 = float(n)
    s1 = s2 = s3 = s4 = 0.0
    t0 = t1 = t2 = 0.0
    for z, w in zip(z_vals, w_vals):
        zf = float(z)
        y = float(w) * float(w)
        z2 = zf * zf
        s1 += zf
        s2 += z2
        s3 += z2 * zf
        s4 += z2 * z2
        t0 += y
        t1 += y * zf
        t2 += y * z2

    # Solve [[s4, s3, s2], [s3, s2, s1], [s2, s1, s0]] * [c2, c1, c0] = [t2, t1, t0]
    mat = [
        [s4, s3, s2, t2],
        [s3, s2, s1, t1],
        [s2, s1, s0, t0],
    ]
    for i in range(3):
        pivot_row = max(range(i, 3), key=lambda r: abs(mat[r][i]))
        if abs(mat[pivot_row][i]) < 1e-18:
            return None
        mat[i], mat[pivot_row] = mat[pivot_row], mat[i]
        piv = mat[i][i]
        for j in range(i, 4):
            mat[i][j] /= piv
        for r in range(3):
            if r == i:
                continue
            factor = mat[r][i]
            for j in range(i, 4):
                mat[r][j] -= factor * mat[i][j]

    c2, c1, c0 = mat[0][3], mat[1][3], mat[2][3]
    if c2 <= 1e-12:
        return None
    best_z = -c1 / (2.0 * c2)
    min_w2 = c0 - (c1 * c1) / (4.0 * c2)
    if min_w2 <= 0.0:
        return None
    min_w = math.sqrt(min_w2)
    rayleigh_mm = math.sqrt(min_w2 / c2)
    divergence_mrad = math.sqrt(c2)

    y_mean = t0 / s0
    ss_res = 0.0
    ss_tot = 0.0
    se_w = 0.0
    for z, w in zip(z_vals, w_vals):
        zf = float(z)
        wf = float(w)
        y = wf * wf
        y_pred = c2 * zf * zf + c1 * zf + c0
        diff_y = y - y_pred
        ss_res += diff_y * diff_y
        diff_m = y - y_mean
        ss_tot += diff_m * diff_m
        w_pred = math.sqrt(max(0.0, y_pred))
        diff_w = wf - w_pred
        se_w += diff_w * diff_w
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 1.0
    rmse_um = math.sqrt(se_w / s0)

    m2 = None
    if wavelength_nm is not None and wavelength_nm > 0.0:
        m2 = (math.pi * min_w * divergence_mrad) / (4.0 * float(wavelength_nm))

    return {
        "best_z_mm": round(best_z, 4),
        "min_w_um": round(min_w, 2),
        "rayleigh_mm": round(rayleigh_mm, 4),
        "divergence_mrad": round(divergence_mrad, 2),
        "m2": round(m2, 2) if m2 is not None else None,
        "r2": round(r2, 4),
        "rmse_um": round(rmse_um, 2),
        "c2": round(c2, 6),
        "c1": round(c1, 6),
        "c0": round(c0, 4),
    }


def deconvolve_dot_smear_um(
    measured_w_um: float, dot_width_mm: float
) -> "tuple[float | None, float]":
    """Remove uniform scan-direction box smear from a measured 1/e^2 diameter.

    A top-hat pulse of length ``L`` has variance ``L^2 / 12``, equivalent to a
    ``4 * sigma`` (1/e^2) diameter contribution of ``(2 / sqrt(3)) * L``.
    Returns ``(deconvolved_um_or_none, w_box_um)``.
    """
    l_um = max(0.0, float(dot_width_mm) * 1000.0)
    w_box_um = (2.0 / math.sqrt(3.0)) * l_um
    meas_f = float(measured_w_um)
    diff_sq = meas_f * meas_f - w_box_um * w_box_um
    if diff_sq <= 0.0:
        return None, round(w_box_um, 2)
    return round(math.sqrt(diff_sq), 2), round(w_box_um, 2)


def _eval_parabola_w_um(fit: "dict | None", z_offset_mm: float) -> "float | None":
    """Evaluate fitted ``w(z)`` diameter in um at ``z_offset_mm``."""
    if not fit:
        return None
    val = (
        float(fit["c2"]) * z_offset_mm * z_offset_mm
        + float(fit["c1"]) * z_offset_mm
        + float(fit["c0"])
    )
    if val <= 0.0:
        return None
    return round(math.sqrt(val), 2)


def _format_focus_sweep_message(result: dict) -> str:
    """Build a concise human-readable summary for focus sweep status/UI."""
    best_off = result.get("best_z_offset_mm")
    timing = result.get("timing") or {}
    elapsed_s = float(timing.get("total_ms", 0)) / 1000.0
    captures = int(timing.get("captures", 0))
    if result.get("coarse_status") == "no_signal":
        return f"Focus sweep failed: no laser signal detected ({captures} frames in {elapsed_s:.1f}s)"
    if best_off is None:
        return f"Focus sweep: fit failed · no valid spot ({captures} frames in {elapsed_s:.1f}s)"

    best_z = result.get("best_z_mm")
    z_label = (
        f"focus {best_z:.3f} mm ({best_off:+.3f})"
        if best_z is not None
        else f"Z {best_off:+.3f} mm"
    )
    parts = [f"Focus sweep complete: {z_label}"]
    coarse_status = result.get("coarse_status")
    if coarse_status == "max_steps":
        parts.append("seek hit max steps")
    elif coarse_status == "limit_hit":
        parts.append("seek hit Z limit")
    fit_x = result.get("fit_x")
    fit_y = result.get("fit_y")
    if fit_x and fit_y:
        parts.append(f"spot {fit_x['min_w_um']:.1f}×{fit_y['min_w_um']:.1f} µm")
        if fit_x.get("m2") is not None and fit_y.get("m2") is not None:
            parts.append(f"M² ~{fit_x['m2']:.1f}×{fit_y['m2']:.1f}")
        r2_min = min(float(fit_x.get("r2", 0.0)), float(fit_y.get("r2", 0.0)))
        parts.append(f"R² {r2_min:.3f}")
    elif fit_x:
        m2_s = f" · M² ~{fit_x['m2']:.1f}" if fit_x.get("m2") is not None else ""
        parts.append(
            f"spot X {fit_x['min_w_um']:.1f} µm (Y fit failed){m2_s} · R² {fit_x.get('r2', 0.0):.3f}"
        )
    elif fit_y:
        m2_s = f" · M² ~{fit_y['m2']:.1f}" if fit_y.get("m2") is not None else ""
        parts.append(
            f"spot Y {fit_y['min_w_um']:.1f} µm (X fit failed){m2_s} · R² {fit_y.get('r2', 0.0):.3f}"
        )
    else:
        parts.append("spot fit failed")

    astig = result.get("astigmatism_mm")
    if astig is not None:
        parts.append(f"astig {astig:+.3f} mm")
    if result.get("shifted"):
        side = "min" if result.get("truncated_low") else "max"
        parts.append(f"shifted ({side} Z limit)")
    elif result.get("truncated_low") or result.get("truncated_high"):
        parts.append("truncated at Z limit")
    sat = int(result.get("saturated_count", 0))
    if sat:
        parts.append(f"{sat} sat")
    clip = int(result.get("clipped_count", 0))
    if clip:
        parts.append(f"{clip} clip")
    parts.append(f"{captures} frames in {elapsed_s:.1f}s")
    return " · ".join(parts)


def _measure_spot_widths_um(
    frame,
    dark_frame,
    cx: float,
    cy: float,
    pixel_size_um: float = SVGA_PIXEL_SIZE_UM,
    half_win: int = 24,
) -> "dict | None":
    """Compute intensity-weighted X/Y 1/e^2 beam diameters in um around ``(cx, cy)``."""
    width = 800
    height = 600
    try:
        shape = getattr(frame, "shape", None)
        if shape is not None and len(shape) == 2:
            height, width = int(shape[0]), int(shape[1])
            is_2d = True
        else:
            is_2d = False
    except Exception:  # noqa: BLE001
        is_2d = False

    def _px(buf, x, y):
        if buf is None:
            return 0
        if is_2d:
            return int(buf[y, x])
        return int(buf[y * width + x])

    icx = int(round(cx))
    icy = int(round(cy))
    x0 = max(0, icx - half_win)
    x1 = min(width, icx + half_win + 1)
    y0 = max(0, icy - half_win)
    y1 = min(height, icy + half_win + 1)
    if x1 <= x0 or y1 <= y0:
        return None

    peak = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            v = _px(frame, x, y) - _px(dark_frame, x, y)
            if v > peak:
                peak = v
    if peak < 15:
        return None

    thresh = max(10.0, peak * 0.12)
    m0 = 0.0
    mx = 0.0
    my = 0.0
    clipped = False
    for y in range(y0, y1):
        for x in range(x0, x1):
            v = _px(frame, x, y) - _px(dark_frame, x, y)
            if v > thresh:
                vf = float(v)
                m0 += vf
                mx += vf * x
                my += vf * y
                if x == x0 or x == x1 - 1 or y == y0 or y == y1 - 1:
                    clipped = True
    if m0 <= 0.0:
        return None

    mean_x = mx / m0
    mean_y = my / m0
    vx = 0.0
    vy = 0.0
    vxy = 0.0
    for y in range(y0, y1):
        for x in range(x0, x1):
            v = _px(frame, x, y) - _px(dark_frame, x, y)
            if v > thresh:
                vf = float(v)
                dx = x - mean_x
                dy = y - mean_y
                vx += vf * dx * dx
                vy += vf * dy * dy
                vxy += vf * dx * dy

    cov_x = max(0.0, vx / m0)
    cov_y = max(0.0, vy / m0)
    cov_xy = vxy / m0
    sigma_x = math.sqrt(cov_x)
    sigma_y = math.sqrt(cov_y)
    disc = math.sqrt((cov_x - cov_y) * (cov_x - cov_y) + 4.0 * cov_xy * cov_xy)
    lam_major = max(0.0, 0.5 * (cov_x + cov_y + disc))
    lam_minor = max(0.0, 0.5 * (cov_x + cov_y - disc))
    angle_deg = 0.5 * math.atan2(2.0 * cov_xy, cov_x - cov_y) * (180.0 / math.pi)
    return {
        "w_x_um": round(4.0 * sigma_x * pixel_size_um, 2),
        "w_y_um": round(4.0 * sigma_y * pixel_size_um, 2),
        "w_major_um": round(4.0 * math.sqrt(lam_major) * pixel_size_um, 2),
        "w_minor_um": round(4.0 * math.sqrt(lam_minor) * pixel_size_um, 2),
        "angle_deg": round(angle_deg, 1),
        "peak": int(peak),
        "saturated": peak >= 245,
        "clipped": clipped,
    }


def _compute_focus_measures(
    frame,
    dark_frame=None,
    cx: "float | None" = None,
    cy: "float | None" = None,
    half_win: int = 32,
    stride: int = 1,
) -> dict:
    """Compute Modified Laplacian (LAPM / LAP2) and Tenengrad (TENG) focus scores.

    Based on:
        Pertuz, S., Puig, D., & Garcia, M. A. (2013).
        "Analysis of focus measure operators for shape-from-focus."
        Pattern Recognition, 46(5), 1415-1432 (preprint 2012).

    Unlike D4sigma width fitting, these operators need no spot segmentation or
    thresholding, so they remain usable far out of focus during a coarse search.
    Both X and Y components are computed separately (so astigmatism can be seen
    and fixing the 1D transpose / duplicate Sobel-X bugs in simple scripts).
    """
    width = 800
    height = 600
    try:
        shape = getattr(frame, "shape", None)
        if shape is not None and len(shape) == 2:
            height, width = int(shape[0]), int(shape[1])
            is_2d = True
        else:
            is_2d = False
    except Exception:  # noqa: BLE001
        is_2d = False

    def _px(x: int, y: int) -> float:
        if is_2d:
            v = int(frame[y, x])
            if dark_frame is not None:
                v -= int(dark_frame[y, x])
        else:
            idx = y * width + x
            v = int(frame[idx])
            if dark_frame is not None:
                v -= int(dark_frame[idx])
        return float(v) if v > 0 else 0.0

    # If no dot center was detected (e.g. badly defocused), locate the brightest
    # region with a 4x4 coarse scan so small ~4 px spots are much less likely to
    # fall between grid points while staying fast on ESP32.
    if cx is None or cy is None:
        best_v = -1.0
        best_x = width // 2
        best_y = height // 2
        for y in range(2, height - 2, 4):
            for x in range(2, width - 2, 4):
                v = _px(x, y)
                if v > best_v:
                    best_v = v
                    best_x = x
                    best_y = y
        cx = float(best_x)
        cy = float(best_y)

    step = max(1, int(stride))
    icx = int(round(cx))
    icy = int(round(cy))
    x0 = max(step, icx - half_win)
    x1 = min(width - step, icx + half_win + 1)
    y0 = max(step, icy - half_win)
    y1 = min(height - step, icy + half_win + 1)

    if x1 <= x0 or y1 <= y0:
        return {
            "lapm_x": 0.0,
            "lapm_y": 0.0,
            "lapm": 0.0,
            "teng_x": 0.0,
            "teng_y": 0.0,
            "teng": 0.0,
            "peak": 0,
            "saturated": False,
        }

    sum_lx = 0.0
    sum_ly = 0.0
    sum_tx = 0.0
    sum_ty = 0.0
    peak = 0.0
    count = 0
    for y in range(y0, y1, step):
        for x in range(x0, x1, step):
            c = _px(x, y)
            if c > peak:
                peak = c
            left = _px(x - step, y)
            right = _px(x + step, y)
            up = _px(x, y - step)
            down = _px(x, y + step)
            ul = _px(x - step, y - step)
            ur = _px(x + step, y - step)
            dl = _px(x - step, y + step)
            dr = _px(x + step, y + step)

            # Modified Laplacian (LAP2) with separate X and Y kernels [-1, 2, -1].
            sum_lx += abs(2.0 * c - left - right)
            sum_ly += abs(2.0 * c - up - down)

            # Tenengrad (TENG) Sobel gradients in X and Y.
            gx = (-ul + ur) + 2.0 * (-left + right) + (-dl + dr)
            gy = (-ul - 2.0 * up - ur) + (dl + 2.0 * down + dr)
            sum_tx += gx * gx
            sum_ty += gy * gy
            count += 1

    inv = 1.0 / max(1, count)
    lapm_x = sum_lx * inv
    lapm_y = sum_ly * inv
    teng_x = sum_tx * inv
    teng_y = sum_ty * inv
    return {
        "lapm_x": round(lapm_x, 3),
        "lapm_y": round(lapm_y, 3),
        "lapm": round(lapm_x + lapm_y, 3),
        "teng_x": round(teng_x, 1),
        "teng_y": round(teng_y, 1),
        "teng": round(teng_x + teng_y, 1),
        "peak": int(peak),
        "saturated": peak >= 245,
    }


async def run_focus_sweep(
    laserhead,
    camera,
    facet: int = 0,
    z_range_mm: float = 0.8,
    z_step_mm: float = 0.2,
    dot_width_mm: float = 0.04,
    wavelength_nm: "float | None" = 405.0,
    coarse_range_mm: float = 0.0,
    progress_callback=None,
):
    """Sweep Z around the current camera height with the polygon spinning.

    When ``coarse_range_mm > 0``, first runs an adaptive hill-climb autofocus
    pass maximizing the Tenengrad (TENG) focus measure (Pertuz et al., 2013,
    Pattern Recognition 46(5), 1415-1432) so badly defocused heads are brought
    into range before the fine sweep.

    Then projects a single short dot per Z step (locked to one facet so
    facet-to-facet offsets cannot smear the measured width), computes X/Y 1/e^2
    diameters plus LAPM/TENG sharpness scores, and fits ``w(z)^2`` parabolas
    to find ``z0_x``, ``z0_y``, astigmatism, ``R^2``, ``RMSE``, divergence, and
    optional ``M^2`` estimate.
    """
    _params, curve, scan_len = _get_optical_context(laserhead)
    z_range_mm = max(0.1, float(z_range_mm))
    z_step_mm = max(0.05, float(z_step_mm))
    coarse_range_mm = max(0.0, float(coarse_range_mm))

    # Respect configured Z axis travel limits (machine coordinates); extend
    # opposite side when clamped.
    z_cfg = CONFIG.get("motors", {}).get("z", {})
    z_min = float(z_cfg.get("min_mm", -50.0))
    z_max = float(z_cfg.get("max_mm", 0.0))
    orig_mpos = list(getattr(laserhead, "mpos", laserhead.wpos))
    start_z = float(orig_mpos[2])
    prev_steppers = bool(getattr(laserhead, "enable_steppers", False))

    async def _move_z(target_z_mm: float) -> None:
        cur_mpos = list(getattr(laserhead, "mpos", laserhead.wpos))
        if abs(target_z_mm - float(cur_mpos[2])) <= 1e-6:
            return
        laserhead.enable_steppers = True
        await laserhead.gotopoint(
            position=[orig_mpos[0], orig_mpos[1], float(target_z_mm)],
            absolute=True,
            workspace=False,
            check_sensors=False,
        )
        if hasattr(laserhead, "wait_fifo_empty"):
            await laserhead.wait_fifo_empty()

    vis = CONFIG.get("calibration", {}).get("visible_pixels")
    if isinstance(vis, (list, tuple)) and len(vis) == 2:
        u_px = 0.5 * (float(vis[0]) + float(vis[1]))
    else:
        u_px = 0.5 * float(scan_len)
    u_mm = float(curve.px_to_u(u_px)) if hasattr(curve, "px_to_u") else (u_px * 0.005)
    probe_events = make_tick_dot_events([u_mm], dot_width_mm=dot_width_mm, curve=curve)

    owned_status = _begin_calibration_scope(
        "focus_sweep",
        "Running coarse autofocus + focus sweep..."
        if coarse_range_mm > 0.0
        else "Running focus sweep...",
    )
    t_total_start = _ticks_ms()
    samples: "list[dict]" = []
    coarse_samples: "list[dict]" = []
    coarse_status: "str | None" = None
    captures = 0
    avg_capture_ms = 0.0
    sweep_center_z = start_z
    z_offsets: "list[float]" = []
    truncated_low = False
    truncated_high = False
    shifted = False

    try:
        laserhead.enable_steppers = True
        await _disable_preview_if_active(laserhead)
        await _start_scanhead_sync(laserhead)

        with camera.analysis_mode(
            frame_size=FrameSize.SVGA, pixel_format=PixelFormat.GRAYSCALE
        ):
            _check_cancelled()
            _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)
            await laserhead.enable_comp(laser0=False, laser1=False, polygon=False)
            await asyncio.sleep(0.05)
            dark_frame, dark_ms = _capture_dark_frame(camera)
            avg_capture_ms = float(dark_ms)
            await _yield_web()

            # Stage 1 (optional): adaptive hill-climb autofocus maximizing
            # Tenengrad (TENG) from Pertuz et al. (2013), Pattern Recognition
            # 46(5), 1415-1432. Mimics tuning by hand: probe +/- step, keep
            # walking in the improving direction until TENG drops, then run
            # the fine D4sigma parabola sweep around that peak.
            if coarse_range_mm > 0.0:
                climb_step = max(0.3, min(0.8, coarse_range_mm * 0.25))
                max_climb_evals = 10
                lo_lim = max(z_min, start_z - coarse_range_mm)
                hi_lim = min(z_max, start_z + coarse_range_mm)

                def _climb_score(entry_c: dict) -> float:
                    # Down-weight saturated plateaus so clipping doesn't beat
                    # true sharp focus.
                    return float(entry_c["teng"]) * (
                        0.25 if entry_c["saturated"] else 1.0
                    )

                async def _eval_coarse(z_pos: float) -> dict:
                    nonlocal captures, avg_capture_ms
                    _check_cancelled()
                    await _move_z(z_pos)
                    await asyncio.sleep(0.05)
                    t_info_c: "dict[str, float | int]" = {}
                    frame_c = await project_and_capture_facet(
                        laserhead,
                        camera,
                        events=probe_events,
                        facet=facet,
                        measured_capture_ms=avg_capture_ms,
                        timing_out=t_info_c,
                    )
                    captures += 1
                    cap_ms_c = int(t_info_c.get("capture_ms", 0))
                    if cap_ms_c > 0:
                        avg_capture_ms = 0.5 * (avg_capture_ms + float(cap_ms_c))
                    # Use get_dots_ulab first so small ~4 px spots are never
                    # missed between coarse grid points.
                    c_dots, _ = get_dots_ulab(
                        frame_c,
                        dark_frame=dark_frame,
                        pixelsize=SVGA_PIXEL_SIZE_UM,
                        min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
                    )
                    c_cx = float(c_dots[0, 0]) if c_dots.shape[0] >= 1 else None
                    c_cy = float(c_dots[0, 1]) if c_dots.shape[0] >= 1 else None
                    c_width = None
                    if c_cx is not None and c_cy is not None:
                        c_width = _measure_spot_widths_um(
                            frame_c,
                            dark_frame,
                            cx=c_cx,
                            cy=c_cy,
                            pixel_size_um=SVGA_PIXEL_SIZE_UM,
                        )
                    fm = _compute_focus_measures(
                        frame_c,
                        dark_frame=dark_frame,
                        cx=c_cx,
                        cy=c_cy,
                        half_win=32 if c_cx is not None else 48,
                        stride=1 if c_cx is not None else 2,
                    )
                    del frame_c
                    gc.collect()
                    c_entry = {
                        "z_mm": round(z_pos, 4),
                        "z_offset_mm": round(z_pos - start_z, 4),
                    }
                    c_entry.update(fm)
                    if c_width is not None:
                        c_entry["w_x_um"] = c_width["w_x_um"]
                        c_entry["w_y_um"] = c_width["w_y_um"]
                    coarse_samples.append(c_entry)
                    score = fm["teng"]
                    logger.info(
                        f"Coarse seek Z={z_pos:.3f} mm (off {z_pos - start_z:+.2f}): "
                        f"TENG={score:.1f} LAPM={fm['lapm']:.3f} peak={fm['peak']}"
                        + (" [SAT]" if fm["saturated"] else "")
                    )
                    pct_c = min(
                        45, round((len(coarse_samples) / max_climb_evals) * 45)
                    )
                    update_calibration_status(
                        progress_pct=pct_c,
                        step_current=len(coarse_samples),
                        step_total=max_climb_evals,
                        message=f"Focus seek {len(coarse_samples)} (Z {z_pos:.2f} mm, TENG {score:.0f})",
                    )
                    if progress_callback is not None:
                        await progress_callback(
                            pct_c, f"Focus seek {len(coarse_samples)}"
                        )
                    await _yield_web()
                    return c_entry

                cur = await _eval_coarse(start_z)
                best_entry = cur
                best_score = _climb_score(cur)
                direction = 0.0

                # Probe up first, then down if up did not improve.
                for trial_dir in (1.0, -1.0):
                    if len(coarse_samples) >= max_climb_evals:
                        break
                    trial_z = start_z + trial_dir * climb_step
                    if trial_z < lo_lim - 1e-6 or trial_z > hi_lim + 1e-6:
                        continue
                    trial_z = max(lo_lim, min(hi_lim, trial_z))
                    cand = await _eval_coarse(trial_z)
                    cand_score = _climb_score(cand)
                    if cand_score > best_score * 1.02:
                        best_entry = cand
                        best_score = cand_score
                        direction = trial_dir
                        break

                # Keep walking in the improving direction until TENG drops.
                coarse_status = "bracketed"
                if direction != 0.0:
                    while True:
                        if len(coarse_samples) >= max_climb_evals:
                            coarse_status = "max_steps"
                            break
                        next_z = float(best_entry["z_mm"]) + direction * climb_step
                        if next_z < lo_lim - 1e-6 or next_z > hi_lim + 1e-6:
                            coarse_status = "limit_hit"
                            break
                        next_z = max(lo_lim, min(hi_lim, next_z))
                        cand = await _eval_coarse(next_z)
                        cand_score = _climb_score(cand)
                        if cand_score > best_score * 1.02:
                            best_entry = cand
                            best_score = cand_score
                        else:
                            # Score dropped: peak is bracketed.
                            coarse_status = "bracketed"
                            break

                # Fail fast if no usable laser signal was seen anywhere in Stage 1.
                if int(best_entry.get("peak", 0)) < 15:
                    coarse_status = "no_signal"
                    logger.warning(
                        f"Coarse seek aborted: no laser signal detected (max peak={best_entry.get('peak', 0)})"
                    )
                    await _move_z(start_z)
                    total_ms = max(0, _ticks_diff(_ticks_ms(), t_total_start))
                    result = {
                        "status": "error",
                        "facet": facet,
                        "start_z_mm": round(start_z, 4),
                        "best_z_offset_mm": None,
                        "best_z_mm": None,
                        "astigmatism_mm": None,
                        "fit_x": None,
                        "fit_y": None,
                        "coarse_status": coarse_status,
                        "coarse_range_mm": coarse_range_mm,
                        "coarse_center_z_mm": round(start_z, 4),
                        "coarse_samples": coarse_samples,
                        "samples": [],
                        "timing": {
                            "total_ms": total_ms,
                            "captures": captures,
                            "avg_capture_ms": round(avg_capture_ms, 1),
                        },
                    }
                    msg = _format_focus_sweep_message(result)
                    result["message"] = msg
                    if owned_status:
                        finish_calibration_status("error", msg)
                    return result

                sweep_center_z = float(best_entry["z_mm"])
                logger.info(
                    f"Coarse seek done ({len(coarse_samples)} frames, status={coarse_status}): "
                    f"best Z={sweep_center_z:.3f} mm "
                    f"(off {sweep_center_z - start_z:+.2f} mm, TENG={best_entry['teng']:.1f})"
                )

            # Build fine sweep offsets centered around sweep_center_z, shifting
            # away from Z limits when clamped so sample count is preserved.
            z_offsets, truncated_low, truncated_high, shifted = (
                _build_focus_sweep_offsets(
                    start_z=sweep_center_z,
                    z_range_mm=z_range_mm,
                    z_step_mm=z_step_mm,
                    z_min=z_min,
                    z_max=z_max,
                )
            )
            if shifted:
                logger.warning(
                    f"Focus sweep shifted within Z limits [{z_min:.2f}, {z_max:.2f}] mm "
                    f"(truncated_low={truncated_low}, truncated_high={truncated_high}) -> "
                    f"{len(z_offsets)} steps: {z_offsets}"
                )

            for idx, z_off in enumerate(z_offsets):
                _check_cancelled()
                target_z = sweep_center_z + z_off
                if target_z < z_min - 1e-6 or target_z > z_max + 1e-6:
                    logger.warning(
                        f"Focus sweep skipping z_offset={z_off} mm (target_z={target_z:.3f} outside [{z_min}, {z_max}])"
                    )
                    continue

                await _move_z(target_z)
                await asyncio.sleep(0.05)

                t_info: "dict[str, float | int]" = {}
                frame = await project_and_capture_facet(
                    laserhead,
                    camera,
                    events=probe_events,
                    facet=facet,
                    measured_capture_ms=avg_capture_ms,
                    timing_out=t_info,
                )
                captures += 1
                cap_ms = int(t_info.get("capture_ms", 0))
                if cap_ms > 0:
                    avg_capture_ms = 0.5 * (avg_capture_ms + float(cap_ms))

                dots, _metrics = get_dots_ulab(
                    frame,
                    dark_frame=dark_frame,
                    pixelsize=SVGA_PIXEL_SIZE_UM,
                    min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
                )
                width_info = None
                dot_cx = None
                dot_cy = None
                if dots.shape[0] >= 1:
                    dot_cx = float(dots[0, 0])
                    dot_cy = float(dots[0, 1])
                    width_info = _measure_spot_widths_um(
                        frame,
                        dark_frame,
                        cx=dot_cx,
                        cy=dot_cy,
                        pixel_size_um=SVGA_PIXEL_SIZE_UM,
                    )
                fm_info = _compute_focus_measures(
                    frame,
                    dark_frame=dark_frame,
                    cx=dot_cx,
                    cy=dot_cy,
                    half_win=32,
                    stride=1,
                )
                del frame
                gc.collect()

                entry: "dict" = {
                    "z_offset_mm": round(target_z - start_z, 4),
                    "z_mm": round(target_z, 4),
                    "lapm": fm_info["lapm"],
                    "lapm_x": fm_info["lapm_x"],
                    "lapm_y": fm_info["lapm_y"],
                    "teng": fm_info["teng"],
                    "teng_x": fm_info["teng_x"],
                    "teng_y": fm_info["teng_y"],
                }
                if width_info is not None:
                    entry.update(width_info)
                else:
                    entry["w_x_um"] = None
                    entry["w_y_um"] = None
                    entry["peak"] = fm_info["peak"]
                    entry["saturated"] = fm_info["saturated"]
                    entry["clipped"] = False
                samples.append(entry)

                flags = []
                if entry.get("saturated"):
                    flags.append("SAT")
                if entry.get("clipped"):
                    flags.append("CLIP")
                flag_s = f" [{','.join(flags)}]" if flags else ""
                ang_s = (
                    f" ang={entry['angle_deg']:+.1f}deg"
                    if entry.get("angle_deg") is not None
                    else ""
                )
                logger.info(
                    f"Focus sweep {idx + 1}/{len(z_offsets)} Z={target_z:.3f} mm "
                    f"(off {entry['z_offset_mm']:+.2f}): wx={entry['w_x_um']} wy={entry['w_y_um']} um{ang_s} "
                    f"TENG={entry['teng']:.1f} LAPM={entry['lapm']:.3f} peak={entry['peak']}{flag_s}"
                )

                base_pct = 45 if coarse_range_mm > 0.0 else 0
                pct = base_pct + round(
                    ((idx + 1) / max(1, len(z_offsets))) * (100 - base_pct)
                )
                update_calibration_status(
                    progress_pct=pct,
                    step_current=idx + 1,
                    step_total=len(z_offsets),
                    message=f"Focus sweep {idx + 1}/{len(z_offsets)} (Z {entry['z_offset_mm']:+.2f} mm)",
                )
                if progress_callback is not None:
                    await progress_callback(pct, f"Focus sweep {idx + 1}/{len(z_offsets)}")
                await _yield_web()

        # Restore original Z height.
        await _move_z(start_z)

        valid_x = [
            (s["z_offset_mm"], s["w_x_um"])
            for s in samples
            if s.get("w_x_um") is not None and not s.get("saturated")
        ]
        valid_y = [
            (s["z_offset_mm"], s["w_y_um"])
            for s in samples
            if s.get("w_y_um") is not None and not s.get("saturated")
        ]

        fit_x = _fit_beam_waist_parabola(
            [p[0] for p in valid_x],
            [p[1] for p in valid_x],
            wavelength_nm=wavelength_nm,
        )
        fit_y = _fit_beam_waist_parabola(
            [p[0] for p in valid_y],
            [p[1] for p in valid_y],
            wavelength_nm=wavelength_nm,
        )

        # Attach fitted w(z) values and log comparison table.
        for s in samples:
            s["w_x_fit_um"] = _eval_parabola_w_um(fit_x, s["z_offset_mm"])
            s["w_y_fit_um"] = _eval_parabola_w_um(fit_y, s["z_offset_mm"])

        best_z_offset_mm = None
        if fit_x and fit_y:
            best_z_offset_mm = round(0.5 * (fit_x["best_z_mm"] + fit_y["best_z_mm"]), 4)
        elif fit_x:
            best_z_offset_mm = fit_x["best_z_mm"]
        elif fit_y:
            best_z_offset_mm = fit_y["best_z_mm"]
        elif valid_x or valid_y:
            pool = valid_x if valid_x else valid_y
            best_z_offset_mm = round(min(pool, key=lambda p: p[1])[0], 4)

        astigmatism_mm = (
            round(fit_x["best_z_mm"] - fit_y["best_z_mm"], 4)
            if (fit_x and fit_y)
            else None
        )
        saturated_count = sum(1 for s in samples if s.get("saturated"))
        clipped_count = sum(1 for s in samples if s.get("clipped"))
        total_ms = max(0, _ticks_diff(_ticks_ms(), t_total_start))

        logger.info(
            "Focus sweep summary (Z_off | wx meas/fit | wy meas/fit | TENG | LAPM | peak | flags):"
        )
        for s in samples:
            fl = []
            if s.get("saturated"):
                fl.append("sat")
            if s.get("clipped"):
                fl.append("clip")
            logger.info(
                f"  {s['z_offset_mm']:+6.2f} mm | "
                f"{s.get('w_x_um')} / {s.get('w_x_fit_um')} um | "
                f"{s.get('w_y_um')} / {s.get('w_y_fit_um')} um | "
                f"{s.get('teng', 0):.0f} | {s.get('lapm', 0):.3f} | "
                f"peak={s.get('peak')} | {','.join(fl) or '-'}"
            )
        if fit_x:
            logger.info(
                f"  Fit X: z0={fit_x['best_z_mm']:+.3f} mm, w0={fit_x['min_w_um']:.1f} um, "
                f"zR={fit_x['rayleigh_mm']:.3f} mm, div={fit_x['divergence_mrad']:.1f} mrad, "
                f"M2~{fit_x['m2']}, R2={fit_x['r2']:.4f}, RMSE={fit_x['rmse_um']:.2f} um"
            )
        if fit_y:
            logger.info(
                f"  Fit Y: z0={fit_y['best_z_mm']:+.3f} mm, w0={fit_y['min_w_um']:.1f} um, "
                f"zR={fit_y['rayleigh_mm']:.3f} mm, div={fit_y['divergence_mrad']:.1f} mrad, "
                f"M2~{fit_y['m2']}, R2={fit_y['r2']:.4f}, RMSE={fit_y['rmse_um']:.2f} um"
            )

        # Deconvolve dot_width_mm scan smear along whichever camera axis aligns
        # with the prism scan direction according to camera_frame.rotation_deg.
        cam_frame = CONFIG.get("calibration", {}).get("camera_frame", {})
        rot_deg = float(cam_frame.get("rotation_deg", 0.0)) % 180.0
        scan_axis_cam = "x" if (rot_deg < 45.0 or rot_deg >= 135.0) else "y"
        raw_w_x_um = float(fit_x["min_w_um"]) if fit_x else None
        raw_w_y_um = float(fit_y["min_w_um"]) if fit_y else None
        w_box_um = round((2.0 / math.sqrt(3.0)) * float(dot_width_mm) * 1000.0, 2)
        beam_w_x_um = raw_w_x_um
        beam_w_y_um = raw_w_y_um
        if scan_axis_cam == "x" and raw_w_x_um is not None:
            beam_w_x_um, w_box_um = deconvolve_dot_smear_um(raw_w_x_um, dot_width_mm)
        elif scan_axis_cam == "y" and raw_w_y_um is not None:
            beam_w_y_um, w_box_um = deconvolve_dot_smear_um(raw_w_y_um, dot_width_mm)

        deconvolved_spot = {
            "scan_axis_cam": scan_axis_cam,
            "dot_width_mm": round(float(dot_width_mm), 4),
            "w_box_um": w_box_um,
            "raw_w_x_um": raw_w_x_um,
            "raw_w_y_um": raw_w_y_um,
            "beam_w_x_um": beam_w_x_um,
            "beam_w_y_um": beam_w_y_um,
        }

        if fit_x or fit_y:
            beam_cfg = CONFIG.setdefault("calibration", {}).setdefault("beam", {})
            # Map camera axes -> machine scan (x) / step (y) axes.
            if scan_axis_cam == "x":
                spot_scan_um = beam_w_x_um if beam_w_x_um is not None else raw_w_x_um
                spot_step_um = beam_w_y_um if beam_w_y_um is not None else raw_w_y_um
                raw_scan_um, raw_step_um = raw_w_x_um, raw_w_y_um
            else:
                spot_scan_um = beam_w_y_um if beam_w_y_um is not None else raw_w_y_um
                spot_step_um = beam_w_x_um if beam_w_x_um is not None else raw_w_x_um
                raw_scan_um, raw_step_um = raw_w_y_um, raw_w_x_um
            if spot_scan_um is not None:
                beam_cfg["spot_x_mm"] = round(spot_scan_um / 1000.0, 4)
            if spot_step_um is not None:
                beam_cfg["spot_y_mm"] = round(spot_step_um / 1000.0, 4)
            beam_cfg["raw_spot_x_mm"] = (
                round(raw_scan_um / 1000.0, 4) if raw_scan_um is not None else None
            )
            beam_cfg["raw_spot_y_mm"] = (
                round(raw_step_um / 1000.0, 4) if raw_step_um is not None else None
            )
            beam_cfg["dot_width_mm"] = round(float(dot_width_mm), 4)
            beam_cfg["astigmatism_mm"] = (
                astigmatism_mm if astigmatism_mm is not None else 0.0
            )
            angles = [
                float(s["angle_deg"])
                for s in samples
                if s.get("angle_deg") is not None and not s.get("saturated")
            ]
            beam_cfg["angle_deg"] = (
                round(sum(angles) / len(angles), 2) if angles else 0.0
            )
            beam_cfg["calibrated"] = True
            update_config()

        result = {
            "status": "success",
            "facet": facet,
            "start_z_mm": round(start_z, 4),
            "best_z_offset_mm": best_z_offset_mm,
            "best_z_mm": (
                round(start_z + best_z_offset_mm, 4)
                if best_z_offset_mm is not None
                else None
            ),
            "astigmatism_mm": astigmatism_mm,
            "fit_x": fit_x,
            "fit_y": fit_y,
            "deconvolved_spot": deconvolved_spot,
            "saturated_count": saturated_count,
            "clipped_count": clipped_count,
            "truncated_low": truncated_low,
            "truncated_high": truncated_high,
            "shifted": shifted,
            "wavelength_nm": wavelength_nm,
            "coarse_status": coarse_status,
            "coarse_range_mm": coarse_range_mm,
            "coarse_center_z_mm": round(sweep_center_z, 4),
            "coarse_samples": coarse_samples,
            "samples": samples,
            "timing": {
                "total_ms": total_ms,
                "captures": captures,
                "avg_capture_ms": round(avg_capture_ms, 1),
            },
        }
        msg = _format_focus_sweep_message(result)
        result["message"] = msg
        if owned_status:
            finish_calibration_status("done", msg)
        return result
    except CalibrationCancelled as exc:
        try:
            await _move_z(start_z)
        except Exception:  # noqa: BLE001, S110
            pass
        if owned_status:
            finish_calibration_status("cancelled", str(exc))
        raise
    except Exception as exc:
        try:
            await _move_z(start_z)
        except Exception:  # noqa: BLE001, S110
            pass
        if owned_status:
            finish_calibration_status("error", str(exc))
        raise
    finally:
        await _stop_scanhead(laserhead)
        laserhead.enable_steppers = prev_steppers


async def run_scan_visibility(
    laserhead,
    camera,
    facet: int = 0,
    step: int = 20,
    fast: bool = True,
    progress_callback=None,
):
    """Scan scanline coordinates to locate sensor FOV bounds (coarse+binary when fast=True)."""
    _params, curve, scan_len = _get_optical_context(laserhead)
    step = max(1, step)
    use_fast = fast and step >= 10 and scan_len > step * 4

    owned_status = _begin_calibration_scope(
        "scan_visibility", f"Scanning visibility (facet F{facet + 1})..."
    )
    t_total_start = _ticks_ms()
    captures = 0
    avg_capture_ms = 0.0

    try:
        laserhead.enable_steppers = True
        await _disable_preview_if_active(laserhead)
        await _start_scanhead_sync(laserhead)

        with camera.analysis_mode(
            frame_size=FrameSize.SVGA, pixel_format=PixelFormat.GRAYSCALE
        ):
            _check_cancelled()
            # 1. Dark Frame Capture (laser OFF, do not force hardware override pin ON)
            _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)
            await laserhead.enable_comp(laser0=False, laser1=False, polygon=False)
            await asyncio.sleep(0.05)
            dark_frame, dark_ms = _capture_dark_frame(camera)
            avg_capture_ms = float(dark_ms)
            logger.info(f"Scan Visibility dark frame captured in {dark_ms} ms")
            await _yield_web()

            bounds, captures, _cap_sum, avg_capture_ms = (
                await _probe_visibility_in_session(
                    laserhead=laserhead,
                    camera=camera,
                    curve=curve,
                    scan_len=scan_len,
                    dark_frame=dark_frame,
                    avg_capture_ms=avg_capture_ms,
                    facet=facet,
                    step=step,
                    fast=fast,
                    progress_base=0,
                    progress_span=100,
                    progress_callback=progress_callback,
                )
            )

        if bounds:
            visible_count = bounds[1] - bounds[0] + 1
            percentage = round((visible_count / scan_len) * 100, 1)
        else:
            visible_count = 0
            percentage = 0.0

        if "calibration" not in CONFIG:
            CONFIG["calibration"] = {}
        CONFIG["calibration"]["visible_pixels"] = bounds
        update_config()

        total_ms = max(0, _ticks_diff(_ticks_ms(), t_total_start))
        timing = {
            "total_ms": total_ms,
            "captures": captures,
            "avg_capture_ms": round(avg_capture_ms, 1),
        }
        msg = (
            f"Visible px {bounds[0]}..{bounds[1]} ({percentage}%, {captures} frames in {total_ms / 1000.0:.1f}s)"
            if bounds
            else f"No laser signal in FOV ({captures} frames in {total_ms / 1000.0:.1f}s)"
        )
        if owned_status:
            finish_calibration_status("done", msg)

        logger.info(
            f"Scan Visibility complete: visible_pixels={bounds} "
            f"({visible_count}/{scan_len} px, {percentage}%), timing={timing}"
        )

        return {
            "status": "success",
            "facet": facet,
            "step": step,
            "fast": use_fast,
            "scanline_length": scan_len,
            "visible_pixels": bounds,
            "count": visible_count,
            "percentage": percentage,
            "timing": timing,
        }
    except CalibrationCancelled as exc:
        if owned_status:
            finish_calibration_status("cancelled", str(exc))
        raise
    except Exception as exc:
        if owned_status:
            finish_calibration_status(
                "error", f"Scan visibility failed: {exc}", str(exc)
            )
        raise
    finally:
        await _stop_scanhead(laserhead)
        _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)


def _read_period_means(laserhead, shift: int, num_facets: int) -> "list[float]":
    raw_means = getattr(laserhead, "cur_facet_means", None)
    if raw_means and len(raw_means) == num_facets:
        return [float(m) for m in (raw_means[shift:] + raw_means[:shift])]
    return [5.0] * num_facets


def _resolve_directed_angle(
    raw_dots, anchor_xy: "tuple[float, float] | None", reg_angle_deg: float
) -> float:
    """Resolve 180-degree regression ambiguity using a single low-u anchor dot."""
    if anchor_xy is None or not raw_dots or raw_dots[0].shape[0] < 2:
        return reg_angle_deg
    f0 = raw_dots[0]
    n = f0.shape[0]
    mx = sum(float(f0[k, 0]) for k in range(n)) / n
    my = sum(float(f0[k, 1]) for k in range(n)) / n
    vx = mx - anchor_xy[0]
    vy = my - anchor_xy[1]
    if math.sqrt(vx * vx + vy * vy) < 20.0:
        return reg_angle_deg
    rad = math.radians(reg_angle_deg)
    if (vx * math.cos(rad) + vy * math.sin(rad)) < 0.0:
        return reg_angle_deg - 180.0 if reg_angle_deg > 0.0 else reg_angle_deg + 180.0
    return reg_angle_deg


async def _measure_scan_dir_anchor(
    laserhead, camera, curve, centers: "list[float]", dark_frame, avg_capture_ms: float
) -> "tuple[tuple[float, float] | None, int]":
    """Project one dot near low-u start to resolve scan vector orientation (+180 deg vs 0)."""
    u_probe = centers[1] if len(centers) >= 3 else centers[0]
    probe_events = make_tick_dot_events([u_probe], dot_width_mm=0.02, curve=curve)
    t_info: "dict[str, float | int]" = {}
    frame = await project_and_capture_facet(
        laserhead,
        camera,
        events=probe_events,
        facet=0,
        measured_capture_ms=avg_capture_ms,
        timing_out=t_info,
    )
    dots, _metrics = get_dots_ulab(
        frame,
        dark_frame=dark_frame,
        pixelsize=SVGA_PIXEL_SIZE_UM,
        min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
    )
    del frame
    gc.collect()
    cap_ms = int(t_info.get("capture_ms", 0))
    if dots.shape[0] >= 1:
        n = dots.shape[0]
        ax = sum(float(dots[k, 0]) for k in range(n)) / n
        ay = sum(float(dots[k, 1]) for k in range(n)) / n
        return (ax, ay), cap_ms
    return None, cap_ms


async def _measure_orth_axis_probe(
    laserhead,
    camera,
    events_1d: "list[tuple[int, int]]",
    base_dots,
    directed_angle_deg: float,
    dark_frame,
    avg_capture_ms: float,
    probe_mm: float = 0.20,
) -> "tuple[dict, int]":
    """Probe a small stage move along ``orth2lsrline`` to resolve CameraFrame handedness."""
    fallback = {
        "rotation_deg": round(float(directed_angle_deg), 4),
        "orth_sign": _get_saved_orth_sign(),
        "measured_scale_um_px": None,
        "orthogonality_deg": None,
        "calibrated": False,
    }
    if (
        not hasattr(laserhead, "gotopoint")
        or not hasattr(laserhead, "mpos")
        or base_dots is None
        or base_dots.shape[0] < 1
    ):
        return fallback, 0

    mtr = getattr(laserhead.cfg, "motor_cfg", None) or {}
    scan_axis = str(mtr.get("orth2lsrline", "x")).lower()
    axes_list = ["x", "y", "z"]
    if scan_axis not in axes_list:
        return fallback, 0
    axis_idx = axes_list.index(scan_axis)

    orig_mpos = [float(v) for v in laserhead.mpos]
    if axis_idx >= len(orig_mpos):
        return fallback, 0

    ax_cfg = CONFIG.get("motors", {}).get(scan_axis, {})
    min_limit = ax_cfg.get("min_mm", None)
    max_limit = ax_cfg.get("max_mm", None)
    step_mag = abs(float(probe_mm))

    delta = step_mag
    if max_limit is not None and (orig_mpos[axis_idx] + delta) > float(max_limit):
        delta = -step_mag
    if min_limit is not None and (orig_mpos[axis_idx] + delta) < float(min_limit):
        delta = step_mag if max_limit is None or (orig_mpos[axis_idx] + step_mag) <= float(max_limit) else 0.0
    if abs(delta) < 1e-6:
        logger.warning("Skipping camera frame axis probe: stage too close to travel limits.")
        return fallback, 0

    target_mpos = list(orig_mpos)
    target_mpos[axis_idx] = orig_mpos[axis_idx] + delta
    prev_steppers = bool(getattr(laserhead, "enable_steppers", False))
    cap_ms = 0
    shifted_dots = None
    moved = False

    try:
        laserhead.enable_steppers = True
        await laserhead.gotopoint(
            position=target_mpos,
            absolute=True,
            workspace=False,
            check_sensors=False,
        )
        moved = True
        if hasattr(laserhead, "wait_fifo_empty"):
            await laserhead.wait_fifo_empty()

        t_info: "dict[str, float | int]" = {}
        frame = await project_and_capture_facet(
            laserhead,
            camera,
            events=events_1d,
            facet=0,
            measured_capture_ms=avg_capture_ms,
            timing_out=t_info,
            v_stage_mm=delta,
        )
        cap_ms = int(t_info.get("capture_ms", 0))
        shifted_dots, _metrics = get_dots_ulab(
            frame,
            dark_frame=dark_frame,
            pixelsize=SVGA_PIXEL_SIZE_UM,
            min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
        )
        del frame
        gc.collect()
    finally:
        _set_mock_camera(mock_v_stage_mm=0.0)
        if moved:
            try:
                await laserhead.gotopoint(
                    position=orig_mpos,
                    absolute=True,
                    workspace=False,
                    check_sensors=False,
                )
                if hasattr(laserhead, "wait_fifo_empty"):
                    await laserhead.wait_fifo_empty()
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Failed returning stage to origin after frame probe: {exc}")
        laserhead.enable_steppers = prev_steppers

    if shifted_dots is None or shifted_dots.shape[0] < 1:
        logger.warning("Camera frame axis probe detected no shifted dots; keeping fallback.")
        return fallback, cap_ms

    n_base = base_dots.shape[0]
    n_shift = shifted_dots.shape[0]
    if n_base == n_shift:
        bx_m = sum(float(base_dots[k, 0]) for k in range(n_base)) / n_base
        by_m = sum(float(base_dots[k, 1]) for k in range(n_base)) / n_base
        sx_m = sum(float(shifted_dots[k, 0]) for k in range(n_shift)) / n_shift
        sy_m = sum(float(shifted_dots[k, 1]) for k in range(n_shift)) / n_shift
        dx_px = sx_m - bx_m
        dy_px = sy_m - by_m
    else:
        probe_px = (abs(delta) * 1000.0) / SVGA_PIXEL_SIZE_UM
        max_match_px = max(probe_px * 2.5, 120.0)
        dx_list: "list[float]" = []
        dy_list: "list[float]" = []
        for kb in range(n_base):
            bx = float(base_dots[kb, 0])
            by = float(base_dots[kb, 1])
            best_d = max_match_px + 1.0
            best_dx = 0.0
            best_dy = 0.0
            for ks in range(n_shift):
                ddx = float(shifted_dots[ks, 0]) - bx
                ddy = float(shifted_dots[ks, 1]) - by
                dist = math.sqrt(ddx * ddx + ddy * ddy)
                if dist <= max_match_px and dist < best_d:
                    best_d = dist
                    best_dx = ddx
                    best_dy = ddy
            if best_d <= max_match_px:
                dx_list.append(best_dx)
                dy_list.append(best_dy)
        if dx_list:
            dx_px = _median_list(dx_list)
            dy_px = _median_list(dy_list)
        else:
            bx_m = sum(float(base_dots[k, 0]) for k in range(n_base)) / n_base
            by_m = sum(float(base_dots[k, 1]) for k in range(n_base)) / n_base
            sx_m = sum(float(shifted_dots[k, 0]) for k in range(n_shift)) / n_shift
            sy_m = sum(float(shifted_dots[k, 1]) for k in range(n_shift)) / n_shift
            dx_px = sx_m - bx_m
            dy_px = sy_m - by_m

    if delta < 0.0:
        dx_px = -dx_px
        dy_px = -dy_px

    if math.sqrt(dx_px * dx_px + dy_px * dy_px) < 5.0:
        logger.warning("Camera frame axis probe shift < 5 px; keeping fallback.")
        return fallback, cap_ms

    rad = math.radians(float(directed_angle_deg))
    frame_info = resolve_camera_frame_from_vectors(
        (math.cos(rad), math.sin(rad)),
        (dx_px, dy_px),
        abs(delta),
    )
    logger.info(
        f"CameraFrame calibrated: rot={frame_info['rotation_deg']} deg, "
        f"orth_sign={frame_info['orth_sign']}, scale={frame_info['measured_scale_um_px']} um/px, "
        f"ortho={frame_info['orthogonality_deg']} deg"
    )
    return frame_info, cap_ms


async def run_facet_calibration(
    laserhead,
    camera,
    iterations: int = 2,
    num_dots: int = 6,
    calibrate_frame: bool = True,
    progress_callback=None,
):
    """Run multi-facet 1D dot calibration and persist facet offsets to config."""
    _params, curve, scan_len = _get_optical_context(laserhead)
    num_facets = int(laserhead.cfg.laser_timing["facets"])
    bounds = CONFIG["calibration"]["visible_pixels"]
    u_min, u_max = _bounds_to_u_range(bounds, scan_len, curve)
    centers = make_dot_centers_mm(u_min, u_max, num_dots=num_dots, margin_mm=0.25)
    base_events = make_tick_dot_events(centers, dot_width_mm=0.02, curve=curve)

    all_iter_results = []
    total_captures = max(1, iterations * num_facets)
    done_captures = 0
    capture_ms_sum = 0
    avg_capture_ms = 0.0
    t_total_start = _ticks_ms()
    owned_status = _begin_calibration_scope(
        "calibrate", "Starting multi-facet 1D calibration..."
    )
    camera_frame = _get_saved_camera_frame()
    orth_sign = int(camera_frame["orth_sign"])

    try:
        laserhead.enable_steppers = True
        await _disable_preview_if_active(laserhead)
        await _start_scanhead_sync(laserhead)

        with camera.analysis_mode(
            frame_size=FrameSize.SVGA, pixel_format=PixelFormat.GRAYSCALE
        ):
            _check_cancelled()
            _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)
            await laserhead.enable_comp(laser0=False, laser1=False, polygon=False)
            await asyncio.sleep(0.05)
            dark_frame, dark_ms = _capture_dark_frame(camera)
            avg_capture_ms = float(dark_ms)
            anchor_xy, probe_ms = await _measure_scan_dir_anchor(
                laserhead, camera, curve, centers, dark_frame, avg_capture_ms
            )
            if probe_ms > 0:
                avg_capture_ms = float(probe_ms)

            for it_idx in range(iterations):
                raw_dots = []
                spot_metrics = []
                for facet in range(num_facets):
                    _check_cancelled()
                    t_info: "dict[str, float | int]" = {}
                    frame = await project_and_capture_facet(
                        laserhead,
                        camera,
                        events=base_events,
                        facet=facet,
                        measured_capture_ms=avg_capture_ms,
                        timing_out=t_info,
                    )
                    dots, metrics = get_dots_ulab(
                        frame,
                        dark_frame=dark_frame,
                        pixelsize=SVGA_PIXEL_SIZE_UM,
                        min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
                    )
                    del frame
                    gc.collect()
                    if dots.shape[0] < 2:
                        raise ValueError(
                            f"Facet {facet}: insufficient calibration dots detected ({dots.shape[0]})."
                        )
                    raw_dots.append(dots)
                    spot_metrics.append(metrics)

                    done_captures += 1
                    cap_ms = int(t_info.get("capture_ms", 0))
                    capture_ms_sum += cap_ms
                    avg_capture_ms = capture_ms_sum / done_captures
                    pct = int((done_captures / total_captures) * 100)
                    update_calibration_status(
                        phase="capture_1d",
                        progress_pct=pct,
                        step_current=done_captures,
                        step_total=total_captures,
                        last_capture_ms=cap_ms,
                        avg_capture_ms=round(avg_capture_ms, 1),
                        message=(
                            f"1D iter {it_idx + 1}/{iterations} F{facet + 1} "
                            f"({cap_ms} ms/frame)"
                        ),
                    )
                    if progress_callback:
                        await progress_callback(pct, facet)

                reg_angle = _median_list([compute_angle_ulab(d) for d in raw_dots])
                directed_angle = _resolve_directed_angle(raw_dots, anchor_xy, reg_angle)
                if it_idx == 0 and calibrate_frame:
                    camera_frame, axis_ms = await _measure_orth_axis_probe(
                        laserhead,
                        camera,
                        base_events,
                        raw_dots[0],
                        directed_angle,
                        dark_frame,
                        avg_capture_ms,
                    )
                    orth_sign = int(camera_frame["orth_sign"])
                    if axis_ms > 0:
                        capture_ms_sum += axis_ms
                res = summarize_facet_dots_ulab(
                    raw_dots,
                    spot_metrics,
                    pixelsize=SVGA_PIXEL_SIZE_UM,
                    compute_rotation=False,
                    rotation_angle_deg=directed_angle,
                    orth_sign=orth_sign,
                )
                all_iter_results.append(res)
                logger.info(
                    f"1D calibration iter {it_idx + 1}/{iterations}: "
                    f"angle={res['0']['global_angle_deg']} deg, orth_sign={orth_sign}, "
                    f"avg_cap={avg_capture_ms:.1f} ms"
                )
                gc.collect()

        shift = await laserhead.remap(0)
        period_means = _read_period_means(laserhead, shift, num_facets)

        facets_cfg = {}
        for facet in range(num_facets):
            f_key = str(facet)
            scan_vals = [float(r[f_key]["Scan_shift_um"]) for r in all_iter_results]
            orth_vals = [float(r[f_key]["Orth_shift_um"]) for r in all_iter_results]
            spot_vals = [float(r[f_key]["mean_spot_size_um"]) for r in all_iter_results]
            ecc_vals = [float(r[f_key]["mean_eccentricity"]) for r in all_iter_results]
            rot_vals = [float(r[f_key]["global_angle_deg"]) for r in all_iter_results]

            scan_mean = sum(scan_vals) / len(scan_vals)
            orth_mean = sum(orth_vals) / len(orth_vals)
            scan_std = (
                math.sqrt(sum((v - scan_mean) ** 2 for v in scan_vals) / len(scan_vals))
                if len(scan_vals) > 1
                else 0.0
            )
            orth_std = (
                math.sqrt(sum((v - orth_mean) ** 2 for v in orth_vals) / len(orth_vals))
                if len(orth_vals) > 1
                else 0.0
            )
            facets_cfg[f_key] = {
                "scan": round(scan_mean / 1000.0, 6),
                "orth": round(orth_mean / 1000.0, 6),
                "scan_mean_um": round(scan_mean, 2),
                "scan_std_um": round(scan_std, 2),
                "orth_mean_um": round(orth_mean, 2),
                "orth_std_um": round(orth_std, 2),
                "spot_size_um": round(sum(spot_vals) / len(spot_vals), 2),
                "eccentricity": round(sum(ecc_vals) / len(ecc_vals), 3),
                "rotation_deg": round(sum(rot_vals) / len(rot_vals), 4),
                "period_ms": round(float(period_means[facet]), 4),
            }

        if "calibration" not in CONFIG:
            CONFIG["calibration"] = {}
        CONFIG["calibration"]["facets"] = facets_cfg
        CONFIG["calibration"]["camera_frame"] = camera_frame
        CONFIG["calibration"]["apply_correction"] = True
        _set_mock_camera(
            mock_calibrated_facets=facets_cfg,
            mock_apply_correction=True,
        )
        update_config()

        total_ms = max(0, _ticks_diff(_ticks_ms(), t_total_start))
        timing = {
            "total_ms": total_ms,
            "captures": done_captures,
            "avg_capture_ms": round(avg_capture_ms, 1),
        }
        if owned_status:
            finish_calibration_status(
                "done",
                f"Facet calibration saved ({done_captures} frames in {total_ms / 1000.0:.1f}s)",
            )

        return {
            "status": "success",
            "iterations": iterations,
            "camera_frame": camera_frame,
            "facets": facets_cfg,
            "timing": timing,
        }
    except CalibrationCancelled as exc:
        if owned_status:
            finish_calibration_status("cancelled", str(exc))
        raise
    except Exception as exc:
        if owned_status:
            finish_calibration_status(
                "error", f"Facet calibration failed: {exc}", str(exc)
            )
        raise
    finally:
        await _stop_scanhead(laserhead)
        _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)


async def run_pattern_error(
    laserhead,
    camera,
    num_dots: int = 6,
    calibrate_first: bool = True,
    exposures_2d: int = 2,
    verify_before_2d: bool = False,
    slicer: str = "analytical",
    full: bool = False,
    calibrate_frame: "bool | None" = None,
    progress_callback=None,
):
    """Execute closed-loop 2D Verified Calibration with adaptive capture timing.

    Modes:
    - ``full=True``: Fresh end-to-end calibration from scratch (``Scan Visibility`` ->
      ``Camera Frame (+0.20 mm X-probe)`` -> ``1D Facet Calibration`` -> ``2D Verify``).
    - ``verify_before_2d=False`` (fast default, ~22 captures): measures the
      uncorrected baseline in a 4-capture 1D pass across all facets and runs the
      full 2D ``VirtualStackerUlab`` pass on the corrected pattern.
    - ``verify_before_2d=True`` (full 2D Before+After comparison): also stacks a
      2D uncorrected pass for Before errors.
    - ``slicer="analytical"`` uses ``slice_dot_grid_events``; ``slicer="vector_core"``
      slices dot polygons through the C99 ``_vector_core`` SPI kernel.
    """
    if slicer not in ("analytical", "vector_core"):
        raise ValueError(f"Unsupported calibration slicer: {slicer}")

    if full:
        calibrate_first = True
        do_frame_calib = True
    else:
        do_frame_calib = (
            calibrate_first if calibrate_frame is None else calibrate_frame
        )

    params, curve, scan_len = _get_optical_context(laserhead)
    num_facets = int(laserhead.cfg.laser_timing["facets"])
    steps_mm = _get_orth_steps_mm(laserhead)
    exposures_2d = max(1, exposures_2d)
    dot_diameter_mm = 0.08
    bounds = CONFIG["calibration"]["visible_pixels"]
    u_min, u_max = _bounds_to_u_range(bounds, scan_len, curve)

    owned_status = _begin_calibration_scope(
        "pattern_error",
        (
            "Starting full calibration (visibility + frame + 2D)..."
            if full
            else f"Starting 2D calibration ({slicer}, exp={exposures_2d})..."
        ),
    )
    t_total_start = _ticks_ms()
    captures = 0
    capture_ms_sum = 0
    avg_capture_ms = 0.0
    camera_frame = _get_saved_camera_frame()
    orth_sign = int(camera_frame["orth_sign"])

    try:
        laserhead.enable_steppers = True
        await _disable_preview_if_active(laserhead)
        await _start_scanhead_sync(laserhead)

        with camera.analysis_mode(
            frame_size=FrameSize.SVGA, pixel_format=PixelFormat.GRAYSCALE
        ):
            _check_cancelled()
            # 1. Dark Frame
            _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)
            await laserhead.enable_comp(laser0=False, laser1=False, polygon=False)
            await asyncio.sleep(0.05)
            dark_frame, dark_ms = _capture_dark_frame(camera)
            avg_capture_ms = float(dark_ms)
            logger.info(
                f"Pattern Error started: dark={dark_ms} ms, slicer={slicer}, "
                f"exposures_2d={exposures_2d}, verify_before_2d={verify_before_2d}, "
                f"full={full}, do_frame_calib={do_frame_calib}"
            )
            await _yield_web()

            if full:
                bounds, vis_caps, vis_sum, avg_capture_ms = (
                    await _probe_visibility_in_session(
                        laserhead=laserhead,
                        camera=camera,
                        curve=curve,
                        scan_len=scan_len,
                        dark_frame=dark_frame,
                        avg_capture_ms=avg_capture_ms,
                        facet=0,
                        step=20,
                        fast=True,
                        progress_base=0,
                        progress_span=20,
                        progress_callback=progress_callback,
                    )
                )
                captures += vis_caps
                capture_ms_sum += vis_sum
                if "calibration" not in CONFIG:
                    CONFIG["calibration"] = {}
                CONFIG["calibration"]["visible_pixels"] = bounds
                if not bounds:
                    raise ValueError(
                        "No laser signal detected in camera FOV — align the laser on the camera first."
                    )
                u_min, u_max = _bounds_to_u_range(bounds, scan_len, curve)

            shift = await laserhead.remap(0)
            period_means = _read_period_means(laserhead, shift, num_facets)
            facets_cfg = dict(CONFIG["calibration"].get("facets") or {})

            async def _capture_1d_baseline(
                phase_name: str, progress_base: int, progress_span: int
            ) -> tuple:
                nonlocal captures, capture_ms_sum, avg_capture_ms
                centers_1d = make_dot_centers_mm(
                    u_min, u_max, num_dots=num_dots, margin_mm=0.25
                )
                events_1d = make_tick_dot_events(
                    centers_1d, dot_width_mm=0.02, curve=curve
                )
                raw_dots = []
                spot_metrics = []
                for facet in range(num_facets):
                    _check_cancelled()
                    t_info: "dict[str, float | int]" = {}
                    frame = await project_and_capture_facet(
                        laserhead,
                        camera,
                        events=events_1d,
                        facet=facet,
                        measured_capture_ms=avg_capture_ms,
                        timing_out=t_info,
                    )
                    dots, metrics = get_dots_ulab(
                        frame,
                        dark_frame=dark_frame,
                        pixelsize=SVGA_PIXEL_SIZE_UM,
                        min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
                    )
                    del frame
                    gc.collect()
                    if dots.shape[0] < 2:
                        raise ValueError(
                            f"Facet {facet}: insufficient calibration dots detected ({dots.shape[0]})."
                        )
                    raw_dots.append(dots)
                    spot_metrics.append(metrics)

                    cap_ms = int(t_info.get("capture_ms", 0))
                    captures += 1
                    capture_ms_sum += cap_ms
                    avg_capture_ms = capture_ms_sum / captures
                    pct = progress_base + int(
                        ((facet + 1) / num_facets) * progress_span
                    )
                    update_calibration_status(
                        phase=phase_name,
                        progress_pct=pct,
                        step_current=facet + 1,
                        step_total=num_facets,
                        last_capture_ms=cap_ms,
                        avg_capture_ms=round(avg_capture_ms, 1),
                        message=f"1D baseline F{facet + 1}/{num_facets} ({cap_ms} ms/frame)",
                    )
                    if progress_callback:
                        await progress_callback(pct, facet)

                anchor_xy, probe_ms = await _measure_scan_dir_anchor(
                    laserhead, camera, curve, centers_1d, dark_frame, avg_capture_ms
                )
                captures += 1
                capture_ms_sum += probe_ms
                avg_capture_ms = capture_ms_sum / captures
                reg_angle = _median_list([compute_angle_ulab(d) for d in raw_dots])
                directed_angle = _resolve_directed_angle(raw_dots, anchor_xy, reg_angle)
                logger.info(
                    f"1D baseline scan angle: {directed_angle:.2f} deg "
                    f"(reg={reg_angle:.2f} deg, anchor={anchor_xy})"
                )

                return raw_dots, spot_metrics, directed_angle, events_1d

            def _slice_2d(offsets_mm: "dict[int, tuple[float, float]]") -> dict:
                if slicer == "vector_core":
                    return slice_dot_grid_vector_core(
                        u_min_mm=u_min,
                        u_max_mm=u_max,
                        params=params,
                        num_dots_x=num_dots,
                        num_dots_y=1,
                        dot_diameter_mm=dot_diameter_mm,
                        line_spacing_um=10.0 / float(exposures_2d),
                        steps_mm=steps_mm,
                        facet_offsets_mm=offsets_mm,
                    )
                return slice_dot_grid_events(
                    u_min_mm=u_min,
                    u_max_mm=u_max,
                    params=params,
                    num_dots_x=num_dots,
                    num_dots_y=1,
                    dot_diameter_mm=dot_diameter_mm,
                    line_spacing_um=10.0 / float(exposures_2d),
                    steps_mm=steps_mm,
                    facet_offsets_mm=offsets_mm,
                )

            async def _run_2d_pass(
                offsets_mm: "dict[int, tuple[float, float]]",
                phase_name: str,
                progress_base: int,
                progress_span: int,
            ) -> dict:
                nonlocal captures, capture_ms_sum, avg_capture_ms
                plan = _slice_2d(offsets_mm)
                total_rows = plan["total_rows"]
                active_rows = plan["rows"]
                gc.collect()
                await _yield_web()
                # Reuse one single stacker buffer across facets (75% less peak heap)
                stacker = VirtualStackerUlab(
                    expected_total_steps=total_rows,
                    line_spacing_um=10.0 / float(exposures_2d),
                    px_size_um=SVGA_PIXEL_SIZE_UM,
                    steps_mm=steps_mm,
                    rotation_angle_deg=global_angle,
                    frame_shape=dark_frame.shape if dark_frame is not None else None,
                    orth_sign=orth_sign,
                )
                rows_by_facet = [
                    [item for item in active_rows if item[1] == f]
                    for f in range(num_facets)
                ]
                n_active = max(1, len(active_rows))
                done_rows = 0
                raw_dots = []
                spot_metrics = []
                try:
                    for facet in range(num_facets):
                        stacker.reset()
                        for row_idx, _f, events in rows_by_facet[facet]:
                            _check_cancelled()
                            t_info: "dict[str, float | int]" = {}
                            frame = await project_and_capture_facet(
                                laserhead,
                                camera,
                                events=events,
                                facet=facet,
                                measured_capture_ms=avg_capture_ms,
                                timing_out=t_info,
                            )
                            stacker.add_exposure(
                                frame, num_steps=row_idx, dark_frame=dark_frame
                            )
                            cap_ms = int(t_info.get("capture_ms", 0))
                            captures += 1
                            capture_ms_sum += cap_ms
                            avg_capture_ms = capture_ms_sum / captures
                            del frame
                            gc.collect()

                            done_rows += 1
                            pct = progress_base + int(
                                (done_rows / n_active) * progress_span
                            )
                            update_calibration_status(
                                phase=phase_name,
                                progress_pct=pct,
                                step_current=done_rows,
                                step_total=len(active_rows),
                                last_capture_ms=cap_ms,
                                avg_capture_ms=round(avg_capture_ms, 1),
                                message=(
                                    f"2D {phase_name} row {done_rows}/{len(active_rows)} "
                                    f"F{facet + 1} ({cap_ms} ms/frame)"
                                ),
                            )
                            if progress_callback:
                                await progress_callback(pct, facet)

                        stacked_frame = stacker.get_result()
                        if stacked_frame is None:
                            raise ValueError(f"Facet {facet}: no 2D rows captured.")
                        dots, metrics = get_dots_ulab(
                            stacked_frame,
                            dark_frame=None,
                            pixelsize=SVGA_PIXEL_SIZE_UM,
                            min_diameter_um=CALIBRATION_MIN_DIAMETER_UM,
                            max_diameter_um=320.0,
                        )
                        if dots.shape[0] < 2:
                            raise ValueError(
                                f"Facet {facet}: insufficient calibration dots detected ({dots.shape[0]})."
                            )
                        raw_dots.append(dots)
                        spot_metrics.append(metrics)
                        await _yield_web()
                finally:
                    del stacker
                    gc.collect()

                return summarize_facet_dots_ulab(
                    raw_dots,
                    spot_metrics,
                    pixelsize=SVGA_PIXEL_SIZE_UM,
                    compute_rotation=False,
                    rotation_angle_deg=global_angle,
                    orth_sign=orth_sign,
                )

            need_1d_calib = calibrate_first or len(facets_cfg) < num_facets
            if not verify_before_2d:
                # Fast path: single 1D uncorrected pass -> CameraFrame probe -> Before baseline (+ calibration),
                # then full 2D VirtualStackerUlab verification on the corrected pattern.
                b1d_base = 20 if full else 0
                b1d_span = 15 if full else 25
                raw_1d, metrics_1d, directed_angle, events_1d = await _capture_1d_baseline(
                    "baseline_1d", progress_base=b1d_base, progress_span=b1d_span
                )
                if do_frame_calib:
                    update_calibration_status(
                        phase="camera_frame",
                        progress_pct=b1d_base + b1d_span,
                        message="Measuring camera coordinate frame (+0.20 mm X probe)...",
                    )
                    camera_frame, axis_ms = await _measure_orth_axis_probe(
                        laserhead,
                        camera,
                        events_1d,
                        raw_1d[0],
                        directed_angle,
                        dark_frame,
                        avg_capture_ms,
                    )
                    orth_sign = int(camera_frame["orth_sign"])
                    if axis_ms > 0:
                        captures += 1
                        capture_ms_sum += axis_ms
                        avg_capture_ms = capture_ms_sum / captures
                res_1d = summarize_facet_dots_ulab(
                    raw_1d,
                    metrics_1d,
                    pixelsize=SVGA_PIXEL_SIZE_UM,
                    compute_rotation=False,
                    rotation_angle_deg=directed_angle,
                    orth_sign=orth_sign,
                )
                before_res = res_1d
                if need_1d_calib:
                    global_angle = float(res_1d["0"]["global_angle_deg"])
                    facets_cfg = {}
                    for facet in range(num_facets):
                        f_key = str(facet)
                        s_um = float(res_1d[f_key]["Scan_shift_um"])
                        o_um = float(res_1d[f_key]["Orth_shift_um"])
                        facets_cfg[f_key] = {
                            "scan": round(s_um / 1000.0, 6),
                            "orth": round(o_um / 1000.0, 6),
                            "scan_mean_um": round(s_um, 2),
                            "scan_std_um": 0.0,
                            "orth_mean_um": round(o_um, 2),
                            "orth_std_um": 0.0,
                            "spot_size_um": res_1d[f_key]["mean_spot_size_um"],
                            "eccentricity": res_1d[f_key]["mean_eccentricity"],
                            "rotation_deg": global_angle,
                            "period_ms": round(float(period_means[facet]), 4),
                        }
                else:
                    rot_angles = [
                        float(facets_cfg[str(f)].get("rotation_deg", 0.0))
                        for f in range(num_facets)
                        if str(f) in facets_cfg
                    ]
                    global_angle = (
                        _median_list(rot_angles)
                        if rot_angles
                        else float(res_1d["0"]["global_angle_deg"])
                    )

                corr_offsets = {
                    f: (
                        float(facets_cfg[str(f)]["scan"]),
                        float(facets_cfg[str(f)]["orth"]),
                    )
                    for f in range(num_facets)
                }
                v2d_base = b1d_base + b1d_span
                after_res = await _run_2d_pass(
                    corr_offsets,
                    phase_name="verify_2d",
                    progress_base=v2d_base,
                    progress_span=100 - v2d_base,
                )
            else:
                # Full dual-2D comparison path
                if need_1d_calib:
                    b1d_base = 20 if full else 0
                    b1d_span = 15
                    raw_1d, metrics_1d, directed_angle, events_1d = await _capture_1d_baseline(
                        "baseline_1d", progress_base=b1d_base, progress_span=b1d_span
                    )
                    if do_frame_calib:
                        update_calibration_status(
                            phase="camera_frame",
                            progress_pct=b1d_base + b1d_span,
                            message="Measuring camera coordinate frame (+0.20 mm X probe)...",
                        )
                        camera_frame, axis_ms = await _measure_orth_axis_probe(
                            laserhead,
                            camera,
                            events_1d,
                            raw_1d[0],
                            directed_angle,
                            dark_frame,
                            avg_capture_ms,
                        )
                        orth_sign = int(camera_frame["orth_sign"])
                        if axis_ms > 0:
                            captures += 1
                            capture_ms_sum += axis_ms
                            avg_capture_ms = capture_ms_sum / captures
                    res_1d = summarize_facet_dots_ulab(
                        raw_1d,
                        metrics_1d,
                        pixelsize=SVGA_PIXEL_SIZE_UM,
                        compute_rotation=False,
                        rotation_angle_deg=directed_angle,
                        orth_sign=orth_sign,
                    )
                    global_angle = float(res_1d["0"]["global_angle_deg"])
                    facets_cfg = {}
                    for facet in range(num_facets):
                        f_key = str(facet)
                        s_um = float(res_1d[f_key]["Scan_shift_um"])
                        o_um = float(res_1d[f_key]["Orth_shift_um"])
                        facets_cfg[f_key] = {
                            "scan": round(s_um / 1000.0, 6),
                            "orth": round(o_um / 1000.0, 6),
                            "scan_mean_um": round(s_um, 2),
                            "scan_std_um": 0.0,
                            "orth_mean_um": round(o_um, 2),
                            "orth_std_um": 0.0,
                            "spot_size_um": res_1d[f_key]["mean_spot_size_um"],
                            "eccentricity": res_1d[f_key]["mean_eccentricity"],
                            "rotation_deg": global_angle,
                            "period_ms": round(float(period_means[facet]), 4),
                        }
                    if full:
                        b_base, b_span, a_base, a_span = 35, 30, 65, 35
                    else:
                        b_base, b_span, a_base, a_span = 15, 40, 55, 45
                else:
                    rot_angles = [
                        float(facets_cfg[str(f)].get("rotation_deg", 0.0))
                        for f in range(num_facets)
                        if str(f) in facets_cfg
                    ]
                    global_angle = _median_list(rot_angles) if rot_angles else 0.0
                    b_base, b_span, a_base, a_span = 0, 50, 50, 50

                zero_offsets = {f: (0.0, 0.0) for f in range(num_facets)}
                before_res = await _run_2d_pass(
                    zero_offsets,
                    phase_name="before_2d",
                    progress_base=b_base,
                    progress_span=b_span,
                )

                corr_offsets = {
                    f: (
                        float(facets_cfg[str(f)]["scan"]),
                        float(facets_cfg[str(f)]["orth"]),
                    )
                    for f in range(num_facets)
                }
                after_res = await _run_2d_pass(
                    corr_offsets,
                    phase_name="after_2d",
                    progress_base=a_base,
                    progress_span=a_span,
                )

        per_facet_report = []
        before_abs_vals = []
        after_abs_vals = []

        for facet in range(num_facets):
            f_key = str(facet)
            b_scan = float(before_res[f_key]["Scan_shift_um"])
            b_orth = float(before_res[f_key]["Orth_shift_um"])
            b_tot = float(before_res[f_key]["Total_error_um"])

            a_scan = float(after_res[f_key]["Scan_shift_um"])
            a_orth = float(after_res[f_key]["Orth_shift_um"])
            a_tot = float(after_res[f_key]["Total_error_um"])

            before_abs_vals.extend([abs(b_scan), abs(b_orth)])
            after_abs_vals.extend([abs(a_scan), abs(a_orth)])

            per_facet_report.append(
                {
                    "facet": facet,
                    "before_scan_um": round(b_scan, 2),
                    "before_orth_um": round(b_orth, 2),
                    "before_total_um": round(b_tot, 2),
                    "corr_scan_um": round(float(facets_cfg[f_key]["scan_mean_um"]), 2),
                    "corr_orth_um": round(float(facets_cfg[f_key]["orth_mean_um"]), 2),
                    "after_scan_um": round(a_scan, 2),
                    "after_orth_um": round(a_orth, 2),
                    "after_total_um": round(a_tot, 2),
                    "spot_size_um": after_res[f_key]["mean_spot_size_um"],
                    "eccentricity": after_res[f_key]["mean_eccentricity"],
                    "rotation_deg": after_res[f_key]["rotation_angle_deg"],
                    "period_ms": facets_cfg[f_key]["period_ms"],
                }
            )

        max_err_before = round(max(before_abs_vals) if before_abs_vals else 0.0, 2)
        max_err_after = round(max(after_abs_vals) if after_abs_vals else 0.0, 2)
        mae_before = round(
            sum(before_abs_vals) / len(before_abs_vals) if before_abs_vals else 0.0, 2
        )
        mae_after = round(
            sum(after_abs_vals) / len(after_abs_vals) if after_abs_vals else 0.0, 2
        )

        within_tolerance = max_err_after <= CALIBRATION_TOLERANCE_UM
        improved = (
            (max_err_after < max_err_before)
            if max_err_before > CALIBRATION_TOLERANCE_UM
            else True
        )
        passed = within_tolerance and improved

        total_ms = max(0, _ticks_diff(_ticks_ms(), t_total_start))
        timing = {
            "total_ms": total_ms,
            "captures": captures,
            "avg_capture_ms": round(avg_capture_ms, 1),
        }

        report = {
            "status": "success",
            "passed": passed,
            "tolerance_um": CALIBRATION_TOLERANCE_UM,
            "max_error_before_um": max_err_before,
            "max_error_after_um": max_err_after,
            "mae_before_um": mae_before,
            "mae_after_um": mae_after,
            "slicer": slicer,
            "exposures_2d": exposures_2d,
            "verify_before_2d": verify_before_2d,
            "visible_pixels": bounds,
            "camera_frame": camera_frame,
            "timing": timing,
            "facets": per_facet_report,
        }

        if "calibration" not in CONFIG:
            CONFIG["calibration"] = {}
        CONFIG["calibration"]["facets"] = facets_cfg
        CONFIG["calibration"]["camera_frame"] = camera_frame
        CONFIG["calibration"]["last_report"] = report
        CONFIG["calibration"]["apply_correction"] = True
        _set_mock_camera(
            mock_calibrated_facets=facets_cfg,
            mock_apply_correction=True,
        )
        update_config()

        if owned_status:
            finish_calibration_status(
                "done",
                (
                    f"2D Verified ({'PASS' if passed else 'FAIL'}: "
                    f"{max_err_after} um, {captures} frames in {total_ms / 1000.0:.1f}s)"
                ),
            )

        logger.info(
            f"Verified Calibration complete: passed={passed}, slicer={slicer}, "
            f"max_before={max_err_before} um -> max_after={max_err_after} um, timing={timing}"
        )
        return report
    except CalibrationCancelled as exc:
        if owned_status:
            finish_calibration_status("cancelled", str(exc))
        raise
    except Exception as exc:
        if owned_status:
            finish_calibration_status(
                "error", f"2D calibration failed: {exc}", str(exc)
            )
        raise
    finally:
        await _stop_scanhead(laserhead)
        _set_mock_camera(mock_laser_events=None, mock_laser_pattern=None)


def update_custom_facets(
    facets_override: "dict | list | None" = None,
    apply_correction: "bool | None" = None,
) -> dict:
    """Update per-facet offsets and/or apply_correction flag."""
    facets_cfg = dict(CONFIG["calibration"]["facets"])

    if isinstance(facets_override, list):
        for item in facets_override:
            f_key = str(item["facet"])
            s_um = round(float(item["corr_scan_um"]), 2)
            o_um = round(float(item["corr_orth_um"]), 2)
            cur = dict(facets_cfg[f_key]) if f_key in facets_cfg else {"period_ms": 5.0}
            cur.update(
                {
                    "scan": round(s_um / 1000.0, 6),
                    "orth": round(o_um / 1000.0, 6),
                    "scan_mean_um": s_um,
                    "orth_mean_um": o_um,
                    "period_ms": float(cur["period_ms"]),
                }
            )
            facets_cfg[f_key] = cur
    elif isinstance(facets_override, dict):
        for f_key_raw, item in facets_override.items():
            f_key = str(f_key_raw)
            s_um = round(float(item["corr_scan_um"]), 2)
            o_um = round(float(item["corr_orth_um"]), 2)
            cur = dict(facets_cfg[f_key]) if f_key in facets_cfg else {"period_ms": 5.0}
            cur.update(
                {
                    "scan": round(s_um / 1000.0, 6),
                    "orth": round(o_um / 1000.0, 6),
                    "scan_mean_um": s_um,
                    "orth_mean_um": o_um,
                    "period_ms": float(cur["period_ms"]),
                }
            )
            facets_cfg[f_key] = cur

    CONFIG["calibration"]["facets"] = facets_cfg
    if apply_correction is not None:
        CONFIG["calibration"]["apply_correction"] = apply_correction

    last_rep = CONFIG["calibration"]["last_report"]
    if isinstance(last_rep, dict):
        for entry in last_rep["facets"]:
            f_key = str(entry["facet"])
            if f_key in facets_cfg:
                entry["corr_scan_um"] = facets_cfg[f_key]["scan_mean_um"]
                entry["corr_orth_um"] = facets_cfg[f_key]["orth_mean_um"]

    apply_flag = bool(CONFIG["calibration"]["apply_correction"])
    _set_mock_camera(
        mock_calibrated_facets=facets_cfg,
        mock_apply_correction=apply_flag,
    )
    update_config()
    return {
        "status": "success",
        "apply_correction": apply_flag,
        "facets": facets_cfg,
        "last_report": last_rep,
    }


def _build_preview_events(laserhead, num_dots: int = 6) -> "list[tuple[int, int]]":
    _params, curve, scan_len = _get_optical_context(laserhead)
    bounds = CONFIG["calibration"]["visible_pixels"]
    u_min, u_max = _bounds_to_u_range(bounds, scan_len, curve)
    centers = make_dot_centers_mm(u_min, u_max, num_dots=num_dots, margin_mm=0.25)
    scan_offset_mm = 0.0
    facets_cfg = CONFIG["calibration"].get("facets") or {}
    apply_corr = bool(CONFIG["calibration"].get("apply_correction"))
    if _preview_facet is not None and apply_corr and str(_preview_facet) in facets_cfg:
        scan_offset_mm = float(facets_cfg[str(_preview_facet)]["scan"])
    return make_tick_dot_events(
        centers, dot_width_mm=0.02, curve=curve, scan_offset_mm=scan_offset_mm
    )


def set_bounds_preview(
    laserhead,
    enabled: "bool | None" = None,
    facet: "int | str | None" = "keep",
    num_dots: int = 6,
) -> bool:
    """Toggle or set 'Preview Dots' projecting dots on 1 or all facets."""
    global _bounds_active, _preview_facet

    if enabled is None:
        _bounds_active = not _bounds_active
    else:
        _bounds_active = enabled

    if facet != "keep":
        if facet is None or facet == "all" or facet == -1 or facet == "-1":
            _preview_facet = None
        else:
            _preview_facet = int(facet)

    bounds = CONFIG["calibration"]["visible_pixels"]

    if _bounds_active:
        events = _build_preview_events(laserhead, num_dots=num_dots)
        _set_mock_camera(
            mock_laser_events=events,
            mock_laser_pattern=None,
            mock_preview_facet=_preview_facet,
        )
        facet_label = (
            f"facet {_preview_facet}" if _preview_facet is not None else "all facets"
        )
        logger.info(
            f"Preview Dots ENABLED ({num_dots} dots on {facet_label}, bounds={bounds})"
        )
    else:
        _set_mock_camera(
            mock_laser_events=None,
            mock_laser_pattern=None,
            mock_preview_facet=None,
        )
        logger.info("Preview Dots DISABLED")

    return _bounds_active


def is_bounds_active() -> bool:
    """Return whether dot preview is currently active."""
    return _bounds_active


def get_preview_facet() -> "int | None":
    """Return currently selected preview facet (0..3 or None for all facets)."""
    return _preview_facet


async def capture_jpeg_with_preview(laserhead, camera):
    """Capture a JPEG snapshot projecting Preview Dots on 1 or all facets."""
    if not _bounds_active:
        return camera.capture()

    events = _build_preview_events(laserhead, num_dots=6)
    _set_mock_camera(
        mock_laser_events=events,
        mock_laser_pattern=None,
        mock_preview_facet=_preview_facet,
    )

    if constants.ESP32:
        async with _fpga_calib_lock:
            had_error = False
            try:
                await _start_scanhead_sync(laserhead)
                true_facet = (
                    await laserhead.remap(_preview_facet)
                    if _preview_facet is not None
                    else None
                )

                async def _push_preview(burst_reps: int) -> None:
                    if true_facet is not None:
                        await _send_events(
                            laserhead,
                            events,
                            steps_line=0,
                            repetitions=burst_reps,
                            facet=true_facet,
                        )
                    else:
                        await _send_events(
                            laserhead,
                            events,
                            steps_line=0,
                            repetitions=burst_reps * 4,
                            facet=None,
                        )

                reps = _calc_exposure_reps(laserhead)
                await _push_preview(reps)
                if getattr(camera, "web_fb_count", 1) >= 2:
                    # Pop pre-laser queued buffer (buf 0) + mid rolling-shutter buffer (buf 1)
                    camera.discard_frame()
                    camera.discard_frame()
                    topup_reps = _calc_exposure_reps(
                        laserhead, measured_capture_ms=650.0
                    )
                    await _push_preview(topup_reps)
                else:
                    camera.discard_frame()

                jpeg_data = camera.capture()
                await _send_events(laserhead, None)
                await laserhead.wait_fifo_empty()
                return jpeg_data
            except Exception:
                had_error = True
                raise
            finally:
                await _stop_scanhead(laserhead, flush_fifo=had_error)

    return camera.capture()
