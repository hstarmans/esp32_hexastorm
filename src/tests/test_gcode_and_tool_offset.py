import asyncio
import copy
import json
import math
import struct
import zlib

import pytest

from control import constants, webapp
from control.laserhead import base as base_mod
from control.laserhead import laserhead
from control.laserhead.base import _linearize_arc_xy, _parse_gcode_words
from microdot.test_client import TestClient


@pytest.fixture(autouse=True)
def isolate_machine_state(tmp_path, monkeypatch):
    """Isolate CONFIG, NVS writes, job folder, and laserhead state across tests."""
    orig_cfg = copy.deepcopy(constants.CONFIG)
    orig_pos = laserhead._position.copy()
    orig_woff = laserhead._work_offset.copy()
    orig_steppers = laserhead.enable_steppers
    orig_state = copy.deepcopy(laserhead._state)
    orig_stop_set = laserhead._stop.is_set()
    orig_pause_set = laserhead._pause.is_set()

    monkeypatch.setattr(webapp, "update_config", lambda: None)
    monkeypatch.setattr(constants, "update_config", lambda: None)
    monkeypatch.setattr(constants.NVS_STORE, "_save_mock", lambda: None)
    monkeypatch.setattr(base_mod.NVS_STORE, "_save_mock", lambda: None)
    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))

    laserhead._position[:] = 0.0
    laserhead._work_offset[:] = 0.0
    laserhead.enable_steppers = False
    laserhead.reset_state()
    laserhead._stop.clear()
    laserhead._pause.clear()
    webapp.devicestate.update()

    try:
        yield tmp_path
    finally:
        constants.CONFIG.clear()
        constants.CONFIG.update(orig_cfg)
        laserhead._position[:] = orig_pos
        laserhead._work_offset[:] = orig_woff
        laserhead.enable_steppers = orig_steppers
        laserhead._state.clear()
        laserhead._state.update(orig_state)
        if orig_stop_set:
            laserhead._stop.set()
        else:
            laserhead._stop.clear()
        if orig_pause_set:
            laserhead._pause.set()
        else:
            laserhead._pause.clear()
        webapp.devicestate.update()


def test_parse_gcode_words_and_arc_helpers():
    """Verify G-code comment/compact word parsing and G2/G3 arc linearization."""
    assert _parse_gcode_words("N10 G01X10.5Y-2.5F300 ; cut") == [
        ("G", 1.0),
        ("X", 10.5),
        ("Y", -2.5),
        ("F", 300.0),
    ]
    assert _parse_gcode_words("G1 (mid comment) X5 Y6 (end)") == [
        ("G", 1.0),
        ("X", 5.0),
        ("Y", 6.0),
    ]
    assert _parse_gcode_words("; only a comment") == []

    # Quarter CCW arc around (0, 0) with radius 10 and helical Z
    ccw_pts = _linearize_arc_xy(
        10.0, 0.0, 0.0, 0.0, 10.0, -0.5, is_ccw=True, i_off=-10.0, j_off=0.0
    )
    assert len(ccw_pts) >= 4
    assert ccw_pts[-1] == pytest.approx([0.0, 10.0, -0.5])
    for x, y, _z in ccw_pts:
        assert math.sqrt(x * x + y * y) == pytest.approx(10.0, abs=1e-4)

    # Full 360-deg CW circle around (0, 0)
    circle_pts = _linearize_arc_xy(
        10.0, 0.0, 0.0, 10.0, 0.0, 0.0, is_ccw=False, i_off=-10.0, j_off=0.0
    )
    assert circle_pts[-1] == pytest.approx([10.0, 0.0, 0.0])
    assert min(pt[0] for pt in circle_pts) == pytest.approx(-10.0, abs=0.05)

    # Positive R (minor <= 180 deg) vs negative R (major > 180 deg)
    minor = _linearize_arc_xy(10.0, 0.0, 0.0, 0.0, 10.0, 0.0, is_ccw=True, radius=10.0)
    major = _linearize_arc_xy(10.0, 0.0, 0.0, 0.0, 10.0, 0.0, is_ccw=True, radius=-10.0)
    assert len(major) > len(minor) * 2
    # Major CCW arc from (10, 0) to (0, 10) has center (10, 10) and sweeps > 180 deg through (20, 10) & (10, 20)
    assert max(pt[0] for pt in major) > 19.0
    assert max(pt[1] for pt in major) > 19.0

    with pytest.raises(ValueError, match="diameter"):
        _linearize_arc_xy(0.0, 0.0, 0.0, 10.0, 0.0, 0.0, is_ccw=True, radius=2.0)


