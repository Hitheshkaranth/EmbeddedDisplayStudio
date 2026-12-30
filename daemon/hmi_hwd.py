#!/usr/bin/env python3
"""
hmi_hwd.py -- Hardware Abstraction Daemon (Layer 1)
===================================================

Part of the BYOA HMI system for Toradex Verdin i.MX8M Plus.
Implements CONTRACT.md sections 2.1-2.5, 5 (sd_notify), 7 (reliability), 8 (hw notes).

Inputs:  /etc/hmi/hwd.json (or --config PATH) -- tag-to-pin map
         /dev/gpiochipN      -- digital I/O via libgpiod (v1.x or v2.x)
         /sys/bus/iio/        -- analog inputs via IIO sysfs
         /dev/verdin-uartN    -- optional serial link via pyserial
Outputs: UDP telemetry frames on 127.0.0.1:5001 (and dynamic subscribers)
         UDP ack frames to command senders on 127.0.0.1:5000
         sd_notify READY=1 and WATCHDOG=1 to systemd

All errors are caught, counted, rate-limited in logs, and published as sys.errors.
No exception may escape the datagram handler or poll loop.
"""

import argparse
import asyncio
import json
import logging
import math
import os
import pathlib
import re
import signal
import socket
import sys
import time
import threading
from typing import Any, Dict, List, Optional, Set, Tuple

# ---------------------------------------------------------------------------
# Modbus support -- stdlib-only client.
# In development, modbus.py is a sibling package (daemon.modbus).
# On the target, hmi_hwd.py is deployed as a single file, so the modbus
# code is inlined.  Try package-relative import, then top-level module.
# ---------------------------------------------------------------------------
try:
    from . import modbus as _modbus_mod
    from .modbus import decode_value, register_count, scale_read, scale_write, encode_value
except ImportError:
    try:
        import modbus as _modbus_mod
        from modbus import decode_value, register_count, scale_read, scale_write, encode_value
    except ImportError:
        _modbus_mod = None
        decode_value = None
        register_count = None
        scale_read = None

# The historian is imported (not inlined) so the panel ships one copy; it is
# optional -- "history" absent from hwd.json means no historian at all.
try:
    from . import historian as _historian_mod
except ImportError:
    try:
        import historian as _historian_mod
    except ImportError:
        _historian_mod = None

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Maximum accepted UDP datagram size in bytes (CONTRACT 2).
MAX_DGRAM_BYTES: int = 8192

# Maximum length of an opaque command id string (CONTRACT 2.2).
MAX_ID_LEN: int = 64

# Sequence number wrap point (CONTRACT 2.4).
SEQ_WRAP: int = 2**31

# Minimum pulse width (ms) and maximum pulse width (ms) (CONTRACT 2.2).
PULSE_MIN_MS: int = 1
PULSE_MAX_MS: int = 10000
# Clients subscribe with a 5-10 s TTL and refresh every 2 s. A cap keeps a
# stray or hostile sender from registering a sink that never expires.
SUBSCRIBE_TTL_MAX_S: float = 60.0


def _reject_constant(name: str):
    """json.loads hook: NaN and +/-Infinity are not JSON, and every numeric
    range check is False for NaN -- a pulse of NaN ms passed validation, drove
    the output high and scheduled its off-transition at time NaN, which never
    comes. Refuse them at the parser, for every command."""
    raise json.JSONDecodeError(f"non-finite number {name}", name, 0)

# Rate-limit window for logging: max 1 line per this many seconds per class.
LOG_RATE_LIMIT_S: float = 5.0

# Tag name validation regex (CONTRACT 2.5).
# Lowercase, dot-separated.  First segment starts with [a-z], subsequent
# segments allow leading digits and underscores per the regex in the contract.
TAG_RE = re.compile(r"^[a-z][a-z0-9]*(\.[a-z0-9_]+)+$")

# Closed set of error codes (CONTRACT 2.3).
ERR_BAD_JSON = "bad_json"
ERR_NOT_OBJ = "not_an_object"
ERR_TOO_LARGE = "too_large"
ERR_UNKNOWN_CMD = "unknown_cmd"
ERR_UNKNOWN_TAG = "unknown_tag"
ERR_NOT_WRITABLE = "not_writable"
ERR_BAD_VALUE = "bad_value"
ERR_HW_ERROR = "hw_error"
ERR_RATE_LIMITED = "rate_limited"
ERR_NO_HISTORY = "no_history"

logger = logging.getLogger("hmi-hwd")

# ---------------------------------------------------------------------------
# Modbus enum + publish/raw helpers
# ---------------------------------------------------------------------------

# CLI flags the daemon accepts (documented by --help). --modbus-live,
# introduced in Wave 5 B3, keeps Modbus live on a real PLC while --sim
# simulation is still used for the non-Modbus backends.
_MODBUS_FLAG_HELP = "--modbus-live   Keep Modbus live (real PLC), simulating " \
                    "only the Modbus sim if --sim is given too"


def cli_flags() -> str:
    """Human-readable list of daemon CLI flags, one per line.

    Side effects:
        None.
    """
    return "\n".join([
        "--config PATH",
        "--sim",
        "--strict",
        "--selftest",
        "--log-level LVL",
        _MODBUS_FLAG_HELP,
    ])


def modbus_publish_value(tcfg: Dict[str, Any], value: Any) -> Any:
    """Publish a logical value over Modbus, mapping an enum to its label.

    A tag whose ``type`` is ``enum`` carries a list ``enum`` of labels. When
    the stored value is a valid index (an int 0..len(enum)-1) the published
    value is the label; anything else (out-of-range index, non-int) is
    published unchanged so a raw number is not silently dropped.

    Args:
        tcfg: tag configuration (see _modbus_tags keys).
        value: the current logical value of the tag.

    Returns:
        The label for a valid enum index, or ``value`` unchanged.
    """
    labels = tcfg.get("enum")
    if labels and isinstance(value, int) and 0 <= value < len(labels):
        return labels[value]
    return value


def modbus_raw_for_write(tcfg: Dict[str, Any], value: Any) -> Any:
    """Resolve the raw integer for a Modbus write from a logical value.

    For an ``enum`` tag the logical value is a label; the raw write value is
    its index. A numeric value is passed through unchanged. An unknown label
    raises ``ValueError`` so the caller can reject it (bad_value).

    Args:
        tcfg: tag configuration.
        value: the value the requester asked to write (label or number).

    Returns:
        The index of a valid label, or ``value`` unchanged when numeric.

    Raises:
        ValueError: if the tag has an enum and ``value`` is not a known label.
    """
    labels = tcfg.get("enum")
    if labels is not None:
        if isinstance(value, int):
            return value
        if value in labels:
            return labels.index(value)
        raise ValueError(f"unknown enum label {value!r}")
    return value


# ---------------------------------------------------------------------------
# sd_notify -- raw AF_UNIX, no libsystemd dependency
# ---------------------------------------------------------------------------

# Cached notification socket, opened on first use and kept for the process
# lifetime. WATCHDOG=1 is sent every poll cycle (10 Hz by default), so opening
# and closing a fresh socket per call churned ~864,000 file descriptors a day
# for no benefit -- the socket is connectionless and the peer address never
# changes.
_notify_sock: Optional[socket.socket] = None


def sd_notify(state: str) -> None:
    """Send a sd_notify datagram to systemd if NOTIFY_SOCKET is set.

    Args:
        state: notification string, e.g. "READY=1" or "WATCHDOG=1".

    Side effects:
        Sends a single datagram to the systemd notification socket, opening
        the cached socket on first use.  Silently does nothing when
        NOTIFY_SOCKET is unset (developer host, non-systemd environment) or on
        any socket error.

    The abstract namespace convention: if the path starts with '@', replace
    it with a NUL byte (Linux abstract socket namespace).
    """
    global _notify_sock

    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\x00" + addr[1:]
    try:
        if _notify_sock is None:
            _notify_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        _notify_sock.sendto(state.encode("utf-8"), addr)
    except OSError:
        # Drop the socket so the next call rebuilds it rather than retrying a
        # descriptor that has gone bad.
        if _notify_sock is not None:
            try:
                _notify_sock.close()
            except OSError:
                pass
            _notify_sock = None

# ---------------------------------------------------------------------------
# Rate-limited logger
# ---------------------------------------------------------------------------

class RateLimitedLogger:
    """Prevents a flooding client from filling the journal.

    Tracks the last-logged wallclock time per error class string. Only emits
    a log line if at least LOG_RATE_LIMIT_S seconds have elapsed since the
    previous emission for that class.
    """

    def __init__(self) -> None:
        # Maps error-class string -> monotonic timestamp of last emission (s).
        self._last: Dict[str, float] = {}

    def warning(self, err_class: str, msg: str, *args: Any) -> None:
        """Log msg at WARNING level if not rate-limited for err_class.

        Args:
            err_class: arbitrary key grouping related errors (e.g. "bad_json").
            msg:       printf-style format string.
            *args:     values interpolated into msg, exactly as logging does it.

        Side effects:
            Writes to the Python logging system at most once per
            LOG_RATE_LIMIT_S seconds per err_class.

        *args exists because every caller in this file passes them. Without it
        each of those ten call sites raised TypeError instead of logging, and
        because they sit before the ack, the caught exception also swallowed
        the CONTRACT 2.3 nack the handler was about to send. The formatting is
        deferred to the logging call so a rate-limited line costs nothing.
        """
        now = time.monotonic()
        prev = self._last.get(err_class, 0.0)
        if now - prev >= LOG_RATE_LIMIT_S:
            logger.warning("[%s] " + msg, err_class, *args)
            self._last[err_class] = now


_rl_log = RateLimitedLogger()

# ---------------------------------------------------------------------------
# GPIO backends -- auto-detected at import time
# ---------------------------------------------------------------------------

# Try to import gpiod and determine which API generation is available.
# On a developer host (or Windows) neither will succeed, so we set both
# flags to False and fall through to SimBackend.
_GPIOD_V1 = False
_GPIOD_V2 = False
_gpiod = None

try:
    import gpiod as _gpiod  # type: ignore[no-redef]
    if hasattr(_gpiod, "request_lines"):
        # v2.x API: module-level request_lines(), LineSettings, etc.
        _GPIOD_V2 = True
    elif hasattr(_gpiod, "Chip"):
        # v1.x API: gpiod.Chip, chip.get_line(), etc.
        _GPIOD_V1 = True
