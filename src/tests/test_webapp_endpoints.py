import asyncio
import copy
import gzip
import json
import re
from pathlib import Path
from typing import Any

import pytest

import vendor_assets
from control import constants, webapp
from control.camera import camera
from control.laserhead import base as base_mod
from control.laserhead import laserhead
from microdot.test_client import TestClient

_REAL_UPDATE_CONFIG = constants.update_config


@pytest.fixture(autouse=True)
def isolate_webapp_state(monkeypatch):
    """Isolate CONFIG, NVS writes, and laserhead state across endpoint tests."""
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

    laserhead._position[:] = 0.0
    laserhead._work_offset[:] = 0.0
    laserhead.enable_steppers = False
    laserhead.state["printing"] = False
    laserhead.state["paused"] = False
    laserhead.state["estop"] = False
    laserhead.state["error_message"] = None
    laserhead.state["components"].update(
        {
            "laser": False,
            "diodetest": None,
            "rotating": False,
            "spindle": 0,
            "fan": 0,
        }
    )
    laserhead._stop.clear()
    laserhead._pause.clear()
    webapp.devicestate.update()

    try:
        yield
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


def _json(res) -> dict[str, Any]:
    assert isinstance(res.json, dict)
    return res.json


def _text(res) -> str:
    assert res.text is not None
    return res.text


async def login(client: TestClient, password: str = "hex"):
    """Authenticate a Microdot TestClient session via POST /."""
    return await client.post(
        "/",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=f"password={password}",
    )


def test_auth_login_logout_and_template_render():
    """Verify login/logout session flow, 401/302 guards, and home.html UI rendering."""

    async def run():
        client = TestClient(webapp.app)

        res_login_page = await client.get("/")
        assert res_login_page.status_code == 200
        login_html = _text(res_login_page)
        assert "Enter System" in login_html
        assert 'name="password"' in login_html

        unauth_api_calls = [
            ("GET", "/api/settings", None),
            ("POST", "/gotopoint", {"position": [1, 1, 0], "absolute": True, "workspace": False}),
            ("POST", "/control/laser", {}),
            ("POST", "/upload", b"123"),
            ("POST", "/deletefile", {"file": "missing.pat"}),
        ]
        for method, path, payload in unauth_api_calls:
            res_unauth = await client.request(method, path, body=payload)
            assert res_unauth.status_code == 401
            assert res_unauth.json == {"error": "Unauthorized"}

        res_unauth_logout = await client.get("/logout")
        assert res_unauth_logout.status_code == 302
        assert res_unauth_logout.headers.get("Location") == "/"

        res_bad_login = await login(client, password="wrong")
        assert res_bad_login.status_code == 302
        res_still_unauth = await client.get("/api/settings")
        assert res_still_unauth.status_code == 401

        res_ok_login = await login(client, password="hex")
        assert res_ok_login.status_code == 302

        res_home = await client.get("/")
        assert res_home.status_code == 200
        home_html = _text(res_home)
        assert 'id="cameraPanel"' in home_html
        assert 'x-data="movement"' in home_html
        assert 'x-data="commands"' in home_html
        assert 'x-data="printLauncher"' in home_html
        assert "window.__INITIAL_FILES__" in home_html
        assert 'x-for="file in $store.machine.files"' in home_html
        assert "static/home.js" in home_html
        assert "Facet Offsets (Camera Calibration)" in home_html
        assert "calibration.lanes.scan_scale" in home_html
        assert "fileCorrectionStatus" in home_html
        assert "hasPreview" in home_html
        assert 'x-show="canEditAdvancedSettings"' in home_html
        assert 'x-data="printPreview"' in home_html
        assert "progressOverlay" in home_html
        assert 'id="lanewidthcorrection"' not in home_html
        assert 'id="modecnc"' not in home_html
        assert 'id="modelaser"' not in home_html
        assert "Lane Width Correction" not in home_html

        res_logout = await client.get("/logout")
        assert res_logout.status_code == 302
        res_after_logout = await client.get("/api/settings")
        assert res_after_logout.status_code == 401

    asyncio.run(run())


