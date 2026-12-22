import asyncio
import importlib.abc
import importlib.util
import json
from typing import Any, ClassVar

import pytest
from control.camera import camera
from control.webapp import app
from microdot.test_client import TestClient


def _json(res) -> dict[str, Any]:
    assert isinstance(res.json, dict)
    return res.json


def _body(res) -> bytes:
    assert res.body is not None
    return res.body


def test_camera_pins_loaded_from_platform_config():
    """Verify camera pins are read directly from PlatformConfig.esp32_cfg."""
    assert camera.cam_cfg["d0"] == 12
    assert camera.cam_cfg["vsync"] == 41
    assert camera.cam_cfg["href"] == 40
    assert camera.cam_cfg["xclk"] == 39
    assert camera.cam_cfg["xclk_freq"] == 10000000
    assert camera.xclk_freq == 10000000
    assert camera.cam_cfg["reset"] == 42
    assert camera.i2c_cfg["sda"] == 18
    assert camera.i2c_cfg["scl"] == 17
    assert camera.data_pins == [12, 14, 21, 13, 11, 10, 9, 8]
    assert "settings" in camera.cam_cfg
    assert isinstance(camera.settings, dict)
    assert camera.settings["exposure_ms"] in (50, 200)
    assert camera.cam is not None


def test_camera_optical_registers_enable_bpc_wpc():
    """Verify set_exposure_ms enables BPC/WPC while keeping AEC/AGC/AWB disabled."""
    camera.set_exposure_ms(camera.exposure_ms)
    cam = camera.cam
    assert cam is not None
    assert cam.exposure_ctrl is False
    assert cam.aec2 is False
    assert cam.gain_ctrl is False
    assert cam.whitebal is False
    assert cam.awb_gain is False
    assert cam.bpc is True
    assert cam.wpc is True


def test_camera_mock_capture():
    """Verify mock capture produces a valid JPEG."""
    data = camera.capture()
    assert data is not None
    assert len(data) > 0
    # Must start with JPEG Start Of Image marker (0xFFD8)
    assert data.startswith(b"\xff\xd8")
    # Must end with JPEG End Of Image marker (0xFFD9)
    assert data.endswith(b"\xff\xd9")


def test_camera_snapshot_endpoint():
    """Verify webserver /api/camera/snapshot endpoint with authorization."""

    async def run():
        client = TestClient(app)

        # Unauthorized access check (API routes return 401)
        res_unauth = await client.get("/api/camera/snapshot")
        assert res_unauth.status_code == 401

        # Authorize session
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # Authorized snapshot check
        res = await client.get("/api/camera/snapshot")
        assert res.status_code == 200
        assert res.headers.get("Content-Type") == "image/jpeg"
        body = _body(res)
        assert body.startswith(b"\xff\xd8")
        assert body.endswith(b"\xff\xd9")

    asyncio.run(run())


def test_calibration_endpoints():
    """Verify camera calibration API: save position, move to camera, alignment beam."""

    async def run():
        client = TestClient(app)

        # Authorize session
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # 1. Save camera calibration position
        res = await client.post(
            "/api/calibration/save_camera_pos",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"position": [105.5, 5.2, 12.3]}),
        )
        assert res.status_code == 200
        data = _json(res)
        assert data["calibration"]["camera_position"] == [105.5, 5.2, 12.3]

        # 2. Move to camera position
        res = await client.post("/api/calibration/move_to_camera")
        assert res.status_code == 200

        # 3. Set camera exposure in ms
        res = await client.post(
            "/api/camera/settings",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"exposure_ms": 50}),
        )
        assert res.status_code == 200
        data = _json(res)
        assert data["calibration"]["camera_exposure_ms"] == 50
        assert camera.exposure_ms == 50

    asyncio.run(run())


def test_camera_error_if_cam_is_none():
    """Verify set_exposure_ms raises RuntimeError if cam is None."""
    import pytest

    old_cam = camera.cam
    try:
        camera.cam = None
        with pytest.raises(RuntimeError, match="Camera is None"):
            camera.set_exposure_ms(100)
    finally:
        camera.cam = old_cam


def test_camera_analysis_mode_and_grayscale():
    """Verify analysis_mode temporarily switches to SVGA GRAYSCALE and restores UXGA JPEG."""
    from camera import FrameSize, PixelFormat

    assert camera.current_frame_size == FrameSize.UXGA
    assert camera.current_pixel_format == PixelFormat.JPEG

    with camera.analysis_mode(
        frame_size=FrameSize.SVGA, pixel_format=PixelFormat.GRAYSCALE
    ):
        assert camera.current_frame_size == FrameSize.SVGA
        assert camera.current_pixel_format == PixelFormat.GRAYSCALE
        arr = camera.capture_grayscale_array()
        assert arr.shape == (600, 800)
        assert arr.dtype.name in ("uint8",)

    # After exiting analysis context, camera must be restored to UXGA JPEG
    assert camera.current_frame_size == FrameSize.UXGA
    assert camera.current_pixel_format == PixelFormat.JPEG


def test_scan_visibility_and_bounds_endpoints():
    """Verify scan visibility and show_bounds API endpoints and state updates."""

    async def run():
        client = TestClient(app)

        # Authorize session
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # 1. Run scan_visibility endpoint
        res = await client.post(
            "/api/calibration/scan_visibility",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"facet": 0, "step": 20}),
        )
        assert res.status_code == 200
        data = _json(res)
        assert data["status"] == "success"
        assert "visible_pixels" in data
        bounds = data["visible_pixels"]
        assert isinstance(bounds, list) and len(bounds) == 2
        assert 0 < bounds[0] < bounds[1] < 560
        assert 30.0 < data["percentage"] < 80.0

        # 2. Toggle show_bounds ON
        res_bounds_on = await client.post(
            "/api/calibration/show_bounds",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "facet": 0}),
        )
        assert res_bounds_on.status_code == 200
        bounds_on_data = _json(res_bounds_on)
        assert bounds_on_data["bounds_active"] is True
        assert bounds_on_data["visible_pixels"] == bounds

        # 3. Snapshot while bounds are active should capture successfully
        snap_res = await client.get("/api/camera/snapshot")
        assert snap_res.status_code == 200
        assert snap_res.headers.get("Content-Type") == "image/jpeg"

        # 4. Toggle show_bounds OFF
        res_bounds_off = await client.post(
            "/api/calibration/show_bounds",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": False, "facet": 0}),
        )
        assert res_bounds_off.status_code == 200
        assert _json(res_bounds_off)["bounds_active"] is False

    asyncio.run(run())


def test_get_dots_ulab_subpixel_accuracy():
    """Verify get_dots_ulab detects sub-pixel 2D Gaussian centroids within < 0.25 px."""
    import numpy as np

    from camera import _draw_gaussian_spot_gray
    from control.calibration import get_dots_ulab

    w, h = 800, 600
    dark_buf = bytearray([15] * (w * h))
    img_buf = bytearray([15] * (w * h))

    ground_truth = [
        (110.25, 294.75),
        (220.60, 296.40),
        (335.15, 298.10),
        (450.80, 300.30),
        (565.40, 302.05),
        (680.90, 303.85),
    ]
    for cx, cy in ground_truth:
        _draw_gaussian_spot_gray(
            img_buf, w, h, cx, cy, sigma=3.2, peak=230.0, radius=10
        )

    dark_arr = np.frombuffer(dark_buf, dtype=np.uint8).reshape((h, w))
    img_arr = np.frombuffer(img_buf, dtype=np.uint8).reshape((h, w))

    dots, metrics = get_dots_ulab(img_arr, dark_frame=dark_arr, pixelsize=4.4)
    assert dots.shape == (6, 2)
    assert metrics["num_dots"] == 6
    assert metrics["mean_spot_size_um"] > 20.0
    assert 0.0 <= metrics["mean_eccentricity"] < 0.25

    for idx, (gx, gy) in enumerate(ground_truth):
        dx = abs(float(dots[idx, 0]) - gx)
        dy = abs(float(dots[idx, 1]) - gy)
        assert dx < 0.20, f"Dot {idx} X error {dx:.4f} px >= 0.20 px"
        assert dy < 0.20, f"Dot {idx} Y error {dy:.4f} px >= 0.20 px"


def test_rotation_and_facet_shifts_math():
    """Verify pure-ulab compute_angle_ulab, rotate_dots_ulab, and calculate_facet_shifts_ulab."""
    import math

    import numpy as np

    from control.calibration import (
        calculate_facet_shifts_ulab,
        compute_angle_ulab,
        rotate_dots_ulab,
    )

    true_angle = 2.35
    theta = math.radians(true_angle)
    c, s = math.cos(theta), math.sin(theta)
    px_size = 4.4

    # Zero-median facet offsets in um
    true_offsets_um = [
        (0.0, 0.0),
        (-35.0, 25.0),
        (20.0, -20.0),
        (0.0, 0.0),
    ]
    base_xs = [120.0, 240.0, 360.0, 480.0, 600.0]
    base_y = 300.0

    rect_dots_list = []
    for s_um, o_um in true_offsets_um:
        pts = []
        for bx in base_xs:
            rx = bx + (s_um / px_size)
            ry = base_y + (o_um / px_size)
            # Rotate into tilted camera sensor frame (+true_angle)
            cx = rx * c - ry * s
            cy = rx * s + ry * c
            pts.append([cx, cy])
        dots = np.array(pts, dtype=float)
        measured_angle = compute_angle_ulab(dots)
        assert abs(measured_angle - true_angle) < 1e-5
        rect = rotate_dots_ulab(dots, measured_angle)
        rect_dots_list.append(rect)

    shifts, _ref = calculate_facet_shifts_ulab(rect_dots_list, pixelsize=px_size)
    assert len(shifts) == 4
    for idx, (s_um, o_um) in enumerate(true_offsets_um):
        # Unified target - virtual_reference sign convention
        assert abs(float(shifts[str(idx)]["Scan_shift_um"]) - s_um) < 1e-2
        assert abs(float(shifts[str(idx)]["Orth_shift_um"]) - o_um) < 1e-2


