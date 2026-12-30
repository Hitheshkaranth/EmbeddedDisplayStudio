"""
tools/hmi_deployer/panel_probe.py
Layer: 3 (Host Deployer)
Purpose: what the Studio asks a panel about itself, and how it reads the reply.

The remote shell one-liners that measure the display, storage and memory, next
to the parsers for the lines they print and the formatters for the figures. The
two halves are one protocol: change a command and its parser together. No Qt
and no window here, so all of it is testable as plain functions.
"""
import re

# Exact, machine-readable marker emitted by DISPLAY_PROBE_COMMAND over SSH.
DISPLAY_RESOLUTION_RE = re.compile(r"^HMI_DISPLAY=(\d{1,5})x(\d{1,5})$")

# Prefer the connected DRM mode. Some embedded BSPs expose only a framebuffer,
# so virtual_size is kept as a fallback. The final ':' makes an unavailable
# display probe non-fatal to Connect / Test.
DISPLAY_PROBE_COMMAND = (
    "for connector in /sys/class/drm/card*-*; do "
    "if [ -f \"$connector/status\" ] && "
    "[ \"$(cat \"$connector/status\")\" = connected ] && "
    "[ -s \"$connector/modes\" ]; then "
    "mode=\"$(head -n 1 \"$connector/modes\")\"; "
    "echo \"HMI_DISPLAY=$mode\"; exit 0; fi; done; "
    "if [ -r /sys/class/graphics/fb0/virtual_size ]; then "
    "size=\"$(tr ',' 'x' < /sys/class/graphics/fb0/virtual_size)\"; "
    "echo \"HMI_DISPLAY=$size\"; fi; :"
)

# Profile records are deliberately line-oriented so the existing SSH worker can
# stream them into the UI without a second protocol or a temporary remote file.
MEMORY_PROFILE_PREFIX = "HMI_PROFILE_"

# All size values except COMPRESSED_BYTES are KiB. The compressed measurement
# is streamed through tar|wc rather than written to /tmp, preserving the
# installer's tmpfs-space guarantee even for a large application.
#
# Field order is load-bearing. Recompressing the active release is the one
# expensive step here -- three minutes for a 300 MiB bundle -- and it used to
# sit in the middle, which meant storage, filesystem and RAM were all held
# behind it. The panel showed three fields and zeroes for everything else until
# the tar finished, which reads as a refresh that did not refresh. Every cheap
# field is now emitted first and streams in immediately; only the compressed
# figure waits, and it announces itself through STAGE while it works.
MEMORY_PROFILE_COMMAND = (
    "current=$(readlink -f /opt/hmi_apps/current 2>/dev/null || true); "
    "if [ -n \"$current\" ] && [ -d \"$current\" ]; then "
    "echo \"HMI_PROFILE_RELEASE=${current##*/}\"; "
    "echo \"HMI_PROFILE_DEPLOY_PATH=$current\"; "
    "app_kb=$(du -sk \"$current\" 2>/dev/null | awk '{print $1}'); "
    "echo \"HMI_PROFILE_APP_KB=${app_kb:-0}\"; "
    "else echo \"HMI_PROFILE_RELEASE=No active deployment\"; "
    "echo \"HMI_PROFILE_DEPLOY_PATH=/opt/hmi_apps/current\"; "
    "echo \"HMI_PROFILE_APP_KB=0\"; fi; "
    "releases_kb=$(du -sk /opt/hmi_apps/releases 2>/dev/null | awk '{print $1}'); "
    "echo \"HMI_PROFILE_RELEASES_KB=${releases_kb:-0}\"; "
    "set -- $(df -kP / 2>/dev/null | awk 'NR == 2 {print $2, $3, $4}'); "
    "echo \"HMI_PROFILE_ROOT_KB=${1:-0}\"; "
    "echo \"HMI_PROFILE_USED_KB=${2:-0}\"; "
    "echo \"HMI_PROFILE_FREE_KB=${3:-0}\"; "
    "ram_kb=$(awk '/MemAvailable:/ {print $2; exit}' /proc/meminfo 2>/dev/null); "
    "echo \"HMI_PROFILE_RAM_AVAILABLE_KB=${ram_kb:-0}\"; "
    "if [ -n \"$current\" ] && [ -d \"$current\" ]; then "
    "echo \"HMI_PROFILE_STAGE=Calculating compressed package size…\"; "
    "compressed_bytes=$(tar -C \"$current\" -czf - . 2>/dev/null | wc -c); "
    "echo \"HMI_PROFILE_COMPRESSED_BYTES=${compressed_bytes:-0}\"; "
    "else echo \"HMI_PROFILE_COMPRESSED_BYTES=0\"; fi; :"
)


def parse_display_resolution(line: str):
    """Parse a resolution marker emitted by the remote SOM.

    Args:
        line: One line of combined SSH stdout/stderr.

    Returns:
        A ``(width, height)`` pixel tuple for a valid marker, otherwise None.
    """
    match = DISPLAY_RESOLUTION_RE.fullmatch(line.strip())
    if match is None:
        return None
    width, height = (int(value) for value in match.groups())
    return (width, height) if width > 0 and height > 0 else None


def parse_memory_profile_line(line: str):
    """Parse one machine-readable memory-profile field from SSH output.

    Args:
        line: One line of remote stdout/stderr.

    Returns:
        A ``(field, value)`` tuple without the profile prefix, or None when
        the line is ordinary console output.
    """
    line = line.strip()
    if not line.startswith(MEMORY_PROFILE_PREFIX):
        return None
    field, separator, value = line[len(MEMORY_PROFILE_PREFIX):].partition("=")
    return (field, value) if separator and field else None


def format_kib(value):
    """Format a non-negative KiB value for a compact status label."""
    value = max(0, int(value))
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.2f} GiB"
    if value >= 1024:
        return f"{value / 1024:.1f} MiB"
    return f"{value} KiB"


def format_bytes(value):
    """Format a non-negative byte count for a compact status label."""
    value = max(0, int(value))
    if value >= 1024 * 1024 * 1024:
        return f"{value / (1024 * 1024 * 1024):.2f} GiB"
    if value >= 1024 * 1024:
        return f"{value / (1024 * 1024):.1f} MiB"
    if value >= 1024:
        return f"{value / 1024:.1f} KiB"
    return f"{value} B"
