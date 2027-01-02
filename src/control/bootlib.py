import asyncio
from time import localtime

try:
    from mrequests import urequests as requests
except ImportError:
    import requests
import json
import logging
import os

import machine

from . import constants

if constants.ESP32:
    import esp
    import network
    import ntptime
    import webrepl

_logging_configured = False
logger = logging.getLogger(__name__)

LOG_BUFFER_MAX = 200
LOG_LINE_MAX_CHARS = 300
_log_buffer: "list[tuple[int, str]]" = []
_log_seq = 0


class RingBufferHandler(logging.Handler):
    """In-memory ring-buffer logging handler exposed to the web UI."""

    def emit(self, record):
        global _log_seq
        if record.levelno < self.level:
            return
        try:
            msg = self.format(record)
        except Exception:  # noqa: BLE001
            return
        if len(msg) > LOG_LINE_MAX_CHARS:
            msg = msg[: LOG_LINE_MAX_CHARS - 3] + "..."
        _log_seq += 1
        _log_buffer.append((_log_seq, msg))
        if len(_log_buffer) > LOG_BUFFER_MAX:
            del _log_buffer[:-LOG_BUFFER_MAX]


def get_log_entries(since: int = 0) -> "tuple[list[tuple[int, str]], int]":
    """Return buffered ``(seq, line)`` entries strictly newer than ``since``."""
    entries = [entry for entry in _log_buffer if entry[0] > since]
    return entries, _log_seq


def clear_log_buffer() -> int:
    """Clear the in-memory log buffer and return the current sequence number."""
    _log_buffer.clear()
    return _log_seq


def wrapper_esp32(res=None):
    def decorator(func):
        if not constants.ESP32:

            def wrapper(*args, **kwargs):
                logger.debug("%s not supported", func.__name__)
                return res

        else:

            def wrapper(*args, **kwargs):
                return func(*args, **kwargs)

        return wrapper

    return decorator


def disk_usage():
    """Compute disk usage

    prints disk usages and returns total, used and free bytes
    """
    statvfs = os.statvfs("/")  # Get file system statistics
    # statvfs[0] is block size
    total_mb = (statvfs[2] * statvfs[0]) / (1024 * 1024)
    free_mb = (statvfs[3] * statvfs[0]) / (1024 * 1024)
    used_mb = total_mb - free_mb
    # Print the results in a user-friendly format
    logger.info(f"Total space: {total_mb:.2f} MB")
    logger.info(f"Used space: {used_mb:.2f} MB")
    logger.info(f"Free space: {free_mb:.2f} MB")
    return total_mb, used_mb, free_mb


@wrapper_esp32()
def start_webrepl():
    """start webrepl"""
    # disable debug output
    # recommended when using webrepl
    esp.osdebug(None)
    # TODO:
    # ideal procedure is first running webrepl_setup
    # password is stored not hashed, this is not ideal
    # webrepl.start()
    webrepl.start(password=constants.CONFIG["webrepl"]["webrepl_password"])


@wrapper_esp32()
async def set_time(tries=3):
    """Update local time."""
    logger.info(f"Local time before synchronization {localtime()}")
    if not is_connected():
        logger.info("Trying to connect to wifi connection")
        if not await connect_wifi():
            return
    for trial in range(tries):
        try:
            # make sure to have internet connection
            ntptime.settime()
            break
        except OSError:
            logger.info(f"Trial {trial + 1} out of {tries}")
            logger.info("Error syncing time, probably not connected")
            await asyncio.sleep(5)
    if localtime()[0] < 2024:
        logger.error("Failed updating time")
    logger.info(f"Local time after synchronization {localtime()}")


def set_log_level(level):
    """Sets the log level for the root logger.  Call this ONCE at the start."""
    if level is None:
        level = logging.INFO
    global _logging_configured

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    if not _logging_configured:
        if root_logger.hasHandlers():
            root_logger.handlers.clear()
        formatter = logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
        )
        # Stream logs to USB serial console AND retain recent lines in RAM for the GUI
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)

        ring_handler = RingBufferHandler()
        ring_handler.setFormatter(formatter)
        root_logger.addHandler(ring_handler)
        _logging_configured = True