def test_calibrate_and_pattern_error_endpoints():
    """Verify full on-board 2D facet calibration and Verified Calibration (pattern_error) API."""

    async def run():
        client = TestClient(app)

        # Authorize session
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # 1. Run multi-facet dot calibration
        res_cal = await client.post(
            "/api/calibration/calibrate",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"iterations": 2, "num_dots": 6}),
        )
        assert res_cal.status_code == 200
        cal_data = _json(res_cal)
        assert cal_data["status"] == "success"
        assert "facets" in cal_data
        for f_key in ("0", "1", "2", "3"):
            assert f_key in cal_data["facets"]
            assert "scan_mean_um" in cal_data["facets"][f_key]
            assert "orth_mean_um" in cal_data["facets"][f_key]
            assert "spot_size_um" in cal_data["facets"][f_key]
            assert "period_ms" in cal_data["facets"][f_key]

        # 2. Run fast Verified Calibration (pattern_error)
        res_ver = await client.post(
            "/api/calibration/pattern_error",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"num_dots": 6, "calibrate_first": True}),
        )
        assert res_ver.status_code == 200
        report = _json(res_ver)
        assert report["status"] == "success"
        assert report["passed"] is True
        assert report["exposures_2d"] == 2
        assert report["timing"]["captures"] <= 25
        assert report["max_error_before_um"] > 30.0
        assert report["max_error_after_um"] <= 30.0
        assert report["max_error_after_um"] < 10.0
        assert report["max_error_after_um"] < report["max_error_before_um"]
        assert len(report["facets"]) == 4

        # 3. Modify Facet 0 custom Scan AND Orth offsets via /api/calibration/update_facets
        #    and re-verify (calibrate_first=False) in true 2D
        custom_facets = [
            {
                "facet": f["facet"],
                "corr_scan_um": f["corr_scan_um"] + (15.0 if f["facet"] == 0 else 0.0),
                "corr_orth_um": f["corr_orth_um"] + (20.0 if f["facet"] == 0 else 0.0),
            }
            for f in report["facets"]
        ]
        res_upd = await client.post(
            "/api/calibration/update_facets",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"facets": custom_facets, "apply_correction": True}),
        )
        assert res_upd.status_code == 200
        assert _json(res_upd)["apply_correction"] is True

        res_custom = await client.post(
            "/api/calibration/pattern_error",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"num_dots": 6, "calibrate_first": False}),
        )
        assert res_custom.status_code == 200
        rep_custom = _json(res_custom)
        assert rep_custom["status"] == "success"
        assert abs(rep_custom["facets"][0]["after_scan_um"]) > 5.0
        assert abs(rep_custom["facets"][0]["after_orth_um"]) > 5.0

    asyncio.run(run())


def test_background_calibration_sse_status_and_cancel():
    """Verify non-blocking background calibration, status/SSE progress, and graceful cancel."""
    from camera import FrameSize, PixelFormat
    from control import webapp

    async def run():
        client = TestClient(app)
        await login_resp_check(client)

        # Enable Preview Dots first and confirm starting calibration disables it + locks camera snapshot
        res_prev = await client.post(
            "/api/calibration/show_bounds",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "facet": 0}),
        )
        assert res_prev.status_code == 200
        assert _json(res_prev)["bounds_active"] is True

        # 1. Start fast scan visibility in background (returns HTTP 202 immediately)
        res_scan_bg = await client.post(
            "/api/calibration/scan_visibility",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"facet": 0, "step": 20, "fast": True, "background": True}),
        )
        assert res_scan_bg.status_code == 202
        scan_bg_data = _json(res_scan_bg)
        assert scan_bg_data["status"] == "started"
        assert scan_bg_data["task"] == "scan_visibility"

        # Starting a second calibration, camera snapshot, or bounds preview concurrently must return 409 Conflict
        res_busy = await client.post(
            "/api/calibration/pattern_error",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"num_dots": 6, "calibrate_first": True}),
        )
        assert res_busy.status_code == 409

        res_snap_busy = await client.get("/api/camera/snapshot")
        assert res_snap_busy.status_code == 409

        res_bounds_busy = await client.post(
            "/api/calibration/show_bounds",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"enabled": True, "facet": 0}),
        )
        assert res_bounds_busy.status_code == 409

        if webapp._calib_bg_task is not None:
            await webapp._calib_bg_task

        from control.calibration import is_bounds_active

        assert is_bounds_active() is False

        res_status = await client.get("/api/calibration/status")
        assert res_status.status_code == 200
        st = _json(res_status)
        assert st["running"] is False
        assert st["state"] == "done"
        assert st["progress_pct"] == 100
        assert webapp.devicestate.data["calibration"]["visible_pixels"] is not None

        # 2. Start 2D pattern_error in background and cancel mid-run
        res_pat_bg = await client.post(
            "/api/calibration/pattern_error",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {"num_dots": 6, "calibrate_first": True, "background": True}
            ),
        )
        assert res_pat_bg.status_code == 202
        await asyncio.sleep(0.02)

        res_cancel = await client.post("/api/calibration/cancel")
        assert res_cancel.status_code == 200
        assert _json(res_cancel)["status"] == "cancelling"

        if webapp._calib_bg_task is not None:
            await webapp._calib_bg_task

        res_status2 = await client.get("/api/calibration/status")
        assert res_status2.status_code == 200
        st2 = _json(res_status2)
        assert st2["running"] is False
        assert st2["state"] == "cancelled"
        assert camera.current_frame_size == FrameSize.UXGA
        assert camera.current_pixel_format == PixelFormat.JPEG

    asyncio.run(run())


async def login_resp_check(client: TestClient) -> None:
    res = await client.post(
        "/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body="password=hex",
    )
    assert res.status_code in (200, 302)