def test_execute_gcode_modal_compact_arcs_dwell_and_cleanup(tmp_path, monkeypatch):
    """Verify execute_gcode clears stale flags, runs compact/modal/arc blocks, and cleans up."""
    gcode_file = tmp_path / "board_outline.gcode"
    gcode_file.write_text(
        "\n".join(
            [
                "(Mill PCB outline)",
                "G21 G90",
                "M3 S200",
                "G0 Z2.0",
                "G1X10Y0F600 ; compact token motion",
                "Y10 (modal G1 continues here)",
                "G3 X0 Y20 I-10 J0",
                "G2 X10 Y30 R10.0 Z1.0",
                "G91",
                "G0 X-5 Y-5",
                "G90",
                "G4 P0.01",
                "M5",
                "M30",
                "G0 X99 Y99 ; must not run after M30",
            ]
        ),
        encoding="utf-8",
    )

    # Simulate stale stop/pause flags left over from an earlier abort
    laserhead._stop.set()
    laserhead._pause.set()

    moves = []
    spindle_events = []
    orig_gotopoint = laserhead.gotopoint
    orig_set_spindle = laserhead.set_spindle

    async def spy_gotopoint(
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        moves.append((list(position), speed, absolute, workspace))
        # Apply coordinate update instantly without sleeping in 300ms chunks per arc segment
        laserhead._validate_target_position(
            position, absolute=absolute, workspace=workspace
        )
        laserhead._update_coordinates(position, absolute=absolute, workspace=workspace)

    async def spy_spindle(value):
        spindle_events.append(int(value))
        await orig_set_spindle(value)

    monkeypatch.setattr(laserhead, "gotopoint", spy_gotopoint)
    monkeypatch.setattr(laserhead, "set_spindle", spy_spindle)

    asyncio.run(laserhead.execute_gcode("board_outline.gcode", spindle_spinup_s=0.01))

    assert laserhead.state["error_message"] is None
    assert laserhead.state["printing"] is False
    assert laserhead.state["paused"] is False
    assert laserhead.enable_steppers is False
    assert laserhead.wpos == pytest.approx([5.0, 25.0, 1.0])
    assert spindle_events[0] == 200
    assert spindle_events[-1] == 0
    assert all(m[0][:2] != [99.0, 99.0] for m in moves)
    assert laserhead.state["job"]["totallines"] == 15
    assert laserhead.state["job"]["currentline"] >= 14
    monkeypatch.setattr(laserhead, "gotopoint", orig_gotopoint)


def test_execute_gcode_custom_origin_and_error_handling(tmp_path, monkeypatch):
    """Verify use_custom_start, G20 rejection, and cleanup on soft-limit error."""
    async def fast_gotopoint(
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        laserhead._validate_target_position(
            position, absolute=absolute, workspace=workspace
        )
        laserhead._update_coordinates(position, absolute=absolute, workspace=workspace)

    monkeypatch.setattr(laserhead, "gotopoint", fast_gotopoint)

    # 1. use_custom_start overrides WPOS zero at job start
    custom_gc = tmp_path / "custom.nc"
    custom_gc.write_text("G90 G0 X10 Y5\n", encoding="utf-8")
    constants.CONFIG["defaultprint"]["use_custom_start"] = True
    constants.CONFIG["defaultprint"]["workspace_origin"] = [12.0, 8.0, 0.0]

    asyncio.run(laserhead.execute_gcode("custom.nc", spindle_spinup_s=0.0))
    assert laserhead.state["error_message"] is None
    assert laserhead.wpos == pytest.approx([10.0, 5.0, 0.0])
    assert laserhead.mpos == pytest.approx([22.0, 13.0, 0.0])

    # 2. G20 inches must abort with clear UI error and turn spindle off
    constants.CONFIG["defaultprint"]["use_custom_start"] = False
    inch_gc = tmp_path / "inch.gcode"
    inch_gc.write_text("M3 S150\nG20\nG1 X1\n", encoding="utf-8")
    asyncio.run(laserhead.execute_gcode("inch.gcode", spindle_spinup_s=0.0))
    assert "G20" in (laserhead.state["error_message"] or "")
    assert laserhead.state["components"]["spindle"] == 0
    assert not laserhead.enable_steppers
    assert not laserhead.state["printing"]

    # 3. Soft-limit error leaves spindle off and printing cleared
    oob_gc = tmp_path / "oob.gcode"
    oob_gc.write_text("M3 S180\nG0 X9999\n", encoding="utf-8")
    asyncio.run(laserhead.execute_gcode("oob.gcode", spindle_spinup_s=0.0))
    assert "exceeds max limit" in (laserhead.state["error_message"] or "")
    assert laserhead.state["components"]["spindle"] == 0
    assert not laserhead.enable_steppers
    assert not laserhead.state["printing"]


def test_laser_print_loop_always_uses_laser_zero_and_webapp(tmp_path, monkeypatch):
    """Verify print_loop always moves laser to Laser Zero (-offset_x, -offset_y) and supports custom MPOS."""
    # Minimal valid zlib-compressed .pat header with 0 lanes
    pat_file = tmp_path / "pcb_e1_nocor.pat"
    pat_file.write_bytes(zlib.compress(struct.pack("<fII", 5.6, 4, 0)))

    constants.CONFIG["tools"] = {"laser": {"offset_x": -10.0, "offset_y": -10.0}}
    constants.CONFIG["defaultprint"]["home_before_print"] = False
    constants.CONFIG["defaultprint"]["use_custom_start"] = False

    moves = []

    async def fast_gotopoint(
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        moves.append(list(position))
        laserhead._validate_target_position(
            position, absolute=absolute, workspace=workspace
        )
        laserhead._update_coordinates(position, absolute=absolute, workspace=workspace)

    async def noop_sleep(_secs):
        return None

    monkeypatch.setattr(laserhead, "gotopoint", fast_gotopoint)
    monkeypatch.setattr(base_mod.asyncio, "sleep", noop_sleep)

    # Even if an older config.json still has apply_laser_offset=False, laser jobs must use Laser Zero
    constants.CONFIG["defaultprint"]["apply_laser_offset"] = False
    asyncio.run(laserhead.print_loop("pcb_e1_nocor.pat"))
    assert moves[0][:2] == pytest.approx([10.0, 10.0])
    assert moves[-1][:2] == pytest.approx([10.0, 10.0])

    # use_custom_start places the laser directly at custom MPOS (X, Y) regardless of laser offset
    moves.clear()
    constants.CONFIG["defaultprint"]["use_custom_start"] = True
    constants.CONFIG["defaultprint"]["workspace_origin"] = [25.0, 30.0, 0.0]
    asyncio.run(laserhead.print_loop("pcb_e1_nocor.pat"))
    assert laserhead.mpos[:2] == pytest.approx([25.0, 30.0])
    assert laserhead.laser_wpos[:2] == pytest.approx([0.0, 0.0])
    constants.CONFIG["defaultprint"]["use_custom_start"] = False

    # Verify /print/control endpoint starts laser jobs cleanly without apply_laser_offset
    async def run_endpoint():
        monkeypatch.setattr(laserhead, "print_loop", lambda _f: asyncio.sleep(0))
        client = TestClient(webapp.app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )
        res = await client.post(
            "/print/control",
            body=json.dumps(
                {
                    "action": "start",
                    "file": "pcb_e1_nocor.pat",
                    "laserpower": 120,
                    "line_spacing_um": 10.0,
                    "singlefacet": False,
                    "lanewidth_correction": 0.0,
                    "workspace_origin": [0, 0, 0],
                    "home_before_print": False,
                    "use_custom_start": False,
                }
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res.status_code == 200

    asyncio.run(run_endpoint())


def test_laser_only_zero_and_print_loop_avoids_soft_limits(tmp_path, monkeypatch):
    """Laser-only zeroing must put laser_wpos at (0,0,0) and avoid soft-limit crashes."""
    pat_file = tmp_path / "laser_only_e1_nocor.pat"
    pat_file.write_bytes(zlib.compress(struct.pack("<fII", 5.6, 4, 0)))

    constants.CONFIG["tools"] = {
        "active": "laser",
        "laser": {"offset_x": 35.0, "offset_y": -12.5, "offset_z": 5.0},
    }
    constants.CONFIG["defaultprint"]["home_before_print"] = False
    constants.CONFIG["defaultprint"]["use_custom_start"] = False

    laserhead._position[:] = [5.0, 5.0, 15.0]
    asyncio.run(laserhead.set_workspace_zero([1, 1, 1], tool="laser"))
    assert laserhead.laser_wpos == pytest.approx([0.0, 0.0, 0.0])
    assert laserhead._work_offset.tolist() == pytest.approx([40.0, -7.5, 20.0])

    # Simulated move slightly away from Laser Zero before starting exposure
    laserhead._position[:] = [20.0, 20.0, 25.0]
    visited_mpos = []

    async def fast_gotopoint(
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        laserhead._validate_target_position(
            position, absolute=absolute, workspace=workspace
        )
        laserhead._update_coordinates(position, absolute=absolute, workspace=workspace)
        visited_mpos.append(list(laserhead.mpos))

    async def noop_sleep(_secs):
        return None

    monkeypatch.setattr(laserhead, "gotopoint", fast_gotopoint)
    monkeypatch.setattr(base_mod.asyncio, "sleep", noop_sleep)

    asyncio.run(laserhead.print_loop("laser_only_e1_nocor.pat"))
    assert visited_mpos[0] == pytest.approx([5.0, 5.0, 15.0])
    assert visited_mpos[-1] == pytest.approx([5.0, 5.0, 15.0])
    assert laserhead.state["error_message"] is None

    # If Z was never zeroed (_work_offset[2]==0 and offset_z==0), keep manual Z unchanged
    visited_mpos.clear()
    constants.CONFIG["tools"]["laser"] = {
        "offset_x": 0.0,
        "offset_y": 0.0,
        "offset_z": 0.0,
    }
    laserhead._position[:] = [10.0, 10.0, 12.0]
    laserhead._work_offset[:] = [10.0, 10.0, 0.0]
    asyncio.run(laserhead.print_loop("laser_only_e1_nocor.pat"))
    assert visited_mpos[0] == pytest.approx([10.0, 10.0, 12.0])
    assert visited_mpos[-1] == pytest.approx([10.0, 10.0, 12.0])


def test_coupled_tools_teach_offset_and_webapp_endpoints(monkeypatch):
    """Verify active tool switching, Teach Laser Offset (X/Y/Z), and tool-aware /gotopoint."""

    async def fast_gotopoint(
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        laserhead._validate_target_position(
            position, absolute=absolute, workspace=workspace
        )
        laserhead._update_coordinates(position, absolute=absolute, workspace=workspace)

    monkeypatch.setattr(laserhead, "gotopoint", fast_gotopoint)

    async def run():
        client = TestClient(webapp.app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # Invalid tool name rejected
        res_bad = await client.post(
            "/api/tools/active",
            body=json.dumps({"tool": "plasma"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_bad.status_code == 400

        # 1. Switch to spindle, move to corner & surface (50, 40, 15), Zero All
        res_spindle = await client.post(
            "/api/tools/active",
            body=json.dumps({"tool": "spindle"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_spindle.status_code == 200
        assert isinstance(res_spindle.json, dict)
        assert res_spindle.json["active_tool"] == "spindle"

        laserhead._position[:] = [50.0, 40.0, 15.0]
        res_zero = await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [1, 1, 1], "tool": "spindle"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_zero.status_code == 200
        assert isinstance(res_zero.json, dict)
        assert res_zero.json["wpos"] == pytest.approx([0.0, 0.0, 0.0])

        # 2. Jog Laser dot sharp onto that exact same corner/surface -> Teach Offset
        laserhead._position[:] = [15.0, 52.5, 22.0]
        res_teach = await client.post(
            "/api/tools/teach_laser_offset",
            body=json.dumps({}),
            headers={"Content-Type": "application/json"},
        )
        assert res_teach.status_code == 200
        assert isinstance(res_teach.json, dict)
        taught = res_teach.json["tools"]["laser"]
        assert taught["offset_x"] == pytest.approx(35.0)
        assert taught["offset_y"] == pytest.approx(-12.5)
        assert taught["offset_z"] == pytest.approx(-7.0)
        assert res_teach.json["laser_wpos"] == pytest.approx([0.0, 0.0, 0.0])

        # 3. Switch to Laser, jog away, then Go To Laser Work Zero (0,0,0) -> returns to Laser MPOS (15, 52.5, 22)
        res_laser = await client.post(
            "/api/tools/active",
            body=json.dumps({"tool": "laser"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_laser.status_code == 200
        assert isinstance(res_laser.json, dict)
        assert res_laser.json["active_tool"] == "laser"

        laserhead._position[:] = [80.0, 80.0, 30.0]
        res_goto_laser = await client.post(
            "/gotopoint",
            body=json.dumps(
                {
                    "position": [0.0, 0.0, 0.0],
                    "absolute": True,
                    "workspace": True,
                    "tool": "laser",
                }
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res_goto_laser.status_code == 200
        assert isinstance(res_goto_laser.json, dict)
        assert res_goto_laser.json["mpos"] == pytest.approx([15.0, 52.5, 22.0])
        assert res_goto_laser.json["laser_wpos"] == pytest.approx([0.0, 0.0, 0.0])

        # 4. Go To Spindle Work Zero (0,0,0) -> returns to Spindle MPOS (50, 40, 15)
        res_goto_spindle = await client.post(
            "/gotopoint",
            body=json.dumps(
                {
                    "position": [0.0, 0.0, 0.0],
                    "absolute": True,
                    "workspace": True,
                    "tool": "spindle",
                }
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res_goto_spindle.status_code == 200
        assert isinstance(res_goto_spindle.json, dict)
        assert res_goto_spindle.json["mpos"] == pytest.approx([50.0, 40.0, 15.0])
        assert res_goto_spindle.json["wpos"] == pytest.approx([0.0, 0.0, 0.0])

    asyncio.run(run())


def test_tools_linked_and_unlinked_zeroing():
    """Verify Linked vs Unlinked zeroing for Laser and Spindle (full and per-axis)."""

    async def run():
        client = TestClient(webapp.app)
        await client.post(
            "/",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body="password=hex",
        )

        # Invalid linked payload rejected
        res_bad = await client.post(
            "/api/tools/linked",
            body=json.dumps({"linked": "yes"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_bad.status_code == 400

        # 1. Start with Spindle Zero at (50, 40, 15) and switch to Unlinked
        laserhead._position[:] = [50.0, 40.0, 15.0]
        await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [1, 1, 1], "tool": "spindle"}),
            headers={"Content-Type": "application/json"},
        )
        res_unlinked = await client.post(
            "/api/tools/linked",
            body=json.dumps({"linked": False}),
            headers={"Content-Type": "application/json"},
        )
        assert res_unlinked.status_code == 200
        assert isinstance(res_unlinked.json, dict)
        assert res_unlinked.json["tools_linked"] is False

        # 2. Unlinked Laser Zero All at (15, 52.5, 22) -> keeps Spindle Zero, learns offset (35, -12.5, -7)
        laserhead._position[:] = [15.0, 52.5, 22.0]
        res_lzero = await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [1, 1, 1], "tool": "laser"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_lzero.status_code == 200
        assert isinstance(res_lzero.json, dict)
        assert res_lzero.json["laser_wpos"] == pytest.approx([0.0, 0.0, 0.0])
        assert res_lzero.json["tools"]["laser"] == pytest.approx(
            {"offset_x": 35.0, "offset_y": -12.5, "offset_z": -7.0}
        )
        # Spindle Zero did not move!
        assert laserhead._work_offset.tolist() == pytest.approx([50.0, 40.0, 15.0])

        # 3. Single-axis Unlinked Laser Z=0 at Z=25 -> only offset_z changes (-10.0), X/Y unchanged
        laserhead._position[:] = [15.0, 52.5, 25.0]
        res_z = await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [0, 0, 1], "tool": "laser"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_z.status_code == 200
        assert isinstance(res_z.json, dict)
        assert res_z.json["tools"]["laser"] == pytest.approx(
            {"offset_x": 35.0, "offset_y": -12.5, "offset_z": -10.0}
        )

        # 4. Unlinked Spindle Zero X/Y at (60, 45, 25) -> Laser X/Y zero stays at (15, 52.5), offset becomes (45, -7.5, -10)
        laserhead._position[:] = [60.0, 45.0, 25.0]
        res_szero = await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [1, 1, 0], "tool": "spindle"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_szero.status_code == 200
        assert isinstance(res_szero.json, dict)
        assert res_szero.json["wpos"][:2] == pytest.approx([0.0, 0.0])
        assert res_szero.json["tools"]["laser"] == pytest.approx(
            {"offset_x": 45.0, "offset_y": -7.5, "offset_z": -10.0}
        )
        assert laserhead._work_offset.tolist() == pytest.approx([60.0, 45.0, 15.0])

        # 5. Re-link and zero Spindle at (80, 70, 20) -> preserves learned offset (45, -7.5, -10) and shifts Laser Zero too
        res_linked = await client.post(
            "/api/tools/linked",
            body=json.dumps({"linked": True}),
            headers={"Content-Type": "application/json"},
        )
        assert res_linked.status_code == 200
        assert isinstance(res_linked.json, dict)
        assert res_linked.json["tools_linked"] is True

        laserhead._position[:] = [80.0, 70.0, 20.0]
        res_coupled = await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [1, 1, 1], "tool": "spindle"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_coupled.status_code == 200
        assert isinstance(res_coupled.json, dict)
        assert res_coupled.json["wpos"] == pytest.approx([0.0, 0.0, 0.0])
        assert res_coupled.json["tools"]["laser"] == pytest.approx(
            {"offset_x": 45.0, "offset_y": -7.5, "offset_z": -10.0}
        )
        # Laser Zero shifted to Spindle Zero - offset = (35, 77.5, 30)
        assert res_coupled.json["laser_wpos"] == pytest.approx([45.0, -7.5, -10.0])

    asyncio.run(run())