except ImportError:
    _gpiod = None


class GpioBackend:
    """Abstract interface for GPIO backends.

    Concrete subclasses wrap either libgpiod v1.x, v2.x, or a software
    simulation.  All methods document their contracts here; subclasses
    honour them.
    """

    def setup_output(self, offset: int, active_low: bool, initial: int) -> None:
        """Claim a GPIO line as an output.

        Args:
            offset:     line offset within the chip (0-based, board-specific).
            active_low: if True, logical 1 drives the pin electrically low.
            initial:    initial logical value to drive (0 or 1).

        Raises:
            OSError: if the kernel refuses the line request.
        """
        raise NotImplementedError

    def setup_input(self, offset: int, active_low: bool) -> None:
        """Claim a GPIO line as an input.

        Args:
            offset:     line offset within the chip.
            active_low: if True, the logical value is inverted from electrical.

        Raises:
            OSError: if the kernel refuses the line request.
        """
        raise NotImplementedError

    def write(self, offset: int, value: int) -> None:
        """Drive an output line to a logical value.

        Args:
            offset: line offset (must have been set up as an output).
            value:  0 or 1, logical.

        Raises:
            OSError: on kernel I/O error.
        """
        raise NotImplementedError

    def read(self, offset: int) -> int:
        """Read the logical value of an input line.

        Args:
            offset: line offset (must have been set up as an input).

        Returns:
            0 or 1, logical value (after active_low inversion by libgpiod).

        Raises:
            OSError: on kernel I/O error.
        """
        raise NotImplementedError

    def release(self) -> None:
        """Release all claimed GPIO lines.

        Called during clean shutdown.  After this call, no further read/write
        operations are valid.

        Side effects:
            Releases kernel line reservations so other processes can claim them.
        """
        raise NotImplementedError


class GpioV1(GpioBackend):
    """GPIO backend using libgpiod 1.x Python bindings (BSP 6 / libgpiod 1.6.x).

    Opens the chip by path once and keeps individual line objects.
    """

    def __init__(self, chip_path: str, consumer: str) -> None:
        """Open a gpiochip character device.

        Args:
            chip_path: path to the character device, e.g. "/dev/gpiochip3".
            consumer:  consumer label for line requests (shown by gpioinfo).

        Raises:
            OSError: if the chip device cannot be opened.
        """
        self._chip = _gpiod.Chip(chip_path, _gpiod.Chip.OPEN_BY_PATH)
        self._consumer = consumer
        # Maps line offset -> gpiod.Line object.
        self._lines: Dict[int, Any] = {}

    def setup_output(self, offset: int, active_low: bool, initial: int) -> None:
        """See GpioBackend.setup_output."""
        line = self._chip.get_line(offset)
        flags = _gpiod.LINE_REQ_FLAG_ACTIVE_LOW if active_low else 0
        line.request(
            consumer=self._consumer,
            type=_gpiod.LINE_REQ_DIR_OUT,
            flags=flags,
            default_vals=[initial],
        )
        self._lines[offset] = line

    def setup_input(self, offset: int, active_low: bool) -> None:
        """See GpioBackend.setup_input."""
        line = self._chip.get_line(offset)
        flags = _gpiod.LINE_REQ_FLAG_ACTIVE_LOW if active_low else 0
        line.request(
            consumer=self._consumer,
            type=_gpiod.LINE_REQ_DIR_IN,
            flags=flags,
        )
        self._lines[offset] = line

    def write(self, offset: int, value: int) -> None:
        """See GpioBackend.write."""
        self._lines[offset].set_value(value)

    def read(self, offset: int) -> int:
        """See GpioBackend.read."""
        return self._lines[offset].get_value()

    def release(self) -> None:
        """See GpioBackend.release."""
        for line in self._lines.values():
            try:
                line.release()
            except Exception:
                pass
        try:
            self._chip.close()
        except Exception:
            pass
        self._lines.clear()


class GpioV2(GpioBackend):
    """GPIO backend using libgpiod 2.x Python bindings (BSP 7 / libgpiod 2.x).

    Uses gpiod.request_lines() which returns a LineRequest object that
    manages multiple lines in a single kernel request.
    """

    def __init__(self, chip_path: str, consumer: str) -> None:
        """Prepare a v2 backend.

        Args:
            chip_path: path to the character device.
            consumer:  consumer label string.

        Note: actual line requests are deferred to setup_output/setup_input
        because each request_lines() call creates a separate LineRequest.
        """
        self._chip_path = chip_path
        self._consumer = consumer
        # Maps line offset -> gpiod.LineRequest handle.
        self._requests: Dict[int, Any] = {}

    def setup_output(self, offset: int, active_low: bool, initial: int) -> None:
        """See GpioBackend.setup_output."""
        settings = _gpiod.LineSettings(
            direction=_gpiod.line.Direction.OUTPUT,
            active_low=active_low,
            output_value=_gpiod.line.Value(initial),
        )
        req = _gpiod.request_lines(
            self._chip_path,
            consumer=self._consumer,
            config={offset: settings},
        )
        self._requests[offset] = req

    def setup_input(self, offset: int, active_low: bool) -> None:
        """See GpioBackend.setup_input."""
        settings = _gpiod.LineSettings(
            direction=_gpiod.line.Direction.INPUT,
            active_low=active_low,
        )
        req = _gpiod.request_lines(
            self._chip_path,
            consumer=self._consumer,
            config={offset: settings},
        )
        self._requests[offset] = req

    def write(self, offset: int, value: int) -> None:
        """See GpioBackend.write."""
        self._requests[offset].set_value(offset, _gpiod.line.Value(value))

    def read(self, offset: int) -> int:
        """See GpioBackend.read."""
        val = self._requests[offset].get_value(offset)
        return val.value if hasattr(val, "value") else int(val)

    def release(self) -> None:
        """See GpioBackend.release."""
        for req in self._requests.values():
            try:
                req.release()
            except Exception:
                pass
        self._requests.clear()


class GpioSim(GpioBackend):
    """Software simulation of GPIO for developer-host testing.

    Stores output values and returns configurable input values so the daemon
    can run on a machine (including Windows) without any hardware or libgpiod.
    Engages automatically when gpiod is unavailable or the chip node is missing.
    """

    def __init__(self) -> None:
        """Initialise empty line stores."""
        # Maps offset -> current logical value (int 0 or 1).
        self._outputs: Dict[int, int] = {}
        self._inputs: Dict[int, int] = {}

    def setup_output(self, offset: int, active_low: bool, initial: int) -> None:
        """See GpioBackend.setup_output.  Stores the initial value."""
        self._outputs[offset] = initial

    def setup_input(self, offset: int, active_low: bool) -> None:
        """See GpioBackend.setup_input.  Defaults to 0."""
        self._inputs[offset] = 0

    def write(self, offset: int, value: int) -> None:
        """See GpioBackend.write.  Updates the in-memory store."""
        self._outputs[offset] = value

    def read(self, offset: int) -> int:
        """See GpioBackend.read.  Returns the stored value (default 0)."""
        if offset in self._inputs:
            return self._inputs[offset]
        return self._outputs.get(offset, 0)

    def release(self) -> None:
        """See GpioBackend.release.  Clears the stores."""
        self._outputs.clear()
        self._inputs.clear()

# ---------------------------------------------------------------------------
# IIO ADC backend
# ---------------------------------------------------------------------------