@wrapper_esp32(res=["connected", "otheroption"])
def list_wlans():
    """Retrieves list of available wireless networks."""
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    results = []
    for ssid in wlan.scan():
        name = ssid[0].decode()
        if len(name) > 0:
            results.append(name)
    return results


@wrapper_esp32(res=True)
def is_connected():
    """True is connected to a wireless network"""
    wlan = network.WLAN(network.STA_IF)
    return wlan.isconnected()


def get_firmware_dct(require_new=True):
    gh = constants.CONFIG["github"]
    head = {
        "User-Agent": f"laserhead {constants.CONFIG['serial']}",
    }
    if len(gh["token"]) > 0:
        head["Authorization"] = f"token {gh['token']}"

    url = f"https://api.github.com/repos/{gh['user']}/{gh['repo']}/releases/latest"

    try:
        r = requests.get(url, headers=head)
    except OSError:
        logger.error("Cannot retrieve firmware url, probably wifi connection")
        return {}

    if getattr(r, "status_code", 0) == 200:
        release_dct = json.loads(r.text)
    else:
        logger.error("Response for firmware url is invalid")
        return {}

    def clean(code):
        if isinstance(code, bool) or code is None:
            return (0, 0, 0)
        s = str(code).lower().replace("v", "").strip()
        try:
            parts = [int(p) for p in s.split(".") if p.isdigit()]
            while len(parts) < 3:
                parts.append(0)
            return tuple(parts[:3])
        except (ValueError, TypeError):
            logger.warning(f"Version number '{code}' invalid, fallback to (0, 0, 0)")
            return (0, 0, 0)

    if (not require_new) or (
        clean(release_dct["tag_name"]) > clean(constants.get_firmware_version())
    ):
        return release_dct
    else:
        logger.info("No new firmware")
        return {}


@wrapper_esp32(res=False)
async def update_firmware(force=False):
    """
    Downloads firmware from GitHub Releases and streams it directly to the
    ESP32 OTA partition. Executes asynchronously to keep hardware loops alive.
    """
    gh = constants.CONFIG["github"]

    # 1. Check for release (Blocking call, but very fast)
    release_dct = get_firmware_dct(require_new=(not force))
    if not release_dct:
        return False

    try:
        asset_url = release_dct["assets"][0]["url"]
        asset_size = release_dct["assets"][0]["size"]
    except (KeyError, IndexError):
        logger.error("Release JSON is missing asset data.")
        return False

    head = {
        "User-Agent": f"laserhead {constants.CONFIG['serial']}",
        "Accept": "application/octet-stream",
    }
    if len(gh["token"]) > 0:
        head["Authorization"] = f"token {gh['token']}"

    logger.warning(
        f"Starting direct-to-flash OTA update ({asset_size / 1024 / 1024:.2f} MB)..."
    )

    if constants.ESP32:
        try:
            # stream=True ensures we don't load the whole file into RAM
            with requests.get(asset_url, headers=head, stream=True) as resp:  # noqa: ASYNC210
                resp_status = getattr(resp, "status_code", 0)
                if resp_status not in (200, 302):
                    logger.error(f"Download failed with status code {resp_status}")
                    return False

                # We want to clean up files BEFORE we reboot.
                from ota.update import OTA

                with OTA() as ota:
                    downloaded = 0

                    # 4096 bytes perfectly matches an ESP32 flash memory page
                    for chunk in resp.iter_content(chunk_size=4096):
                        if not chunk:
                            break

                        ota.write(chunk)
                        downloaded += len(chunk)

                        # Yield control back to the async loop!
                        # This keeps your webserver responding and prevents watchdog crashes.
                        await asyncio.sleep(0)

                    if downloaded < asset_size:
                        logger.error(
                            f"Incomplete download! Got {downloaded}/{asset_size} bytes."
                        )
                        return False

            logger.info("OTA Flash successful! Validating and finalizing partition...")

            # 3. Clean up the file system before reboot
            logger.info("Purging old frozen assets...")
            for fld in ["templates", "static"]:
                try:
                    for f in os.listdir(fld):
                        os.remove(f"{fld}/{f}")
                    os.rmdir(fld)
                except OSError:
                    pass

            # 4. Trigger the reboot safely (deploy_assets() preserves & merges config.json)
            logger.warning(
                "Update applied! Rebooting into new firmware in 2 seconds..."
            )
            await asyncio.sleep(2)
            machine.reset()

        except Exception as e:  # noqa: BLE001
            logger.error(f"OTA Update crashed: {e}")
            return False

    else:
        # Mock behavior for PC
        logger.info(
            f"Mock OTA: Simulated direct-to-flash of {asset_url} ({asset_size} bytes)"
        )
        return True