def test_event_driven_print_loop_and_zero_steps(tmp_path, monkeypatch):
    """Verify BaseLaserhead 24 MHz print_loop, zero-step packets, e1_nocor repeats, and e4_cor non-repeat."""
    import struct
    import zlib

    from control import constants
    from control.laserhead.base import BaseLaserhead, _parse_job_suffix

    assert _parse_job_suffix("job_e4_fcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_lcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_flcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_cor.pat") == (4, True)
    assert _parse_job_suffix("job_e1_nocor.pat") == (1, False)
    from hexastorm import ulabext
    from hexastorm.config import Spi

    lh = BaseLaserhead()
    bits_scanline = int(lh.cfg.get_optical_params()["bitsinscanline"])
    scanline_ticks = int(lh.cfg.laser_timing["scanline_ticks"])

    # 1. Verify steps_line=0 produces valid variable-length SPI packets with half_period=0
    zero_step_bits = [1, 0, 1] + [0] * (bits_scanline - 3)
    byte_lst = lh.bit_to_byte_list(zero_step_bits, steps_line=0, direction=1)
    cmd_lst = lh.byte_to_cmd_list(byte_lst)
    assert len(cmd_lst) == 3  # 1 header word + 2 event words (3 transitions -> 2 words)
    assert all(len(pkt) == Spi.command_bytes + Spi.word_bytes for pkt in cmd_lst)
    hdr_payload = int.from_bytes(cmd_lst[0][1:8], "big")
    assert (hdr_payload & 1) == 1
    assert ((hdr_payload >> 1) & 0xFFFF) == 2
    assert (hdr_payload >> 17) == 0

    # 2. Build 2-lane x 4-facet compressed event-driven .pat helper
    def make_line_bits(num_pulses: int) -> list[int]:
        bits = [0] * bits_scanline
        for p in range(num_pulses):
            start = 10 + p * 20
            bits[start : start + 5] = [1] * 5
        return bits

    pulse_counts_per_lane = [
        [0, 1, 2, 3],
        [0, 2, 1, 3],
    ]
    expected_event_words = [0, 1, 2, 3, 0, 2, 1, 3]
    lanes = len(pulse_counts_per_lane)
    facets_lane = len(pulse_counts_per_lane[0])

    def write_pat(filename: str, steps_line: float) -> str:
        compressor = zlib.compressobj()
        pat_bytes = bytearray()
        pat_bytes.extend(
            compressor.compress(struct.pack("<fII", 1.5, facets_lane, lanes))
        )
        for lane_idx, counts in enumerate(pulse_counts_per_lane):
            direction = 1 if lane_idx % 2 == 0 else 0
            for count in counts:
                line_bytes = lh.bit_to_byte_list(
                    make_line_bits(count), steps_line=steps_line, direction=direction
                )
                for pkt in lh.byte_to_cmd_list(line_bytes):
                    pat_bytes.extend(compressor.compress(pkt))
        pat_bytes.extend(compressor.flush())
        (tmp_path / filename).write_bytes(bytes(pat_bytes))
        return filename

    fname_e1 = write_pat("testjob_e1_nocor.pat", steps_line=1.0)
    fname_e4 = write_pat("testjob_e4_cor.pat", steps_line=0.25)

    def parse_scanline_headers(buf: bytes) -> list[tuple[int, int, int]]:
        pkt_len = Spi.command_bytes + Spi.word_bytes
        parsed = []
        idx = 0
        while idx + pkt_len <= len(buf):
            if (
                buf[idx] == Spi.Commands.write
                and buf[idx + pkt_len - 1] == Spi.Instructions.scanline
            ):
                payload = int.from_bytes(buf[idx + 1 : idx + pkt_len - 1], "big")
                direction = payload & 1
                event_words = (payload >> 1) & 0xFFFF
                half_period = payload >> 17
                parsed.append((direction, event_words, half_period))
                idx += (1 + event_words) * pkt_len
            else:
                idx += pkt_len
        return parsed

    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "home_before_print", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "use_custom_start", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "singlefacet", False)

    async def fast_sleep(_delay):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    recorded_cmds: list[bytes] = []
    orig_send_command = lh.send_command
    lane_end_x: list[float] = []
    orig_gotopoint = lh.gotopoint

    async def spy_gotopoint(position, **kwargs):
        if not kwargs.get("absolute", True):
            lane_end_x.append(float(lh.mpos[0]))
        return await orig_gotopoint(position, **kwargs)

    async def capture_send_command(command, timeout=0):
        if hasattr(command, "__len__") and len(command) > 0:
            recorded_cmds.append(bytes(command))
        return await orig_send_command(command, timeout=timeout)

    monkeypatch.setattr(lh, "gotopoint", spy_gotopoint)
    monkeypatch.setattr(lh, "send_command", capture_send_command)

    steps_mm_x = float(lh.cfg.motor_cfg["steps_mm"][lh.cfg.motor_cfg["orth2lsrline"]])

    async def run():
        # 3. Verify e1_nocor with GUI exposureperline=1 (8 packets, 1 step/line)
        monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 1)
        recorded_cmds.clear()
        lane_end_x.clear()
        await lh.print_loop(fname_e1)

        exp1_headers = [
            hdr for cmd in recorded_cmds for hdr in parse_scanline_headers(cmd)
        ]
        expected_hp_1 = ulabext.calc_step_half_period(1.0, scanline_ticks)
        assert len(exp1_headers) == lanes * facets_lane
        assert [h[1] for h in exp1_headers] == expected_event_words
        assert [h[0] for h in exp1_headers] == [1, 1, 1, 1, 0, 0, 0, 0]
        assert all(h[2] == expected_hp_1 for h in exp1_headers)
        assert abs(lane_end_x[0] - (facets_lane * (1.0 / steps_mm_x))) < 1e-6

        # 4. Verify e1_nocor with GUI exposureperline=4 repeats each line 4x with 24 MHz quarter-step half_period
        exposures = 4
        monkeypatch.setitem(
            constants.CONFIG["defaultprint"], "exposureperline", exposures
        )
        recorded_cmds.clear()
        lane_end_x.clear()
        await lh.print_loop(fname_e1)

        scanline_cmds = [
            cmd for cmd in recorded_cmds if lh._count_scanlines_in_command(cmd) > 0
        ]
        assert len(scanline_cmds) == lanes * facets_lane
        expected_hp_4 = ulabext.calc_step_half_period(1.0 / exposures, scanline_ticks)
        for line_idx, cmd in enumerate(scanline_cmds):
            assert lh._count_scanlines_in_command(cmd) == exposures
            headers = parse_scanline_headers(cmd)
            assert len(headers) == exposures
            expected_dir = 0 if ((line_idx // facets_lane) % 2 == 1) else 1
            for direction, event_words, half_period in headers:
                assert event_words == expected_event_words[line_idx]
                assert direction == expected_dir
                assert half_period == expected_hp_4
        assert abs(lane_end_x[0] - (facets_lane * (1.0 / steps_mm_x))) < 1e-6

        # 5. Verify e4_cor with GUI exposureperline=1 does NOT re-repeat 4x and advances 0.25 step/file line
        monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 1)
        recorded_cmds.clear()
        lane_end_x.clear()
        await lh.print_loop(fname_e4)
        e4_headers = [
            hdr for cmd in recorded_cmds for hdr in parse_scanline_headers(cmd)
        ]
        assert len(e4_headers) == lanes * facets_lane
        assert [h[1] for h in e4_headers] == expected_event_words
        assert all(h[2] == expected_hp_4 for h in e4_headers)
        assert abs(lane_end_x[0] - (facets_lane * (0.25 / steps_mm_x))) < 1e-6

    asyncio.run(run())


def test_check_crash_loop_rtc_raises_in_safe_mode(monkeypatch):
    """Verify check_crash_loop_rtc() allows up to MAX_BOOT_CRASHES - 1 and raises at limit."""
    import pytest

    import main as main_mod
    from control import bootlib

    class DummyRTC:
        def __init__(self, initial):
            self.buf = initial

        def memory(self, data=None):
            if data is None:
                return self.buf
            self.buf = data
            return None

    assert bootlib.MAX_BOOT_CRASHES == 15
    assert main_mod.BOOT_STABLE_DELAY_S == 20

    # Below limit (count = 14) must increment without entering safe mode
    rtc_ok = DummyRTC(str(bootlib.MAX_BOOT_CRASHES - 1).encode())
    monkeypatch.setattr(bootlib.machine, "RTC", lambda: rtc_ok, raising=False)
    bootlib.check_crash_loop_rtc()
    assert rtc_ok.buf == str(bootlib.MAX_BOOT_CRASHES).encode()
    assert bootlib.is_safe_mode() is False

    # At limit (count = 15) must raise SAFE MODE error and flag safe mode
    rtc_limit = DummyRTC(str(bootlib.MAX_BOOT_CRASHES).encode())
    monkeypatch.setattr(bootlib.machine, "RTC", lambda: rtc_limit, raising=False)
    with pytest.raises(RuntimeError, match="SAFE MODE ACTIVATED"):
        bootlib.check_crash_loop_rtc()
    assert bootlib.is_safe_mode() is True

    # Marking boot successful writes explicit b"0" and clears safe mode
    bootlib.mark_boot_successfull()
    assert rtc_limit.buf == b"0"
    assert bootlib.is_safe_mode() is False


def test_print_loop_prep_without_suffix_and_invalid_override(monkeypatch):
    """Verify plain job names work and invalid GUI exposure overrides reset printing."""
    from control import constants
    from control.laserhead.base import BaseLaserhead, _parse_job_suffix

    assert _parse_job_suffix("job_e4_fcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_lcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_flcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_cor.pat") == (4, True)
    assert _parse_job_suffix("job_e1_nocor.pat") == (1, False)

    lh = BaseLaserhead()
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 2)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "singlefacet", False)

    ok = asyncio.run(lh.print_loop_prep("plain_job.pat"))
    assert ok is True
    assert lh.state["printing"] is True
    assert lh.state["job"]["exposureperline"] == 2

    invalid = asyncio.run(lh.print_loop_prep("job_e1_cor.pat"))
    assert invalid is False
    assert lh.state["printing"] is False  # pyrefly: ignore[unnecessary-comparison]
    assert lh.state["error_message"] is not None


def test_print_loop_aborts_on_sync_failure(tmp_path, monkeypatch):
    """Verify print_loop aborts cleanly without sending scanlines if synchronize fails."""
    import struct
    import zlib

    from control import constants
    from control.laserhead.base import BaseLaserhead, _parse_job_suffix

    assert _parse_job_suffix("job_e4_fcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_lcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_flcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_cor.pat") == (4, True)
    assert _parse_job_suffix("job_e1_nocor.pat") == (1, False)

    lh = BaseLaserhead()
    bits_scanline = int(lh.cfg.get_optical_params()["bitsinscanline"])
    compressor = zlib.compressobj()
    pat_bytes = bytearray()
    pat_bytes.extend(compressor.compress(struct.pack("<fII", 1.5, 4, 1)))
    line_bytes = lh.bit_to_byte_list([0] * bits_scanline, steps_line=1, direction=1)
    for pkt in lh.byte_to_cmd_list(line_bytes):
        pat_bytes.extend(compressor.compress(pkt))
    pat_bytes.extend(compressor.flush())

    fname = "sync_fail_e1_nocor.pat"
    (tmp_path / fname).write_bytes(bytes(pat_bytes))

    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "home_before_print", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "use_custom_start", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "singlefacet", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 1)

    async def fast_sleep(_delay):
        return None

    async def fail_sync(value=True):
        return False

    sent_scanlines = 0
    orig_send_command = lh.send_command

    async def capture_send_command(command, timeout=0):
        nonlocal sent_scanlines
        if hasattr(command, "__len__") and len(command) > 0:
            sent_scanlines += lh._count_scanlines_in_command(command)
        return await orig_send_command(command, timeout=timeout)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(lh, "synchronize", fail_sync)
    monkeypatch.setattr(lh, "send_command", capture_send_command)

    asyncio.run(lh.print_loop(fname))

    assert sent_scanlines == 0
    assert lh.state["printing"] is False
    assert "synchronization failed" in (lh.state["error_message"] or "")