def test_motion_workspace_and_estop_endpoints():
    """Verify gotopoint, soft limits, clearerror, workspace zero, home, and E-stop lock."""

    async def run():
        client = TestClient(webapp.app)
        await login(client)

        res_move = await client.post(
            "/gotopoint",
            body=json.dumps(
                {"position": [10.0, 5.0, 1.0], "absolute": True, "workspace": False}
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res_move.status_code == 200
        assert _json(res_move)["mpos"] == pytest.approx([10.0, 5.0, 1.0])

        res_zero = await client.post(
            "/setworkspacezero",
            body=json.dumps({"axes": [1, 1, 0]}),
            headers={"Content-Type": "application/json"},
        )
        assert res_zero.status_code == 200
        assert _json(res_zero)["wpos"][:2] == pytest.approx([0.0, 0.0])

        res_home = await client.post(
            "/home",
            body=json.dumps({"axes": [1, 0, 0]}),
            headers={"Content-Type": "application/json"},
        )
        assert res_home.status_code == 200
        assert _json(res_home)["mpos"][0] == pytest.approx(0.0)

        res_oob = await client.post(
            "/gotopoint",
            body=json.dumps(
                {"position": [9999.0, 0.0, 0.0], "absolute": True, "workspace": False}
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res_oob.status_code == 400
        assert "error" in _json(res_oob)
        assert laserhead.state["error_message"] is not None

        res_clear = await client.post("/clearerror")
        assert res_clear.status_code == 200
        assert _json(res_clear)["error_message"] is None

        res_abort = await client.post("/control/abort")
        assert res_abort.status_code == 200
        assert _json(res_abort)["estop"] is True

        res_locked = await client.post(
            "/gotopoint",
            body=json.dumps(
                {"position": [5.0, 5.0, 0.0], "absolute": True, "workspace": False}
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res_locked.status_code == 400
        assert "E-STOP" in _json(res_locked)["error"]

        res_reset = await client.post("/control/reset")
        assert res_reset.status_code == 200
        reset_data = _json(res_reset)
        assert reset_data["estop"] is False
        assert reset_data["error_message"] is None

    asyncio.run(run())


def test_peripheral_controls_and_printing_guards(monkeypatch):
    """Verify peripheral controls, facet mean persistence, and 409 guards while printing."""
    diodetest_calls = []

    async def fake_test_diode():
        diodetest_calls.append(True)

    monkeypatch.setattr(laserhead, "test_diode", fake_test_diode)

    async def run():
        client = TestClient(webapp.app)
        await login(client)

        res_laser = await client.post("/control/laser")
        assert res_laser.status_code == 200
        assert _json(res_laser)["components"]["laser"] is True

        res_prism = await client.post("/control/prism")
        assert res_prism.status_code == 200
        assert _json(res_prism)["components"]["rotating"] is True

        res_spindle = await client.post(
            "/control/spindle",
            body=json.dumps({"value": 128}),
            headers={"Content-Type": "application/json"},
        )
        assert res_spindle.status_code == 200
        assert _json(res_spindle)["components"]["spindle"] == 128

        res_fan = await client.post(
            "/control/fan",
            body=json.dumps({"value": 200}),
            headers={"Content-Type": "application/json"},
        )
        assert res_fan.status_code == 200
        assert _json(res_fan)["components"]["fan"] == 200

        res_save_empty = await client.post("/control/save_facet_means")
        assert res_save_empty.status_code == 400

        laserhead.state["components"]["diodetest"] = {
            "facets": {
                "0": {"mean_ms": 5.01},
                "1": {"mean_ms": 5.02},
                "2": {"mean_ms": 4.99},
                "3": {"mean_ms": 5.00},
            }
        }
        res_save_ok = await client.post("/control/save_facet_means")
        assert res_save_ok.status_code == 200
        assert constants.CONFIG["laserhead"]["facetmeans"] == [5.01, 5.02, 4.99, 5.00]
        assert _json(res_save_ok)["components"]["diodetest"]["facets"]["0"]["delta_mean_ms"] == 0.0

        res_diode = await client.post("/control/diodetest")
        assert res_diode.status_code == 200
        assert res_diode.json == {"status": "started"}
        await asyncio.sleep(0)
        assert len(diodetest_calls) == 1

        laserhead.state["printing"] = True
        for path, body in (
            ("/control/laser", {}),
            ("/control/prism", {}),
            ("/control/diodetest", {}),
            ("/control/save_facet_means", {}),
            (
                "/print/control",
                {
                    "action": "start",
                    "file": "job_e1_nocor.pat",
                    "laserpower": 100,
                    "exposureperline": 1,
                    "singlefacet": False,
                    "lanewidth_correction": 0.0,
                    "workspace_origin": [0, 0, 0],
                    "home_before_print": False,
                    "use_custom_start": False,
                },
            ),
        ):
            res_busy = await client.post(
                path,
                body=json.dumps(body),
                headers={"Content-Type": "application/json"},
            )
            assert res_busy.status_code == 409

    asyncio.run(run())


def test_upload_and_delete_file_endpoints(tmp_path, monkeypatch):
    """Verify /upload validation, path sanitization, quota enforcement, and /deletefile."""
    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))

    async def run():
        client = TestClient(webapp.app)
        await login(client)

        res_empty = await client.post(
            "/upload",
            headers={"Content-Disposition": 'attachment; filename="empty.pat"'},
            body=b"",
        )
        assert res_empty.status_code == 400

        res_no_name = await client.post(
            "/upload",
            headers={"Content-Type": "application/octet-stream"},
            body=b"payload",
        )
        assert res_no_name.status_code == 400

        payload = b"HEXASTORM_PAT_DATA_1234"
        prev_ver = laserhead._state_version
        upload_waiter = asyncio.create_task(laserhead.statechange.wait())
        await asyncio.sleep(0)
        res_ok = await client.post(
            "/upload",
            headers={
                "Content-Disposition": 'attachment; filename="../../evil dir/board_e1_nocor.pat"',
                "Content-Type": "application/octet-stream",
            },
            body=payload,
        )
        assert res_ok.status_code == 200
        await asyncio.wait_for(upload_waiter, timeout=1.0)
        assert laserhead._state_version == prev_ver + 1
        expected_file = tmp_path / "board_e1_nocor.pat"
        assert expected_file.is_file()
        assert expected_file.read_bytes() == payload
        assert "board_e1_nocor.pat" in webapp.devicestate.data["files"]
        assert _json(res_ok)["files"] == webapp.devicestate.data["files"]

        res_second = await client.post(
            "/upload",
            headers={
                "Content-Disposition": 'attachment; filename="alpha_job.pat"',
                "Content-Type": "application/octet-stream",
            },
            body=b"ALPHA",
        )
        assert res_second.status_code == 200
        assert webapp.devicestate.data["files"] == [
            "alpha_job.pat",
            "board_e1_nocor.pat",
        ]
        assert _json(res_second)["files"] == webapp.devicestate.data["files"]

        monkeypatch.setitem(
            constants.CONFIG["webserver"], "max_content_length", 0.000001
        )
        res_quota = await client.post(
            "/upload",
            headers={"Content-Disposition": 'attachment; filename="too_big.pat"'},
            body=b"X" * 64,
        )
        assert res_quota.status_code == 413

        res_del_missing_param = await client.post(
            "/deletefile",
            body=json.dumps({}),
            headers={"Content-Type": "application/json"},
        )
        assert res_del_missing_param.status_code == 400

        res_del_404 = await client.post(
            "/deletefile",
            body=json.dumps({"file": "does_not_exist.pat"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_del_404.status_code == 404

        prev_ver = laserhead._state_version
        delete_waiter = asyncio.create_task(laserhead.statechange.wait())
        await asyncio.sleep(0)
        res_del_ok = await client.post(
            "/deletefile",
            body=json.dumps({"file": "board_e1_nocor.pat"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_del_ok.status_code == 200
        await asyncio.wait_for(delete_waiter, timeout=1.0)
        assert laserhead._state_version == prev_ver + 1
        assert not expected_file.exists()
        assert "board_e1_nocor.pat" not in webapp.devicestate.data["files"]
        assert webapp.devicestate.data["files"] == ["alpha_job.pat"]
        assert _json(res_del_ok)["files"] == webapp.devicestate.data["files"]

    asyncio.run(run())


def test_print_control_and_settings_and_ota_check(monkeypatch):
    """Verify /print/control lifecycle, /api/settings GET/POST, and /api/system/update/check."""
    started_files = []
    motor_apply_calls = []

    async def fake_print_loop(fname):
        started_files.append(fname)

    monkeypatch.setattr(laserhead, "print_loop", fake_print_loop)
    monkeypatch.setattr(
        laserhead, "apply_motor_settings", lambda: motor_apply_calls.append(True)
    )

    async def run():
        client = TestClient(webapp.app)
        await login(client)

        res_get = await client.get("/api/settings")
        assert res_get.status_code == 200
        settings_data = _json(res_get)
        assert set(settings_data.keys()) == {
            "wifi_login",
            "motors",
            "tools",
            "defaultprint",
            "calibration",
        }
        assert settings_data["calibration"]["lanes"]["scan_scale"] == 1.0
        assert settings_data["calibration"]["lanes"]["tilt_deg"] == 90.0

        updated_cal = dict(settings_data["calibration"])
        updated_cal["facets"] = {"0": {"scan": 0.01, "orth": -0.02}}
        updated_cal["lanes"] = {
            "scan_scale": 0.967,
            "step_scale": 1.005,
            "seam_offset_mm": -0.04,
            "bidir_v_offset_mm": 0.02,
            "tilt_deg": 90.25,
        }
        res_save_cal = await client.post(
            "/api/settings",
            body=json.dumps({"calibration": updated_cal}),
            headers={"Content-Type": "application/json"},
        )
        assert res_save_cal.status_code == 200
        assert constants.CONFIG["calibration"]["lanes"]["scan_scale"] == 0.967
        assert constants.CONFIG["calibration"]["facets"]["0"]["scan"] == 0.01

        updated_defaultprint = dict(settings_data["defaultprint"])
        updated_defaultprint["lanewidth_correction"] = 0.25
        res_save = await client.post(
            "/api/settings",
            body=json.dumps({"defaultprint": updated_defaultprint}),
            headers={"Content-Type": "application/json"},
        )
        assert res_save.status_code == 200
        assert _json(res_save)["status"] == "success"
        assert constants.CONFIG["defaultprint"]["lanewidth_correction"] == 0.25
        assert len(motor_apply_calls) == 2

        res_start = await client.post(
            "/print/control",
            body=json.dumps(
                {
                    "action": "start",
                    "file": "subdir/board_e1_nocor.pat",
                    "laserpower": 110,
                    "exposureperline": 2,
                    "singlefacet": False,
                    "workspace_origin": [1.0, 2.0, 0.0],
                    "home_before_print": False,
                    "use_custom_start": False,
                }
            ),
            headers={"Content-Type": "application/json"},
        )
        assert res_start.status_code == 200
        await asyncio.sleep(0)
        assert started_files == ["subdir_board_e1_nocor.pat"]

        res_pause = await client.post(
            "/print/control",
            body=json.dumps({"action": "pause"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_pause.status_code == 200
        assert _json(res_pause)["paused"] is True

        res_stop = await client.post(
            "/print/control",
            body=json.dumps({"action": "stop"}),
            headers={"Content-Type": "application/json"},
        )
        assert res_stop.status_code == 200
        assert laserhead._stop.is_set() is True

        monkeypatch.setattr(
            webapp.bootlib,
            "get_firmware_dct",
            lambda require_new=True: {"tag_name": "v9.9.9"},
        )
        res_upd_new = await client.get("/api/system/update/check")
        assert res_upd_new.status_code == 200
        upd_new_data = _json(res_upd_new)
        assert upd_new_data["update_available"] is True
        assert upd_new_data["latest_version"] == "v9.9.9"

        monkeypatch.setattr(
            webapp.bootlib,
            "get_firmware_dct",
            lambda require_new=True: {},
        )
        res_upd_none = await client.get("/api/system/update/check")
        assert res_upd_none.status_code == 200
        assert _json(res_upd_none)["update_available"] is False

    asyncio.run(run())


def test_static_files_and_path_traversal():
    """Verify public /static/ serving and rejection of '..' traversal attempts."""

    async def run():
        client = TestClient(webapp.app)

        res_js = await client.get("/static/home.js")
        assert res_js.status_code == 200
        assert "Alpine.store" in _text(res_js)

        res_trav = await client.get("/static/../config.json")
        assert res_trav.status_code == 404

        res_gz = await client.get("/static/vendor/bootstrap-5.3.3.min.css")
        assert res_gz.status_code == 200
        assert res_gz.headers["Content-Encoding"] == "gzip"
        assert res_gz.headers["Content-Type"] == "text/css"
        assert res_gz.headers["Cache-Control"] == "max-age=0"
        assert res_gz.body is not None
        assert gzip.decompress(res_gz.body).startswith(b"@charset")

    asyncio.run(run())


def test_vendor_files_are_immutable_on_esp32(monkeypatch):
    """Versioned /static/vendor/ files get a one-year immutable cache on the device."""
    monkeypatch.setattr(constants, "ESP32", True)

    async def run():
        client = TestClient(webapp.app)
        res = await client.get("/static/vendor/htmx-2.0.8.min.js")
        assert res.headers["Cache-Control"] == "max-age=31536000, immutable"
        res_js = await client.get("/static/home.js")
        assert res_js.headers["Cache-Control"] == "max-age=86400"

    asyncio.run(run())


def test_vendored_icon_subset_covers_templates():
    """Fails when a template uses a bi-* icon missing from the subset; run `uv run vendor-assets`."""
    header = (vendor_assets.HEADER_TEMPLATE).read_text(encoding="utf-8")
    css_name = re.search(r"/static/vendor/(bootstrap-icons-[0-9a-f]+\.css)", header)
    assert css_name, "base_header.html must link the subset icons stylesheet"
    css_gz = vendor_assets.VENDOR_DIR / (css_name.group(1) + ".gz")
    css = gzip.decompress(css_gz.read_bytes()).decode()
    shipped = set(re.findall(r"\.(bi-[a-z0-9-]+)::before", css))
    assert vendor_assets.used_icons() <= shipped
    font = re.search(r'url\("([^"]+\.woff2)"\)', css)
    assert font and (vendor_assets.VENDOR_DIR / font.group(1)).is_file()


def test_frontend_routes_match_registered_webapp_routes():
    """Verify every endpoint referenced in home.js and HTML templates exists in app.url_map."""
    root_dir = Path(__file__).resolve().parents[1] / "root"
    sources = [(root_dir / "static" / "home.js").read_text()]
    for html_path in sorted((root_dir / "templates").glob("*.html")):
        sources.append(html_path.read_text())

    combined = "\n".join(sources)
    patterns = [
        re.compile(r"""fetch\(\s*['"]([^'"?]+)"""),
        re.compile(r"""(?:window\.)?api\.post\(\s*['"]([^'"?]+)"""),
        re.compile(r"""xhr\.open\(\s*['"][A-Z]+['"]\s*,\s*['"]([^'"?]+)"""),
        re.compile(r"""EventSource\(\s*['"]([^'"?]+)"""),
        re.compile(r"""<a[^>]+href=['"](/[^'"]*?)['"]"""),
    ]
    extracted_paths = set()
    for pat in patterns:
        extracted_paths.update(pat.findall(combined))

    assert len(extracted_paths) >= 20
    missing = [
        path
        for path in sorted(extracted_paths)
        if not any(
            url_pattern.match(path) is not None
            for _, url_pattern, *_ in webapp.app.url_map
        )
    ]
    assert not missing, f"Frontend references unregistered routes: {missing}"


def test_save_settings_after_abort_and_without_camera(monkeypatch, tmp_path):
    """Verify saving settings succeeds after /control/abort even when camera.cam is None."""
    monkeypatch.setattr(constants, "CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr(constants, "update_config", _REAL_UPDATE_CONFIG)
    monkeypatch.setattr(webapp, "update_config", _REAL_UPDATE_CONFIG)

    orig_cam = camera.cam

    async def run():
        client = TestClient(webapp.app)
        await login(client)

        res_abort = await client.post("/control/abort")
        assert res_abort.status_code == 200
        assert _json(res_abort)["estop"] is True

        camera.cam = None

        res_get = await client.get("/api/settings")
        assert res_get.status_code == 200
        motors = copy.deepcopy(_json(res_get)["motors"])
        motors["y"]["stallguard_threshold"] = 120

        res_save = await client.post(
            "/api/settings",
            body=json.dumps({"motors": motors}),
            headers={"Content-Type": "application/json"},
        )
        assert res_save.status_code == 200
        save_data = _json(res_save)
        assert save_data["status"] == "success"
        assert "UNLOCK" in save_data["message"]
        assert constants.CONFIG["motors"]["y"]["stallguard_threshold"] == 120

        res_reset = await client.post("/control/reset")
        assert res_reset.status_code == 200
        assert _json(res_reset)["estop"] is False

    try:
        asyncio.run(run())
    finally:
        camera.cam = orig_cam


def _write_test_pat(
    path: Path, lanes: int, facets_lane: int, words_per_line: int
) -> int:
    """Create a minimal zlib-compressed .pat file and return bytes per scanline."""
    import struct
    import zlib

    from hexastorm.config import Spi

    bytes_per_word = Spi.command_bytes + Spi.word_bytes
    ev_words = words_per_line - 1
    payload = (1000 << 17) | ((ev_words & 0xFFFF) << 1) | 1
    hdr = (
        bytes([Spi.Commands.write])
        + payload.to_bytes(7, "big")
        + bytes([Spi.Instructions.scanline])
    )
    line_pkt = hdr + (b"\x00" * (ev_words * bytes_per_word))
    header = struct.pack("<fII", 5.6, facets_lane, lanes)
    raw = header + (line_pkt * (lanes * facets_lane))
    path.write_bytes(zlib.compress(raw))
    return len(line_pkt)


def test_print_loop_chunks_dense_scanlines_under_fifo_margin(tmp_path, monkeypatch):
    """Verify print_loop splits dense scanline bursts under fifo_margin_words // 2."""
    pat_file = tmp_path / "dense_e4_cor.pat"
    line_bytes = _write_test_pat(
        pat_file, lanes=1, facets_lane=50, words_per_line=14
    )
    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "exposureperline", 1)
    monkeypatch.setitem(constants.CONFIG["defaultprint"], "singlefacet", False)
    monkeypatch.setattr(laserhead.cfg.hdl_cfg, "fifo_margin_words", 600)
    monkeypatch.setattr(laserhead.cfg.hdl_cfg, "lines_chunk", 50)

    orig_sleep = asyncio.sleep

    async def fast_sleep(_t):
        await orig_sleep(0)

    async def noop(*_args, **_kwargs):
        return None

    async def fake_sync(_val=True):
        return True

    async def fake_remap(facet_id=0):
        return 0

    bursts: list[bytes] = []

    async def spy_send_command(cmd, timeout=0, debug=False):
        if timeout:
            bursts.append(bytes(cmd))
        return bytearray(cmd)

    monkeypatch.setattr(base_mod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(laserhead, "flush_buffer", noop)
    monkeypatch.setattr(laserhead, "gotopoint", noop)
    monkeypatch.setattr(laserhead, "enable_comp", noop)
    monkeypatch.setattr(laserhead, "synchronize", fake_sync)
    monkeypatch.setattr(laserhead, "remap", fake_remap)
    monkeypatch.setattr(laserhead, "write_line", noop)
    monkeypatch.setattr(laserhead, "wait_fifo_empty", noop)
    monkeypatch.setattr(laserhead, "send_command", spy_send_command)

    asyncio.run(laserhead.print_loop("dense_e4_cor.pat"))

    max_allowed_bytes = (600 // 2) * 9
    assert len(bursts) >= 3
    assert all(len(b) <= max_allowed_bytes for b in bursts)
    assert sum(len(b) for b in bursts) == 50 * line_bytes


def test_print_loop_timeout_sets_clear_error_and_cleans_up(tmp_path, monkeypatch):
    """Verify bare asyncio.TimeoutError in print_loop surfaces a clear error and stops printing."""
    pat_file = tmp_path / "timeout_e4_cor.pat"
    _write_test_pat(pat_file, lanes=1, facets_lane=5, words_per_line=4)
    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(tmp_path))

    orig_sleep = asyncio.sleep

    async def fast_sleep(_t):
        await orig_sleep(0)

    async def noop(*_args, **_kwargs):
        return None

    async def fake_sync(_val=True):
        return True

    async def fake_remap(facet_id=0):
        return 0

    async def failing_send_command(cmd, timeout=0, debug=False):
        if timeout:
            raise asyncio.TimeoutError()
        return bytearray(cmd)

    monkeypatch.setattr(base_mod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(laserhead, "flush_buffer", noop)
    monkeypatch.setattr(laserhead, "gotopoint", noop)
    monkeypatch.setattr(laserhead, "enable_comp", noop)
    monkeypatch.setattr(laserhead, "synchronize", fake_sync)
    monkeypatch.setattr(laserhead, "remap", fake_remap)
    monkeypatch.setattr(laserhead, "wait_fifo_empty", noop)
    monkeypatch.setattr(laserhead, "send_command", failing_send_command)

    async def run():
        client = TestClient(webapp.app)
        await login(client)
        res = await client.post(
            "/print/control",
            body=json.dumps(
                {
                    "action": "start",
                    "file": "timeout_e4_cor.pat",
                    "laserpower": 130,
                    "exposureperline": 1,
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

        for _ in range(50):
            await orig_sleep(0.01)
            if laserhead.state["error_message"]:
                break

        err_msg = laserhead.state["error_message"]
        assert laserhead.state["printing"] is False
        assert laserhead.enable_steppers is False
        assert err_msg
        assert "RuntimeError" in err_msg
        assert "FPGA FIFO timeout" in err_msg
        assert "lane 1/1" in err_msg

    asyncio.run(run())


def test_hxp2_file_meta_preview_and_stream(tmp_path, monkeypatch):
    """Verify /api/files/<name>/meta, /preview, and HXP2 print_loop streaming."""
    import struct
    import zlib
    import control.laserhead.base as base_mod

    job_dir = tmp_path / "jobs"
    job_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setitem(constants.CONFIG["webserver"], "job_folder", str(job_dir))

    # Build a minimal valid HXP2 .pat file (with untagged filename)
    meta = {
        "version": 2,
        "source": "demo.svg",
        "width_mm": 10.0,
        "height_mm": 8.0,
        "lanes": 2,
        "lanewidth_mm": 5.5975,
        "exposures": 4,
        "facet_correction": True,
        "lane_correction": False,
        "facets": {"0": {"scan": 0.01, "orth": -0.02}},
        "lanes_cal": {"scan_scale": 1.0},
    }
    meta_bytes = json.dumps(meta).encode("utf-8")
    png_bytes = b"\x89PNG\r\n\x1a\nFAKE_PNG_THUMB"
    # Empty zlib payload with 0 facets_in_lane, 1 lane so print_loop finishes immediately
    zlib_payload = zlib.compress(struct.pack("<fII", 5.5975, 0, 1))
    hxp2_bytes = (
        b"HXP2"
        + struct.pack("<II", len(meta_bytes), len(png_bytes))
        + meta_bytes
        + png_bytes
        + zlib_payload
    )
    (job_dir / "clean_board.pat").write_bytes(hxp2_bytes)
    (job_dir / "legacy_e1_nocor.pat").write_bytes(zlib_payload)

    async def noop(*_args, **_kwargs):
        return None

    async def fast_sleep(*_args, **_kwargs):
        return None

    async def fake_sync(*_args, **_kwargs):
        return True

    async def fake_remap(*_args, **_kwargs):
        return 0

    monkeypatch.setattr(base_mod.asyncio, "sleep", fast_sleep)
    monkeypatch.setattr(laserhead, "flush_buffer", noop)
    monkeypatch.setattr(laserhead, "gotopoint", noop)
    monkeypatch.setattr(laserhead, "enable_comp", noop)
    monkeypatch.setattr(laserhead, "synchronize", fake_sync)
    monkeypatch.setattr(laserhead, "remap", fake_remap)
    monkeypatch.setattr(laserhead, "wait_fifo_empty", noop)

    async def run():
        client = TestClient(webapp.app)
        await login(client)

        res_meta = await client.get("/api/files/meta?file=clean_board.pat")
        assert res_meta.status_code == 200
        m_json = _json(res_meta)
        assert m_json["format"] == "hxp2"
        assert m_json["has_preview"] is True
        assert m_json["meta"]["exposures"] == 4
        assert m_json["meta"]["facet_correction"] is True

        res_prev = await client.get("/api/files/preview?file=clean_board.pat")
        assert res_prev.status_code == 200
        assert res_prev.body == png_bytes

        res_leg = await client.get("/api/files/meta?file=legacy_e1_nocor.pat")
        assert res_leg.status_code == 200
        l_json = _json(res_leg)
        assert l_json["format"] == "legacy"
        assert l_json["has_preview"] is False
        assert l_json["meta"]["exposures"] == 1
        assert l_json["meta"]["facet_correction"] is False

        res_leg_prev = await client.get("/api/files/preview?file=legacy_e1_nocor.pat")
        assert res_leg_prev.status_code == 404

        res_bad = await client.get("/api/files/meta?file=..%2Fsecret")
        assert res_bad.status_code == 400

        # Verify print_loop_prep rejects runtime repeat > 1 on HXP2 corrected file
        constants.CONFIG["defaultprint"]["exposureperline"] = 4
        assert await laserhead.print_loop_prep("clean_board.pat") is False

        # And succeeds + streams past HXP2 header when exposureperline == 1
        constants.CONFIG["defaultprint"]["exposureperline"] = 1
        constants.CONFIG["defaultprint"]["singlefacet"] = False
        await laserhead.print_loop("clean_board.pat")
        assert laserhead.state["job"]["exposureperline"] == 4
        assert laserhead.state["error_message"] is None

    asyncio.run(run())