async def _finalize_ota_and_reboot():
    """Purge stale frozen web assets and reboot into the newly flashed OTA slot."""
    logger.info("OTA Flash successful! Validating and finalizing partition...")
    logger.info("Purging old frozen assets...")
    for fld in ["templates", "static"]:
        try:
            for f in os.listdir(fld):
                os.remove(f"{fld}/{f}")
            os.rmdir(fld)
        except OSError:
            pass
    logger.warning("Update applied! Rebooting into new firmware in 2 seconds...")
    await asyncio.sleep(2)
    machine.reset()


@wrapper_esp32(res=False)
async def flash_firmware_stream(stream, expected_size=0):
    """Stream a raw ESP32 ``micropython.bin`` directly into the inactive OTA slot."""
    min_size = 100_000
    remaining = expected_size if expected_size > 0 else None

    async def _next_chunk():
        nonlocal remaining
        if remaining is not None:
            if remaining <= 0:
                return b""
            data = await stream.read(min(remaining, 4096))
            if data:
                remaining -= len(data)
            return data
        return await stream.read(4096)

    if constants.ESP32:
        try:
            first_chunk = await _next_chunk()
            if not first_chunk or first_chunk[0] != 0xE9:
                logger.error("Invalid firmware binary: missing ESP32 0xE9 magic byte.")
                return False

            from ota.update import OTA

            with OTA() as ota:
                written = 0
                chunk = first_chunk
                while chunk:
                    ota.write(chunk)
                    written += len(chunk)
                    await asyncio.sleep(0)
                    chunk = await _next_chunk()

            if expected_size > 0 and written != expected_size:
                logger.error(
                    f"Incomplete firmware upload! Got {written}/{expected_size} bytes."
                )
                return False
            if written < min_size:
                logger.error(f"Firmware binary too small ({written} bytes).")
                return False

            await _finalize_ota_and_reboot()
            return True
        except Exception as e:  # noqa: BLE001
            logger.error(f"Local OTA upload crashed: {e}")
            return False

    # Mock behavior on PC
    first_chunk = await _next_chunk()
    if not first_chunk or first_chunk[0] != 0xE9:
        logger.error("Mock local OTA rejected: missing ESP32 0xE9 magic byte.")
        return False
    written = len(first_chunk)
    while True:
        chunk = await _next_chunk()
        if not chunk:
            break
        written += len(chunk)
    if expected_size > 0 and written != expected_size:
        return False
    logger.info(f"Mock local OTA: validated {written} bytes.")
    return True


def _disable_wifi_powersave(wlan) -> None:
    """Disable ESP32 Wi-Fi modem power-save so HTTP/SSE stays responsive."""
    pm_none = getattr(wlan, "PM_NONE", getattr(network.WLAN, "PM_NONE", None))
    if pm_none is not None:
        try:
            wlan.config(pm=pm_none)
        except (ValueError, OSError):
            pass