def test_calibration_esp32_uses_synchronize_kwarg(monkeypatch):
    """Verify calibration routines call enable_comp(..., synchronize=...) on ESP32."""
    import types

    import numpy as np

    from control import calibration, constants

    calls = []

    class StrictLaserhead:
        def __init__(self):
            self.cfg = types.SimpleNamespace(
                laser_timing={
                    "scanline_ticks": 42000,
                    "bitsinscanline": 40,
                    "rpm": 3000,
                    "facets": 4,
                }
            )

        async def synchronize(self, value=True):
            return True

        async def remap(self, facet_id=0):
            return int(facet_id) % 4

        async def enable_comp(
            self,
            laser0=None,
            laser1=None,
            polygon=None,
            synchronize=None,
            singlefacet=None,
        ):
            calls.append((laser0, laser1, polygon, synchronize, singlefacet))

        async def write_events(
            self, events, steps_line=1, direction=0, repetitions=1, facet=None
        ):
            return None

        async def write_line(
            self, bit_lst, steps_line=1, direction=0, repetitions=1, facet=None
        ):
            return None

        async def wait_fifo_empty(self):
            return None

    class DummyAnalysisCtx:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return False

    class DummyCamera:
        def analysis_mode(self, **kwargs):
            return DummyAnalysisCtx()

        def discard_frame(self):
            return None

        def capture_grayscale_array(self):
            return np.zeros((10, 10), dtype=np.uint8)

    monkeypatch.setattr(constants, "ESP32", True)
    monkeypatch.setattr(calibration, "constants", constants)
    monkeypatch.setattr(calibration, "update_config", lambda: None)
    monkeypatch.setitem(
        calibration.CONFIG, "calibration", dict(calibration.CONFIG["calibration"])
    )

    async def fast_sleep(_delay):
        return None

    monkeypatch.setattr(calibration.asyncio, "sleep", fast_sleep)

    result = asyncio.run(
        calibration.run_scan_visibility(
            laserhead=StrictLaserhead(),
            camera=DummyCamera(),
            facet=0,
            step=20,
        )
    )
    assert result["status"] == "success"
    assert any(c[3] is True for c in calls)
    assert all(c[1] is not True for c in calls)


@pytest.mark.parametrize("interrupted_boot", [False, True])
def test_deploy_assets_migrates_existing_config_old(tmp_path, monkeypatch, interrupted_boot):
    """Verify deploy_assets() migrates a pre-existing config_old.json, also when an interrupted
    earlier migration left a factory config.json next to it."""
    import sys
    import types

    import control
    from control import constants

    monkeypatch.delattr(control, "frozen_root", raising=False)
    old_cfg = tmp_path / "config_old.json"
    new_cfg = tmp_path / "config.json"
    old_cfg.write_text(
        json.dumps({"serial": "CUSTOM-999", "wifi_login": {"ssid": "LabWiFi"}})
    )
    if interrupted_boot:
        new_cfg.write_text(json.dumps({"serial": "DEFAULT-000", "wifi_login": {"ssid": ""}}))

    class StubFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, fullname, path, target=None):
            if fullname in ("control.build_info", "control.frozen_root"):
                return importlib.util.spec_from_loader(fullname, self)
            return None

        def create_module(self, spec):
            return types.ModuleType(spec.name)

        def exec_module(self, module):
            if module.__name__ == "control.build_info":
                setattr(module, "BUILD_ID", "build_test_123")
            elif module.__name__ == "control.frozen_root":
                new_cfg.write_text(
                    json.dumps(
                        {
                            "serial": "DEFAULT-000",
                            "wifi_login": {"ssid": "", "password": "secret"},
                            "new_key": 42,
                        }
                    )
                )

    finder = StubFinder()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delitem(sys.modules, "control.build_info", raising=False)
    monkeypatch.delitem(sys.modules, "control.frozen_root", raising=False)
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    monkeypatch.setattr(constants, "ESP32", True)
    monkeypatch.setattr(constants, "CONFIG_FILE", str(new_cfg))
    monkeypatch.setattr(constants, "CONFIG_OLD_FILE", str(old_cfg))

    constants.deploy_assets(overwrite=True)

    merged = json.loads(new_cfg.read_text())
    assert merged["serial"] == "CUSTOM-999"
    assert merged["wifi_login"]["ssid"] == "LabWiFi"
    assert merged["wifi_login"]["password"] == "secret"
    assert merged["new_key"] == 42
    assert not old_cfg.exists()


def test_preview_dots_on_demand_and_scanhead_shutdown_on_esp32(monkeypatch):
    """Verify Preview Dots avoids background FIFO feeding and turns scanhead OFF."""
    import pytest
    from control import calibration, constants

    assert not hasattr(calibration, "_bounds_hardware_feeder")
    assert not hasattr(calibration, "_bounds_feeder_task")

    class _FakeCfg:
        laser_timing: ClassVar[dict[str, int]] = {
            "bitsinscanline": 560,
            "scanline_ticks": 42000,
            "rpm": 3000,
            "facets": 4,
        }

    class _FakeLaserhead:
        cfg = _FakeCfg()

        def __init__(self):
            self.sync_calls = []
            self.comp_calls = []
            self.sent_events = []
            self.flushed = 0
            self.wait_calls = 0
            self.raise_on_wait = False

        async def synchronize(self, value=True):
            self.sync_calls.append(value)
            return True

        async def enable_comp(self, **kwargs):
            self.comp_calls.append(kwargs)

        async def remap(self, facet_id=0):
            return int(facet_id)

        async def write_events(self, events, steps_line=0, repetitions=1, facet=None):
            self.sent_events.append((events, repetitions, facet))

        async def wait_fifo_empty(self):
            self.wait_calls += 1
            if self.raise_on_wait:
                raise TimeoutError("fifo timeout")

        def flush(self):
            self.flushed += 1

    class _FakeCamera:
        def __init__(self):
            self.discards = 0

        def discard_frame(self):
            self.discards += 1

        def capture(self):
            return b"\xff\xd8mock\xff\xd9"

    async def run():
        lh = _FakeLaserhead()
        cam = _FakeCamera()
        monkeypatch.setattr(constants, "ESP32", True)
        monkeypatch.setattr(calibration, "_bounds_active", False)
        monkeypatch.setattr(calibration, "_preview_facet", 0)

        calibration.set_bounds_preview(lh, enabled=True, facet=0)
        try:
            data = await calibration.capture_jpeg_with_preview(lh, cam)
            assert data == b"\xff\xd8mock\xff\xd9"
            assert lh.sync_calls == [True, False]
            assert cam.discards == 1
            assert lh.sent_events[-1][0] is None
            assert lh.comp_calls[-1] == {
                "laser0": False,
                "laser1": False,
                "polygon": False,
                "synchronize": False,
            }
            assert lh.flushed == 0

            # Timeout during FIFO drain must flush and still power down scanhead
            lh.raise_on_wait = True
            with pytest.raises(TimeoutError):
                await calibration.capture_jpeg_with_preview(lh, cam)
            assert lh.flushed == 1
            assert lh.sync_calls == [True, False, True, False]
            assert lh.comp_calls[-1]["synchronize"] is False
            assert lh.comp_calls[-1]["polygon"] is False
        finally:
            calibration.set_bounds_preview(lh, enabled=False)

    asyncio.run(run())


def test_scan_visibility_rejects_hotpixel_noise_and_stops_scanhead(monkeypatch):
    """Verify Scan Visibility filters 2x2 sensor noise and disables synchronize on exit."""
    from contextlib import contextmanager

    import numpy as np
    from control import calibration, constants

    class _FakeCfg:
        laser_timing: ClassVar[dict[str, int]] = {
            "bitsinscanline": 560,
            "scanline_ticks": 42000,
            "rpm": 3000,
            "facets": 4,
        }

    class _FakeLaserhead:
        cfg = _FakeCfg()

        def __init__(self):
            self.sync_calls = []
            self.comp_calls = []
            self.active_t_start = None
            self.flushed = 0

        async def synchronize(self, value=True):
            self.sync_calls.append(value)
            return True

        async def enable_comp(self, **kwargs):
            self.comp_calls.append(kwargs)

        async def remap(self, facet_id=0):
            return int(facet_id)

        async def write_events(self, events, steps_line=0, repetitions=1, facet=None):
            if events:
                self.active_t_start = events[0][0]

        async def wait_fifo_empty(self):
            return None

        def flush(self):
            self.flushed += 1

    class _FakeCamera:
        def __init__(self, lh):
            self.lh = lh
            self.discards = 0
            self.capture_idx = 0

        @contextmanager
        def analysis_mode(self, **_kwargs):
            yield self

        def discard_frame(self):
            self.discards += 1

        def capture_grayscale_array(self):
            frame = np.full((600, 800), 22, dtype=np.uint8)
            if self.capture_idx > 0 and self.lh.active_t_start is not None:
                px = round((self.lh.active_t_start * 560) / 42000)
                if 200 <= px <= 440:
                    # Realistic 3x3 laser spot (~13.2 um) well above hotpixel threshold
                    frame[298:302, 398:402] = 110
                else:
                    # Simulate OV2640 2x2 hotpixel noise (~9.9 um, peak ~35)
                    frame[20:22, 20:22] = 57
            self.capture_idx += 1
            return frame

    async def run():
        lh = _FakeLaserhead()
        cam = _FakeCamera(lh)
        orig_bounds = constants.CONFIG["calibration"].get("visible_pixels")
        monkeypatch.setattr(constants, "ESP32", True)
        monkeypatch.setattr(calibration, "update_config", lambda: None)
        try:
            res = await calibration.run_scan_visibility(
                lh, cam, facet=0, step=20, fast=True
            )
            bounds = res["visible_pixels"]
            assert bounds is not None
            assert 190 <= bounds[0] <= 210
            assert 435 <= bounds[1] <= 450
            assert lh.sync_calls == [True, False]
            assert lh.comp_calls[-1] == {
                "laser0": False,
                "laser1": False,
                "polygon": False,
                "synchronize": False,
            }
            # 2 discards for dark frame + 2 discards per probe
            assert cam.discards == 2 + 2 * res["timing"]["captures"]

            # Sync failure must raise RuntimeError and still power down scanhead
            import pytest

            async def _fail_sync(_value=True):
                lh.sync_calls.append(_value)
                return False if _value else True

            monkeypatch.setattr(lh, "synchronize", _fail_sync)
            with pytest.raises(RuntimeError, match="synchronization failed"):
                await calibration.run_scan_visibility(
                    lh, cam, facet=0, step=20, fast=True
                )
            assert lh.sync_calls[-1] is False
            assert lh.comp_calls[-1] == {
                "laser0": False,
                "laser1": False,
                "polygon": False,
                "synchronize": False,
            }
        finally:
            constants.CONFIG["calibration"]["visible_pixels"] = orig_bounds

    asyncio.run(run())