class IioAdc:
    """Reads analog channels from the Linux IIO sysfs interface.

    Resolves the IIO device by its 'name' attribute (never by index), then
    opens the *_raw sysfs file once and uses seek(0)+read() on each poll
    (the standard cheap sysfs read pattern).

    Value formula: volts = ((raw + offset) * scale_mv / 1000.0) * gain + transform_offset
    where scale is in mV (IIO convention for voltage channels).
    """

    # Base path for IIO device enumeration.
    IIO_BASE = pathlib.Path("/sys/bus/iio/devices")

    def __init__(self, device_name: str) -> None:
        """Locate the IIO device by name and prepare for channel reads.

        Args:
            device_name: value of the device's 'name' sysfs attribute,
                         e.g. "ads1015".

        Raises:
            FileNotFoundError: if no IIO device with that name exists.
        """
        self._device_path: Optional[pathlib.Path] = None
        self._device_name = device_name
        # Maps tag -> (raw_fd, offset_val, scale_val, gain, transform_offset).
        self._channels: Dict[str, Tuple[Any, float, float, float, float]] = {}
        self._resolve_device()

    def _resolve_device(self) -> None:
        """Walk /sys/bus/iio/devices/ and match the 'name' attribute.

        Raises:
            FileNotFoundError: when no matching device is found.
        """
        if not self.IIO_BASE.is_dir():
            raise FileNotFoundError(
                "IIO sysfs base %s does not exist" % self.IIO_BASE
            )
        for entry in self.IIO_BASE.iterdir():
            name_file = entry / "name"
            if name_file.is_file():
                try:
                    found = name_file.read_text().strip()
                except OSError:
                    continue
                if found == self._device_name:
                    self._device_path = entry
                    logger.info(
                        "IIO device '%s' found at %s",
                        self._device_name,
                        entry,
                    )
                    return
        raise FileNotFoundError(
            "No IIO device named '%s' under %s" % (self._device_name, self.IIO_BASE)
        )

    def add_channel(
        self,
        tag: str,
        channel_file: str,
        offset_file: str,
        scale_file: str,
        gain: float = 1.0,
        transform_offset: float = 0.0,
    ) -> None:
        """Register a channel for periodic polling.

        Args:
            tag:              tag name, e.g. "ai.pot".
            channel_file:     sysfs file for the raw reading, e.g. "in_voltage0_raw".
            offset_file:      sysfs file for the channel offset (may not exist;
                              defaults to 0 if missing).
            scale_file:       sysfs file for the channel scale in mV.
            gain:             optional linear-transform gain applied after
                              IIO conversion.  For a voltage divider with
                              ratio 1:11, set gain=11.0 so the published
                              value is in real volts.
            transform_offset: optional linear-transform offset (volts) added
                              after gain is applied.

        Raises:
            FileNotFoundError: if the raw channel file does not exist.
            RuntimeError: if called before the IIO device path was resolved.

        Side effects:
            Opens the raw file descriptor and keeps it for the process lifetime.
        """
        if self._device_path is None:
            raise RuntimeError("IIO device path not resolved before channel setup")
        raw_path = self._device_path / channel_file
        if not raw_path.is_file():
            raise FileNotFoundError("Channel file %s not found" % raw_path)

        # Read offset (default 0) and scale (must exist) once at init.
        offset_val = 0.0
        offset_path = self._device_path / offset_file
        if offset_path.is_file():
            try:
                offset_val = float(offset_path.read_text().strip())
            except (OSError, ValueError):
                pass

        scale_val = 1.0
        scale_path = self._device_path / scale_file
        if scale_path.is_file():
            try:
                scale_val = float(scale_path.read_text().strip())
            except (OSError, ValueError):
                logger.warning("Cannot read IIO scale for %s, defaulting to 1.0 mV", tag)

        raw_fd = open(raw_path, "r")
        self._channels[tag] = (raw_fd, offset_val, scale_val, gain, transform_offset)
        logger.info(
            "IIO channel %s: offset=%.3f, scale=%.3f mV, gain=%.3f, xform_offset=%.3f",
            tag, offset_val, scale_val, gain, transform_offset,
        )

    def read(self, tag: str) -> Optional[float]:
        """Read a channel and return the value in volts.

        Args:
            tag: tag name previously registered via add_channel().

        Returns:
            Voltage as float, or None if the read failed (fd error / parse).

        Side effects:
            Seeks the file descriptor to 0 and reads.  If the read fails,
            attempts to reopen the file once; if that also fails, returns None.
        """
        entry = self._channels.get(tag)
        if entry is None:
            return None
        raw_fd, offset_val, scale_val, gain, transform_offset = entry
        try:
            raw_fd.seek(0)
            raw_str = raw_fd.read().strip()
            raw = float(raw_str)
        except (OSError, ValueError):
            # Attempt reopen once (e.g. after a device re-enumeration).
            try:
                raw_fd.close()
            except OSError:
                pass
            try:
                raw_fd = open(raw_fd.name, "r")
                self._channels[tag] = (raw_fd, offset_val, scale_val, gain, transform_offset)
                raw_fd.seek(0)
                raw = float(raw_fd.read().strip())
            except (OSError, ValueError):
                return None
        # IIO voltage scale is in mV; convert to V.
        volts = ((raw + offset_val) * scale_val) / 1000.0
        # Apply optional per-tag linear transform for divider-scaled rails.
        volts = volts * gain + transform_offset
        return round(volts, 6)

    def channels(self) -> List[str]:
        """Return the tags registered for polling.

        Returns:
            A list of tag names, safe to iterate while read() reopens a
            channel's file descriptor (it is a copy, not a live view).

        Exists so the poll loop does not have to reach into _channels; the
        simulated backend offers the same method, so the caller needs no
        knowledge of which one it holds.
        """
        return list(self._channels.keys())

    def close(self) -> None:
        """Close all open file descriptors.

        Called during daemon shutdown.
        """
        for tag, (raw_fd, _, _, _, _) in self._channels.items():
            try:
                raw_fd.close()
            except OSError:
                pass
        self._channels.clear()


class IioSim:
    """Simulated IIO ADC for developer-host use.

    Returns deterministic ramp values so the GUI can exercise ADC-bound
    widgets without hardware.
    """

    def __init__(self) -> None:
        # Maps tag -> (gain, transform_offset) for simulation scaling.
        self._channels: Dict[str, Tuple[float, float]] = {}
        # Monotonic counter driving the simulated ramp.
        self._tick: int = 0

    def add_channel(
        self,
        tag: str,
        channel_file: str = "",
        offset_file: str = "",
        scale_file: str = "",
        gain: float = 1.0,
        transform_offset: float = 0.0,
    ) -> None:
        """Register a simulated channel.  See IioAdc.add_channel for args."""
        self._channels[tag] = (gain, transform_offset)

    def read(self, tag: str) -> Optional[float]:
        """Return a simulated voltage that ramps 0-3.3 V.

        The simulated raw ramps through 0-4095 (12-bit), with a fixed
        scale of ~0.805 mV/LSB (3.3 V / 4096).
        """
        if tag not in self._channels:
            return None
        gain, transform_offset = self._channels[tag]
        self._tick = (self._tick + 1) % 4096
        raw = self._tick
        volts = (raw * 0.8056640625) / 1000.0
        volts = volts * gain + transform_offset
        return round(volts, 6)

    def channels(self) -> List[str]:
        """Return the tags registered for polling.  See IioAdc.channels."""
        return list(self._channels.keys())

    def close(self) -> None:
        """No-op for simulation."""
        self._channels.clear()

# ---------------------------------------------------------------------------
# UART link (optional, pyserial)
# ---------------------------------------------------------------------------

class UartLink:
    """Optional serial link using pyserial in a background thread.

    Feeds two tags:
        uart.rx   -- cumulative count of received lines (int)
        uart.last -- last received line, stripped (str)

    If pyserial is not installed or the port does not exist, the feature
    disables itself with a warning; it never crashes the daemon.
    """

    def __init__(
        self,
        port: str,
        baudrate: int = 115200,
        bytesize: int = 8,
        parity: str = "N",
        stopbits: int = 1,
        timeout_s: float = 0.1,
    ) -> None:
        """Open the serial port and start the reader thread.

        Args:
            port:      device path, e.g. "/dev/verdin-uart3".
            baudrate:  baud rate (default 115200).
            bytesize:  data bits (5-8, default 8).
            parity:    "N", "E", "O" (default "N").
            stopbits:  1 or 2 (default 1).
            timeout_s: read timeout in seconds (default 0.1).

        Raises:
            ImportError: if pyserial is not installed (caller catches).
            serial.SerialException: if the port cannot be opened.
        """
        import serial  # type: ignore[import-untyped]
        self._serial = serial.Serial(
            port=port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=timeout_s,
        )
        # Cumulative count of received lines.
        self.rx_count: int = 0
        # Last received line (stripped of trailing whitespace).
        self.last_line: str = ""
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._reader_loop, name="uart-reader", daemon=True
        )
        self._thread.start()
        logger.info("UART link opened on %s @ %d baud", port, baudrate)

    def _reader_loop(self) -> None:
        """Background thread: read lines from the serial port.

        Runs until _stop is set.  Each decoded line increments rx_count
        and overwrites last_line.  Decode errors are replaced with U+FFFD.
        """
        while not self._stop.is_set():
            try:
                raw = self._serial.readline()
                if raw:
                    self.last_line = raw.decode("utf-8", errors="replace").strip()
                    self.rx_count += 1
            except Exception:
                if not self._stop.is_set():
                    _rl_log.warning("uart_read", "UART read error")
                time.sleep(0.1)

    def transmit(self, data: str) -> bool:
        """Write a string to the serial port.

        Args:
            data: the string to transmit (may include \\r\\n).

        Returns:
            True on success, False on any I/O error.
        """
        try:
            self._serial.write(data.encode("utf-8"))
            return True
        except Exception:
            _rl_log.warning("uart_write", "UART write error")
            return False

    def close(self) -> None:
        """Stop the reader thread and close the serial port.

        Side effects:
            Joins the reader thread (with a 1-second timeout) and closes the
            underlying serial file descriptor.
        """
        self._stop.set()
        self._thread.join(timeout=1.0)
        try:
            self._serial.close()
        except Exception:
            pass

# ---------------------------------------------------------------------------
# Tag store
# ---------------------------------------------------------------------------

class TagStore:
    """Central store for all tag values.

    Tags are registered at startup and never added/removed at runtime.
    Values are typed: bool for di.*/do.*, float or None for ai.*, int/str
    for sys.* and uart.*.
    """

    def __init__(self) -> None:
        # Maps tag name -> current value (bool, float, int, str, or None).
        self._tags: Dict[str, Any] = {}
        # Set of writable tags (do.* outputs and uart.tx).
        self._writable: Set[str] = set()
        # Set of all tags for the list command.
        self._all_tags: Set[str] = set()

    def register(self, tag: str, initial: Any, writable: bool = False) -> None:
        """Register a tag with its initial value.

        Args:
            tag:      dotted tag name conforming to TAG_RE.
            initial:  initial value (type determines the tag's type).
            writable: if True, the tag accepts 'set' commands.
        """
        self._tags[tag] = initial
        self._all_tags.add(tag)
        if writable:
            self._writable.add(tag)

    def get(self, tag: str) -> Any:
        """Return the current value of a tag, or KeyError if not registered."""
        return self._tags[tag]

    def set(self, tag: str, value: Any) -> None:
        """Update a tag's value.

        Args:
            tag:   registered tag name.
            value: new value (caller ensures type compatibility).
        """
        self._tags[tag] = value

    def is_writable(self, tag: str) -> bool:
        """Return True if the tag accepts set/pulse commands."""
        return tag in self._writable

    def exists(self, tag: str) -> bool:
        """Return True if the tag is registered."""
        return tag in self._all_tags

    def snapshot(self) -> Dict[str, Any]:
        """Return a shallow copy of all tag values for telemetry."""
        return dict(self._tags)

    def tag_list(self) -> List[str]:
        """Return a sorted list of all tag names for the 'list' command."""
        return sorted(self._all_tags)

