import asyncio
import logging

try:
    from typing import TYPE_CHECKING
except ImportError:
    TYPE_CHECKING = False

if TYPE_CHECKING:
    from typing import Any

from control import bootlib, constants

logger = logging.getLogger(__name__)
BOOT_STABLE_DELAY_S = 20

lh = None
app = None
_import_error = None

if not (constants.ESP32 and bootlib.is_safe_mode()):
    try:
        from control.laserhead import laserhead as _lh

        lh = _lh
        from control.webapp import app as _app

        app = _app
    except Exception as _exc:  # noqa: BLE001
        _import_error = _exc
        logger.error(f"Startup import failed: {_exc}")


async def network_manager():
    """
    Handles initial WiFi connection attempts with retry logic and LED feedback.
    - Red: Connecting / Searching
    - Green: Connected to local WiFi
    - Blue: Access Point mode active
    """
    max_attempts = 6
    connected = False

    if lh is not None:
        await lh.set_leds(red=True, green=False, blue=False)

    for attempt in range(max_attempts):
        logger.info(f"Network: Connection attempt {attempt + 1}/{max_attempts}")
        if await bootlib.connect_wifi():
            logger.info("Network: Connected successfully!")
            await bootlib.set_time()
            connected = True
            if lh is not None:
                await lh.set_leds(red=False, green=True, blue=False)
            break
        await asyncio.sleep(10)  # Wait 10s between trials

    if not connected:
        logger.warning("Network: Could not connect within 60 seconds. Running offline.")
        if lh is not None:
            await lh.set_leds(red=False, green=False, blue=True)


async def main():
    tasks: "list[Any]" = []

    # Start the Background Network Manager (LEDs, WiFi connection, Time)
    network_task = asyncio.create_task(network_manager())
    tasks.append(network_task)

    # start webrepl if configured
    if constants.CONFIG["webrepl"]["start"]:
        logger.info("Starting WebREPL mode...")
        bootlib.start_webrepl()

    # start WebServer
    if app is not None and constants.CONFIG["webserver"]["start"]:
        port = (
            int(constants.CONFIG["webserver"].get("port", 80))
            if constants.ESP32
            else 5000
        )
        logger.info(f"Main: Starting Webserver NOW on port {port}...")
        # We gather the webserver (foreground) and network (background)
        tasks.append(asyncio.create_task(app.start_server(port=port, debug=False)))

    async def _mark_boot_stable():
        await asyncio.sleep(BOOT_STABLE_DELAY_S)
        bootlib.mark_boot_successfull()

    tasks.append(asyncio.create_task(_mark_boot_stable()))
    await asyncio.gather(*tasks)


async def safe_mode_recovery(reason="SAFE MODE"):
    """Minimal headless recovery mode: Wi-Fi (+ AP fallback) + WebREPL only."""
    logger.error(
        f"{reason}: skipping webserver/hardware startup; starting Wi-Fi + WebREPL for recovery."
    )
    connected = False
    for attempt in range(6):
        logger.info(f"Recovery Wi-Fi attempt {attempt + 1}/6")
        if await bootlib.connect_wifi(create_ap=True):
            connected = True
            break
        await asyncio.sleep(5)
    if not connected:
        logger.warning("Recovery: Wi-Fi failed; AP fallback should be active.")
    try:
        bootlib.start_webrepl()
        logger.info("Recovery: WebREPL started for remote recovery.")
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Recovery: failed to start WebREPL: {exc}")
    # Keep the event loop alive so WebREPL/network tasks remain responsive.
    while True:
        await asyncio.sleep(60)


if constants.ESP32:
    if bootlib.is_safe_mode():
        try:
            asyncio.run(safe_mode_recovery("SAFE MODE"))
        except KeyboardInterrupt:
            logger.error("Keyboard interrupt")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Safe Mode recovery error: {e}")
    elif _import_error is not None:
        try:
            asyncio.run(safe_mode_recovery(f"IMPORT ERROR ({_import_error})"))
        except KeyboardInterrupt:
            logger.error("Keyboard interrupt")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Recovery error: {e}")
    else:
        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            logger.error("Keyboard interrupt")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Unexpected error: {e}")
