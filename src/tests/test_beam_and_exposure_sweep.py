import asyncio
import json
import struct
import zlib

from control import constants
from control.calibration import deconvolve_dot_smear_um
from control.laserhead.base import BaseLaserhead
from hexastorm import ulabext
from hexastorm.config import Spi


def test_deconvolve_dot_smear_um():
    # L = 40 um -> w_box = 40 * 2 / sqrt(3) ≈ 46.19 um
    beam_um, w_box_um = deconvolve_dot_smear_um(47.5, 0.04)
    assert abs(w_box_um - 46.19) < 0.05
    assert beam_um is not None
    assert 10.5 < beam_um < 11.5

    # When smear exceeds measured width, returns None rather than negative sqrt.
    beam_none, w_box_2 = deconvolve_dot_smear_um(30.0, 0.04)
    assert beam_none is None
    assert abs(w_box_2 - 46.19) < 0.05


def test_print_loop_supports_sweep_events_line_spacing_um(tmp_path, monkeypatch):
    """HXP2 sweep_events with 'line_spacing_um' update step half_period directly."""
    lh = BaseLaserhead()
    orig_folder = constants.CONFIG["webserver"]["job_folder"]
    orig_home = constants.CONFIG["defaultprint"]["home_before_print"]
    constants.CONFIG["webserver"]["job_folder"] = str(tmp_path)
    constants.CONFIG["defaultprint"]["home_before_print"] = False

    try:
        scanline_ticks = int(lh.cfg.laser_timing["scanline_ticks"])
        scan_axis = lh.cfg.motor_cfg["orth2lsrline"]
        steps_per_mm = float(lh.cfg.motor_cfg["steps_mm"][scan_axis])
        pkt = bytes([Spi.Commands.write]) + bytes(
            ulabext.pack_scanline_events([], 1.0, 1, scanline_ticks)
        )[::-1]
        pkt_len = len(pkt)
        assert pkt_len == Spi.command_bytes + Spi.word_bytes
        payload = zlib.compress(struct.pack("<fII", 5.0, 3, 1) + pkt * 3)
        meta = {
            "line_spacing_um": 10.0,
            "facet_correction": False,
            "lane_correction": False,
            "sweep_events": [
                {"lane": 0, "pos_mm": 0.0, "laserpower": 130, "line_spacing_um": 10.0},
                {"lane": 0, "pos_mm": 0.01, "laserpower": 130, "line_spacing_um": 7.5},
                {"lane": 0, "pos_mm": 0.02, "laserpower": 130, "line_spacing_um": 6.0},
            ],
        }
        meta_bytes = json.dumps(meta).encode("utf-8")
        pat_path = tmp_path / "fem_dose_10um_nocor.pat"
        pat_path.write_bytes(
            b"HXP2" + struct.pack("<II", len(meta_bytes), 0) + meta_bytes + payload
        )

        sent_chunks = []

        async def _fake_send(cmd, timeout=0):
            sent_chunks.append((len(cmd), bytes(cmd)))
            return bytearray(len(cmd))

        monkeypatch.setattr(lh, "send_command", _fake_send)
        asyncio.run(lh.print_loop("fem_dose_10um_nocor.pat"))

        # Each scanline is sent once (no repeat_factor) with its exact step half_period.
        assert [n for n, _ in sent_chunks[:3]] == [pkt_len, pkt_len, pkt_len]
        assert lh.state["job"]["line_spacing_um"] == 6.0
        assert lh.state["job"]["laserpower"] == 130

        for spacing_um, (_n, data) in zip((10.0, 7.5, 6.0), sent_chunks[:3]):
            payload_int = int.from_bytes(data[1:8], "big")
            hp_encoded = (payload_int >> 17) & ((1 << 39) - 1)
            expected_hp = ulabext.calc_step_half_period(
                (spacing_um / 1000.0) * steps_per_mm, scanline_ticks
            )
            assert hp_encoded == expected_hp
    finally:
        constants.CONFIG["webserver"]["job_folder"] = orig_folder
        constants.CONFIG["defaultprint"]["home_before_print"] = orig_home