# ---------------------------------------------------------------------------
# Configuration loader
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    """Load and validate the hwd.json configuration file.

    Args:
        path: filesystem path to the JSON config file.

    Returns:
        Parsed configuration dict with top-level keys: daemon, gpio, adc, uart.

    Raises:
        SystemExit: on missing file, invalid JSON, or missing required keys.

    Validates that every tag name in the config passes TAG_RE.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        logger.error("Config file not found: %s", path)
        sys.exit(1)
    except json.JSONDecodeError as exc:
        logger.error("Invalid JSON in config %s: %s", path, exc)
        sys.exit(1)

    required_sections = ("daemon", "gpio")
    for sec in required_sections:
        if sec not in cfg:
            logger.error("Config missing required section '%s'", sec)
            sys.exit(1)

    # Validate the daemon section's numeric fields before anything consumes
    # them. A poll_interval_ms of 0 turns the publisher into a busy loop that
    # saturates a core and floods every subscriber; a malformed
    # telemetry_sink used to raise ValueError out of __init__ as a traceback
    # rather than a diagnosable message.
    dcfg = cfg["daemon"]

    poll_ms = dcfg.get("poll_interval_ms", 100)
    if not isinstance(poll_ms, (int, float)) or poll_ms <= 0:
        logger.error(
            "daemon.poll_interval_ms must be a positive number, got %r", poll_ms
        )
        sys.exit(1)

    cmd_port = dcfg.get("cmd_port", 5000)
    if not isinstance(cmd_port, int) or not (1 <= cmd_port <= 65535):
        logger.error("daemon.cmd_port must be 1..65535, got %r", cmd_port)
        sys.exit(1)

    sink = dcfg.get("telemetry_sink", "127.0.0.1:5001")
    if not isinstance(sink, str) or ":" not in sink:
        logger.error(
            "daemon.telemetry_sink must be 'host:port', got %r", sink
        )
        sys.exit(1)
    sink_port = sink.rsplit(":", 1)[1]
    if not sink_port.isdigit() or not (1 <= int(sink_port) <= 65535):
        logger.error(
            "daemon.telemetry_sink port must be 1..65535, got %r", sink_port
        )
        sys.exit(1)

    # Validate tag names in gpio outputs and inputs, and adc channels.
    for section_key in ("outputs", "inputs"):
        section = cfg.get("gpio", {}).get(section_key, {})
        for tag in section:
            if not TAG_RE.match(tag):
                logger.error("Invalid tag name '%s' in gpio.%s", tag, section_key)
                sys.exit(1)

    if "adc" in cfg:
        for tag in cfg["adc"].get("channels", {}):
            if not TAG_RE.match(tag):
                logger.error("Invalid tag name '%s' in adc.channels", tag)
                sys.exit(1)

    # Validate modbus block (optional, CONTRACT C6).
    if "modbus" in cfg:
        mcfg = cfg["modbus"]
        if not isinstance(mcfg, dict):
            logger.error("modbus config must be an object")
            sys.exit(1)
        host = mcfg.get("host")
        if not isinstance(host, str):
            logger.error("modbus.host must be a string, got %r", host)
            sys.exit(1)
        port = mcfg.get("port", 502)
        if not isinstance(port, int) or not (1 <= port <= 65535):
            logger.error("modbus.port must be 1..65535, got %r", port)
            sys.exit(1)
        unit_id = mcfg.get("unit_id", 1)
        if not isinstance(unit_id, int) or unit_id < 0:
            logger.error("modbus.unit_id must be a non-negative int, got %r", unit_id)
            sys.exit(1)
        timeout = mcfg.get("timeout_s", 1.0)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            logger.error("modbus.timeout_s must be a positive number, got %r", timeout)
            sys.exit(1)
        poll_interval = mcfg.get("poll_interval_ms", 200)
        if not isinstance(poll_interval, (int, float)) or poll_interval <= 0:
            logger.error("modbus.poll_interval_ms must be a positive number, got %r", poll_interval)
            sys.exit(1)
        reconnect = mcfg.get("reconnect_s", 5.0)
        if not isinstance(reconnect, (int, float)) or reconnect <= 0:
            logger.error("modbus.reconnect_s must be a positive number, got %r", reconnect)
            sys.exit(1)
        # Validate tags.
        for tag_name, tcfg in mcfg.get("tags", {}).items():
            if not TAG_RE.match(tag_name):
                logger.error("Invalid tag name '%s' in modbus.tags", tag_name)
                sys.exit(1)
            if not isinstance(tcfg, dict):
                logger.error("modbus.tag '%s' config must be an object", tag_name)
                sys.exit(1)
            kind = tcfg.get("kind")
            if kind not in ("coil", "discrete", "holding", "input"):
                logger.error("modbus.tag '%s' kind must be one of coil/discrete/holding/input, got %r", tag_name, kind)
                sys.exit(1)
            addr = tcfg.get("address")
            if not isinstance(addr, int) or addr < 0:
                logger.error("modbus.tag '%s' address must be a non-negative int", tag_name)
                sys.exit(1)
            type_name = tcfg.get("type", "bool")
            if kind in ("coil", "discrete"):
                if type_name != "bool":
                    logger.error("modbus.tag '%s': kind '%s' requires type 'bool', got %r", tag_name, kind, type_name)
                    sys.exit(1)
            else:
                if type_name not in ("int16", "uint16", "int32", "uint32", "float32"):
                    logger.error("modbus.tag '%s': kind '%s' type must be int16/uint16/int32/uint32/float32, got %r", tag_name, kind, type_name)
                    sys.exit(1)
            # writable only on coil/holding.
            if tcfg.get("writable", False) and kind not in ("coil", "holding"):
                logger.error("modbus.tag '%s': writable=true only valid for coil/holding", tag_name)
                sys.exit(1)

    return cfg

# ---------------------------------------------------------------------------
# Subscriber registry
# ---------------------------------------------------------------------------

class SubscriberRegistry:
    """Manages dynamic telemetry subscribers with TTL-based expiry.

    Each subscriber is identified by its (host, port) address.  The static
    sink (from config) is always included and never expires.
    """

    def __init__(self, static_sink: Tuple[str, int], default_ttl: float = 5.0) -> None:
        """Initialise with the static telemetry sink.

        Args:
            static_sink:  (host, port) that always receives telemetry.
            default_ttl:  default time-to-live for dynamic subscribers (seconds).
        """
        self._static_sink = static_sink
        self._default_ttl = default_ttl
        # Maps (host, port) -> expiry monotonic timestamp.
        self._dynamic: Dict[Tuple[str, int], float] = {}

    def subscribe(self, addr: Tuple[str, int], ttl: Optional[float] = None) -> None:
        """Register or refresh a dynamic subscriber.

        Args:
            addr: (host, port) of the subscriber.
            ttl:  time-to-live in seconds; uses default if None.
        """
        t = ttl if ttl is not None else self._default_ttl
        self._dynamic[addr] = time.monotonic() + t

    def unsubscribe(self, addr: Tuple[str, int]) -> None:
        """Remove a dynamic subscriber immediately.

        Args:
            addr: (host, port) to remove.
        """
        self._dynamic.pop(addr, None)

    def get_targets(self) -> List[Tuple[str, int]]:
        """Return all active subscriber addresses, including the static sink.

        Side effects:
            Prunes expired subscribers (silent expiry per CONTRACT).

        Returns:
            List of (host, port) tuples.
        """
        now = time.monotonic()
        # Prune expired entries.
        expired = [a for a, exp in self._dynamic.items() if now >= exp]
        for a in expired:
            del self._dynamic[a]
        targets = [self._static_sink]
        for addr in self._dynamic:
            if addr != self._static_sink:
                targets.append(addr)
        return targets

# ---------------------------------------------------------------------------
# Asyncio UDP command protocol
# ---------------------------------------------------------------------------

class CommandProtocol(asyncio.DatagramProtocol):
    """Handles incoming UDP commands on the daemon's command port.

    Implements CONTRACT section 2.2 (commands) and 2.3 (acks).
    Every code path is wrapped in try/except so no exception can escape
    the datagram handler (CONTRACT section 7).

    Args (constructor):
        daemon: reference to the HwDaemon instance for dispatching commands.
    """

    def __init__(self, daemon: "HwDaemon") -> None:
        self._daemon = daemon
        self._transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:  # type: ignore[override]
        """Called by asyncio when the socket is ready."""
        self._transport = transport

    def datagram_received(self, data: bytes, addr: Tuple[str, int]) -> None:
        """Process one incoming datagram.

        Args:
            data: raw bytes from the network.
            addr: (host, port) of the sender.

        Side effects:
            May modify tag values, subscribe/unsubscribe callers, or
            transmit UART data.  Sends an ack datagram when the command
            contains an 'id' field (or for ping/list).

        Error handling:
            Oversized, non-UTF-8, non-JSON, non-object datagrams are
            counted, rate-limited logged, and answered with ack{ok:false}
            when an id can be extracted.
        """
        try:
            self._handle(data, addr)
        except Exception:
            # Absolute last-resort catch.  Should never fire because
            # _handle() has its own try/except, but the contract says
            # "no exception may escape the datagram handler".
            self._daemon.error_count += 1
            _rl_log.warning("internal", "Unhandled exception in datagram handler")

    def _handle(self, data: bytes, addr: Tuple[str, int]) -> None:
        """Inner dispatch, separated for clarity.  All exceptions are caught."""
        # -- Size check (CONTRACT: >8192 B dropped + counted) --
        if len(data) > MAX_DGRAM_BYTES:
            self._daemon.error_count += 1
            _rl_log.warning(
                ERR_TOO_LARGE, "Oversized datagram (%d B) from %s", len(data), addr
            )
            # Cannot reliably parse an id from an oversized payload.
            # Try anyway for best-effort ack.
            msg_id = self._extract_id_best_effort(data)
            if msg_id:
                self._send_nack(msg_id, ERR_TOO_LARGE, addr)
            return

        # -- UTF-8 decode --
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            self._daemon.error_count += 1
            _rl_log.warning(ERR_BAD_JSON, "Non-UTF-8 datagram from %s", addr)
            return

        # -- JSON parse --
        try:
            msg = json.loads(text, parse_constant=_reject_constant)
        except json.JSONDecodeError:
            self._daemon.error_count += 1
            _rl_log.warning(ERR_BAD_JSON, "Malformed JSON from %s", addr)
            msg_id = self._extract_id_regex(text)
            if msg_id:
                self._send_nack(msg_id, ERR_BAD_JSON, addr)
            return

        # -- Must be a JSON object --
        # A well-formed array or scalar has no addressable "id" member, so the
        # regex extractor is the only way to correlate a reply. Without this
        # branch the not_an_object code in the CONTRACT 2.3 closed set was
        # unreachable: the daemon simply went silent and the sender learned
        # nothing about why its command was ignored.
        if not isinstance(msg, dict):
            self._daemon.error_count += 1
            _rl_log.warning(ERR_NOT_OBJ, "Non-object JSON from %s", addr)
            msg_id = self._extract_id_regex(text)
            if msg_id:
                self._send_nack(msg_id, ERR_NOT_OBJ, addr)
            return

        # -- Extract optional id (max 64 chars, must be string) --
        msg_id = msg.get("id")
        if msg_id is not None:
            if not isinstance(msg_id, str) or len(msg_id) > MAX_ID_LEN:
                msg_id = None

        cmd = msg.get("cmd")
        if not isinstance(cmd, str):
            self._daemon.error_count += 1
            _rl_log.warning(ERR_UNKNOWN_CMD, "Missing or non-string 'cmd' from %s", addr)
            if msg_id:
                self._send_nack(msg_id, ERR_UNKNOWN_CMD, addr)
            return

        # -- Dispatch --
        if cmd == "set":
            self._cmd_set(msg, msg_id, addr)
        elif cmd == "pulse":
            self._cmd_pulse(msg, msg_id, addr)
        elif cmd == "uart_tx":
            self._cmd_uart_tx(msg, msg_id, addr)
        elif cmd == "subscribe":
            self._cmd_subscribe(msg, msg_id, addr)
        elif cmd == "unsubscribe":
            self._cmd_unsubscribe(msg, msg_id, addr)
        elif cmd == "list":
            self._cmd_list(msg_id, addr)
        elif cmd == "ping":
            self._cmd_ping(msg_id, addr)
        elif cmd == "history":
            self._cmd_history(msg, msg_id, addr)
        else:
            self._daemon.error_count += 1
            _rl_log.warning(ERR_UNKNOWN_CMD, "Unknown command '%s' from %s", cmd, addr)
            if msg_id:
                self._send_nack(msg_id, ERR_UNKNOWN_CMD, addr)

    # -- Command handlers --

    def _cmd_set(self, msg: dict, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'set' command: drive an output tag to a value.

        Validates the tag exists, is writable, and value is 0/1/true/false.
        Supports both GPIO outputs (do.*) and Modbus tags (mb.*).
        """
        tag = msg.get("tag")
        if not isinstance(tag, str) or not self._daemon.tags.exists(tag):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_UNKNOWN_TAG, addr)
            return
        if not self._daemon.tags.is_writable(tag):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_NOT_WRITABLE, addr)
            return
        value = msg.get("value")
        modbus_spec = getattr(self._daemon, "_modbus_tags", {}).get(tag, {})
        holding = modbus_spec.get("kind") == "holding"
        if holding:
            try:
                value = modbus_raw_for_write(modbus_spec, value)
                valid = isinstance(value, (int, float)) and math.isfinite(value)
            except (ValueError, TypeError):
                valid = False
        else:
            valid = value in (0, 1, True, False)
        if not valid:
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_BAD_VALUE, addr)
            return
        int_val = value if holding else int(bool(value))
        try:
            self._daemon.gpio_write(tag, int_val)
            if msg_id:
                self._send_ack(msg_id, addr)
        except Exception:
            self._daemon.error_count += 1
            _rl_log.warning(ERR_HW_ERROR, "Write error for %s", tag)
            if msg_id:
                self._send_nack(msg_id, ERR_HW_ERROR, addr)

    def _cmd_pulse(self, msg: dict, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'pulse' command: drive output high for N ms then low.

        Validates the tag and pulse width (1..10000 ms).
        """
        tag = msg.get("tag")
        if not isinstance(tag, str) or not self._daemon.tags.exists(tag):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_UNKNOWN_TAG, addr)
            return
        if not self._daemon.tags.is_writable(tag):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_NOT_WRITABLE, addr)
            return
        ms = msg.get("ms")
        if (not isinstance(ms, (int, float)) or isinstance(ms, bool) or not math.isfinite(ms)
                or ms < PULSE_MIN_MS or ms > PULSE_MAX_MS):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_BAD_VALUE, addr)
            return
        try:
            self._daemon.gpio_write(tag, 1)
            # Schedule the off-transition.  Using call_later keeps it
            # non-blocking (no thread, no sleep).
            loop = asyncio.get_running_loop()
            loop.call_later(ms / 1000.0, self._daemon.gpio_write_safe, tag, 0)
            if msg_id:
                self._send_ack(msg_id, addr)
        except Exception:
            self._daemon.error_count += 1
            _rl_log.warning(ERR_HW_ERROR, "GPIO pulse error for %s", tag)
            if msg_id:
                self._send_nack(msg_id, ERR_HW_ERROR, addr)

    def _cmd_uart_tx(self, msg: dict, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'uart_tx' command: transmit data on the serial port."""
        if self._daemon.uart is None:
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_HW_ERROR, addr)
            return
        data = msg.get("data")
        if not isinstance(data, str):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_BAD_VALUE, addr)
            return
        ok = self._daemon.uart.transmit(data)
        if msg_id:
            if ok:
                self._send_ack(msg_id, addr)
            else:
                self._daemon.error_count += 1
                self._send_nack(msg_id, ERR_HW_ERROR, addr)

    def _cmd_subscribe(self, msg: dict, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'subscribe' command: register sender as telemetry sink."""
        ttl = msg.get("ttl")
        if ttl is not None and (not isinstance(ttl, (int, float)) or isinstance(ttl, bool)
                                or not math.isfinite(ttl) or ttl <= 0):
            ttl = None
        elif ttl is not None:
            ttl = min(float(ttl), SUBSCRIBE_TTL_MAX_S)
        self._daemon.subscribers.subscribe(addr, ttl)
        if msg_id:
            self._send_ack(msg_id, addr)

    def _cmd_unsubscribe(self, msg: dict, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'unsubscribe' command: remove sender from dynamic sinks."""
        self._daemon.subscribers.unsubscribe(addr)
        if msg_id:
            self._send_ack(msg_id, addr)

    def _cmd_list(self, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'list' command: return the tag catalogue.

        Always sends a response (CONTRACT 2.3: ping/list always get a reply).
        """
        reply: Dict[str, Any] = {
            "t": "ack",
            "ok": True,
            "tags": self._daemon.tags.tag_list(),
        }
        if msg_id:
            reply["id"] = msg_id
        self._send_raw(reply, addr)

    def _cmd_ping(self, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'ping' command.

        Always sends a response (CONTRACT 2.3).
        """
        reply: Dict[str, Any] = {"t": "ack", "ok": True}
        if msg_id:
            reply["id"] = msg_id
        self._send_raw(reply, addr)

    def _cmd_history(self, msg: dict, msg_id: Optional[str], addr: Tuple[str, int]) -> None:
        """Handle the 'history' command (CONTRACT 13.4).

        Replies no_history when the daemon has no historian or the tag is not
        logged, unknown_tag for an unregistered tag, bad_value for out of
        range seconds/points, otherwise a compact history object whose
        datagram stays within the 8192 B limit (200 samples fit).
        """
        if self._daemon._historian is None:
            if msg_id:
                self._send_nack(msg_id, ERR_NO_HISTORY, addr)
            return
        tag = msg.get("tag")
        if not isinstance(tag, str) or not self._daemon.tags.exists(tag):
            self._daemon.error_count += 1
            if msg_id:
                self._send_nack(msg_id, ERR_UNKNOWN_TAG, addr)
            return
        if not self._daemon._historian.logs(tag):
            if msg_id:
                self._send_nack(msg_id, ERR_NO_HISTORY, addr)
            return
        seconds = msg.get("seconds", 3600)
        points = msg.get("points", 200)
        if (not isinstance(seconds, (int, float)) or isinstance(seconds, bool)
                or not math.isfinite(seconds) or not (1 <= seconds <= 604800)):
            if msg_id:
                self._send_nack(msg_id, ERR_BAD_VALUE, addr)
            return
        if (not isinstance(points, (int, float)) or isinstance(points, bool)
                or not math.isfinite(points) or not (1 <= points <= 200)):
            if msg_id:
                self._send_nack(msg_id, ERR_BAD_VALUE, addr)
            return
        samples = self._daemon._historian.query(tag, int(seconds), int(points))
        if msg_id:
            self._send_history_ack(msg_id, addr, tag, samples)

    def _send_history_ack(self, msg_id: str, addr: Tuple[str, int], tag: str,
                          samples: list) -> None:
        """Serialise a history ack as compact JSON, keeping it under the
        datagram ceiling; 200 samples fit, so cap the result there."""
        history = {"tag": tag, "samples": samples}
        reply = {"t": "ack", "ok": True, "id": msg_id, "history": history}
        try:
            payload = json.dumps(reply, separators=(",", ":")).encode("utf-8")
            if len(payload) <= MAX_DGRAM_BYTES:
                self._send_raw(reply, addr)
            else:
                self._send_raw({"t": "ack", "ok": True, "id": msg_id,
                                "history": {"tag": tag, "samples": []}}, addr)
        except Exception:
            pass

    # -- Ack/nack helpers --

    def _send_ack(self, msg_id: str, addr: Tuple[str, int]) -> None:
        """Send a positive acknowledgement."""
        self._send_raw({"t": "ack", "id": msg_id, "ok": True}, addr)

    def _send_nack(self, msg_id: str, err: str, addr: Tuple[str, int]) -> None:
        """Send a negative acknowledgement with an error code."""
        self._send_raw({"t": "ack", "id": msg_id, "ok": False, "err": err}, addr)

    def _send_raw(self, obj: dict, addr: Tuple[str, int]) -> None:
        """Serialize and send a JSON object as a UDP datagram.

        Args:
            obj:  dictionary to JSON-encode.
            addr: destination (host, port).

        Side effects:
            Writes to the UDP transport.  Silently drops if the transport
            is not available.
        """
        if self._transport is None:
            return
        try:
            payload = json.dumps(obj, separators=(",", ":")).encode("utf-8")
            self._transport.sendto(payload, addr)
        except Exception:
            pass

    @staticmethod
    def _extract_id_best_effort(data: bytes) -> Optional[str]:
        """Try to extract an 'id' from an oversized/corrupt datagram.

        Uses a regex on the first 512 bytes (enough to find a near-beginning id).
        Returns None if nothing usable is found.
        """
        try:
            head = data[:512].decode("utf-8", errors="replace")
            return CommandProtocol._extract_id_regex(head)
        except Exception:
            return None

    @staticmethod
    def _extract_id_regex(text: str) -> Optional[str]:
        """Try to extract an 'id' value from a JSON-like string via regex.

        This is a best-effort fallback for malformed JSON.
        """
        m = re.search(r'"id"\s*:\s*"([^"]{1,64})"', text)
        return m.group(1) if m else None

    def error_received(self, exc: Exception) -> None:
        """Called by asyncio when a previous send raised an ICMP error.

        Args:
            exc: the OSError asyncio recovered from the socket.

        An ICMP port-unreachable is the normal consequence of acking a client
        that has already exited; it says nothing about the daemon's health, so
        it is counted for diagnostics and rate-limited rather than logged per
        occurrence.  The method name matters: asyncio calls `error_received`,
        and the previous spelling (`error_datagram_received`) was never
        invoked by anything.
        """
        self._daemon.error_count += 1
        _rl_log.warning("icmp", "ICMP error on command socket: %s", exc)

# ---------------------------------------------------------------------------
# Main daemon
# ---------------------------------------------------------------------------

class HwDaemon:
    """The Hardware Abstraction Daemon -- Layer 1 of the BYOA HMI system.

    Owns the GPIO, ADC, and UART hardware (or their simulations), polls
    inputs at the configured interval, publishes telemetry frames, and
    serves commands over UDP.
    """

    def __init__(self, cfg: dict, force_sim: bool = False, strict: bool = False, modbus_live: bool = False) -> None:
        """Initialise the daemon from a parsed configuration.

        Args:
            cfg:       parsed hwd.json dict.
            force_sim: if True, use simulation backends regardless of hardware.
            strict:    if True, exit non-zero instead of falling back to sim.
            modbus_live: if True, keep the Modbus backend live (real PLC)
                      even with --sim (Wave 5 B3).
            modbus_live: if True, keep the Modbus backend live (real PLC)
                      even with --sim (Wave 5 B3).

        Side effects:
            Opens GPIO character devices, IIO sysfs files, and optionally the
            serial port.  Registers signal handlers for SIGTERM and SIGINT.
        """
        self.cfg = cfg
        self.tags = TagStore()
        self.error_count: int = 0
        # Modbus live on a real PLC even when --sim is given (Wave 5 B3).
        self.modbus_live = modbus_live
        # Monotonic sequence number for telemetry frames, wraps at 2^31.
        self._seq: int = 0
        # Wallclock at daemon start for sys.uptime calculation.
        self._start_mono: float = time.monotonic()
        # Tags whose read failed on the most recent poll (CONTRACT 13.4
        # quality map). Cleared each poll and only "bad" tags are added.
        self._bad_read: set = set()

        # -- Historian (CONTRACT 13.4), created after the tag set is known so
        #    it can validate against the configured "history" block. A malformed
        #    block is a config error at startup; no block means no historian.
        self._historian = None
        hist_cfg = cfg.get("history")
        if hist_cfg is not None and _historian_mod is not None:
            try:
                self._historian = _historian_mod.from_config(hist_cfg)
            except _historian_mod.HistoryConfigError as exc:
                logger.error("history config error: %s", exc)
                self._historian = None

        # -- Parse daemon section --
        dcfg = cfg["daemon"]
        # Poll interval in seconds (converted from ms in config).
        self._poll_s: float = dcfg.get("poll_interval_ms", 100) / 1000.0
        self._cmd_port: int = dcfg.get("cmd_port", 5000)
        sink_str: str = dcfg.get("telemetry_sink", "127.0.0.1:5001")
        host, port_s = sink_str.rsplit(":", 1)
        self._static_sink: Tuple[str, int] = (host, int(port_s))
        sub_ttl: float = dcfg.get("subscriber_ttl_s", 5.0)

        self.subscribers = SubscriberRegistry(self._static_sink, sub_ttl)

        # -- GPIO init --
        # Maps tag -> offset for fast lookup during poll/write.
        self._output_map: Dict[str, int] = {}
        self._input_map: Dict[str, int] = {}
        # Maps offset -> tag for reverse lookup.
        self._offset_to_output_tag: Dict[int, str] = {}
        # Maps tag -> safe_state value (int 0 or 1) for shutdown.
        self._safe_states: Dict[str, int] = {}

        self.gpio: GpioBackend = self._init_gpio(cfg["gpio"], force_sim, strict)

        # -- ADC init --
        self.adc: Any = self._init_adc(cfg.get("adc"), force_sim)

        # -- UART init --
        self.uart: Optional[UartLink] = self._init_uart(cfg.get("uart"), force_sim)

        # -- Modbus init --
        self._modbus_client: Optional[Any] = None
        self._modbus_sim: Optional[Any] = None
        self._modbus_tags: Dict[str, dict] = {}
        self._modbus_safe_states: Dict[str, int] = {}
        self._modbus_online_event: threading.Event = threading.Event()
        self._modbus_stop: threading.Event = threading.Event()
        self._modbus_thread: Optional[threading.Thread] = None
        self._init_modbus(cfg.get("modbus"), force_sim, modbus_live)

        # -- System tags --
        self.tags.register("sys.uptime", 0.0)
        self.tags.register("sys.errors", 0)

        # UART tags (always registered so the tag map is stable).
        self.tags.register("uart.rx", 0)
        self.tags.register("uart.last", "")

        # -- Command protocol and transport (set during run) --
        self._cmd_protocol: Optional[CommandProtocol] = None
        self._transport: Optional[asyncio.DatagramTransport] = None

    def _init_gpio(
        self, gpio_cfg: dict, force_sim: bool, strict: bool
    ) -> GpioBackend:
        """Create and configure the GPIO backend.

        Tries real hardware first (v2 then v1); falls back to sim unless
        --strict was given.

        Args:
            gpio_cfg:  the "gpio" section of hwd.json.
            force_sim: skip hardware entirely.
            strict:    exit non-zero if hardware is unavailable.

        Returns:
            Configured GpioBackend subclass.
        """
        chip_path: str = gpio_cfg.get("chip", "/dev/gpiochip0")
        consumer: str = gpio_cfg.get("consumer", "hmi-hwd")

        backend: Optional[GpioBackend] = None

        if not force_sim:
            if _gpiod is None:
                if strict:
                    logger.error("gpiod module not available and --strict is set")
                    sys.exit(1)
                logger.warning(
                    "gpiod module not available; engaging SimBackend. "
                    "Install python3-libgpiod on the target."
                )
            elif not os.path.exists(chip_path):
                if strict:
                    logger.error("GPIO chip %s not found and --strict is set", chip_path)
                    sys.exit(1)
                logger.warning(
                    "GPIO chip %s not found; engaging SimBackend. "
                    "Running on developer host.",
                    chip_path,
                )
            else:
                try:
                    if _GPIOD_V2:
                        backend = GpioV2(chip_path, consumer)
                        logger.info("Using libgpiod v2.x backend")
                    elif _GPIOD_V1:
                        backend = GpioV1(chip_path, consumer)
                        logger.info("Using libgpiod v1.x backend")
                except OSError as exc:
                    if strict:
                        logger.error("GPIO init failed: %s", exc)
                        sys.exit(1)
                    logger.warning("GPIO init failed (%s); engaging SimBackend", exc)

        if backend is None:
            backend = GpioSim()
            if not force_sim:
                # Warning already logged above for the specific reason.
                pass
            else:
                logger.warning(
                    "Simulation mode (--sim): GPIO operations are simulated"
                )

        # Configure outputs.
        for tag, ocfg in gpio_cfg.get("outputs", {}).items():
            offset: int = ocfg["offset"]
            active_low: bool = ocfg.get("active_low", False)
            safe_state: int = ocfg.get("safe_state", 0)
            try:
                backend.setup_output(offset, active_low, safe_state)
            except OSError as exc:
                logger.error("Cannot claim output %s (offset %d): %s", tag, offset, exc)
                if strict:
                    sys.exit(1)
            self._output_map[tag] = offset
            self._offset_to_output_tag[offset] = tag
            self._safe_states[tag] = safe_state
            self.tags.register(tag, bool(safe_state), writable=True)

        # Configure inputs.
        for tag, icfg in gpio_cfg.get("inputs", {}).items():
            offset = icfg["offset"]
            active_low = icfg.get("active_low", False)
            try:
                backend.setup_input(offset, active_low)
            except OSError as exc:
                logger.error("Cannot claim input %s (offset %d): %s", tag, offset, exc)
                if strict:
                    sys.exit(1)
            self._input_map[tag] = offset
            self.tags.register(tag, False)

        return backend

    def _init_adc(self, adc_cfg: Optional[dict], force_sim: bool) -> Any:
        """Create and configure the ADC backend.

        Falls back to IioSim if the IIO device is not found or we are in sim mode.

        Args:
            adc_cfg:   the "adc" section of hwd.json, or None.
            force_sim: skip hardware entirely.

        Returns:
            IioAdc or IioSim instance.
        """
        if adc_cfg is None:
            return IioSim()

        device_name: str = adc_cfg.get("iio_device_name", "")
        channels: dict = adc_cfg.get("channels", {})
        adc: Any = None

        if not force_sim:
            try:
                adc = IioAdc(device_name)
            except FileNotFoundError as exc:
                logger.warning("IIO ADC not available (%s); using simulated ADC", exc)

        if adc is None:
            adc = IioSim()

        for tag, ch_cfg in channels.items():
            try:
                adc.add_channel(
                    tag,
                    channel_file=ch_cfg.get("channel_file", ""),
                    offset_file=ch_cfg.get("offset_file", ""),
                    scale_file=ch_cfg.get("scale_file", ""),
                    gain=ch_cfg.get("gain", 1.0),
                    transform_offset=ch_cfg.get("transform_offset", 0.0),
                )
            except FileNotFoundError as exc:
                logger.warning("ADC channel %s unavailable: %s", tag, exc)
            # Register the tag regardless (publish None on read failure).
            self.tags.register(tag, None)

        return adc

    def _init_uart(self, uart_cfg: Optional[dict], force_sim: bool) -> Optional[UartLink]:
        """Open the optional UART link.

        Returns None (with a warning) if pyserial is not installed, the port
        does not exist, or we are in sim mode.

        Args:
            uart_cfg:  the "uart" section of hwd.json, or None.
            force_sim: skip hardware.

        Returns:
            UartLink instance, or None.
        """
        if uart_cfg is None or force_sim:
            if uart_cfg is not None and force_sim:
                logger.info("UART disabled in simulation mode")
            return None

        port = uart_cfg.get("port", "")
        try:
            return UartLink(
                port=port,
                baudrate=uart_cfg.get("baudrate", 115200),
                bytesize=uart_cfg.get("bytesize", 8),
                parity=uart_cfg.get("parity", "N"),
                stopbits=uart_cfg.get("stopbits", 1),
                timeout_s=uart_cfg.get("timeout_s", 0.1),
            )
        except ImportError:
            logger.warning(
                "pyserial not installed; UART feature disabled. "
                "Install with: pip install pyserial"
            )
            return None
        except Exception as exc:
            logger.warning("UART port %s unavailable (%s); feature disabled", port, exc)
            return None

    def _init_modbus(self, modbus_cfg: Optional[dict], force_sim: bool, modbus_live: bool = False) -> None:
        """Initialise the Modbus TCP backend.

        Creates the Modbus client (real or simulated), registers mb.* tags,
        and starts the poll thread.

        Args:
            modbus_cfg: the "modbus" section of hwd.json, or None.
            force_sim:  if True, use ModbusSim regardless of host reachability.
            modbus_live: if True, force the real client regardless of --sim,
                      so the panel "Test against PLC" honours the host in the map.

        Side effects:
            Creates ModbusTcpClient or ModbusSim, registers mb.* tags in
            the tag store, starts a background poll thread.
        """
        if modbus_cfg is None:
            self._modbus_client = None
            self._modbus_sim = None
            self._modbus_tags: Dict[str, dict] = {}
            self._modbus_safe_states: Dict[str, int] = {}
            self._modbus_online_event = threading.Event()
            return

        mcfg = modbus_cfg

        # -- Modbus backend --
        # --modbus-live wins over --sim: the panel's "Test against PLC" honours
        # the PLC host in the map. All the *other* backends (GPIO/ADC/UART)
        # still honour --sim.
        modbus_serve_sim = force_sim and not modbus_live
        if modbus_serve_sim:
            logger.warning("Simulation mode (--sim): Modbus operations are simulated")
            client = _modbus_mod.ModbusSim()
            self._modbus_sim = client
            self._modbus_client = None
        else:
            host = mcfg.get("host", "127.0.0.1")
            port = mcfg.get("port", 502)
            unit_id = mcfg.get("unit_id", 1)
            timeout = mcfg.get("timeout_s", 1.0)
            client: Any = _modbus_mod.ModbusTcpClient(host, port, unit_id, timeout)
            self._modbus_client = client
            self._modbus_sim = None

        self._modbus_tags = {}
        self._modbus_safe_states = {}

        # Register mb.* tags.
        for tag_name, tcfg in mcfg.get("tags", {}).items():
            kind = tcfg.get("kind", "holding")
            writable = tcfg.get("writable", False)
            # Initial value: 0/false. An enum's initial index is 0 (first label).
            initial = 0 if kind in ("holding", "input") else False
            self.tags.register(tag_name, initial, writable=writable)
            self._modbus_tags[tag_name] = {
                "kind": kind,
                "address": tcfg["address"],
                "type": tcfg.get("type", "bool"),
                "scale": tcfg.get("scale", 1.0),
                "offset": tcfg.get("offset", 0.0),
                "word_order": tcfg.get("word_order", "big"),
                "writable": writable,
            }
            if "enum" in tcfg:
                self._modbus_tags[tag_name]["enum"] = tcfg["enum"]
            # Track safe_state for writable coils/registers.
            if "safe_state" in tcfg and (kind == "coil" or kind == "holding"):
                self._modbus_safe_states[tag_name] = int(tcfg["safe_state"])

        # Register sys.modbus_online (CONTRACT C6).
        self.tags.register("sys.modbus_online", False)

        # Start the modbus poll thread.
        self._modbus_stop = threading.Event()
        poll_interval_s = mcfg.get("poll_interval_ms", 200) / 1000.0
        reconnect_s = mcfg.get("reconnect_s", 5.0)
        self._modbus_thread = threading.Thread(
            target=self._modbus_poll_loop,
            name="modbus-poll",
            daemon=True,
            args=(poll_interval_s, reconnect_s),
        )
        self._modbus_thread.start()
        logger.info("Modbus poll thread started (interval=%dms, host=%s:%d)",
                     mcfg.get("poll_interval_ms", 200), mcfg.get("host", "127.0.0.1"), mcfg.get("port", 502))

    def _modbus_poll_loop(self, poll_interval_s: float, reconnect_s: float) -> None:
        """Background thread: poll Modbus tags and update the tag store.

        Runs continuously until _modbus_stop is set.  Read failures set
        tags to None, count sys.errors, and retry after back-off.
        No exception may escape this loop (CONTRACT 7).

        Args:
            poll_interval_s: time between polls (seconds).
            reconnect_s: back-off time after a connect failure (seconds).
        """
        # Give the client a moment to initialize.
        time.sleep(0.1)

        while not self._modbus_stop.is_set():
            delay = poll_interval_s
            try:
                self._do_modbus_poll()
                # Mark online on first successful poll.
                self._modbus_online_event.set()
            except Exception:
                self._modbus_online_event.clear()
                self.error_count += 1
                _rl_log.warning("modbus_poll", "Modbus poll error, retrying in %.1fs", reconnect_s)
                # Back off for real: retrying at the poll rate opened a new
                # TCP connection to a dead PLC several times a second.
                delay = max(poll_interval_s, reconnect_s)

            self._modbus_stop.wait(timeout=delay)

    def _do_modbus_poll(self) -> None:
        """Perform a single Modbus poll cycle.

        Reads all configured tags and updates the tag store.  For writable
        tags, only reads (writes are driven by commands).  The sim and the
        TCP client share the FC 1-4 read API, so one loop serves both.

        Raises:
            Exception: any network-level failure (connect, socket, framing),
                so the poll loop can count it and back off.  Device-level
                exceptions (ModbusError) degrade the one tag to None.

        Side effects:
            Updates tag store via thread-safe dict operations.
        """
        client = self._modbus_sim if self._modbus_sim is not None else self._modbus_client
        if client is None:
            return
        if self._modbus_sim is None and not client.online:
            # Ensure the link is up before touching any tag; the poll loop
            # treats the raise as a network error and schedules a reconnect.
            if not client._connect():
                raise RuntimeError(client.last_error or "connect failed")

        readers = {
            "coil": client.read_coils,
            "discrete": client.read_discrete_inputs,
            "holding": client.read_holding_registers,
            "input": client.read_input_registers,
        }
        for tag_name, tcfg in self._modbus_tags.items():
            kind = tcfg["kind"]
            type_name = tcfg["type"]
            try:
                if kind in ("coil", "discrete"):
                    raw_data = readers[kind](tcfg["address"], 1)
                    self.tags.set(tag_name, bool(raw_data[0]) if raw_data else False)
                else:
                    raw_data = readers[kind](tcfg["address"], register_count(type_name))
                    raw_val = decode_value(raw_data, type_name, tcfg["word_order"]) if raw_data else 0
                    value = scale_read(raw_val, type_name, tcfg["scale"], tcfg["offset"])
                    # An enum tag stores its index and publishes its label so
                    # the panel can show "A"/"B"/"C" instead of 0/1/2.
                    if "enum" in tcfg:
                        value = modbus_publish_value(tcfg, value)
                    self.tags.set(tag_name, value)
            except _modbus_mod.ModbusError:
                # Device-level error: set to None (CONTRACT 2.4).
                self.tags.set(tag_name, None)
            # Anything else is network-level: let the poll loop handle back-off.

        if self._modbus_sim is not None:
            # sys.modbus_online is always True for the sim.
            self.tags.set("sys.modbus_online", True)

    def gpio_write(self, tag: str, value: int) -> None:
        """Write a logical value to a GPIO output or Modbus tag.

        Routes to the appropriate backend based on the tag prefix:
            do.*  -> GPIO output
            mb.*  -> Modbus coil/register write

        Args:
            tag:   output tag name (must be registered and writable).
            value: 0 or 1, logical.

        Raises:
            OSError: on GPIO hardware I/O error (caller counts).
            ModbusError: on Modbus device exception (caller counts).

        Side effects:
            Drives the physical GPIO line or Modbus register,
            and updates the tag store.
        """
        if tag.startswith("mb."):
            self._modbus_write(tag, value)
        else:
            offset = self._output_map[tag]
            self.gpio.write(offset, value)
            self.tags.set(tag, bool(value))

    def _modbus_write(self, tag: str, value: int) -> None:
        """Write a value to a Modbus tag (coil or holding register).

        Sends the write to the Modbus device and only acks if the device
        acknowledges.  Updates the tag store on success.

        Args:
            tag:   Modbus tag name (starts with "mb.").
            value: 0 or 1 for coils; 0..65535 for holding registers.

        Raises:
            ModbusError: if the Modbus device returns an exception.
            RuntimeError: if the transport is unavailable.

        Side effects:
            Sends a Modbus write command; updates tag store on success.
        """
        tcfg = self._modbus_tags.get(tag)
        if tcfg is None:
            return
        kind = tcfg["kind"]
        address = tcfg["address"]
        type_name = tcfg["type"]

        # Use the sim if available, otherwise the real client.
        client = self._modbus_sim or self._modbus_client
        if client is None:
            raise RuntimeError("Modbus client not initialised")

        try:
            if kind == "coil":
                client.write_single_coil(address, value)
                self.tags.set(tag, bool(value))
            elif kind == "holding":
                # An enum tag resolves the label to its raw index here. A label
                # outside the enum is rejected (bad_value) rather than written.
                write_value = modbus_raw_for_write(tcfg, value)
                raw = scale_write(write_value, type_name, tcfg["scale"], tcfg["offset"])
                encoded = encode_value(raw, type_name)
                words = [int.from_bytes(encoded[i:i + 2], "big") for i in range(0, len(encoded), 2)]
                if tcfg["word_order"] == "little":
                    words.reverse()
                if len(words) == 1:
                    client.write_single_register(address, words[0])
                else:
                    client.write_multiple_registers(address, words)
                self.tags.set(tag, scale_read(raw, type_name, tcfg["scale"], tcfg["offset"]))
        except Exception:
            # Re-raise so the caller can count the error.
            raise

    def gpio_write_safe(self, tag: str, value: int) -> None:
        """gpio_write wrapped in try/except for use as a call_later callback.

        Errors are counted and rate-limited logged but never propagated,
        because call_later callbacks must not raise.
        """
        try:
            self.gpio_write(tag, value)
        except Exception:
            self.error_count += 1
            _rl_log.warning(ERR_HW_ERROR, "GPIO write error (deferred) for %s", tag)

    def _poll_inputs(self) -> None:
        """Read all GPIO inputs and ADC channels, update the tag store.

        Called once per poll cycle.  Errors degrade the tag to None (for ADC)
        or to the last known value (for GPIO), and increment the error counter.
        """
        # A tag absent from the quality map this cycle is good again, so clear
        # it before each poll (CONTRACT 13.4).
        self._bad_read.clear()

        # GPIO inputs.
        for tag, offset in self._input_map.items():
            try:
                val = self.gpio.read(offset)
                self.tags.set(tag, bool(val))
            except Exception:
                self.error_count += 1
                _rl_log.warning(ERR_HW_ERROR, "GPIO read error for %s", tag)
                # Tag retains its previous value (better than None for a bool).

        # ADC channels.  A failed read publishes None (CONTRACT 2.4) and is
        # counted, exactly as a failed GPIO read is: sys.errors is documented
        # as a cumulative hardware error count, so a channel that is failing
        # every cycle must be visible there rather than only in the journal.
        if self.adc is not None:
            for tag in self.adc.channels():
                val = self.adc.read(tag)
                if val is None:
                    self.error_count += 1
                    _rl_log.warning(ERR_HW_ERROR, "ADC read error for %s", tag)
                    self._bad_read.add(tag)
                self.tags.set(tag, val)

        # UART tags.
        if self.uart is not None:
            self.tags.set("uart.rx", self.uart.rx_count)
            self.tags.set("uart.last", self.uart.last_line)

        # System tags.
        self.tags.set("sys.uptime", round(time.monotonic() - self._start_mono, 3))
        self.tags.set("sys.errors", self.error_count)

        # Modbus online status (convenience for screens).
        if self._modbus_online_event.is_set():
            self.tags.set("sys.modbus_online", True)
        elif self._modbus_tags:
            self.tags.set("sys.modbus_online", False)

        # Feed the historian every numeric tag of this frame (CONTRACT 13.4).
        # A bad read is left out of observe() as well: only real numbers log.
        if self._historian is not None:
            for tag, val in self.tags.snapshot().items():
                if self._historian.logs(tag) and isinstance(val, (int, float)) \
                        and not isinstance(val, bool):
                    self._historian.observe(tag, val)

    def _build_telemetry_frame(self) -> bytes:
        """Build a single telemetry JSON frame per CONTRACT 2.4.

        Returns:
            UTF-8 encoded JSON bytes.
        """
        frame = {
            "t": "tags",
            "seq": self._seq,
            "ts": time.time(),
            "src": "hmi-hwd",
            "tags": self.tags.snapshot(),
        }
        self._seq = (self._seq + 1) % SEQ_WRAP

        # Tag quality map (CONTRACT 13.4): only tags whose read failed this
        # cycle appear, each "bad"; a tag absent from the map is good again.
        if self._bad_read:
            frame["q"] = {tag: "bad" for tag in self._bad_read}

        return json.dumps(frame, separators=(",", ":")).encode("utf-8")

    def _safe_shutdown(self) -> None:
        """Drive all outputs to their configured safe states, release resources.

        Called on SIGTERM/SIGINT.  Errors are logged but never raised.
        Also stops the Modbus poll thread.

        Side effects:
            Drives GPIO outputs, releases GPIO lines, closes ADC fds and the
            UART port, writes Modbus safe states, and stops the Modbus poll
            thread.
        """
        logger.info("Driving outputs to safe states and releasing resources")

        # Stop the Modbus poll thread first.
        if self._modbus_stop is not None:
            self._modbus_stop.set()
            if self._modbus_thread is not None:
                try:
                    self._modbus_thread.join(timeout=2.0)
                except Exception:
                    pass

        # Write Modbus safe states (best-effort).
        for tag, safe_val in self._modbus_safe_states.items():
            try:
                self._modbus_write(tag, safe_val)
            except Exception:
                logger.warning("Failed to set safe state for Modbus tag %s", tag)

        # GPIO safe states and release.
        for tag, safe_val in self._safe_states.items():
            try:
                self.gpio_write(tag, safe_val)
            except Exception:
                logger.warning("Failed to set safe state for %s", tag)
        self.gpio.release()
        if self.adc is not None:
            self.adc.close()
        if self.uart is not None:
            self.uart.close()

        # Close Modbus TCP client.
        if self._modbus_client is not None:
            try:
                self._modbus_client.close()
            except Exception:
                pass

        # Flush and close the historian before we let the OS reap our sockets.
        # close() is safe to call when the daemon has no historian.
        if self._historian is not None:
            self._historian.close()

    async def _publisher(self, send_sock: socket.socket) -> None:
        """Async task: poll inputs and publish telemetry at the configured rate.

        Args:
            send_sock: UDP socket used to send telemetry datagrams.

        Side effects:
            Reads all hardware, builds a frame, sends it to all subscribers.
            Sends WATCHDOG=1 to systemd each cycle.

        This task runs until cancelled.  It catches all exceptions internally
        to satisfy CONTRACT section 7.
        """
        while True:
            try:
                self._poll_inputs()
                # Batched commit for the historian (CONTRACT 13.4): at most
                # every 5 s, except it flushes on this first call.
                if self._historian is not None:
                    self._historian.maybe_commit()
                frame = self._build_telemetry_frame()
                targets = self.subscribers.get_targets()
                for addr in targets:
                    try:
                        send_sock.sendto(frame, addr)
                    except OSError:
                        pass
                sd_notify("WATCHDOG=1")
            except Exception:
                self.error_count += 1
                _rl_log.warning("poll", "Error in poll/publish cycle")
            await asyncio.sleep(self._poll_s)

    async def run(self, selftest: bool = False, modbus_live: bool = False) -> int:
        """Main entry point: bind the command socket, start the publisher.

        Args:
            selftest: if True, poll once, print one telemetry frame to stdout,
                      shut down cleanly, and return 0.
            modbus_live: if True, keep the Modbus backend live (real PLC) even
                      when --sim simulation is requested for the other backends.

        Returns:
            Exit code (0 on success, non-zero on error).
        """
        loop = asyncio.get_running_loop()

        # Create the UDP command socket.
        transport, protocol = await loop.create_datagram_endpoint(
            lambda: CommandProtocol(self),
            local_addr=("127.0.0.1", self._cmd_port),
        )
        self._cmd_protocol = protocol
        self._transport = transport

        # Sending socket for telemetry (separate from the command socket
        # to avoid port conflicts).
        send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        if selftest:
            self._poll_inputs()
            frame_bytes = self._build_telemetry_frame()
            sys.stdout.write(frame_bytes.decode("utf-8") + "\n")
            sys.stdout.flush()
            transport.close()
            send_sock.close()
            self._safe_shutdown()
            return 0

        # Signal handling (Unix; on Windows SIGTERM is not available,
        # but SIGINT is -- sufficient for developer use).
        stop_event = asyncio.Event()

        def _signal_handler() -> None:
            """Set the stop event so the main loop exits cleanly."""
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _signal_handler)
            except NotImplementedError:
                # Windows does not support add_signal_handler for SIGTERM.
                # Fall back to signal.signal for SIGINT.
                pass

        # On Windows, use signal.signal as a fallback for SIGINT.
        if sys.platform == "win32":
            def _win_handler(signum: int, frame: Any) -> None:
                stop_event.set()
            signal.signal(signal.SIGINT, _win_handler)

        sd_notify("READY=1")
        logger.info(
            "Hardware daemon ready -- cmd=127.0.0.1:%d, sink=%s:%d, poll=%dms",
            self._cmd_port,
            self._static_sink[0],
            self._static_sink[1],
            int(self._poll_s * 1000),
        )

        pub_task = asyncio.ensure_future(self._publisher(send_sock))

        await stop_event.wait()

        pub_task.cancel()
        try:
            await pub_task
        except asyncio.CancelledError:
            pass

        transport.close()
        send_sock.close()

        # Stop the modbus poll thread before safe shutdown.
        if self._modbus_stop is not None:
            self._modbus_stop.set()
            if self._modbus_thread is not None:
                try:
                    self._modbus_thread.join(timeout=2.0)
                except Exception:
                    pass

        self._safe_shutdown()
        logger.info("Shutdown complete")
        return 0

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Parse arguments and run the daemon.

    CLI flags:
        --config PATH   Path to hwd.json (default /etc/hmi/hwd.json).
        --sim           Force simulation backends (no hardware access).
        --strict        Exit non-zero if hardware is unavailable (target mode).
        --selftest      Init, poll once, print one telemetry frame, exit 0.
        --log-level LVL Logging level: DEBUG, INFO, WARNING, ERROR (default INFO).
    """
    parser = argparse.ArgumentParser(
        description="HMI Hardware Abstraction Daemon (Layer 1)",
    )
    parser.add_argument(
        "--config",
        default="/etc/hmi/hwd.json",
        help="Path to hwd.json config file (default: /etc/hmi/hwd.json)",
    )
    parser.add_argument(
        "--sim",
        action="store_true",
        help="Force simulation backends, ignoring real hardware",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if hardware is unavailable (for target use)",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Init, poll once, print one JSON telemetry frame to stdout, exit 0",
    )
    parser.add_argument(
        "--modbus-live",
        dest="modbus_live",
        action="store_true",
        help="Keep Modbus live on a real PLC (Wave 5 B3)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO)",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    cfg = load_config(args.config)

    force_sim = args.sim
    strict = args.strict
    modbus_live = args.modbus_live
    if force_sim and strict:
        logger.error("--sim and --strict are mutually exclusive")
        sys.exit(1)

    daemon = HwDaemon(cfg, force_sim=force_sim, strict=strict, modbus_live=modbus_live)

    exit_code = asyncio.run(daemon.run(selftest=args.selftest, modbus_live=modbus_live))
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
