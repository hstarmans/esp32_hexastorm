import asyncio
import logging

from hexastorm.fpga_host.micropython import ESP32Host
from hexastorm.fpga_host.syncwrap import syncable
from hexastorm.fpga_host.tools import find_shift

from .. import constants
from .base import BaseLaserhead

logger = logging.getLogger(__name__)


class Laserhead(ESP32Host, BaseLaserhead):
    def __init__(self):
        ESP32Host.__init__(self)
        BaseLaserhead.__init__(
            self
        )  # overwrites self._position, motors need to be present
        self.cur_facet_means = None

    @property
    def facet_means(self):
        "Retrieve period per facet in ms as list"
        return constants.CONFIG["laserhead"]["facetmeans"]

    async def update_facet_means(self):
        "Set period per facet in ms with list"
        self.cur_facet_means = await self.measure_facet_means()
        constants.CONFIG["laserhead"]["facetmeans"] = self.cur_facet_means
        constants.update_config()

    async def remap(self, facet_id=0):
        """
        Maps a calibrated facet ID to its current physical index
        based on rotational shift.

        facet_id  -- facet_id to determine internal facet off
        """
        num_facets = int(self.cfg.laser_timing["facets"])
        if self.cur_facet_means is None:
            if (await self.fpga_state)["synchronized"]:
                self.cur_facet_means = await self.measure_facet_means()
            else:
                mapped = int(facet_id) % num_facets
                logger.warning(
                    f"Facet remap called without facet timing means; returning {mapped}."
                )
                return mapped

        # Calculate how many positions the facets have rotated and goodness-of-fit metrics
        shift, corr, _rmse = find_shift(self.cur_facet_means, self.facet_means)

        # Apply the shift to find the new position
        current_index = int((facet_id + shift) % num_facets)

        key = (int(facet_id), int(shift), current_index)
        msg = (
            f"Facet remap: facet_id {facet_id} mapped to index {current_index} "
            f"(shift: {shift}, correlation: {corr:.4f})."
        )
        if getattr(self, "_last_facet_remap", None) != key:
            self._last_facet_remap = key
            logger.info(msg)
        else:
            logger.debug(msg)

        return current_index

    def apply_motor_settings(self):
        """Explicitly push config.json settings directly to the TMC drivers."""
        super().apply_motor_settings()

        if getattr(self, "_state", {}).get("estop", False):
            logger.warning(
                "Machine is in E-Stop; skipping TMC2209 UART update until UNLOCK."
            )
            return

        motors_config = constants.CONFIG["motors"]

        # Extract metadata from the block
        non_tmc_keys = set(motors_config.get("non_tmc_keys", []))
        motor_globals = motors_config.get("motor_globals", {})

        # set values on TMC2209
        for ax_name, tmc in self.steppers.items():
            try:
                tmc_uart = getattr(tmc, "tmc_uart", None)
                if tmc_uart is not None and hasattr(tmc_uart, "flushSerialBuffer"):
                    tmc_uart.flushSerialBuffer()

                # 1. Apply global fallbacks first
                for key, value in motor_globals.items():
                    if key not in non_tmc_keys:
                        setattr(tmc, key, value)

                # 2. Apply axis-specific overrides (ensure it's actually an axis dictionary)
                if ax_name in motors_config and isinstance(motors_config[ax_name], dict):
                    for key, value in motors_config[ax_name].items():
                        if key not in non_tmc_keys:
                            setattr(tmc, key, value)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"Failed to apply TMC2209 settings for axis {ax_name}: {e}"
                )

    async def enable_comp(
        self,
        laser0=None,
        laser1=None,
        polygon=None,
        synchronize=None,
        singlefacet=None,
    ):
        """enable components

        laser0      -- True enables laser channel 0
        laser1      -- True enables laser channel 1
        polygon     -- True enables polygon motor (False = off)
        synchronize -- Enables photodiode synchronization
        singlefacet -- Enables single-facet mode
        """
        await BaseLaserhead.enable_comp(
            self,
            laser0=laser0,
            laser1=laser1,
            polygon=polygon,
            synchronize=synchronize,
            singlefacet=singlefacet,
        )
        await ESP32Host.enable_comp(
            self,
            laser0=laser0,
            laser1=laser1,
            polygon=polygon,
            synchronize=synchronize,
            singlefacet=singlefacet,
        )

    async def toggle_laser(self):
        await super().toggle_laser()
        await self.enable_comp(laser0=self.state["components"]["laser"])

    async def toggle_prism(self):
        await super().toggle_prism()
        await self.enable_comp(polygon=self.state["components"]["rotating"])

    async def gotopoint(
        self,
        position,
        speed=None,
        absolute=True,
        check_sensors=False,
        workspace=False,
        validate_limits=True,
    ):
        """
        Wraps the hardware gotopoint function to automatically handle stepper enabling
        and state notifications for the web UI.
        """
        # Validate soft limits before sending move to hardware
        if validate_limits:
            self._validate_target_position(
                position, absolute=absolute, workspace=workspace
            )

        # 1. Execute hardware command (blocks until physical move is complete)
        result = await ESP32Host.gotopoint(
            self,
            position=position,
            speed=speed,
            absolute=absolute,
            workspace=workspace,
            check_sensors=check_sensors,
            validate_limits=validate_limits,
        )

        # 2. Update RAM and NVS instantly using the synchronous helper from base.py
        self._save_position()

        # 3. Trigger SSE update for the web clients
        await self.notify_listeners()
        return result

    async def emergency_stop(self):
        """Hardware emergency stop: holds fpga_reset LOW to reset FPGA logic & FIFOs."""
        logger.warning("Hardware EMERGENCY ABORT triggered!")
        if hasattr(self, "fpga_reset") and self.fpga_reset is not None:
            self.fpga_reset.value(0)
        await super().emergency_stop()

    async def reset_estop(self):
        """Re-flash FPGA bitstream, restore SPI/steppers, and clear E-Stop alarm state."""
        logger.info("Resetting E-Stop state on hardware...")
        try:
            if hasattr(self, "fpga_reset") and self.fpga_reset is not None:
                self.fpga_reset.value(1)
            if hasattr(self, "reset"):
                self.reset()
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error during hardware reset: {e}")
        await super().reset_estop()
        try:
            self.apply_motor_settings()
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error applying motor settings after E-Stop reset: {e}")

    async def home_axes(self, axes, speed=None, displacement=200, pull_off=10):
        if getattr(self, "_state", {}).get("estop", False):
            raise ValueError("Machine is locked in E-STOP state! Reset machine first.")
        logger.info(f"Homing axes {axes}.")

        for tmc in self.steppers.values():
            tmc.spread_cycle = False

        try:
            await ESP32Host.home_axes(
                self,
                axes,
                speed=speed,
                displacement=displacement,
                pull_off=pull_off,
            )
        finally:
            for tmc in self.steppers.values():
                try:
                    tmc.spread_cycle = True
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"Failed to restore spread_cycle after homing: {e}")

        self._save_position()
        await self.notify_listeners()

    async def set_workspace_zero(self, axes=None, tool=None, linked=None):  # pyrefly: ignore[bad-override]
        # Update workspace offsets / unlinked tool offset and persist to NVS
        self._update_workspace_zero(axes, tool=tool, linked=linked)
        await self.notify_listeners()

    async def set_spindle(self, value: "int | float"):
        await BaseLaserhead.set_spindle(self, value)
        await self.set_spindle_speed(self.state["components"]["spindle"])
        await self.notify_listeners()

    async def set_fan(self, value: "int | float"):
        await BaseLaserhead.set_fan(self, value)
        await self.set_fan_speed(self.state["components"]["fan"])
        await self.notify_listeners()

    async def synchronize(self, value=True):
        """Synchronize laser with phodiode.

        Args:
            value (bool): True to enable synchronization, False to disable.
        """
        res = await super().synchronize(value)
        if value and not res:
            # ESP32Host.synchronize() only waits 2s, while FPGA spinup + stable lock >= 2.625s.
            spinup_s = float(self.cfg.laser_timing.get("spinup_time", 1.5))
            stable_s = float(self.cfg.laser_timing.get("stable_time", 1.125))
            extra_s = max(3.0, spinup_s + stable_s + 1.5)
            poll_steps = max(1, int(extra_s / 0.2))
            for _ in range(poll_steps):
                await asyncio.sleep(0.2)
                st = await self.fpga_state
                if st.get("synchronized"):
                    res = True
                    break
                if st.get("error"):
                    break
        if value and res:
            self.cur_facet_means = await self.measure_facet_means()
        else:
            self.cur_facet_means = None
        return res

    async def test_diode(self):
        logger.debug("Starting diode test.")
        self.state["components"]["diodetest"] = None
        await self.notify_listeners()

        fpga_st = await self.fpga_state
        cur_sync = fpga_st["synchronized"]
        cur_polygon = bool(self._pin_state & (1 << 2))

        try:
            if not cur_sync:
                sync_success = await self.synchronize(True)
                if not sync_success:
                    logger.error("Diode test failed: Laser cannot be synchronized.")
                    self.state["components"]["diodetest"] = {
                        "passed": False,
                        "error_reason": "Laser cannot be synchronized",
                        "global_mean_ms": 0.0,
                        "global_deviation_perc": 0.0,
                        "expected_rpm": self.cfg.laser_timing["rpm"],
                        "measured_rpm": 0,
                        "facets": {},
                    }
                    return

            if self.cur_facet_means is None:
                self.cur_facet_means = await self.measure_facet_means()
            shift = find_shift(self.cur_facet_means, self.facet_means)[0]

            # 2. Pass shift and stored calibration reference down to the parent
            self.state["components"]["diodetest"] = await super().test_laserhead(
                shift=shift,
                ref_facet_means=self.facet_means,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Diode test failed with exception: {exc}")
            self.state["components"]["diodetest"] = {
                "passed": False,
                "error_reason": f"Diode test error: {exc}",
                "global_mean_ms": 0.0,
                "global_deviation_perc": 0.0,
                "expected_rpm": self.cfg.laser_timing["rpm"],
                "measured_rpm": 0,
                "facets": {},
            }
        finally:
            if not cur_sync:
                try:
                    await self.synchronize(False)
                    await self.enable_comp(polygon=cur_polygon)
                except Exception as cleanup_exc:  # noqa: BLE001
                    logger.warning(f"Diode test cleanup warning: {cleanup_exc}")
            await self.notify_listeners()


@syncable
class LaserheadSync(Laserhead):
    def __init__(self, sync=True):
        super().__init__()