def test_capture_dark_frame_takes_max_of_two_frames_on_esp32(monkeypatch):
    """Verify ESP32 dark frame uses 2 discards and pixel-wise max of 2 dark captures."""
    import numpy as np
    from control import calibration, constants

    class _DarkCam:
        def __init__(self):
            self.discards = 0
            self.idx = 0

        def discard_frame(self):
            self.discards += 1

        def capture_grayscale_array(self):
            arr = np.full((10, 10), 20, dtype=np.uint8)
            if self.idx == 0:
                arr[2, 2] = 90
            else:
                arr[7, 7] = 105
            self.idx += 1
            return arr

    cam = _DarkCam()
    monkeypatch.setattr(constants, "ESP32", True)
    frame, cap_ms = calibration._capture_dark_frame(cam)
    assert cam.discards == 2
    assert cam.idx == 2
    assert cap_ms >= 0
    assert int(frame[2, 2]) == 90
    assert int(frame[7, 7]) == 105
    assert int(frame[0, 0]) == 20


def test_scan_visibility_ignores_isolated_coarse_glitch(monkeypatch):
    """Verify isolated coarse glitch (e.g. px=50) does not corrupt contiguous bounds."""
    from contextlib import contextmanager

    import numpy as np
    from control import calibration, constants

    class _FakeCfg:
        laser_timing: ClassVar[dict[str, int]] = {
            "bitsinscanline": 560,
            "scanline_ticks": 42000,
            "rpm": 3000,
            "facets": 4,
        }

    class _FakeLaserhead:
        cfg = _FakeCfg()

        def __init__(self):
            self.active_t_start = None

        async def synchronize(self, value=True):
            return True

        async def enable_comp(self, **kwargs):
            return None

        async def remap(self, facet_id=0):
            return int(facet_id)

        async def write_events(self, events, steps_line=0, repetitions=1, facet=None):
            if events:
                self.active_t_start = events[0][0]

        async def wait_fifo_empty(self):
            return None

        def flush(self):
            return None

    class _GlitchCamera:
        def __init__(self, lh):
            self.lh = lh
            self.capture_idx = 0

        @contextmanager
        def analysis_mode(self, **_kwargs):
            yield self

        def discard_frame(self):
            return None

        def capture_grayscale_array(self):
            frame = np.full((600, 800), 22, dtype=np.uint8)
            if self.capture_idx >= 2 and self.lh.active_t_start is not None:
                px = round((self.lh.active_t_start * 560) / 42000) + 1
                if px == 50 or (200 <= px <= 440):
                    frame[298:302, 398:402] = 120
            self.capture_idx += 1
            return frame

    async def run():
        lh = _FakeLaserhead()
        cam = _GlitchCamera(lh)
        orig_bounds = constants.CONFIG["calibration"].get("visible_pixels")
        monkeypatch.setattr(constants, "ESP32", True)
        monkeypatch.setattr(calibration, "update_config", lambda: None)
        try:
            res = await calibration.run_scan_visibility(
                lh, cam, facet=0, step=20, fast=True
            )
            bounds = res["visible_pixels"]
            assert bounds is not None
            assert 195 <= bounds[0] <= 205
            assert 435 <= bounds[1] <= 445
        finally:
            constants.CONFIG["calibration"]["visible_pixels"] = orig_bounds

    asyncio.run(run())


def test_camera_snapshot_dark_skips_preview_dots(monkeypatch):
    """Verify GET /api/camera/snapshot?dark=1 flushes stale DMA frame and skips preview."""
    from control import webapp

    events = []
    calls = {"preview": 0, "direct": 0, "discard": 0}

    async def _fake_preview(_lh, _cam):
        calls["preview"] += 1
        events.append("preview")
        return b"\xff\xd8preview\xff\xd9"

    def _fake_discard():
        calls["discard"] += 1
        events.append("discard")

    def _fake_direct():
        calls["direct"] += 1
        events.append("capture")
        return b"\xff\xd8dark\xff\xd9"

    monkeypatch.setattr(webapp, "capture_jpeg_with_preview", _fake_preview)
    monkeypatch.setattr(webapp.camera, "discard_frame", _fake_discard)
    monkeypatch.setattr(webapp.camera, "capture", _fake_direct)

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )
        res_dark = await client.get("/api/camera/snapshot?dark=1")
        assert res_dark.status_code == 200
        assert _body(res_dark) == b"\xff\xd8dark\xff\xd9"

        res_norm = await client.get("/api/camera/snapshot")
        assert res_norm.status_code == 200
        assert _body(res_norm) == b"\xff\xd8preview\xff\xd9"
        assert calls == {"preview": 1, "direct": 1, "discard": 1}
        assert events == ["discard", "capture", "preview"]

    asyncio.run(run())


def test_camera_web_mode_uses_double_buffer_and_analysis_mode_uses_single(
    monkeypatch,
):
    """Verify web mode uses fb_count=2 with GrabMode.LATEST and analysis_mode switches 2->1->2."""
    from control import calibration
    from control.camera import FrameSize, GrabMode, PixelFormat, camera

    assert camera.settings.get("grab_mode") == GrabMode.LATEST
    assert camera.web_fb_count == 2

    reconfig_calls = []
    orig_reconfigure = camera.reconfigure

    def _spy_reconfigure(**kwargs):
        reconfig_calls.append(kwargs)
        return orig_reconfigure(**kwargs)

    monkeypatch.setattr(camera, "reconfigure", _spy_reconfigure)

    with camera.analysis_mode(
        frame_size=FrameSize.SVGA, pixel_format=PixelFormat.GRAYSCALE
    ):
        pass

    assert len(reconfig_calls) == 2
    assert reconfig_calls[0]["fb_count"] == 1
    assert reconfig_calls[1]["fb_count"] == 2

    # When bounds preview is disabled, live view reads the latest buffered frame directly
    order = []

    class _DummyCam:
        def discard_frame(self):
            order.append("discard")

        def capture(self):
            order.append("capture")
            return b"\xff\xd8fresh\xff\xd9"

    monkeypatch.setattr(calibration, "_bounds_active", False)
    data = asyncio.run(calibration.capture_jpeg_with_preview(None, _DummyCam()))
    assert data == b"\xff\xd8fresh\xff\xd9"
    assert order == ["capture"]


def test_capture_jpeg_with_preview_double_buffer_discards_two_frames_and_tops_up(
    monkeypatch,
):
    """Verify web_fb_count=2 preview discards 2 DMA frames and tops up FIFO before capture."""
    from control import calibration, constants

    calls: list[tuple[Any, ...]] = []
    write_reps: list[int] = []

    class _FakeCfg:
        laser_timing: ClassVar[dict[str, int]] = {
            "bitsinscanline": 560,
            "scanline_ticks": 42000,
            "rpm": 3000,
            "facets": 4,
        }

    class _DummyLaserhead:
        cfg = _FakeCfg()

        async def synchronize(self, value=True):
            calls.append(("sync", value))
            return True

        async def enable_comp(self, **kwargs):
            calls.append(("enable_comp", kwargs.get("synchronize")))

        async def remap(self, facet_id=0):
            return int(facet_id)

        async def write_events(self, events, steps_line=0, repetitions=1, facet=None):
            calls.append(("write_events", bool(events)))
            if events:
                write_reps.append(int(repetitions))

        async def wait_fifo_empty(self):
            calls.append(("wait_fifo_empty",))

        def flush(self):
            calls.append(("flush",))

    class _DummyCam:
        web_fb_count = 2

        def discard_frame(self):
            calls.append(("discard_frame",))

        def capture(self):
            calls.append(("capture",))
            return b"\xff\xd8full_preview\xff\xd9"

    monkeypatch.setattr(constants, "ESP32", True)
    monkeypatch.setattr(calibration, "_bounds_active", True)
    monkeypatch.setattr(calibration, "_preview_facet", None)
    try:
        data = asyncio.run(
            calibration.capture_jpeg_with_preview(_DummyLaserhead(), _DummyCam())
        )
    finally:
        calibration._bounds_active = False

    assert data == b"\xff\xd8full_preview\xff\xd9"
    assert calls == [
        ("sync", True),
        ("enable_comp", True),
        ("write_events", True),
        ("discard_frame",),
        ("discard_frame",),
        ("write_events", True),
        ("capture",),
        ("write_events", False),
        ("wait_fifo_empty",),
        ("sync", False),
        ("enable_comp", False),
    ]
    # Top-up burst must exceed the initial burst since it covers measured_capture_ms=650ms
    assert len(write_reps) == 2
    assert write_reps[1] > write_reps[0]