@wrapper_esp32(res=False)
async def connect_wifi(force=False, create_ap=True):
    """
    Tries to connect to WiFi.

    :param bool force: Force reconnection even if already connected.
    :param bool create_ap: If True and WiFi fails, starts Access Point mode.

    :return bool: True if connected to WiFi, False otherwise.
    """
    made_connection = False
    wlan = network.WLAN(network.STA_IF)
    ap = network.WLAN(network.AP_IF)
    wlan.active(True)
    wlan.config(reconnects=False)
    _disable_wifi_powersave(wlan)

    wifi_login = constants.CONFIG.get("wifi_login", {})
    hostname = str(wifi_login.get("hostname", "hexastorm")).strip() or "hexastorm"
    if hasattr(network, "hostname"):
        try:
            network.hostname(hostname)
            logger.info(f"Network hostname set to {hostname}")
        except (OSError, ValueError) as e:
            logger.warning(f"Failed to set network hostname '{hostname}': {e}")

    if not wlan.isconnected() or force:
        if wifi_login.get("static_enabled", False):
            wlan.ifconfig(
                (
                    wifi_login.get("static_ip"),
                    wifi_login.get("dnsmask"),
                    wifi_login.get("gateway_ip"),
                    wifi_login.get("primary_dns"),
                )
            )
        wlan.disconnect()
        await asyncio.sleep(0.5)

        try:
            wlan.connect(wifi_login.get("ssid", ""), wifi_login.get("password", ""))
        except OSError as e:
            logger.error(f"WLAN Connect failed with error: {e}")

        max_wait = 10
        while max_wait > 0:
            if wlan.status() == network.STAT_WRONG_PASSWORD:
                logger.error("Wrong WiFi password!")
                break
            if wlan.isconnected():
                made_connection = True
                break
            max_wait -= 1
            await asyncio.sleep(1)

    else:
        made_connection = True

    if made_connection:
        ap.active(False)
        _disable_wifi_powersave(wlan)
        logger.info(f"Network config {wlan.ifconfig()}")
    elif create_ap:
        wlan.active(False)
        logger.error("Cannot connect to WiFi, creating Access Point...")

        try:
            # Fallbacks in case config keys are missing or invalid
            ap_essid = str(wifi_login.get("essid", "hexastorm"))
            ap_pass = str(wifi_login.get("ap_password", "hexastorm"))

            # Ensure password meets 8-character minimum for WPA2
            if len(ap_pass) < 8:
                ap_pass = ap_pass.ljust(8, "0")

            # Activate AP interface first before configuring
            ap.active(True)
            ap.config(
                essid=ap_essid,
                authmode=network.AUTH_WPA_WPA2_PSK,
                max_clients=10,
                password=ap_pass,
            )
            logger.info(f"Access Point active: essid {ap_essid}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Failed to start Access Point: {e}")

    return made_connection


MAX_BOOT_CRASHES = 15
SAFE_MODE = False


def is_safe_mode() -> bool:
    """Return True if check_crash_loop_rtc() halted boot into Safe Mode."""
    return SAFE_MODE


def check_crash_loop_rtc():
    """Prevents boot loops by tracking crashes in RTC memory (survives soft resets).

    If the crash count reaches MAX_BOOT_CRASHES (15), the device enters Safe Mode
    instead of booting, allowing USB recovery. To reset manually, power cycle
    the device.
    """
    global SAFE_MODE
    rtc = machine.RTC()

    # Read RTC memory (it returns bytes)
    data = rtc.memory()

    try:
        count = int(data)
    # If it's empty or garbage (first boot after power loss), reset to 0
    except (ValueError, TypeError):
        count = 0

    logger.info(f"Boot count (RTC): {count}")

    # Check Safety Limit
    if count >= MAX_BOOT_CRASHES:
        SAFE_MODE = True
        logger.error("!!! DETECTED CRASH LOOP (RTC) !!!")
        logger.error("Stopping boot process to protect device.")
        logger.info("Connect via WebREPL or Serial (Ctrl+C to bypass if stuck).")
        raise RuntimeError("SAFE MODE ACTIVATED: Boot halted due to crash loop.")

    # Increment and Save back to RTC (No flash write!)
    SAFE_MODE = False
    rtc.memory(str(count + 1).encode())


def mark_boot_successfull():
    """Clear the RTC crash counter."""
    global SAFE_MODE
    machine.RTC().memory(b"0")
    SAFE_MODE = False
    logger.info("System stable. RTC boot counter reset to 0.")


@wrapper_esp32(res=True)
def cancel_ota_rollback() -> bool:
    """Confirm the running OTA image is valid and prevent bootloader rollback.

    Call this explicitly over WebREPL (or after verifying Wi-Fi, HTTP, and
    WebREPL are healthy) so a bad OTA update can still auto-rollback on reboot.
    """
    try:
        import ota.rollback

        ota.rollback.cancel()
        logger.info("OTA rollback cancelled: running firmware marked valid.")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Failed to cancel OTA rollback: {exc}")
        return False


@wrapper_esp32()
def mount_sd():
    """Mounts SDCard and change working directory."""
    try:
        sd = machine.SDCard(slot=2)
        getattr(os, "mount")(sd, "/sd")
    except OSError:
        logger.error(
            """Cannot connect to sdcard.\n"""
            """Hard reboot is required, not mounted"""
        )