def test_pattern_error_resolves_180deg_flipped_vertical_camera(monkeypatch):
    """Verify -89 deg vertical camera does not trigger +180 deg sign-inversion in Scan."""
    from camera import Camera as MockCamera
    from control import calibration, constants
    from control.camera import camera as cam_ctrl
    from control.laserhead import laserhead as lh

    orig_cal = json.loads(json.dumps(constants.CONFIG["calibration"]))
    monkeypatch.setattr(MockCamera, "mock_rotation_deg", -89.0)
    monkeypatch.setattr(
        MockCamera,
        "mock_facet_offsets_um",
        {
            0: (22.0, 32.0),
            1: (57.0, -15.0),
            2: (-23.0, -62.0),
            3: (-130.0, 15.0),
        },
    )
    # 600px vertical SVGA height is 2.64 mm; [220, 340] keeps all 6 dots inside sensor FOV
    monkeypatch.setitem(constants.CONFIG["calibration"], "visible_pixels", [220, 340])
    monkeypatch.setattr(calibration, "update_config", lambda: None)

    try:
        report = asyncio.run(
            calibration.run_pattern_error(
                lh,
                cam_ctrl,
                num_dots=6,
                calibrate_first=True,
                exposures_2d=2,
                verify_before_2d=False,
            )
        )
    finally:
        constants.CONFIG["calibration"].clear()
        constants.CONFIG["calibration"].update(orig_cal)

    assert report["status"] == "success"
    assert abs(report["facets"][0]["rotation_deg"] - (-89.0)) < 1.0
    assert report["passed"] is True
    assert report["max_error_after_um"] < 15.0


def test_manual_laser_and_prism_toggle_disables_preview_dots():
    """Verify toggling motor or laser manually disables Preview Dots automatically."""
    from control import calibration, webapp

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )
        try:
            calibration.set_bounds_preview(webapp.laserhead, enabled=True, facet="all")
            assert calibration.is_bounds_active() is True
            res_prism = await client.post("/control/prism")
            assert res_prism.status_code == 200
            assert calibration.is_bounds_active() is False

            calibration.set_bounds_preview(webapp.laserhead, enabled=True, facet="all")
            assert calibration.is_bounds_active() is True
            res_laser = await client.post("/control/laser")
            assert res_laser.status_code == 200
            assert calibration.is_bounds_active() is False
        finally:
            calibration.set_bounds_preview(webapp.laserhead, enabled=False)
            if webapp.laserhead.state["components"]["laser"]:
                await webapp.laserhead.toggle_laser()
            if webapp.laserhead.state["components"]["rotating"]:
                await webapp.laserhead.toggle_prism()

    asyncio.run(run())


def test_camera_snapshot_sync_error_disables_preview_and_returns_message(monkeypatch):
    """Verify snapshot sync error disables Preview Dots and returns clean 500 text."""
    from control import calibration, webapp

    async def _fail_preview(_lh, _cam):
        raise RuntimeError(
            "Laser synchronization failed: photodiode lock could not be established."
        )

    monkeypatch.setattr(webapp, "capture_jpeg_with_preview", _fail_preview)

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )
        try:
            calibration.set_bounds_preview(webapp.laserhead, enabled=True, facet="all")
            assert calibration.is_bounds_active() is True
            res = await client.get("/api/camera/snapshot")
            assert res.status_code == 500
            assert b"photodiode lock could not be established" in _body(res)
            assert calibration.is_bounds_active() is False
        finally:
            calibration.set_bounds_preview(webapp.laserhead, enabled=False)

    asyncio.run(run())


def test_log_ring_buffer_and_api_endpoints():
    """Verify RingBufferHandler caps lines at LOG_BUFFER_MAX and /api/logs serves slices."""
    import logging

    from control import bootlib

    test_logger = logging.getLogger("test.logs")
    prev_level = test_logger.level
    test_logger.setLevel(logging.INFO)
    ring = bootlib.RingBufferHandler()
    ring.setFormatter(
        logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    )
    test_logger.addHandler(ring)
    bootlib.clear_log_buffer()

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # Exceed LOG_BUFFER_MAX to confirm ring-buffer trimming works
        total_msgs = bootlib.LOG_BUFFER_MAX + 15
        for idx in range(total_msgs):
            test_logger.info(f"msg-{idx}")

        res_all = await client.get("/api/logs")
        assert res_all.status_code == 200
        data_all = _json(res_all)
        assert len(data_all["lines"]) == bootlib.LOG_BUFFER_MAX
        assert "msg-15" in data_all["lines"][0]["text"]
        seq_mid = data_all["seq"]

        test_logger.warning("msg-new-after")
        res_inc = await client.get(f"/api/logs?since={seq_mid}")
        assert res_inc.status_code == 200
        data_inc = _json(res_inc)
        assert len(data_inc["lines"]) == 1
        assert "msg-new-after" in data_inc["lines"][0]["text"]

        res_clr = await client.post("/api/logs/clear")
        assert res_clr.status_code == 200
        res_empty = await client.get("/api/logs")
        assert _json(res_empty)["lines"] == []

    try:
        asyncio.run(run())
    finally:
        test_logger.removeHandler(ring)
        test_logger.setLevel(prev_level)
        bootlib.clear_log_buffer()


def test_notify_listeners_increments_state_version():
    """Verify notify_listeners() monotonically increments _state_version for SSE."""
    from control.laserhead.base import BaseLaserhead

    lh = BaseLaserhead()
    v0 = lh._state_version
    asyncio.run(lh.notify_listeners())
    asyncio.run(lh.notify_listeners())
    assert lh._state_version == v0 + 2


def test_debug_console_exec_sync_async_and_print(monkeypatch):
    """Verify /api/debug/exec handles sync/async code, print capture, state, errors, and printing guard."""
    import json

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        async def post_code(code: str):
            return await client.post(
                "/api/debug/exec",
                headers={"Content-Type": "application/json"},
                body=json.dumps({"code": code}),
            )

        res_expr = await post_code("2 + 3 * 4")
        assert res_expr.status_code == 200
        d_expr = _json(res_expr)
        assert d_expr["ok"] is True
        assert d_expr["result"] == "14"

        res_print = await post_code("print('hello-dbg', 123)")
        assert res_print.status_code == 200
        d_print = _json(res_print)
        assert d_print["ok"] is True
        assert d_print["output"] == "hello-dbg 123\n"
        assert d_print["result"] is None

        # Variables persist across invocations in the console namespace
        res_set = await post_code("dbg_val = 41")
        assert _json(res_set)["ok"] is True
        res_get = await post_code("dbg_val + 1")
        assert _json(res_get)["result"] == "42"

        # Await expression and await statement forms
        res_await_expr = await post_code("(await asyncio.sleep(0)) or 'async-ok'")
        assert res_await_expr.status_code == 200
        d_await = _json(res_await_expr)
        assert d_await["ok"] is True
        assert d_await["result"] == "'async-ok'"

        res_await_stmt = await post_code(
            "_ = await asyncio.sleep(0)\nprint('awaited-stmt')"
        )
        assert res_await_stmt.status_code == 200
        assert _json(res_await_stmt)["output"] == "awaited-stmt\n"

        # Runtime and syntax errors return HTTP 200 with ok=False and traceback/error
        res_err = await post_code("1 / 0")
        assert res_err.status_code == 200
        d_err = _json(res_err)
        assert d_err["ok"] is False
        assert "ZeroDivisionError" in (d_err["error"] or "")

        res_empty = await post_code("   ")
        assert res_empty.status_code == 400

        # Guard refuses console execution while printing
        from control import webapp as webapp_mod

        monkeypatch.setitem(webapp_mod.laserhead.state, "printing", True)
        res_busy = await post_code("1 + 1")
        assert res_busy.status_code == 409

    asyncio.run(run())


def test_debug_file_browser_and_traversal_guard():
    """Verify /api/debug/files and /api/debug/file list/read/download safely and reject '..'."""
    import json

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        res_list = await client.get("/api/debug/files?path=/")
        assert res_list.status_code == 200
        d_list = _json(res_list)
        assert d_list["path"] == "/"
        names = {e["name"]: e for e in d_list["entries"]}
        assert "config.json" in names
        assert names["config.json"]["is_dir"] is False
        assert names["config.json"]["size"] > 0

        res_file = await client.get("/api/debug/file?path=/config.json")
        assert res_file.status_code == 200
        d_file = _json(res_file)
        assert d_file["path"] == "/config.json"
        assert d_file["binary"] is False
        parsed = json.loads(d_file["content"])
        assert "calibration" in parsed

        res_dl = await client.get("/api/debug/file?path=/config.json&download=1")
        assert res_dl.status_code == 200
        assert b"calibration" in _body(res_dl)

        # Directory traversal and invalid file path checks
        assert (
            await client.get("/api/debug/files?path=/../control")
        ).status_code == 400
        assert (
            await client.get("/api/debug/file?path=/../../etc/passwd")
        ).status_code == 400
        assert (await client.get("/api/debug/file?path=/")).status_code == 400

    asyncio.run(run())


def test_sse_push_logs_helper():
    """Verify _push_sse_logs emits event='logs' only when new ring-buffer lines arrive."""
    import logging

    from control import bootlib, webapp

    test_logger = logging.getLogger("test.sse_logs")
    prev_level = test_logger.level
    test_logger.setLevel(logging.INFO)
    ring = bootlib.RingBufferHandler()
    test_logger.addHandler(ring)
    seq0 = bootlib.clear_log_buffer()

    sent = []

    class FakeSSE:
        async def send(self, data, event=None):
            sent.append((event, data))

    async def run():
        fake = FakeSSE()
        seq1 = await webapp._push_sse_logs(fake, seq0)
        assert seq1 == seq0
        assert sent == []

        test_logger.info("sse-line-1")
        test_logger.warning("sse-line-2")
        seq2 = await webapp._push_sse_logs(fake, seq1)
        assert seq2 > seq1
        assert len(sent) == 1
        ev, payload = sent[0]
        assert ev == "logs"
        assert payload["seq"] == seq2
        assert [item["text"] for item in payload["lines"]] == [
            "sse-line-1",
            "sse-line-2",
        ]

        # Calling again with updated seq should emit nothing
        seq3 = await webapp._push_sse_logs(fake, seq2)
        assert seq3 == seq2
        assert len(sent) == 1

    try:
        asyncio.run(run())
    finally:
        test_logger.removeHandler(ring)
        test_logger.setLevel(prev_level)
        bootlib.clear_log_buffer()


def test_camera_position_axes_mask_and_move(monkeypatch):
    """Verify camera_position_axes persists and skips disabled axes during move_to_camera."""
    import copy

    import pytest

    from control import constants, webapp
    from control.laserhead import base as base_mod
    from control.laserhead import laserhead

    orig_cfg = copy.deepcopy(constants.CONFIG)
    orig_pos = laserhead._position.copy()
    monkeypatch.setattr(webapp, "update_config", lambda: None)
    monkeypatch.setattr(constants.NVS_STORE, "_save_mock", lambda: None)
    monkeypatch.setattr(base_mod.NVS_STORE, "_save_mock", lambda: None)

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # Save position with Y disabled [True, False, True]
        res = await client.post(
            "/api/calibration/save_camera_pos",
            headers={"Content-Type": "application/json"},
            body=json.dumps(
                {"position": [105.5, 5.2, 12.3], "axes": [True, False, True]}
            ),
        )
        assert res.status_code == 200
        data = _json(res)
        assert data["calibration"]["camera_position"] == [105.5, 5.2, 12.3]
        assert data["calibration"]["camera_position_axes"] == [True, False, True]
        assert constants.CONFIG["calibration"]["camera_position_axes"] == [
            True,
            False,
            True,
        ]

        # Moving to camera must keep Y at 42.0 while moving X and Z
        laserhead._position[:] = [10.0, 42.0, 1.0]
        res = await client.post("/api/calibration/move_to_camera")
        assert res.status_code == 200
        assert _json(res)["mpos"] == pytest.approx([105.5, 42.0, 12.3])

        # Enabling all axes moves Y as well while preserving saved position
        res = await client.post(
            "/api/calibration/save_camera_pos",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"axes": [True, True, True]}),
        )
        assert res.status_code == 200
        assert _json(res)["calibration"]["camera_position"] == [105.5, 5.2, 12.3]
        assert _json(res)["calibration"]["camera_position_axes"] == [True, True, True]

        res = await client.post("/api/calibration/move_to_camera")
        assert res.status_code == 200
        assert _json(res)["mpos"] == pytest.approx([105.5, 5.2, 12.3])

        # Disabling all axes performs a no-op move without error
        res = await client.post(
            "/api/calibration/save_camera_pos",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"axes": [False, False, False]}),
        )
        assert res.status_code == 200
        laserhead._position[:] = [20.0, 30.0, 4.0]
        res = await client.post("/api/calibration/move_to_camera")
        assert res.status_code == 200
        assert _json(res)["mpos"] == pytest.approx([20.0, 30.0, 4.0])

    try:
        asyncio.run(run())
    finally:
        constants.CONFIG.clear()
        constants.CONFIG.update(orig_cfg)
        laserhead._position[:] = orig_pos
        webapp.devicestate.update()


def test_full_calibration_detects_mirrored_camera_frame_and_returns_stage(monkeypatch):
    """Verify full=True runs visibility -> +0.20mm X-probe -> 1D/2D verify with mirrored camera."""
    import copy

    import numpy as np
    import pytest

    from camera import Camera as MockCamera
    from control import calibration, constants, webapp
    from control.camera import camera as cam_ctrl
    from control.laserhead import base as base_mod
    from control.laserhead import laserhead

    orig_cfg = copy.deepcopy(constants.CONFIG)
    orig_pos = laserhead._position.copy()
    true_offsets = {
        0: (18.0, 28.0),
        1: (48.0, -18.0),
        2: (-20.0, -56.0),
        3: (-110.0, 14.0),
    }
    monkeypatch.setattr(MockCamera, "mock_rotation_deg", -89.0)
    monkeypatch.setattr(MockCamera, "mock_orth_sign", -1)
    monkeypatch.setattr(MockCamera, "mock_facet_offsets_um", true_offsets)
    # Start with stale/empty visibility & uncalibrated camera_frame to confirm full=True refreshes all
    monkeypatch.setitem(constants.CONFIG["calibration"], "visible_pixels", None)
    monkeypatch.setitem(
        constants.CONFIG["calibration"],
        "camera_frame",
        {
            "rotation_deg": 0.0,
            "orth_sign": 1,
            "measured_scale_um_px": None,
            "orthogonality_deg": None,
            "calibrated": False,
        },
    )
    monkeypatch.setattr(calibration, "update_config", lambda: None)
    monkeypatch.setattr(constants.NVS_STORE, "_save_mock", lambda: None)
    monkeypatch.setattr(base_mod.NVS_STORE, "_save_mock", lambda: None)

    laserhead._position[:] = [90.0, 10.0, 10.0]

    try:
        report = asyncio.run(
            calibration.run_pattern_error(
                laserhead,
                cam_ctrl,
                num_dots=6,
                calibrate_first=True,
                exposures_2d=2,
                verify_before_2d=False,
                full=True,
            )
        )
        # Stage must return cleanly to its original MPOS after the +0.20 mm X-axis probe
        assert laserhead.mpos == pytest.approx([90.0, 10.0, 10.0])
    finally:
        constants.CONFIG.clear()
        constants.CONFIG.update(orig_cfg)
        laserhead._position[:] = orig_pos
        webapp.devicestate.update()

    assert report["status"] == "success"
    assert report["passed"] is True
    assert report["visible_pixels"] is not None
    cf = report["camera_frame"]
    assert cf["calibrated"] is True
    assert cf["orth_sign"] == -1
    assert abs(cf["rotation_deg"] - (-89.0)) < 1.5
    assert abs(cf["measured_scale_um_px"] - 4.4) < 0.3
    assert abs(cf["orthogonality_deg"] - 90.0) < 2.0

    # Verify recovered corr_orth_um matches physical ground-truth signs (NOT inverted!)
    ref_o = float(np.median([v[1] for v in true_offsets.values()]))
    for f_entry in report["facets"]:
        exp_o = true_offsets[int(f_entry["facet"])][1] - ref_o
        assert abs(f_entry["corr_orth_um"] - exp_o) < 6.0
    assert report["max_error_after_um"] < 15.0


def test_camera_frame_probe_reverses_near_max_x_limit_and_api_full(monkeypatch):
    """Verify X-probe steps -0.20 mm near max_mm without soft-limit error, and /api full=True."""
    import copy

    import pytest

    from camera import Camera as MockCamera
    from control import calibration, constants, webapp
    from control.laserhead import base as base_mod
    from control.laserhead import laserhead

    orig_cfg = copy.deepcopy(constants.CONFIG)
    orig_pos = laserhead._position.copy()
    monkeypatch.setattr(MockCamera, "mock_rotation_deg", 1.5)
    monkeypatch.setattr(MockCamera, "mock_orth_sign", -1)
    monkeypatch.setattr(calibration, "update_config", lambda: None)
    monkeypatch.setattr(webapp, "update_config", lambda: None)
    monkeypatch.setattr(constants.NVS_STORE, "_save_mock", lambda: None)
    monkeypatch.setattr(base_mod.NVS_STORE, "_save_mock", lambda: None)

    # Place X right near max_mm (200.0) so +0.20 mm would exceed soft limit
    laserhead._position[:] = [199.95, 10.0, 10.0]

    async def run():
        client = TestClient(app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )
        res = await client.post(
            "/api/calibration/pattern_error",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"num_dots": 6, "calibrate_first": True, "full": True}),
        )
        assert res.status_code == 200
        return _json(res)

    try:
        report = asyncio.run(run())
        assert laserhead.mpos == pytest.approx([199.95, 10.0, 10.0])
    finally:
        constants.CONFIG.clear()
        constants.CONFIG.update(orig_cfg)
        laserhead._position[:] = orig_pos
        webapp.devicestate.update()

    assert report["status"] == "success"
    assert report["passed"] is True
    assert report["camera_frame"]["calibrated"] is True
    assert report["camera_frame"]["orth_sign"] == -1
    assert abs(report["camera_frame"]["rotation_deg"] - 1.5) < 1.5


def test_analysis_mode_enforces_min_and_max_calibration_exposure_and_restores(
    monkeypatch,
):
    """Verify calibration enforces 50-200 ms shutter window and restores developer live shutter."""
    from control import calibration, constants
    from control.camera import camera
    from control.laserhead import laserhead

    orig_exp = camera.exposure_ms
    orig_cfg_exp = constants.CONFIG["calibration"]["camera_exposure_ms"]

    try:
        # 1. Low live shutter (5 ms for single facet view) -> clamped up to 50 ms in analysis_mode
        camera.set_exposure_ms(5)
        assert camera.exposure_ms == 5
        with camera.analysis_mode():
            assert camera.exposure_ms == constants.MIN_CALIBRATION_EXPOSURE_MS
            assert camera.exposure_ms == 50
        assert camera.exposure_ms == 5

        # 2. High live shutter (1000 ms) -> capped at 200 ms in analysis_mode
        camera.set_exposure_ms(1000)
        assert camera.exposure_ms == 1000
        with camera.analysis_mode():
            assert camera.exposure_ms == constants.MAX_CALIBRATION_EXPOSURE_MS
            assert camera.exposure_ms == 200
        assert camera.exposure_ms == 1000

        # 3. _calc_exposure_reps clamps 5 ms -> 50 ms and 1000 ms -> 200 ms
        monkeypatch.setitem(constants.CONFIG["calibration"], "camera_exposure_ms", 5)
        reps_low = calibration._calc_exposure_reps(laserhead)
        monkeypatch.setitem(constants.CONFIG["calibration"], "camera_exposure_ms", 50)
        reps_50 = calibration._calc_exposure_reps(laserhead)
        assert reps_low == reps_50

        monkeypatch.setitem(
            constants.CONFIG["calibration"], "camera_exposure_ms", 1000
        )
        reps_high = calibration._calc_exposure_reps(laserhead)
        monkeypatch.setitem(constants.CONFIG["calibration"], "camera_exposure_ms", 200)
        reps_200 = calibration._calc_exposure_reps(laserhead)
        assert reps_high == reps_200
    finally:
        constants.CONFIG["calibration"]["camera_exposure_ms"] = orig_cfg_exp
        camera.set_exposure_ms(orig_exp)


def test_camera_controller_shares_laserhead_i2c_bus(monkeypatch):
    """Verify CameraController shares laserhead.i2c via i2c= and falls back to sda/scl when absent."""
    import control.camera as cam_mod
    from control.laserhead import laserhead

    captured = []
    real_camera_cls = cam_mod.Camera

    class SpyCamera(real_camera_cls):
        def __init__(self, *args, **kwargs):
            captured.append(dict(kwargs))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cam_mod, "Camera", SpyCamera)

    # Case A: shared I2C from control.laserhead.laserhead
    fake_i2c = object()
    monkeypatch.setattr(laserhead, "i2c", fake_i2c, raising=False)
    cam_mod.CameraController()
    assert captured[-1].get("i2c") is fake_i2c
    assert "sda_pin" not in captured[-1]
    assert "scl_pin" not in captured[-1]

    # Case B: no shared I2C -> falls back to configured sda_pin/scl_pin
    monkeypatch.delattr(laserhead, "i2c", raising=False)
    cam_mod.CameraController()
    assert "i2c" not in captured[-1]
    assert captured[-1]["sda_pin"] == 18
    assert captured[-1]["scl_pin"] == 17

    # Case C: explicit i2c argument overrides module lookup
    explicit_i2c = object()
    cam_mod.CameraController(i2c=explicit_i2c)
    assert captured[-1].get("i2c") is explicit_i2c
    assert "sda_pin" not in captured[-1]
    assert "scl_pin" not in captured[-1]


def test_print_loop_realigns_facet_offset_every_lane(tmp_path, monkeypatch, caplog):
    """Verify print_loop re-sends offset_0 alignment lines at the start of every lane (and skips for singlefacet)."""
    import logging
    import struct
    import zlib

    from control import constants
    from control.laserhead.base import BaseLaserhead, _parse_job_suffix

    assert _parse_job_suffix("job_e4_fcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_lcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_flcor.pat") == (4, True)
    assert _parse_job_suffix("job_e4_cor.pat") == (4, True)
    assert _parse_job_suffix("job_e1_nocor.pat") == (1, False)

    lh = BaseLaserhead()

    def build_pat(filename: str, lanes: int, facets_lane: int, steps_line: float) -> str:
        compressor = zlib.compressobj()
        pat_bytes = bytearray()
        pat_bytes.extend(
            compressor.compress(struct.pack("<fII", 1.5, facets_lane, lanes))
        )
        for lane_idx in range(lanes):
            direction = 1 if lane_idx % 2 == 0 else 0
            for _ in range(facets_lane):
                line_bytes = lh.events_to_byte_list(
                    [(100, 255), (200, 0)], steps_line=steps_line, direction=direction
                )
                for pkt in lh.byte_to_cmd_list(line_bytes):
                    pat_bytes.extend(compressor.compress(pkt))
        pat_bytes.extend(compressor.flush())
        (tmp_path / filename).write_bytes(bytes(pat_bytes))
        return filename

    fname_multi = build_pat("realign_3lanes_e4_cor.pat", lanes=3, facets_lane=4, steps_line=0.25)
    fname_single = build_pat("single_2lanes_e1_nocor.pat", lanes=2, facets_lane=2, steps_line=1.0)

    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "home_before_print", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "use_custom_start", False)

    async def fast_sleep(_delay):
        return None

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)

    async def fake_remap(facet_id=0):
        return 2

    monkeypatch.setattr(lh, "remap", fake_remap)

    events_log: list[tuple] = []
    fifo_waits: list[float] = []
    orig_gotopoint = lh.gotopoint
    orig_write_events = lh.write_events
    orig_write_line = lh.write_line
    orig_send_command = lh.send_command
    orig_wait_fifo = lh.wait_fifo_empty

    async def spy_wait_fifo_empty(poll_interval=0.01, check_sensors=False, timeout=5.0):
        fifo_waits.append(float(timeout))
        events_log.append(("wait_fifo", float(timeout)))
        return await orig_wait_fifo(
            poll_interval=poll_interval, check_sensors=check_sensors, timeout=timeout
        )

    async def spy_gotopoint(position, **kwargs):
        if not kwargs.get("absolute", True):
            events_log.append(("lane_move", list(position)))
        return await orig_gotopoint(position, **kwargs)

    async def spy_write_events(events, steps_line=1, direction=0, repetitions=1, facet=None):
        events_log.append(("align_line", steps_line, lh.enable_steppers))
        return await orig_write_events(
            events,
            steps_line=steps_line,
            direction=direction,
            repetitions=repetitions,
            facet=facet,
        )

    async def spy_write_line(bit_lst, steps_line=1, direction=0, repetitions=1, facet=None):
        if len(bit_lst) == 0:
            events_log.append(("end_lane", lh.enable_steppers))
        return await orig_write_line(
            bit_lst,
            steps_line=steps_line,
            direction=direction,
            repetitions=repetitions,
            facet=facet,
        )

    async def spy_send_command(command, timeout=0):
        if hasattr(command, "__len__") and len(command) > 0:
            n_lines = lh._count_scanlines_in_command(command)
            if n_lines > 0:
                events_log.append(("scanlines", n_lines, lh.enable_steppers))
        return await orig_send_command(command, timeout=timeout)

    monkeypatch.setattr(lh, "gotopoint", spy_gotopoint)
    monkeypatch.setattr(lh, "write_events", spy_write_events)
    monkeypatch.setattr(lh, "write_line", spy_write_line)
    monkeypatch.setattr(lh, "send_command", spy_send_command)
    monkeypatch.setattr(lh, "wait_fifo_empty", spy_wait_fifo_empty)

    # Case 1: 3-lane corrected pattern with offset_0=2 -> 2 alignment lines before EVERY lane
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "singlefacet", False)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 1)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="control.laserhead.base"):
        asyncio.run(lh.print_loop(fname_multi))

    assert any(f"Printing '{fname_multi}'" in m for m in caplog.messages)
    assert any(f"Finished exposure of '{fname_multi}'" in m for m in caplog.messages)
    assert events_log == [
        ("align_line", 0, True),
        ("align_line", 0, True),
        ("scanlines", 4, True),
        ("end_lane", True),
        ("wait_fifo", 60.0),
        ("lane_move", [0, 1.5, 0]),
        ("align_line", 0, True),
        ("align_line", 0, True),
        ("scanlines", 4, True),
        ("end_lane", True),
        ("wait_fifo", 60.0),
        ("lane_move", [0, 1.5, 0]),
        ("align_line", 0, True),
        ("align_line", 0, True),
        ("scanlines", 4, True),
        ("end_lane", True),
        ("wait_fifo", 60.0),
        ("wait_fifo", 30.0),
    ]

    # Case 2: singlefacet=True skips offset_0 alignment lines
    events_log.clear()
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "singlefacet", True)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 1)
    asyncio.run(lh.print_loop(fname_single))

    align_calls = [ev for ev in events_log if ev[0] == "align_line"]
    assert align_calls == []
