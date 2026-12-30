"""
tools/hmi_deployer/mainwindow.py
Layer: 3 (Host Deployer)
Purpose: Main application window, layout, actions, and state machine.
"""
import os
import json
import time
import re
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QApplication,
    QSplitter, QGroupBox, QFormLayout, QLineEdit, QProgressBar,
    QPlainTextEdit, QFileDialog, QMessageBox, QTabWidget, QLabel, QFrame,
    QScrollArea, QSizePolicy
)
from PySide6.QtCore import Qt, QSettings, QTimer, QSize
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from .devicepanel import DevicePanel, PANEL_PRESETS
from .live_preview import LivePreviewWindow
from .deployer import (
    DependencyWorker, PackageWorker, validate_bundle, detect_bundle,
    detect_qt_binding, write_manifest,
)
from .telemetry import TelemetrySimulator, TelemetryRelay
from .ssh import (
    LOG_UNITS, SshWorker, UploadWorker, build_activate_command,
    build_dep_check_command, build_logs_command,
    build_release_list_command, build_ssh_cmd, build_upload_cmd,
    parse_release_line,
)
from .qt_deploy import QtRuntimeDeployMixin
from .scaffold import create_bundle
from .taglab import TagLabSender
from .readiness_core import audit_readiness

try:
    from ui.python.shadcn import apply, icon, qml_import_path
except ImportError:
    # Dummy mock if not running correctly
    def apply(app, theme): pass
    def icon(name, size=18, color=None): from PySide6.QtGui import QIcon; return QIcon()
    def qml_import_path(): return ""

# Product version, shown hard right in the footer. Single source of truth.
APP_VERSION = "0.1.4"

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

# Shown in place of a measurement the SOM has not reported yet.
PROFILE_PENDING_TEXT = "Measuring…"

# Opening height of the Studio window, in device-independent pixels. The window
# is a preview pane beside a tool pane and both are tall: the panel bezel plus
# its caption on one side, three stacked cards on the other.
DEFAULT_WINDOW_HEIGHT = 1000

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

# ---- SSH step budgets -------------------------------------------------------
# One timeout cannot serve every step of a deploy: the commands differ in cost
# by three orders of magnitude. Each is a watchdog, not an expectation.

# Commands that answer immediately (mkdir, a checksum file, rollback, restart).
SSH_SHORT_TIMEOUT_S = 30

# A connection survey invokes systemd and hmi-install status on the SOM. Those
# are normally quick, but a busy target may need longer than a filesystem mkdir.
SSH_TEST_TIMEOUT_S = 60

# Recompressing a release is streamed on the SOM and is intentionally allowed
# more time than a simple SSH status operation. A 314 MiB release measured at
# 179s against the previous 180s budget -- close enough to the watchdog that an
# ordinary bundle would be cut off mid-measurement and report a failure that
# was really a deadline.
MEMORY_PROFILE_TIMEOUT_S = 420

# A journal follow has no natural end: it runs until the user stops it or
# the panel goes away. The watchdog is a backstop against a session that has
# silently died, not an expectation of how long anyone watches logs.
LOG_FOLLOW_TIMEOUT_S = 24 * 60 * 60

# How much journal history to fetch before following.
LOG_HISTORY_LINES = 200

# Lines kept in memory. A panel that logs steadily for a day would grow the
# view without bound; this keeps the most recent window instead.
LOG_BUFFER_LINES = 5000
# Journal lines arriving within this window share one repaint of the view.
LOG_RENDER_DELAY_MS = 50

# Fallback for callers that do not say what they are running.
DEFAULT_SSH_TIMEOUT_S = 60

# `hmi-install install` waits up to GUI_READY_TIMEOUT (25 s) for the panel to
# render, and on failure rolls back and restarts again before it exits. On an
# idle panel the whole thing measures 14 s; the allowance is for a panel that
# is busy running the application it is about to replace, where every step --
# extraction, two systemctl calls, the readiness wait, the rollback path --
# competes with it for the same cores.
INSTALL_TIMEOUT_S = 300

# Bundle upload: a fixed allowance plus time proportional to the payload. The
# floor rate is deliberately pessimistic (256 KiB/s) so a slow or congested
# field link is not mistaken for a hang.
SCP_BASE_TIMEOUT_S = 60
SCP_MIN_BYTES_PER_S = 256 * 1024

# Asked of the panel when an install is cut off before it reported a result.
#
# `hmi-install` rolls a release that will not render back on its own, but only
# if it survives long enough to do it: our watchdog killing the ssh, or the link
# dropping, takes the installer with it and can leave `current` pointing at a
# release that never came up. The panel is the only authority on what actually
# happened, so it is asked -- and it undoes the swap itself if the GUI is not
# running.
INSTALL_RECOVERY_COMMAND = (
    'echo "HMI_CURRENT=$(basename "$(readlink -f /opt/hmi_apps/current)")"; '
    'if hmi-install status 2>/dev/null | grep -qE "^gui:[[:space:]]+ready"; '
    'then echo "HMI_RECOVER=ok"; else echo "HMI_RECOVER=rollback"; '
    "hmi-install rollback; fi"
)

# ---- Deploy progress model --------------------------------------------------
# Percentages are apportioned by how long each phase actually takes, not by how
# many phases there are: on any real bundle the upload dominates everything
# else, so a bar that gave each step equal weight would sit at 40% for minutes
# and then sprint. Upload progress is exact (bytes sent); the install phase is
# advanced by the installer's own STEP lines.
PROGRESS_PACKAGED = 6
PROGRESS_UPLOAD_START = 8
PROGRESS_UPLOAD_END = 72
PROGRESS_INSTALL_START = 75

# Installer STEP tags in the order hmi-install emits them, mapped to the bar.
# Tags absent from a given run (a first install emits no prune) simply never
# fire; the bar is monotonic because each tag sets an absolute value.
INSTALL_STEP_PROGRESS = {
    "install-start": 76,
    "validate-path": 78,
    "verify-sha256": 82,
    "extract": 88,
    "validate-manifest": 90,
    "save-previous": 91,
    "swap-symlink": 93,
    "restart-gui": 96,
    "enable-boot": 98,
    "prune": 99,
    "install-complete": 100,
}

# What each STEP tag is doing, for the stage caption under the bar.
INSTALL_STEP_LABEL = {
    "install-start": "Starting install on the panel",
    "validate-path": "Checking the uploaded bundle",
    "verify-sha256": "Verifying checksum",
    "extract": "Extracting release",
    "validate-manifest": "Validating manifest on the target",
    "save-previous": "Recording the current release for rollback",
    "swap-symlink": "Switching the panel to the new release",
    "restart-gui": "Restarting the UI and waiting for it to render",
    "enable-boot": "Setting it as the boot default",
    "prune": "Pruning old releases",
    "install-complete": "Deployment complete",
}


class MainWindow(QtRuntimeDeployMixin, QMainWindow):
    def __init__(self, exit_after_ms=0):
        super().__init__()
        self.setWindowTitle("EmbeddedDisplay Studio")
        self._open_at_a_size_that_fits()
        self.exit_after_ms = exit_after_ms

        self.settings = QSettings("MIL-HMI", "Deployer")
        self.bundle_dir = self.settings.value("last_bundle", "")
        # Dark is the product default: the tool sits beside a panel that
        # runs Theme.mode="dark", and matching it keeps the preview and the
        # chrome reading as one surface. The toggle still switches both.
        self.theme = "dark"

        self.simulator = None
        self.relay = None
        # Answers the daemon's command port while Tag Lab sends (offline).
        self._cmd_sink = None
        self._cmd_poll_timer = None
        # The connected panel's tag list, while a relay is up.
        self._panel_catalogue = None
        # Tag Lab sender – mutually exclusive with simulator and relay.
        self.taglab_sender: TagLabSender = None
        # Manifest of the loaded bundle; the panel picker's Custom entry reads it.
        self.current_manifest = None
        # Pixel geometry read from the connected SOM. A resolution cannot tell
        # us the physical diagonal, so inches remain a user-selected preview value.
        self.detected_resolution = None
        # Most recent profile fields streamed from the connected SOM.
        self.memory_profile = {}
        self._profile_values = {}
        self._profile_bars = {}
        self._profile_bar_values = {}
        # Releases the panel reported, and the live journal follow.
        self._releases = []
        self._log_worker = None
        self._log_lines = []
        self.ssh_worker = None
        # Every SSH/SCP worker still running. A deploy chains four of them, and
        # a QThread destroyed while running takes the process down with it.
        self._ssh_workers = []
        # When the current bundle upload began, for the throughput line.
        self._upload_started = 0.0
        # Set once a deploy has failed, so later steps cannot paint over it.
        self._deploy_failed = False
        self._last_install_step = ""
        # Bumped by every deploy. A callback carrying an older number belongs
        # to a deployment that is over, and must not touch the bar, the
        # console, or the temporary files of the one running now.
        self._deploy_generation = getattr(self, "_deploy_generation", 0) + 1
        # Last line any SSH/SCP step printed, so a failure can name its cause.
        self._last_transport_line = ""
        # Whether the currently loaded bundle passed validate_bundle.
        self._bundle_is_valid = False
        # Link state for readiness auditing: idle, connecting, connected, fault.
        self._link_state = "idle"

        self.setup_ui()
        self.apply_theme()

        # closeEvent covers the user shutting the window, but not every way the
        # application can end: app.quit(), the last window closing, or a signal
        # all skip it. Any of those leaves the telemetry relay's QThread alive
        # into interpreter shutdown, and Qt aborts the process when a running
        # QThread is destroyed -- which surfaces as a crash on exit, right after
        # a deploy, because a deploy is what starts the relay.
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._shutdown_transport)

        self._restore_detected_resolution()

        if self.bundle_dir and os.path.isdir(self.bundle_dir):
            self.load_bundle(self.bundle_dir)

        if self.exit_after_ms > 0:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(self.exit_after_ms, self.close)

    # What the Connect button says the link is doing. The button used to read
    # "Connect" throughout: while a connection was being attempted, after one
    # succeeded, and after one timed out. A connect to an unreachable panel
    # takes its full timeout to fail, so for that whole minute the only
    # feedback was a console line, and pressing the button again queued a
    # second attempt behind the first.
    #
    # text, icon, enabled
    LINK_STATES = {
        "idle": ("Connect", "plug-connected", True),
        "connecting": ("Connecting...", "loader-2", False),
        "connected": ("Connected", "plug-connected", True),
        "fault": ("Reconnect", "plug-off", True),
    }

    def _set_link_state(self, state: str) -> None:
        """Show on the Connect button whether the link is trying or established.

        Args:
            state: one of LINK_STATES. An unknown state falls back to "idle"
                rather than leaving the button describing the previous attempt.

        Side effects: rewrites the button's text, icon, enabled state and its
        `linkState` property, which the stylesheet colours.
        """
        text, icon_name, enabled = self.LINK_STATES.get(state, self.LINK_STATES["idle"])
        # Mirroring needs a panel on the other end; losing the link also
        # stops a mirror that is already running.
        if hasattr(self, "btn_mirror"):
            connected = state == "connected"
            self.btn_mirror.setEnabled(connected)
            if not connected and self.btn_mirror.isChecked():
                self.btn_mirror.setChecked(False)
        self.btn_test.setText(text)
        self.btn_test.setEnabled(enabled)
        self._themed_icon(self.btn_test, icon_name)
        # Qt does not restyle on a property change by itself.
        self.btn_test.setProperty("linkState", state)
        if hasattr(self, "_connect_beam"):
            self._connect_beam.set_active(state == "connecting")
        self.btn_test.style().unpolish(self.btn_test)
        self.btn_test.style().polish(self.btn_test)
        self._link_state = state
        if state == "connected":
            self._start_link_watch()
        elif state == "idle":
            self._stop_link_watch()
        if hasattr(self, "btn_disconnect"):
            self.btn_disconnect.setEnabled(state in ("connecting", "connected"))
            self.btn_disconnect.setText("Cancel" if state == "connecting" else "Disconnect")
        self._refresh_readiness()
        # The badge text is set right after this by the callers; read it once
        # they are done.
        if hasattr(self, "btn_device"):
            QTimer.singleShot(0, self._sync_link_chrome)

    def _start_link_watch(self):
        """Begin watching the panel's link once it is connected.

        The watch probes SSH; on a change it tells the chip (see
        _on_link_watch_down/_on_link_watch_up). One QTimer, reused on every
        connect, drives check_now() at the watch's interval.
        """
        if not hasattr(self, "link_watch") or not hasattr(self, "inp_host"):
            return
        host = self.inp_host.text().strip()
        if not host:
            return
        if getattr(self, "_link_watch_timer", None) is None:
            from PySide6.QtCore import QTimer
            timer = QTimer(self)
            timer.timeout.connect(self.link_watch.check_now)
            self._link_watch_timer = timer
        self.link_watch.start(host, self.ssh_port())
        self._link_watch_timer.setInterval(self.link_watch.interval_ms)
        self._link_watch_timer.start()
        self.link_watch.check_now()

    def _stop_link_watch(self):
        """Stop watching the link on disconnect; leave the timer so a later
        connect can reuse it."""
        if not hasattr(self, "link_watch"):
            return
        self.link_watch.stop()
        timer = getattr(self, "_link_watch_timer", None)
        if timer is not None:
            timer.stop()

    def _refresh_link_chrome(self):
        """Recolour the chip and status bar for the current link state.

        Shares _sync_link_chrome's colouring but is also used for the transient
        "linkdown" state the watch sets, which is not a real _link_state value.
        """
        self._sync_link_chrome(down=(getattr(self, "_link_state", "idle") == "linkdown"))

    def _offer_to_forget_host_key(self) -> None:
        """A known_hosts entry from another board at this address blocks the
        link with "Host key verification failed"; forgetting it lets the
        next Connect accept the panel that is there now."""
        from .deploy_key import forget_host
        host = self.inp_host.text().strip()
        self.log(f"Connect refused: ~/.ssh/known_hosts holds a different host key for {host} "
                 "(a previous board at this address, or a stale entry).")
        answer = QMessageBox.question(
            self, "Host key mismatch",
            f"Your known_hosts already holds a different SSH host key for {host}.\n\n"
            "That is normal when a panel's DHCP address was used by another board "
            "before. Forget the stored key and connect again?\n\n"
            "Only do this for a panel you expect at this address.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer == QMessageBox.Yes:
            forget_host(host, self.ssh_port())
            self.log(f"Forgot the stored host key for {host}; connecting again.")
            self.on_test_conn()

    # ------------------------------------------------------------------
    # Deploy key bundles
    # ------------------------------------------------------------------

    def on_export_key(self) -> None:
        """Write a .hmikey for the key in the Key field (or the ~/.ssh default)."""
        from .deploy_key import DeployKeyError, default_private_key, export_bundle
        key = self.inp_key.text().strip() or default_private_key()
        host = self.inp_host.text().strip()
        if not key:
            QMessageBox.warning(self, "No key to export",
                                "The Key field is empty and there is no id_ed25519 / id_ecdsa / "
                                "id_rsa in your ~/.ssh. Point the Key field at the private key the "
                                "panel trusts.")
            return
        if not host:
            QMessageBox.warning(self, "No panel", "Fill in the Target IP first; the bundle carries it.")
            return
        # Only a key the panel actually accepts is worth handing over. The
        # Key field may name one key while the link works through another
        # (ssh offers the ~/.ssh defaults as well), so try the field's key
        # alone first, then the defaults, and pack the one that opens the
        # door.
        from .deploy_key import working_key_for
        user = self.inp_user.text().strip() or "root"
        self.log(f"Checking which key {host} accepts...")
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            chosen, reasons = working_key_for(host, user, self.ssh_port(), [key])
        finally:
            QApplication.restoreOverrideCursor()
        for reason in reasons:
            self.log("  " + reason)
        if not chosen:
            QMessageBox.critical(
                self, "No key opens the panel",
                f"None of your keys is accepted by {host} on its own:\n\n" + "\n".join(reasons) +
                "\n\nProvision the panel with deploy/provision_panel.py from this machine first, "
                "or point the Key field at the key it was provisioned with.")
            return
        if os.path.normcase(chosen) != os.path.normcase(key):
            self.log(f"The panel accepts {chosen}, not the Key field's {key}; exporting that one.")
        suggested = os.path.join(os.path.expanduser("~"), f"{host.replace('.', '-')}-deploy.hmikey")
        path, _ = QFileDialog.getSaveFileName(self, "Export deploy key", suggested,
                                              "HMI deploy key (*.hmikey)")
        if not path:
            return
        try:
            written = export_bundle(chosen, path, host, user, self.ssh_port(), label=host)
        except DeployKeyError as exc:
            QMessageBox.critical(self, "Export failed", str(exc))
            return
        self.log(f"Deploy key exported to {written} (verified against {host})")
        QMessageBox.information(
            self, "Deploy key exported",
            f"Written:\n{written}\n\nIt contains the private key that opens {host}, verified just "
            "now. Hand it to the other user directly; they import it with the Import key button "
            "and can deploy at once.")

    def on_import_key(self) -> None:
        """Install a .hmikey and point the connection fields at its panel."""
        from .deploy_key import DeployKeyError, import_bundle
        path, _ = QFileDialog.getOpenFileName(self, "Import deploy key", os.path.expanduser("~"),
                                              "HMI deploy key (*.hmikey)")
        if not path:
            return
        try:
            info = import_bundle(path)
        except DeployKeyError as exc:
            QMessageBox.critical(self, "Import failed", str(exc))
            return
        self.apply_deploy_key(info)
        self.log(f"Deploy key installed at {info['key']} for {info['user']}@{info['host']}:{info['port']}"
                 f" (exported by {info['exported_by']} {info['exported_at']})")
        if info.get("host_keys_installed"):
            self.log(f"The panel's host key is now trusted in ~/.ssh/known_hosts ({info['host_keys_installed']} entries).")
        else:
            self.log("The bundle carried no host key; the first Connect accepts the panel's.")
        # Try the link now and say exactly what is wrong if it is not there,
        # rather than leaving "it does not work" for the console to explain.
        from .deploy_key import verify_key
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            ok, reason = verify_key(info["key"], info["host"], info.get("user", "root"), info.get("port", 22))
        finally:
            QApplication.restoreOverrideCursor()
        if ok:
            self.log(f"Verified: {info['key']} opens {info['user']}@{info['host']}. Press Connect.")
            QMessageBox.information(self, "Deploy key ready",
                                    f"The key opens {info['host']}. Press Connect, then Deploy.")
            return
        self.log(f"Key check failed: {reason}")
        advice = {
            "no-ssh": "Install the OpenSSH client (Windows: Settings > Apps > Optional features > "
                      "OpenSSH Client) and try again.",
            "unreachable": "The panel did not answer. Check the wired network and that this machine "
                           "has an address on the panel's subnet.",
            "host-key": "known_hosts holds another key for this address. Press Connect; the Studio "
                        "will offer to forget it.",
            "refused": "The panel does not trust this key. Ask for a bundle exported with the key "
                       "the panel was provisioned with (the exporter's Studio verifies that now).",
            "permissions": "ssh refuses a key other users can read. Re-import the bundle; the Studio "
                           "restricts the file to your account.",
        }.get(reason.split(":", 1)[0], "See the console for ssh's own message.")
        QMessageBox.warning(self, "Deploy key installed, but the panel could not be reached",
                            f"{reason}\n\n{advice}")

    def apply_deploy_key(self, info: dict) -> None:
        """Fill Key / host / user / port from an imported bundle and save them."""
        if self._link_state in ("connecting", "connected"):
            self.disconnect_panel()
        self.inp_key.setText(info["key"])
        self.inp_host.setText(info["host"])
        self.inp_user.setText(info.get("user", "root"))
        self.inp_port.setText(str(info.get("port", 22)))
        self.save_settings()

    def disconnect_panel(self) -> None:
        """Drop the link to the panel: stop the relay and the command loop,
        cancel a connect still in flight, and say so on every indicator that
        claimed the link was up.

        The design's own tags stay in the Designer; the panel's catalogue
        leaves with the relay (_stop_all_senders does that).
        """
        if self._link_state == "connecting":
            for worker in list(self._ssh_workers):
                if getattr(worker, "isRunning", lambda: False)():
                    worker.cancel()
            self.log("Connection attempt cancelled.")
        elif self._link_state == "connected":
            self.log("Disconnected from the panel.")
        else:
            return
        self._stop_all_senders()
        self.device_panel.set_led_state(0)
        self._stop_link_watch()
        if hasattr(self, "lbl_connection"):
            self.lbl_connection.setText("●  DISCONNECTED")
            self.lbl_connection.setProperty("state", "")
            self.lbl_connection.style().unpolish(self.lbl_connection)
            self.lbl_connection.style().polish(self.lbl_connection)
        if self.detected_resolution is not None:
            width, height = self.detected_resolution
            self.lbl_target_resolution.setText(f"{width} x {height} px (last seen; not connected)")
        else:
            self.lbl_target_resolution.setText("Not detected")
        self._set_link_state("idle")

    def _themed_icon(self, widget, name: str) -> None:
        """
        Give a widget an icon that follows the theme.

        Args:
            widget: anything with setIcon.
            name: the Tabler icon name.

        Icons are rendered to pixmaps at the colour they are asked for, so a
        stylesheet swap cannot reach them the way it reaches every other
        widget. Remembering which icon each widget wears is what lets them all
        be re-rendered when the theme changes -- without it, toggling to dark
        left a row of black glyphs on a black bar.
        """
        if not hasattr(self, "_icon_names"):
            self._icon_names = {}
        self._icon_names[widget] = name
        widget.setIcon(icon(name))

    def _restyle_icons(self) -> None:
        """Re-render every themed icon in the colour of the current theme."""
        for widget, name in getattr(self, "_icon_names", {}).items():
            try:
                widget.setIcon(icon(name))
            except RuntimeError:
                # The widget was destroyed; it will not be asked again.
                pass
        for widget, name in getattr(self, "_label_icon_names", {}).items():
            try:
                widget.setPixmap(icon(name).pixmap(17, 17))
            except RuntimeError:
                pass
        for widget, name in getattr(self, "_page_icon_names", {}).items():
            try:
                widget.setPixmap(icon(name).pixmap(24, 24))
            except RuntimeError:
                pass
        for (tab_bar, index), name in getattr(self, "_tab_icon_names", {}).items():
            try:
                tab_bar.setTabIcon(index, icon(name))
            except RuntimeError:
                pass

    def _themed_label_icon(self, widget, name: str) -> None:
        """Give a QLabel a small Tabler icon that follows theme changes."""
        if not hasattr(self, "_label_icon_names"):
            self._label_icon_names = {}
        self._label_icon_names[widget] = name
        widget.setPixmap(icon(name).pixmap(17, 17))

    def _themed_tab_icon(self, tab_bar, index: int, name: str) -> None:
        """Attach a tab icon that is re-rendered with the active theme."""
        if not hasattr(self, "_tab_icon_names"):
            self._tab_icon_names = {}
        self._tab_icon_names[(tab_bar, index)] = name
        tab_bar.setTabIcon(index, icon(name))

    def _section_heading(self, title: str, icon_name: str) -> QHBoxLayout:
        """Build a compact icon-and-title header for a console module."""
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 4)
        row.setSpacing(8)
        mark = QLabel()
        mark.setObjectName("sectionIcon")
        mark.setFixedSize(20, 20)
        mark.setAlignment(Qt.AlignCenter)
        self._themed_label_icon(mark, icon_name)
        label = QLabel(title)
        label.setObjectName("sectionTitle")
        row.addWidget(mark)
        row.addWidget(label)
        row.addStretch()
        return row

    def _open_at_a_size_that_fits(self) -> None:
        """Open at the preferred size, or the screen's, whichever is smaller.

        The preferred size is a desktop-sized window. Display scaling shrinks
        the desktop in the units Qt lays out in -- a 1920x1080 screen is
        1280x720 at 150% -- so a fixed opening size puts part of the window,
        and the controls on it, past the edge of the screen. Margins leave room
        for the taskbar and the frame.
        """
        width, height = 1280, DEFAULT_WINDOW_HEIGHT
        screen = QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            width = min(width, max(640, available.width() - 40))
            height = min(height, max(480, available.height() - 60))
            # Centre the window on the primary screen so it never lands
            # off-screen on multi-monitor setups or scaled displays.
            x = available.x() + (available.width()  - width)  // 2
            y = available.y() + (available.height() - height) // 2
            self.move(x, y)
        self.resize(width, height)

    def _scrollable(self, page):
        """Wrap a workspace page so it scrolls instead of growing the window.

        A page's own minimum height was the window's minimum height: Display
        Console alone asked for 998 px, which with the chrome forced a floor of
        1214 px. On a 1920x1080 screen at 150% scaling the desktop is 1280x720
        in the units Qt lays out in, so the window could not fit on the screen
        at all and its contents were pushed over each other.

        Scrolling is the honest answer at any scale: the cards keep their
        readable size and the pane shows as many as fit.
        """
        area = QScrollArea()
        area.setWidget(page)
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # The pages paint their own cards on the workspace ground; a viewport
        # with its own background would draw a lighter rectangle behind them.
        area.setStyleSheet("QScrollArea, QScrollArea > QWidget > QWidget "
                           "{ background: transparent; }")
        return area

    def _page_heading(self, title: str, icon_name: str) -> QHBoxLayout:
        """Build the title row that opens a workspace page.

        Args:
            title: The page name, which is the tab's name and nothing more.
            icon_name: The Tabler icon the page's tab wears, so the heading and
                the tab it belongs to carry the same mark.

        Returns:
            A row holding the icon and the page title.

        Each page states its own name beside its own icon; without it, a page
        reached from the tab bar had no heading of its own and the only thing
        naming it was the tab the user had already left behind.
        """
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        mark = QLabel()
        mark.setObjectName("pageTitleIcon")
        mark.setFixedSize(26, 26)
        mark.setAlignment(Qt.AlignCenter)
        self._themed_page_icon(mark, icon_name)
        label = QLabel(title)
        label.setObjectName("consolePageTitle")
        row.addWidget(mark)
        row.addWidget(label)
        row.addStretch()
        return row

    def _themed_page_icon(self, widget, name: str) -> None:
        """Give a page heading its icon at title scale, following the theme."""
        if not hasattr(self, "_page_icon_names"):
            self._page_icon_names = {}
        self._page_icon_names[widget] = name
        widget.setPixmap(icon(name).pixmap(24, 24))

    def apply_theme(self):
        """
        Pushes the current theme's stylesheet onto the QApplication.

        Logs what it applied: a silently-missing stylesheet looks identical to a
        light theme, which is exactly the kind of failure that wastes an hour.
        """
        import logging
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        apply(app, self.theme)
        # apply() is what tells the icon renderer which palette is on screen,
        # so the re-render has to follow it, not precede it.
        self._restyle_icons()
        if hasattr(self, "view_nav") and hasattr(self, "_right_tabs"):
            # Its icons are copies of primary_nav's: take the re-rendered ones.
            self._view_tabs = []
            mode = self._mode_of_tab(self._right_tabs.currentIndex())
            if mode >= 0:
                self._apply_mode_views(mode)
        if hasattr(self, "designer_workspace"):
            self.designer_workspace.apply_theme(self.theme)
        if hasattr(self, "_ai_tab"):
            self._ai_tab.apply_theme(self.theme)
        if hasattr(self, "_code_tab"):
            self._code_tab.apply_theme(self.theme)
        for effect in ("logo_ring", "_connect_beam", "_deploy_beam", "_refresh_beam", "primary_nav", "mode_nav", "view_nav"):
            if hasattr(self, effect):
                getattr(self, effect).set_theme(self.theme)
        logging.getLogger("EmbeddedDisplay Studio").info(
            "theme=%s stylesheet=%d chars", self.theme, len(app.styleSheet() or "")
        )

    def setup_ui(self):
        central_widget = QWidget()
        self.setCentralWidget(central_widget)

        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(12, 8, 12, 0)
        main_layout.setSpacing(8)

        # Top Bar
        top_bar = QHBoxLayout()
        from PySide6.QtWidgets import QPushButton, QLabel, QTabBar
        from PySide6.QtGui import QPixmap

        # Use the supplied product mark exactly as shipped with Studio.
        logo_path = os.path.join(os.path.dirname(__file__), "resources", "logo_128.png")
        self.lbl_logo = QLabel()
        self.lbl_logo.setObjectName("studioMark")
        self.lbl_logo.setAlignment(Qt.AlignCenter)
        self.lbl_logo.setPixmap(
            QPixmap(logo_path).scaled(26, 26, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        )
        self.lbl_logo.setFixedSize(28, 28)
        # The mark sits in a slowly flowing liquid-metal rim (Libraries.dev
        # metal-fx, ported in ui/python/fx/metal.py); 15 fps, a few px.
        from ui.python.fx.metal import MetalRing
        self.logo_ring = MetalRing(self.lbl_logo, ring=2, padding=1)
        self.logo_ring.setFixedSize(34, 34)
        self.logo_ring.start()

        # Wordmark beside the logo, in the design system's heading style.
        title_wrap = QWidget()
        title_layout = QVBoxLayout(title_wrap)
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(0)
        self.lbl_title = QLabel("EmbeddedDisplay Studio")
        self.lbl_title.setObjectName("productTitle")
        self.lbl_subtitle = QLabel("HMI DEPLOYMENT & VALIDATION CONSOLE")
        self.lbl_subtitle.setObjectName("productSubtitle")

        # A QLabel never offers to be narrower than its text, and these two are
        # the widest things in the command strip: together they put a 389 px
        # floor under the window. On a 1920x1080 screen at 150% scaling the
        # desktop is 1280x720 in the units Qt lays out in, so a floor built
        # from text the window title already carries is not one worth keeping.
        # Ignored lets them give way first; nothing else in the row can.
        for label in (self.lbl_title, self.lbl_subtitle):
            label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            label.setMinimumWidth(0)
        title_layout.addWidget(self.lbl_title)
        title_layout.addWidget(self.lbl_subtitle)

        self.lbl_connection = QLabel("●  DISCONNECTED")
        self.lbl_connection.setObjectName("connectionBadge")
        # Reports state; it is not operated. It gives way before any control
        # does, and its colour still reads when the word is clipped.
        self.lbl_connection.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_connection.setMinimumWidth(0)

        # The target is operated from a compact command strip: Target IP ->
        # Port -> Connect -> live link state. This keeps the common path in
        # the same immediate visual hierarchy as the reference console.
        self.inp_host = QLineEdit(self.settings.value("host", "192.168.1.100"))
        self.inp_host.setObjectName("targetHostInput")
        self.inp_host.setMinimumWidth(150)
        self.inp_host.setPlaceholderText("10.66.48.44")
        self.inp_port = QLineEdit(str(self.settings.value("port", "22")))
        self.inp_port.setObjectName("targetPortInput")
        self.inp_port.setFixedWidth(68)
        self.inp_port.setPlaceholderText("22")
        self.btn_test = QPushButton("Connect")
        self.btn_test.setObjectName("connectButton")
        from ui.python.fx.beam import BorderBeam
        self._connect_beam = BorderBeam(self.btn_test, size="sm", variant="ocean", radius=10)
        self._themed_icon(self.btn_test, "plug-connected")
        self.btn_test.clicked.connect(self.on_test_conn)
        # The link's other half. Connect used to be the only verb: once the
        # relay was up the panel fed every preview until the Studio closed,
        # and the only way to point the Studio at another board, or at Tag
        # Lab, was to restart it. Enabled while connecting (it cancels the
        # attempt) and while connected (it tears the link down).
        self.btn_disconnect = QPushButton("Disconnect")
        self.btn_disconnect.setObjectName("connectButton")
        self._themed_icon(self.btn_disconnect, "plug-off")
        self.btn_disconnect.clicked.connect(self.disconnect_panel)
        self.btn_disconnect.setEnabled(False)

        self.btn_open = QPushButton("Open Bundle...")
        self.btn_open.setObjectName("topBarAction")
        self.btn_open.setProperty("variant", "outline")
        self._themed_icon(self.btn_open, "folder-open")
        self.btn_open.clicked.connect(self.on_open_bundle)

        self.btn_new = QPushButton("New App...")
        self.btn_new.setObjectName("topBarAction")
        self.btn_new.setProperty("variant", "secondary")
        self._themed_icon(self.btn_new, "plus")
        self.btn_new.clicked.connect(self.on_new_app)

        self.btn_theme = QPushButton("")
        self.btn_theme.setProperty("variant", "ghost")
        self._themed_icon(self.btn_theme, "sun" if self.theme == "dark" else "moon")
        self.btn_theme.clicked.connect(self.on_toggle_theme)

        from ui.python import fx
        self.btn_motion = QPushButton("")
        self.btn_motion.setProperty("variant", "ghost")
        self.btn_motion.setCheckable(True)
        self.btn_motion.setChecked(fx.animations_enabled())
        self.btn_motion.setToolTip("Animations: on (click to use still effects)")
        self._themed_icon(self.btn_motion, "sparkles")
        self.btn_motion.toggled.connect(self.on_toggle_motion)

        # -- One row of chrome (Studio 2 shell) ---------------------------------
        # Logo and project menu; the mode switch (Design, Simulate, Code,
        # Deploy) with the current mode's own views beside it; then the device
        # chip, whose popover holds the connection controls that used to own
        # the header on every tab. The old header spent three rows on this.
        from PySide6.QtWidgets import QFrame, QGridLayout, QMenu
        self.lbl_title.setText("Studio")
        self.lbl_subtitle.hide()

        self.btn_project = QPushButton("Project")
        self.btn_project.setObjectName("projectMenuButton")
        self.btn_project.setToolTip("New app, open bundle")
        project_menu = QMenu(self.btn_project)
        project_menu.addAction("New app...", self.on_new_app)
        project_menu.addAction("Open bundle...", self.on_open_bundle)
        self.btn_project.setMenu(project_menu)
        # The menu is how a person reaches these now; the buttons stay (hidden)
        # for code and tests that click them.
        for legacy in (self.btn_open, self.btn_new):
            legacy.setParent(central_widget)
            legacy.hide()

        self.btn_device = QPushButton("")
        self.btn_device.setObjectName("deviceChip")
        self.btn_device.setCursor(Qt.PointingHandCursor)
        self.btn_device.clicked.connect(self._toggle_device_popover)

        # The connection controls, in a popover under the chip.
        self._device_popover = QFrame(self, Qt.Popup)
        self._device_popover.setObjectName("devicePopover")
        popover = QGridLayout(self._device_popover)
        popover.setContentsMargins(14, 14, 14, 14)
        popover.setHorizontalSpacing(8)
        popover.setVerticalSpacing(10)
        target_label = QLabel("TARGET IP")
        target_label.setObjectName("connectionFieldLabel")
        port_label = QLabel("PORT")
        port_label.setObjectName("connectionFieldLabel")
        popover.addWidget(target_label, 0, 0)
        popover.addWidget(port_label, 0, 1)
        popover.addWidget(self.inp_host, 1, 0)
        popover.addWidget(self.inp_port, 1, 1)
        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.btn_find_panels = QPushButton("Find panels…")
        self.btn_find_panels.setObjectName("findPanelsButton")
        self.btn_find_panels.setProperty("variant", "outline")
        self.btn_find_panels.setFixedHeight(28)
        self.btn_find_panels.clicked.connect(self._find_panels)
        buttons.addWidget(self.btn_find_panels)
        buttons.addWidget(self.btn_test)
        buttons.addWidget(self.btn_disconnect)
        popover.addLayout(buttons, 2, 0, 1, 2)
        popover.addWidget(self.lbl_connection, 3, 0, 1, 2)
        self.inp_host.setMinimumWidth(200)
        self.inp_host.textChanged.connect(lambda _text: self._sync_link_chrome())
        self.inp_host.returnPressed.connect(self.btn_test.click)

        # The link is watched separately from Test Connection: a probe answers
        # only while it runs, so a panel dropped between checks would otherwise
        # look "Connected" until the next connect. LinkWatch fires linkDown when
        # the panel goes away (the chip goes red) and linkUp when it returns.
        from .link_watch import LinkWatch
        self.link_watch = LinkWatch(interval_ms=6000)
        self.link_watch.linkDown.connect(self._on_link_watch_down)
        self.link_watch.linkUp.connect(self._on_link_watch_up)

        from ui.python.fx.liquid import LiquidTabBar
        self.mode_nav = LiquidTabBar()
        self.mode_nav.setObjectName("modeNav")
        self.mode_nav.setDrawBase(False)
        self.mode_nav.setExpanding(False)
        self.mode_nav.setElideMode(Qt.ElideNone)
        self.mode_nav.setIconSize(QSize(15, 15))
        self.mode_nav.setFixedHeight(36)
        self.mode_nav.setAccessibleName("Studio mode")

        # The workspace views. primary_nav holds all of them and stays in sync
        # with the content QTabWidget (code reads it), but is not shown: hiding
        # tabs inside one QTabBar leaves a stale scroll offset. view_nav is
        # rebuilt with the current mode's views and hides for a mode with one.
        self.primary_nav = LiquidTabBar()
        self.primary_nav.setObjectName("primaryNav")
        self.primary_nav.setDrawBase(False)
        self.primary_nav.setExpanding(False)
        self.primary_nav.setElideMode(Qt.ElideNone)
        self.primary_nav.setIconSize(QSize(14, 14))
        self.primary_nav.setFixedHeight(32)
        self.primary_nav.hide()
        self.view_nav = LiquidTabBar()
        self.view_nav.setObjectName("primaryNav")
        self.view_nav.setDrawBase(False)
        self.view_nav.setExpanding(False)
        self.view_nav.setElideMode(Qt.ElideNone)
        self.view_nav.setIconSize(QSize(14, 14))
        self.view_nav.setFixedHeight(32)
        self.view_nav.setAccessibleName("Views in this mode")
        self._view_tabs: list = []      # view_nav position -> workspace tab index
        self.view_nav.currentChanged.connect(self._on_view_picked)
        for bar in (self.mode_nav, self.view_nav):
            bar.setUsesScrollButtons(False)

        top_bar.setSpacing(8)
        top_bar.addWidget(self.logo_ring)
        top_bar.addWidget(title_wrap)
        top_bar.addWidget(self.btn_project)
        top_bar.addStretch(1)
        top_bar.addWidget(self.mode_nav)
        top_bar.addSpacing(6)
        top_bar.addWidget(self.view_nav)
        top_bar.addStretch(1)
        top_bar.addWidget(self.btn_device)
        top_bar.addWidget(self.btn_motion)
        top_bar.addWidget(self.btn_theme)

        main_layout.addLayout(top_bar)

        # Splitter
        splitter = QSplitter(Qt.Horizontal)
        self._workspace_splitter = splitter
        main_layout.addWidget(splitter, 1)

        # Left: Device Panel, with a caption strip directly beneath the bezel
        # reporting the emulated geometry and letting the user pick a panel.
        from PySide6.QtWidgets import QComboBox

        panel_wrap = QWidget()
        self._preview_panel_wrap = panel_wrap
        panel_wrap.setObjectName("previewPanel")
        panel_layout = QVBoxLayout(panel_wrap)
        panel_layout.setContentsMargins(12, 12, 12, 12)
        panel_layout.setSpacing(10)

        self.device_panel = DevicePanel()
        # A native preview that cannot run explains itself here rather than
        # leaving the bezel silently showing the placeholder card.
        self.device_panel.previewMessage.connect(self.log)
        panel_layout.addWidget(self.device_panel, 1)

        caption = QHBoxLayout()
        caption.setContentsMargins(4, 0, 4, 0)

        # Live resolution readout for whatever the preview is currently emulating.
        self.lbl_resolution = QLabel(self.device_panel.resolution_text())
        self.lbl_resolution.setObjectName("panelResolution")

        # Panel picker. Selecting a diagonal re-lays out the preview at that
        # resolution, so an app can be checked against a 7" 1024x600 panel
        # without editing its manifest first.
        self.cmb_panel = QComboBox()
        for label, _inches, _w, _h in PANEL_PRESETS:
            self.cmb_panel.addItem(label)
        self._detected_panel_index = self.cmb_panel.count()
        self.cmb_panel.addItem("Connected target (run Connect / Test)")
        self._custom_panel_index = self.cmb_panel.count()
        self.cmb_panel.addItem("Custom (from manifest)")
        self.cmb_panel.setCurrentIndex(3)          # 10.1" 1280x800, the common default
        self.cmb_panel.currentIndexChanged.connect(self.on_panel_size_changed)

        display_label = QLabel("DISPLAY PROFILE")
        display_label.setObjectName("eyebrowLabel")
        caption.addWidget(display_label)
        caption.addWidget(self.cmb_panel)
        caption.addStretch()
        caption.addWidget(self.lbl_resolution)
        panel_layout.addLayout(caption)

        # The wrapper inherits the panel's floor so the splitter cannot collapse it.
        panel_wrap.setMinimumWidth(self.device_panel.minimumWidth())
        splitter.addWidget(panel_wrap)
        splitter.setCollapsible(0, False)

        # Right: Tools tab widget
        # The Deploy tab holds the original target/deployment/console content.
        # The Tag Lab tab holds the Tag Lab panel.
        self._right_tabs = QTabWidget()
        self._right_tabs.setObjectName("workspaceTabs")
        self._right_tabs.setAccessibleName("Deployer tool tabs")

        # Native visual authoring is additive: raw QML bundles still load and
        # deploy exactly as before, while .edsui projects use the same preview,
        # Tag Lab and deployment contracts after generation.
        from designer.ui import DesignerWorkspace
        self.designer_workspace = DesignerWorkspace()
        self.designer_workspace.message.connect(self.log)
        self.designer_workspace.previewRequested.connect(self._preview_designed_bundle)
        self.designer_workspace.deployRequested.connect(self._deploy_designed_bundle)
        self._right_tabs.addTab(self.designer_workspace, "Designer")
        self._themed_tab_icon(self._right_tabs.tabBar(), self._right_tabs.indexOf(self.designer_workspace), "file-code")

        # ── AI Design tab ────────────────────────────────────────────────
        from tools.hmi_deployer.ai_tab import AIDesignTab
        from tools.hmi_deployer.ai_design import ODConnector, ProviderConfig
        from tools.hmi_deployer.ai_generator import AIDesignAgent
        from designer.palette.widget_registry import default_registry

        self._od_connector = ODConnector()
        self._ai_agent = AIDesignAgent(self._od_connector, default_registry())
        self._ai_tab = AIDesignTab(self._od_connector, self._ai_agent.generator)
        self._ai_tab.statusMessage.connect(self.log)
        # The tab diffs against, and applies onto, the live Designer project.
        self._ai_tab.set_workspace(self.designer_workspace)
        self._ai_tab.canvasFocusRequested.connect(
            lambda: self._right_tabs.setCurrentWidget(self.designer_workspace))
        self._right_tabs.addTab(self._ai_tab, "AI Design")
        self._themed_tab_icon(self._right_tabs.tabBar(), self._right_tabs.indexOf(self._ai_tab), "bolt")
        # The Designer's composer asks the AI in words; the AI Design view
        # does the work (its provider, its log) and the result lands on the
        # canvas the request came from.
        self.designer_workspace.aiRequested.connect(self._ask_ai_from_canvas)
        self._ai_watch = QTimer(self)
        self._ai_watch.setInterval(700)
        self._ai_watch.timeout.connect(self._watch_canvas_ai)

        # ── Code tab ─────────────────────────────────────────────────────
        # The project as code (docs/CODE_SECTION.md): files and widgets on
        # the left, editors in the middle with the design view pinned first,
        # the opencode agent on the right. The Designer's "Code" action and
        # Ctrl+Shift+K switch to the design view.
        from designer.ide.code_section import CodeSection
        self._code_tab = CodeSection(self.designer_workspace)
        self._code_tab.message.connect(self.log)
        # The Backend pane shows the preview's live tags once the device
        # panel has built its TagEngine; until then it simulates them.
        self._code_tab.set_engine_provider(lambda: getattr(self.device_panel, "tag_engine", None))

        def show_design_code():
            self._right_tabs.setCurrentWidget(self._code_tab)
            self._code_tab.show_design()
        self.designer_workspace.host_code_window(self._code_tab.design, show_design_code)
        self._right_tabs.addTab(self._code_tab, "Code")
        self._themed_tab_icon(self._right_tabs.tabBar(), self._right_tabs.indexOf(self._code_tab), "file-code")

        # ── Deploy (Studio 2): Display Console and System Profile, one view ─
        # The release on top -- what will ship, its actions, and the four
        # steps of a deploy -- then two columns: is it ready, and what the
        # panel already holds (left); the device and its health (right); the
        # console underneath. The bezel to the left is what is on the glass.
        deploy_page = QWidget()
        deploy_page.setObjectName("deployConsolePage")
        right_layout = QVBoxLayout(deploy_page)
        right_layout.setContentsMargins(12, 12, 12, 12)
        right_layout.setSpacing(12)

        def card(title, icon_name, trailing=None):
            box = QGroupBox()
            box.setProperty("class", "consoleSectionPanel")
            outer = QVBoxLayout(box)
            outer.setContentsMargins(14, 12, 14, 14)
            outer.setSpacing(8)
            heading = self._section_heading(title, icon_name)
            if trailing is not None:
                heading.addStretch()
                heading.addWidget(trailing)
            outer.addLayout(heading)
            body = QFrame()
            body.setProperty("class", "consoleSectionBody")
            outer.addWidget(body)
            return box, body

        # -- the release: title, what will ship, the actions --------------
        release_box = QGroupBox()
        release_box.setProperty("class", "consoleSectionPanel")
        from ui.python.fx.beam import BorderBeam
        self._deploy_beam = BorderBeam(release_box, size="line", variant="colorful")
        release_layout = QVBoxLayout(release_box)
        release_layout.setContentsMargins(14, 12, 14, 14)
        release_layout.setSpacing(10)
        release_layout.addLayout(self._page_heading("Release", "upload"))
        self.val_label = QLabel("No bundle loaded.")
        self.val_label.setObjectName("releaseSummary")
        self.val_label.setWordWrap(True)
        release_layout.addWidget(self.val_label)

        self.btn_deploy = QPushButton("Deploy to Target")
        self.btn_deploy.setObjectName("primaryAction")
        self.btn_deploy.setProperty("variant", "default")
        self.btn_deploy.setProperty("deploymentAction", True)
        self._themed_icon(self.btn_deploy, "upload")
        self.btn_deploy.clicked.connect(self.on_deploy)
        self.btn_deploy.setEnabled(False)
        self.btn_deploy.setFixedHeight(30)

        # The bezel shows the screen; this runs it. Same generated QML, same
        # tag engine, in a window of its own at the panel's real size, so
        # the buttons and selectors can actually be operated.
        self.btn_live_preview = QPushButton("Live preview")
        self.btn_live_preview.setToolTip(
            "Runs the design's generated QML in a window on this desktop's Qt, "
            "on the Studio's tag feed. The bezel and the Code section show what "
            "the panel draws (hmi-ui)."
        )
        self.btn_live_preview.setProperty("variant", "outline")
        self._themed_icon(self.btn_live_preview, "eye")
        self.btn_live_preview.clicked.connect(self.open_live_preview)
        self.btn_live_preview.setEnabled(False)
        self.btn_live_preview.setFixedHeight(30)
        self._live_preview = None

        # The bezel draws the design as hmi-ui would render it, once, with
        # nothing behind it. Once an application is actually running on a
        # panel that still frame disagrees with the glass, whose values are
        # moving; this mirrors the panel itself, a frame a second.
        self.btn_mirror = QPushButton("Mirror the panel")
        self.btn_mirror.setToolTip(
            "Shows what the connected panel is displaying right now, live "
            "values and all, refreshed once a second."
        )
        self.btn_mirror.setProperty("variant", "outline")
        self.btn_mirror.setCheckable(True)
        self._themed_icon(self.btn_mirror, "device-desktop")
        self.btn_mirror.toggled.connect(self.toggle_panel_mirror)
        self.btn_mirror.setEnabled(False)
        self.btn_mirror.setFixedHeight(30)

        self.mirror_combo = QComboBox()
        self.mirror_combo.setToolTip(
            "How often the console redraws the panel's glass. Slower costs less "
            "of the link and the target; faster follows the moving values more "
            "closely."
        )
        for _rate in (1, 2, 4):
            self.mirror_combo.addItem("%d fps" % _rate, _rate)
        self.mirror_combo.setProperty("variant", "secondary")
        self.mirror_combo.setEnabled(False)
        self.mirror_combo.setFixedHeight(30)
        self.btn_mirror.toggled.connect(self._sync_mirror_rate)

        self.btn_restart = QPushButton("Restart GUI")
        self.btn_restart.setProperty("variant", "outline")
        self.btn_restart.setProperty("deploymentAction", True)
        self._themed_icon(self.btn_restart, "refresh")
        self.btn_restart.clicked.connect(self.on_restart)
        self.btn_restart.setFixedHeight(30)

        self.btn_rollback = QPushButton("Rollback")
        self.btn_rollback.setProperty("variant", "destructive")
        self.btn_rollback.setProperty("deploymentAction", True)
        self._themed_icon(self.btn_rollback, "history")
        self.btn_rollback.clicked.connect(self.on_rollback)
        self.btn_rollback.setFixedHeight(30)

        release_actions = QGridLayout()
        release_actions.setHorizontalSpacing(8)
        release_actions.setVerticalSpacing(8)
        release_actions.addWidget(self.btn_deploy, 0, 0, 1, 2)
        release_actions.addWidget(self.btn_live_preview, 0, 2)
        release_actions.addWidget(self.btn_mirror, 1, 0)
        release_actions.addWidget(self.mirror_combo, 1, 1)
        release_actions.addWidget(self.btn_restart, 1, 2)
        release_actions.addWidget(self.btn_rollback, 1, 2)
        for column in range(3):
            release_actions.setColumnStretch(column, 1)
        release_layout.addLayout(release_actions)

        # The four steps, driven by the same calls as the bar below.
        from .deploy_steps import DeploySteps
        self.deploy_steps = DeploySteps()
        release_layout.addWidget(self.deploy_steps)

        # Deployment progress. A deploy spends most of its wall clock inside
        # one silent scp, so without this the tool looks frozen for minutes on
        # a large bundle -- which has been reported as a hang more than once.
        # The fixed slot keeps the card's height steady while it fills.
        self.progress_slot = QWidget()
        self.progress_slot.setObjectName("deploymentProgressSlot")
        self.progress_slot.setFixedHeight(46)
        progress_layout = QVBoxLayout(self.progress_slot)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(4)
        self.progress = QProgressBar()
        self.progress.setObjectName("deploymentProgressBar")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        # The percentage belongs in the stage line; the bar stays a clean
        # visual indicator.
        self.progress.setTextVisible(False)
        self.progress.setFormat("%p%")
        self.progress.setFixedHeight(8)
        self.progress.setVisible(True)
        progress_layout.addWidget(self.progress)
        self.lbl_stage = QLabel("Ready to deploy")
        self.lbl_stage.setWordWrap(False)
        self.lbl_stage.setFixedHeight(24)
        self.lbl_stage.setStyleSheet("color: #a1a1aa;")
        self.lbl_stage.setVisible(True)
        progress_layout.addWidget(self.lbl_stage)
        release_layout.addWidget(self.progress_slot)
        right_layout.addWidget(release_box)

        columns = QHBoxLayout()
        columns.setSpacing(12)
        left_column = QVBoxLayout()
        left_column.setSpacing(12)
        right_column = QVBoxLayout()
        right_column.setSpacing(12)
        columns.addLayout(left_column, 1)
        columns.addLayout(right_column, 1)
        right_layout.addLayout(columns)

        # -- readiness: a checklist ------------------------------------------
        readiness_box, readiness_body = card("Readiness", "circle-check")
        readiness_body_layout = QVBoxLayout(readiness_body)
        readiness_body_layout.setContentsMargins(12, 10, 12, 10)
        readiness_body_layout.setSpacing(6)
        self._readiness_labels = {}
        self._readiness_marks = {}
        for row_name in ("Bundle", "Target", "Display", "Tags"):
            row = QHBoxLayout()
            row.setSpacing(8)
            mark = QLabel("•")
            mark.setObjectName("readinessMark")
            mark.setFixedSize(20, 20)
            mark.setAlignment(Qt.AlignCenter)
            lbl = QLabel("—")
            lbl.setObjectName("readinessRow")
            lbl.setWordWrap(True)
            row.addWidget(mark, 0, Qt.AlignTop)
            row.addWidget(lbl, 1)
            self._readiness_labels[row_name] = lbl
            self._readiness_marks[row_name] = mark
            readiness_body_layout.addLayout(row)
        self._readiness_summary = QLabel("")
        self._readiness_summary.setObjectName("readinessSummary")
        self._readiness_summary.setWordWrap(True)
        self._readiness_summary.setStyleSheet("color: #a1a1aa;")
        readiness_body_layout.addWidget(self._readiness_summary)
        self._refresh_readiness()
        left_column.addWidget(readiness_box)

        # -- installed releases ------------------------------------------------
        # The panel retains KEEP_RELEASES beyond current and previous, but
        # Rollback reaches exactly one back. A regression noticed two deploys
        # late could be listed and never returned to.
        releases_box, releases_body = card("Installed releases", "history")
        releases_body_layout = QVBoxLayout(releases_body)
        releases_body_layout.setContentsMargins(12, 10, 12, 10)
        releases_body_layout.setSpacing(8)
        self.cmb_releases = QComboBox()
        self.cmb_releases.setAccessibleName("Installed releases on the panel")
        self.cmb_releases.setToolTip(
            "Releases the panel still holds. Activating one re-points the "
            "panel at it and restarts the GUI; the release running now becomes "
            "the rollback target."
        )
        self.cmb_releases.addItem("Connect to list releases")
        self.cmb_releases.setEnabled(False)
        releases_body_layout.addWidget(self.cmb_releases)
        releases_actions = QHBoxLayout()
        releases_actions.setSpacing(8)
        self.btn_refresh_releases = QPushButton("Refresh")
        self.btn_refresh_releases.setProperty("variant", "outline")
        self.btn_refresh_releases.setProperty("deploymentAction", True)
        self._themed_icon(self.btn_refresh_releases, "refresh")
        self.btn_refresh_releases.clicked.connect(self.refresh_releases)
        self.btn_refresh_releases.setFixedHeight(28)
        self.btn_activate = QPushButton("Activate release")
        self.btn_activate.setProperty("variant", "secondary")
        self.btn_activate.setProperty("deploymentAction", True)
        self._themed_icon(self.btn_activate, "upload")
        self.btn_activate.clicked.connect(self.on_activate_release)
        self.btn_activate.setFixedHeight(28)
        self.btn_activate.setEnabled(False)
        releases_actions.addWidget(self.btn_refresh_releases)
        releases_actions.addWidget(self.btn_activate)
        releases_body_layout.addLayout(releases_actions)
        left_column.addWidget(releases_box)
        left_column.addStretch()

        # -- the device: login, keys, the display it reported ----------------
        conn_box, conn_body = card("Device", "server")
        conn_form = QFormLayout(conn_body)
        conn_form.setContentsMargins(12, 10, 12, 10)
        self.inp_user = QLineEdit(self.settings.value("user", "root"))
        self.inp_user.setObjectName("targetDetailInput")
        self.inp_key = QLineEdit(self.settings.value("key", ""))
        self.inp_key.setObjectName("targetDetailInput")
        self.inp_key.setPlaceholderText("Leave empty for default agent")
        conn_form.addRow("User:", self.inp_user)
        conn_form.addRow("Key:", self.inp_key)
        # The key the panel trusts lives in one person's ~/.ssh. A deploy key
        # bundle (.hmikey) carries it, with the panel's address, to the next
        # person who has to deploy -- see deploy_key.py.
        key_row = QHBoxLayout()
        key_row.setSpacing(6)
        self.btn_export_key = QPushButton("Export key…")
        self.btn_export_key.setProperty("variant", "outline")
        self.btn_export_key.setToolTip("Pack the deploy key and this panel's address into a .hmikey "
                                       "file for another user")
        self.btn_export_key.clicked.connect(self.on_export_key)
        self.btn_import_key = QPushButton("Import key…")
        self.btn_import_key.setProperty("variant", "outline")
        self.btn_import_key.setToolTip("Install a .hmikey file and connect to the panel it names")
        self.btn_import_key.clicked.connect(self.on_import_key)
        key_row.addWidget(self.btn_export_key)
        key_row.addWidget(self.btn_import_key)
        key_row.addStretch(1)
        conn_form.addRow("", key_row)
        self.lbl_target_resolution = QLabel("Not detected")
        self.lbl_target_resolution.setObjectName("targetResolution")
        conn_form.addRow("Display:", self.lbl_target_resolution)
        right_column.addWidget(conn_box)

        # -- device health (was the System Profile tab) ----------------------
        self.btn_refresh_profile = QPushButton("Refresh")
        self._refresh_beam = BorderBeam(self.btn_refresh_profile, size="sm", variant="ocean", radius=10)
        self.btn_refresh_profile.setProperty("variant", "outline")
        self.btn_refresh_profile.setProperty("busy", "false")
        self.btn_refresh_profile.setFixedHeight(28)
        self._themed_icon(self.btn_refresh_profile, "refresh")
        self.btn_refresh_profile.clicked.connect(self.refresh_memory_profile)
        health_box, health_body = card("Device health", "cpu", trailing=self.btn_refresh_profile)
        health_layout = QVBoxLayout(health_body)
        health_layout.setContentsMargins(12, 10, 12, 10)
        health_layout.setSpacing(10)
        active_layout = QFormLayout()
        self._add_profile_value(active_layout, "Package:", "RELEASE", "Not queried")
        self._add_profile_value(active_layout, "Deployed at:", "DEPLOY_PATH", "Not queried")
        self._add_profile_value(active_layout, "Current application:", "APP_KB", "Not queried")
        self._add_profile_value(active_layout, "Compressed package:", "COMPRESSED_BYTES", "Not queried")
        self._add_profile_value(active_layout, "Available RAM:", "RAM_AVAILABLE_KB", "Not queried")
        self._add_profile_value(active_layout, "Root filesystem:", "ROOT_SUMMARY", "Not queried")
        self._add_profile_value(active_layout, "Profile status:", "STATUS", "Connect to refresh")
        health_layout.addLayout(active_layout)
        storage_layout = QVBoxLayout()
        storage_layout.setSpacing(6)
        self._add_profile_bar(storage_layout, "OS image capacity", "ROOT_KB")
        self._add_profile_bar(storage_layout, "Other system files", "SYSTEM_KB")
        self._add_profile_bar(storage_layout, "Application storage", "RELEASES_KB")
        self._add_profile_bar(storage_layout, "Free system storage", "FREE_KB")
        self._add_profile_bar(storage_layout, "Compressed current package", "COMPRESSED_BYTES")
        health_layout.addLayout(storage_layout)
        right_column.addWidget(health_box)
        right_column.addStretch()

        # -- console ------------------------------------------------------------
        self.console = QPlainTextEdit()
        self.console.setObjectName("deployConsole")
        self.console.setReadOnly(True)
        self.console.setMinimumHeight(150)
        console_box, console_body = card("Console", "terminal-2")
        console_body_layout = QVBoxLayout(console_body)
        console_body_layout.setContentsMargins(10, 10, 10, 10)
        console_body_layout.addWidget(self.console, 1)
        right_layout.addWidget(console_box, 1)

        deploy_scroll = self._scrollable(deploy_page)
        self._right_tabs.addTab(deploy_scroll, "Deploy")
        self._themed_tab_icon(self._right_tabs.tabBar(), self._right_tabs.indexOf(deploy_scroll), "upload")
        # Health is measured when this view is first shown (_on_tab_changed).
        self._profile_page = deploy_scroll

        # ── Tag Lab tab ────────────────────────────────────────────────────
        # Imported here (deferred) so the tab is only instantiated after
        # PySide6 is confirmed available. TagLabPanel guards its own imports.
        from .taglab_panel import TagLabPanel
        self.taglab_panel = TagLabPanel()
        self._themed_page_icon(self.taglab_panel.title_icon, "activity")
        self.taglab_panel.sendingStarted.connect(self._on_taglab_start)
        self.taglab_panel.sendingStopped.connect(self._on_taglab_stop)
        # Phase B: wire the CommandSink so incoming commands are logged
        if hasattr(self, "_cmd_sink") and self._cmd_sink is not None:
            self.taglab_panel.sink = self._cmd_sink
        # ── Simulate (Studio 2): Tag Lab and the panel journal, one view ───
        # The tags you drive on top; underneath, a drawer with what the
        # screen sent back (Commands) and what the panel's services said
        # (Panel log). The bezel preview to the left is the live screen.
        # Reading the journal used to be a tab of its own, away from the
        # tags that caused what it reports.
        simulate_page = QWidget()
        simulate_page.setObjectName("simulatePage")
        simulate_layout = QVBoxLayout(simulate_page)
        simulate_layout.setContentsMargins(0, 0, 0, 0)
        simulate_layout.setSpacing(0)
        simulate_split = QSplitter(Qt.Vertical)
        simulate_split.setObjectName("simulateSplit")
        simulate_split.setChildrenCollapsible(False)
        simulate_split.setHandleWidth(1)
        simulate_split.addWidget(self.taglab_panel)

        self.simulate_drawer = QTabWidget()
        self.simulate_drawer.setObjectName("simulateDrawer")
        self.simulate_drawer.setDocumentMode(True)
        self.simulate_drawer.tabBar().setUsesScrollButtons(False)
        self.simulate_drawer.tabBar().setExpanding(False)
        self.simulate_drawer.addTab(self.taglab_panel.commands_widget, "Commands")

        logs_page = QWidget()
        logs_page.setObjectName("panelLogPage")
        logs_layout = QVBoxLayout(logs_page)
        logs_layout.setContentsMargins(10, 8, 10, 8)
        logs_layout.setSpacing(6)
        logs_controls = QHBoxLayout()
        logs_controls.setSpacing(8)
        self.btn_logs_follow = QPushButton("Start Following")
        self.btn_logs_follow.setProperty("variant", "default")
        self.btn_logs_follow.setProperty("deploymentAction", True)
        self._themed_icon(self.btn_logs_follow, "activity")
        self.btn_logs_follow.setFixedHeight(28)
        self.btn_logs_follow.setToolTip("Follow the journal of the panel's loader and hardware daemon")
        self.btn_logs_follow.clicked.connect(self.on_toggle_logs)

        self.inp_log_filter = QLineEdit()
        self.inp_log_filter.setPlaceholderText("Filter (substring, case-insensitive)")
        self.inp_log_filter.setObjectName("targetDetailInput")
        self.inp_log_filter.textChanged.connect(self._render_logs)

        self.btn_logs_clear = QPushButton("Clear")
        self.btn_logs_clear.setProperty("variant", "outline")
        self.btn_logs_clear.setProperty("deploymentAction", True)
        self.btn_logs_clear.setFixedHeight(28)
        self.btn_logs_clear.clicked.connect(self.on_clear_logs)

        logs_controls.addWidget(self.btn_logs_follow)
        logs_controls.addWidget(self.inp_log_filter, 1)
        logs_controls.addWidget(self.btn_logs_clear)
        logs_layout.addLayout(logs_controls)

        self.logs_view = QPlainTextEdit()
        self.logs_view.setObjectName("panelLogView")
        self.logs_view.setReadOnly(True)
        self.logs_view.setPlaceholderText(
            "Not following. Connect to the panel and press Start Following."
        )
        logs_layout.addWidget(self.logs_view, 1)
        self.simulate_drawer.addTab(logs_page, "Panel log")
        simulate_split.addWidget(self.simulate_drawer)
        simulate_split.setStretchFactor(0, 3)
        simulate_split.setStretchFactor(1, 2)
        simulate_layout.addWidget(simulate_split, 1)
        self._right_tabs.addTab(simulate_page, "Simulate")
        self._themed_tab_icon(self._right_tabs.tabBar(), self._right_tabs.indexOf(simulate_page), "activity")

        # Selecting the tab is the request for the measurement.
        self._right_tabs.currentChanged.connect(self._on_tab_changed)

        tab_icons = ("device-imac", "device-desktop", "file-code", "upload", "activity")
        for index in range(self._right_tabs.count()):
            self.primary_nav.addTab(self._right_tabs.tabText(index))
            self._themed_tab_icon(self.primary_nav, index, tab_icons[index])
        self._right_tabs.tabBar().hide()
        self.primary_nav.currentChanged.connect(self._right_tabs.setCurrentIndex)
        self._right_tabs.currentChanged.connect(self.primary_nav.setCurrentIndex)

        # Four modes over the seven views: each view belongs to one mode, the
        # mode switch picks the mode, and primary_nav shows its views.
        self._mode_last: dict = {}
        for name, icon in zip((mode for mode, _views in self.MODES),
                              ("device-imac", "activity", "file-code", "upload")):
            self.mode_nav.addTab(name)
            self._themed_tab_icon(self.mode_nav, self.mode_nav.count() - 1, icon)
        self.mode_nav.currentChanged.connect(self._on_mode_changed)
        self._right_tabs.currentChanged.connect(self._sync_mode_to_tab)
        self._sync_mode_to_tab(self._right_tabs.currentIndex())

        splitter.addWidget(self._right_tabs)
        splitter.setSizes([800, 400])
        self._on_tab_changed(self._right_tabs.currentIndex())

        # Status bar: the link, the open application and the display on the
        # left, attribution and version on the right. It replaces a footer
        # that carried only the signature, so connection and app state are
        # visible from every mode.
        status_strip = QWidget()
        status_strip.setObjectName("statusStrip")
        footer = QHBoxLayout(status_strip)
        footer.setContentsMargins(4, 5, 4, 6)
        footer.setSpacing(18)
        self.lbl_status_link = QLabel("")
        self.lbl_status_app = QLabel("")
        self.lbl_status_display = QLabel("")
        for item in (self.lbl_status_link, self.lbl_status_app, self.lbl_status_display):
            item.setObjectName("statusItem")
            # Preferred, not Ignored: an Ignored label in a row with a stretch
            # is laid out at zero width. Minimum 0 keeps them from setting a
            # floor under the window.
            item.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            item.setMinimumWidth(0)
            footer.addWidget(item)

        self.lbl_footer = QLabel("FLYVI TECHNOLOGIES")
        self.lbl_footer.setObjectName("footerText")

        self.lbl_version = QLabel(APP_VERSION)
        self.lbl_version.setObjectName("footerVersion")

        # The footer is a signature. It put a 612 px floor under the window on
        # its own, which is a lot of screen to reserve for something nobody
        # clicks.
        self.lbl_footer.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
        self.lbl_version.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        for chrome in (self.lbl_footer, self.lbl_version):
            chrome.setMinimumWidth(0)

        footer.addStretch()
        footer.addWidget(self.lbl_footer)
        footer.addWidget(self.lbl_version)
        main_layout.addWidget(status_strip)

        self._style_footer()
        self._sync_link_chrome()
        self.cmb_panel.currentIndexChanged.connect(lambda _index: self._sync_link_chrome())

    def _ask_ai_from_canvas(self, prompt: str) -> None:
        """A request typed over the canvas: send it, with the page and the
        selection as context, through the AI Design view, and report back in
        the composer."""
        tab = self._ai_tab
        workspace = self.designer_workspace
        if tab.streaming:
            workspace.show_composer_reply("The AI is still working on the previous request.", busy=True)
            return
        # A file the request names ("add C:\...\logo.png to the header") goes
        # into the project's assets first: the AI and the panel only know it there.
        prompt, imported = workspace.import_prompt_images(prompt)
        self._canvas_imported = imported
        request = (f"{prompt}\n\n{workspace.ai_context()}\n\n"
                   "Change the current design as asked, keep everything else as it is, "
                   "and return the whole updated design.")
        self._ai_before = tab.last_project
        self._canvas_tags_before = set(workspace.project.required_tags())
        tab.brief_input.setPlainText(request)
        tab._on_send()
        if not tab.streaming:
            workspace.show_composer_reply("The AI could not start: check the provider and model in AI Design.")
            return
        copied = f"Copied {', '.join(imported)} into the project. " if imported else ""
        workspace.show_composer_reply(f"{copied}Asking the AI… the result lands on this canvas.", busy=True)
        self._ai_watch.start()

    def _watch_canvas_ai(self) -> None:
        tab = self._ai_tab
        if tab.streaming or getattr(tab, "_queued_section_request", None):
            return
        self._ai_watch.stop()
        workspace = self.designer_workspace
        if tab.last_project is getattr(self, "_ai_before", None):
            workspace.show_composer_reply("The AI returned no design. Open AI Design to see its reply.")
        elif tab.auto_apply.isChecked():
            # A change request said "keep everything else". A reply that drops
            # most of what the page showed is a model failing at that, not a
            # change anyone asked for: put the page back rather than lose it.
            before = getattr(self, "_canvas_tags_before", set())
            lost = before - set(workspace.project.required_tags())
            if before and len(lost) > 0.4 * len(before) and workspace.undo_stack.canUndo():
                workspace.undo_stack.undo()
                workspace.show_composer_reply(
                    f"The AI's reply left out {len(lost)} of the {len(before)} tags this page shows, "
                    "so the page was put back. Ask again, or open AI Design to see the reply.")
                return
            self._repoint_imported_images(workspace)
            workspace.show_composer_reply("Done: applied to the canvas. Ctrl+Z undoes it.")
        else:
            workspace.show_composer_reply("Ready in AI Design: press Apply to canvas there.")

    def _repoint_imported_images(self, workspace) -> None:
        """An image the request brought in, named loosely by the reply.

        The AI was told "assets/acme.png" and wrote "assets/acme" or
        "acme.png"; an Image whose source matches an imported asset by name
        but is not a file is pointed at the asset, so it shows a picture
        rather than an empty placeholder.
        """
        imported = getattr(self, "_canvas_imported", None) or []
        if not imported or not workspace.bundle_dir:
            return
        by_stem = {os.path.splitext(os.path.basename(a))[0].lower(): a for a in imported}
        changed = False
        for widget in workspace.project.all_widgets():
            source = str(widget.properties.get("source") or "")
            if widget.type != "Image" or not source:
                continue
            if os.path.isfile(os.path.join(workspace.bundle_dir, source)):
                continue
            asset = by_stem.get(os.path.splitext(os.path.basename(source))[0].lower())
            if asset:
                widget.properties["source"] = asset
                changed = True
        if changed:
            workspace._load_page()

    # The Studio's modes and the views (workspace tabs, by title) in each.
    MODES = (
        ("Design", ("Designer", "AI Design")),
        ("Simulate", ("Simulate",)),
        ("Code", ("Code",)),
        ("Deploy", ("Deploy",)),
    )

    def _mode_of_tab(self, index: int) -> int:
        """The mode a workspace tab belongs to, or -1 for one in no mode."""
        title = self._right_tabs.tabText(index)
        for mode, (_name, views) in enumerate(self.MODES):
            if title in views:
                return mode
        return -1

    def _on_mode_changed(self, mode: int) -> None:
        """A mode was picked: show its views, landing on the one last used."""
        if not 0 <= mode < len(self.MODES):
            return
        self._apply_mode_views(mode)
        if self._mode_of_tab(self._right_tabs.currentIndex()) == mode:
            return
        target = self._mode_last.get(mode)
        if target is None:
            views = self.MODES[mode][1]
            target = next((i for i in range(self._right_tabs.count())
                           if self._right_tabs.tabText(i) == views[0]), None)
        if target is not None:
            self._right_tabs.setCurrentIndex(target)

    def _sync_mode_to_tab(self, index: int) -> None:
        """A view was shown (by the user or by code, e.g. "Open in Designer"):
        follow it with the mode switch."""
        mode = self._mode_of_tab(index)
        if mode < 0:
            return
        self._mode_last[mode] = index
        if self.mode_nav.currentIndex() != mode:
            self.mode_nav.blockSignals(True)
            self.mode_nav.setCurrentIndex(mode)
            self.mode_nav.blockSignals(False)
        self._apply_mode_views(mode)

    def _apply_mode_views(self, mode: int) -> None:
        """view_nav holds the mode's views, the shown one selected; a mode
        with one view hides it."""
        views = self.MODES[mode][1]
        tabs = [i for i in range(self._right_tabs.count()) if self._right_tabs.tabText(i) in views]
        current = self._right_tabs.currentIndex()
        self.view_nav.blockSignals(True)
        if tabs != self._view_tabs:
            while self.view_nav.count():
                self.view_nav.removeTab(0)
            for index in tabs:
                self.view_nav.addTab(self._right_tabs.tabText(index))
                self.view_nav.setTabIcon(self.view_nav.count() - 1, self.primary_nav.tabIcon(index))
            self._view_tabs = tabs
        if current in tabs:
            self.view_nav.setCurrentIndex(tabs.index(current))
        self.view_nav.blockSignals(False)
        self.view_nav.setVisible(len(tabs) > 1)

    def _on_view_picked(self, position: int) -> None:
        if 0 <= position < len(self._view_tabs):
            self._right_tabs.setCurrentIndex(self._view_tabs[position])

    def _toggle_device_popover(self) -> None:
        """The device chip opens the connection controls under itself."""
        if self._device_popover.isVisible():
            self._device_popover.hide()
            return
        self._device_popover.adjustSize()
        anchor = self.btn_device.mapToGlobal(self.btn_device.rect().bottomRight())
        self._device_popover.move(anchor.x() - self._device_popover.width(), anchor.y() + 6)
        self._device_popover.show()
        self.inp_host.setFocus()

    def _find_panels(self):
        """Scan the local network and fill the target field from a panel's
        hello. Chooses the first responder when several answer.

        A panel answers the discovery datagram with its host name, model and
        the daemon version it runs; the address it replies from is its real
        location, so the operator can connect straight away. When nothing
        answers (the common case on a quiet shop floor) the field is left
        untouched and the reason is logged.
        """
        from .discovery import discover
        self.log("Finding panels...")
        try:
            panels = discover(timeout=1.5)
        except Exception as error:
            self.log(f"Find panels could not run: {error}")
            return
        if not panels:
            self.log("No panels answered the discovery query.")
            return
        chosen = panels[0]
        self.inp_host.setText(chosen.get("ip", ""))
        host = chosen.get("host", "")
        model = chosen.get("model", "")
        hwd = chosen.get("hwd", "")
        what = ", ".join(part for part in (host, model, hwd) if part)
        self.log(f"Found panel: {what or chosen['ip']}. Login below, then Test Connection.")

    def _on_link_watch_down(self):
        """The link the chip was showing as up has dropped: say so on the chip
        and the status bar, without changing what the Connect button does."""
        if getattr(self, "_link_state", "idle") in ("connecting", "connected"):
            self._was_connected = getattr(self, "_link_state", "idle") == "connected"
            self._link_state = "linkdown"
            self._sync_link_chrome()

    def _on_link_watch_up(self):
        """The link came back after a drop; the next Test Connection re-establishes
        it cleanly, so clear the "down" marker the drop set."""
        if getattr(self, "_link_state", "idle") == "linkdown":
            self._link_state = "connected" if getattr(self, "_was_connected", False) else "idle"
            self._sync_link_chrome()

    def _sync_link_chrome(self, down: bool = False) -> None:
        """The device chip and the status bar follow the link, the target and
        the open application.

        Args:
            down: when true, the chip is marked "Link down" even though the
                connect button still believes it is up -- the watcher found the
                panel gone while Test Connection had it as connected.
        """
        if not hasattr(self, "btn_device") or not hasattr(self, "lbl_status_link"):
            return
        state = getattr(self, "_link_state", "idle")
        if down:
            state = "linkdown"
        host = self.inp_host.text().strip() or "No target"
        words = {"connected": "Connected", "connecting": "Connecting",
                 "fault": "Connection fault",
                 "linkdown": "Link down"}.get(state, "Not connected")
        marker = "●" if state != "linkdown" else "○"
        resolution = ""
        if hasattr(self, "device_panel"):
            try:
                resolution = self.device_panel.resolution_text()
            except Exception:
                resolution = ""
        self.btn_device.setText(f"{marker}  {host}")
        self.btn_device.setToolTip(f"{words} · {host}" + (f" · {resolution}" if resolution else "")
                                    + "\nClick to connect or change the target")
        self.lbl_status_link.setText(f"{marker}  {words} · {host}")
        bundle = getattr(self, "bundle_dir", "") or ""
        app_name = os.path.basename(bundle.rstrip("/\\")) if bundle else ""
        self.lbl_status_app.setText(app_name or "No application open")
        if hasattr(self, "btn_project"):
            self.btn_project.setText(app_name or "Project")
        self.lbl_status_display.setText(resolution)
        for widget in (self.btn_device, self.lbl_status_link):
            widget.setProperty("linkState", state)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _style_footer(self):
        """
        Applies the muted footer styling.

        Done in code rather than the global stylesheet because the footer must
        follow the light/dark toggle, and the two generated stylesheets do not
        know about these two object names.
        """
        muted = "#94a3b8" if self.theme == "dark" else "#64748b"
        for widget in (self.lbl_footer, self.lbl_version):
            widget.setStyleSheet(f"color: {muted}; font-size: 12px;")

        if hasattr(self, "lbl_connection"):
            self.lbl_connection.style().unpolish(self.lbl_connection)
            self.lbl_connection.style().polish(self.lbl_connection)

    def _add_profile_value(self, layout, label, key, initial):
        """Add one selectable text value to a memory-profile form.

        Args:
            layout: Form layout receiving the new row.
            label: User-facing row label.
            key: Machine-readable profile field name.
            initial: Text shown before the first remote refresh.

        Side effects: creates and stores a QLabel in ``_profile_values``.
        """
        value = QLabel(initial)
        value.setWordWrap(True)
        value.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._profile_values[key] = value
        layout.addRow(label, value)

    def _add_profile_bar(self, layout, label, key):
        """Add one shadcn-styled horizontal capacity bar to the profile tab.

        Args:
            layout: Vertical layout receiving the label and progress bar.
            label: User-facing resource name.
            key: Machine-readable profile field represented by this bar.

        Side effects: creates and stores a QProgressBar in ``_profile_bars``.
        """
        # The measurement is stated beside the resource name, not painted
        # inside the bar. A bar is two-toned by definition -- filled chunk on
        # an empty track -- and no single text colour reads on both: dark text
        # vanished into a full chunk in light mode, light text vanished into
        # the empty track. Outside the bar it is legible at any percentage in
        # either theme, and the bar is left to do the one thing a bar is for.
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 2)
        header.addWidget(QLabel(label))
        header.addStretch()
        value = QLabel("Not queried")
        value.setObjectName("profileBarValue")
        value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._profile_bar_values[key] = value
        header.addWidget(value)
        layout.addLayout(header)

        bar = QProgressBar()
        bar.setObjectName("profileCapacityBar")
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setTextVisible(False)
        self._profile_bars[key] = bar
        layout.addWidget(bar)

    def on_panel_size_changed(self, index):
        """
        Applies the selected panel geometry to the preview.

        Args:
            index: row in cmb_panel. The connected-target row uses geometry
                detected over SSH; Custom falls back to the manifest screen.
        """
        if 0 <= index < len(PANEL_PRESETS):
            _label, inches, width, height = PANEL_PRESETS[index]
        elif index == self._detected_panel_index and self.detected_resolution:
            width, height = self.detected_resolution
            inches = 0.0
        else:
            screen = (self.current_manifest or {}).get("screen", {})
            width = int(screen.get("width", 1280))
            height = int(screen.get("height", 800))
            # A manifest states a resolution but not the glass it runs on, so
            # the diagonal from whichever preset was last chosen is kept.
            inches = 0.0
        self.device_panel.set_target_resolution(width, height, inches)
        self.lbl_resolution.setText(self.device_panel.resolution_text())

    def _record_detected_resolution(self, line):
        """Apply a display resolution marker emitted by the connected SOM.

        Args:
            line: One remote output line. Lines that do not contain a valid
                HMI_DISPLAY marker are ignored.

        Side effects: updates the target readout, picker, preview, and console.
        """
        resolution = parse_display_resolution(line)
        if resolution is None:
            return

        width, height = resolution
        # Remembered across runs. Without this the Studio opened on its default
        # 10.1" 1280x800 every time and only learned the truth when Connect was
        # pressed -- so a 1024x768 panel was designed for, previewed and judged
        # at 16:10 until then, and the difference was read as the panel being
        # wrong rather than the Studio guessing.
        self.settings.setValue("panel_width", width)
        self.settings.setValue("panel_height", height)
        self._apply_detected_resolution(width, height, live=True)
        self.log(f"Connected SOM display detected: {width} x {height} px")

    def _refresh_readiness(self) -> None:
        """Observational refresh of the Readiness section.

        Calls ``audit_readiness`` with the current state and updates the
        four row labels and the overall summary.  This method never changes
        deployment behaviour: it does not touch ``btn_deploy`` or any
        deployment control.
        """
        connected = getattr(self, "_link_state", "unknown") == "connected"
        items = audit_readiness(
            bundle_valid=getattr(self, "_bundle_is_valid", False),
            manifest=getattr(self, "current_manifest", None),
            connected=connected,
            detected_resolution=self.detected_resolution,
            project=getattr(getattr(self, "designer_workspace", None), "project", None),
        )
        severity_colors = {
            "ready": "#22c55e",
            "warning": "#f59e0b",
            "error": "#ef4444",
            "info": "#a1a1aa",
        }
        labels = getattr(self, "_readiness_labels", None)
        if labels is None:
            return
        marks = getattr(self, "_readiness_marks", {})
        glyphs = {"ready": "✓", "warning": "!", "error": "×", "info": "•"}
        for item in items:
            lbl = labels.get(item.name)
            if lbl is not None:
                color = severity_colors.get(item.severity, "#a1a1aa")
                lbl.setText(f"{item.name}: {item.detail}")
                mark = marks.get(item.name)
                if mark is not None:
                    # A checklist: the mark carries the colour, the words
                    # stay readable in the body colour.
                    mark.setText(glyphs.get(item.severity, "•"))
                    mark.setProperty("severity", item.severity)
                    mark.setStyleSheet(f"color: {color}; font-weight: 700;")
                    lbl.setStyleSheet("")
                else:
                    lbl.setStyleSheet(f"color: {color};")
            else:
                lbl = self._readiness_labels.get(item.name, QLabel(item.detail))
                self._readiness_labels[item.name] = lbl

        # Overall summary: count severities.
        counts = {"ready": 0, "warning": 0, "error": 0, "info": 0}
        for item in items:
            counts[item.severity] = counts.get(item.severity, 0) + 1
        if counts["error"] > 0:
            summary_text = "Deployment blocked: fix errors before deploying."
            summary_color = "#ef4444"
        elif counts["warning"] > 0:
            summary_text = "Deployment possible but not all checks passed."
            summary_color = "#f59e0b"
        elif counts["ready"] == 4:
            summary_text = "All checks passed."
            summary_color = "#22c55e"
        else:
            summary_text = "Readiness: informational items present."
            summary_color = "#a1a1aa"
        self._readiness_summary.setText(summary_text)
        self._readiness_summary.setStyleSheet(f"color: {summary_color};")

    def _apply_detected_resolution(self, width, height, live):
        """Point the readout, the picker, the preview and the canvas at a panel.

        Args:
            width, height: the panel's pixel geometry.
            live: True when a probe just reported it, False when it is being
                restored from the last session -- which the labels say, because
                a remembered geometry presented as a live one is how the wrong
                board gets designed for.
        """
        display_text = f"{width} x {height} px"
        self.detected_resolution = (width, height)
        self.lbl_target_resolution.setText(
            display_text if live else f"{display_text} (last seen)")
        self.cmb_panel.setItemText(
            self._detected_panel_index,
            f"Connected target — {display_text}" if live
            else f"Last connected target — {display_text}",
        )
        # setCurrentIndex emits nothing when the row is already current, so a
        # reconnect to a panel of a different size would leave the preview on
        # the previous geometry. Apply it directly instead of relying on the
        # signal.
        self.cmb_panel.setCurrentIndex(self._detected_panel_index)
        self.on_panel_size_changed(self._detected_panel_index)
        # The designer draws against the same glass the preview emulates, so it
        # follows the detected geometry rather than the manifest's guess.
        if hasattr(self, "designer_workspace"):
            self.designer_workspace.apply_target_resolution(width, height)
        self._refresh_readiness()

    def _restore_detected_resolution(self):
        """Open on the geometry of the panel this Studio last spoke to."""
        try:
            width = int(self.settings.value("panel_width", 0) or 0)
            height = int(self.settings.value("panel_height", 0) or 0)
        except (TypeError, ValueError):
            return
        if width > 0 and height > 0:
            self._apply_detected_resolution(width, height, live=False)

    def _profile_number(self, key):
        """Return one non-negative integer field from the current SOM profile."""
        try:
            return max(0, int(self.memory_profile.get(key, "0")))
        except (TypeError, ValueError):
            return 0

    def _set_profile_bar(self, key, amount, total, text, pending=False):
        """Render one memory-profile bar relative to its relevant capacity.

        Args:
            key: Bar key registered by _add_profile_bar.
            amount: Numerator in KiB or bytes, depending on the bar.
            total: Matching denominator. Zero produces an unavailable bar.
            text: Human-readable measurement shown inside the bar.
            pending: True while the fields behind this bar are still in flight,
                which is reported as such rather than drawn as an empty bar.
        """
        bar = self._profile_bars[key]
        value = self._profile_bar_values[key]
        if pending:
            bar.setValue(0)
            value.setText(PROFILE_PENDING_TEXT)
            return
        if total <= 0:
            bar.setValue(0)
            value.setText(text)
            return
        percent = min(100, round(amount * 100 / total))
        bar.setValue(percent)
        value.setText(f"{text}  ({percent}%)")

    def _profile_pending(self, *keys):
        """True when any of these fields has not arrived from the SOM yet.

        A field that is still in flight is not a field worth zero. Rendering an
        absent measurement as "0 KiB" made a running refresh look like a
        finished one that had found an empty board.
        """
        return any(key not in self.memory_profile for key in keys)

    def _render_memory_profile(self):
        """Render all visible profile cards and capacity bars from stored fields."""
        root_kb = self._profile_number("ROOT_KB")
        used_kb = self._profile_number("USED_KB")
        free_kb = self._profile_number("FREE_KB")
        releases_kb = self._profile_number("RELEASES_KB")
        app_kb = self._profile_number("APP_KB")
        compressed_bytes = self._profile_number("COMPRESSED_BYTES")
        system_kb = max(0, used_kb - releases_kb)

        pending = PROFILE_PENDING_TEXT

        self._profile_values["RELEASE"].setText(
            pending if self._profile_pending("RELEASE")
            else self.memory_profile["RELEASE"]
        )
        self._profile_values["DEPLOY_PATH"].setText(
            pending if self._profile_pending("DEPLOY_PATH")
            else self.memory_profile["DEPLOY_PATH"]
        )
        self._profile_values["APP_KB"].setText(
            pending if self._profile_pending("APP_KB") else format_kib(app_kb)
        )

        compressed_pending = self._profile_pending("COMPRESSED_BYTES")
        compressed_text = pending if compressed_pending else format_bytes(compressed_bytes)
        card_text = compressed_text
        if not compressed_pending and compressed_bytes:
            card_text += " (recomputed from active release)"
        self._profile_values["COMPRESSED_BYTES"].setText(card_text)

        self._profile_values["RAM_AVAILABLE_KB"].setText(
            pending if self._profile_pending("RAM_AVAILABLE_KB")
            else format_kib(self._profile_number("RAM_AVAILABLE_KB"))
        )
        self._profile_values["ROOT_SUMMARY"].setText(
            pending if self._profile_pending("ROOT_KB", "FREE_KB")
            else f"{format_kib(root_kb)} total · {format_kib(free_kb)} free"
        )

        self._set_profile_bar(
            "ROOT_KB", root_kb, root_kb, format_kib(root_kb),
            pending=self._profile_pending("ROOT_KB"),
        )
        self._set_profile_bar(
            "SYSTEM_KB", system_kb, root_kb, f"{format_kib(system_kb)} used",
            pending=self._profile_pending("ROOT_KB", "USED_KB", "RELEASES_KB"),
        )
        self._set_profile_bar(
            "RELEASES_KB", releases_kb, root_kb, f"{format_kib(releases_kb)} retained",
            pending=self._profile_pending("ROOT_KB", "RELEASES_KB"),
        )
        self._set_profile_bar(
            "FREE_KB", free_kb, root_kb, format_kib(free_kb),
            pending=self._profile_pending("ROOT_KB", "FREE_KB"),
        )
        self._set_profile_bar(
            "COMPRESSED_BYTES",
            compressed_bytes,
            app_kb * 1024,
            compressed_text,
            pending=compressed_pending,
        )

    def _record_memory_profile_line(self, line):
        """Consume a streamed profile field from the SOM and refresh the tab.

        Args:
            line: One remote output line from MEMORY_PROFILE_COMMAND.

        Side effects: updates in-memory profile fields and the visible tab.
        """
        parsed = parse_memory_profile_line(line)
        if parsed is None:
            return
        key, value = parsed
        self.memory_profile[key] = value
        if key == "STAGE":
            self._profile_values["STATUS"].setText(value)
            return
        if key == "COMPRESSED_BYTES":
            # The stage banner belongs to the measurement that was running. It
            # is the last field the SOM sends, so its arrival -- not the SSH
            # process exiting some seconds later -- is what ends the stage. Left
            # to the exit code alone, "Calculating compressed package size…"
            # stayed on screen over a completed profile, and stayed there for
            # good whenever the command was cut short by its watchdog.
            self._profile_values["STATUS"].setText("Current SOM snapshot")
        self._render_memory_profile()

    def _on_tab_changed(self, _index: int) -> None:
        """Adapt the shell to the selected workspace and lazily profile."""
        # Designer owns a resolution-accurate bezel around its canvas. Hide
        # the separate runtime preview there so the editor gets the full
        # workspace; every operational tab retains the established preview.
        in_designer = self._right_tabs.currentWidget() is self.designer_workspace
        in_ai = self._right_tabs.currentWidget() in (self._ai_tab, self._code_tab)
        self._preview_panel_wrap.setVisible(not in_designer and not in_ai)
        if in_designer or in_ai:
            self.device_panel.suspend_preview()
        if self._right_tabs.currentWidget() is self._code_tab:
            self._code_tab.refresh()
        elif self.bundle_dir and self.device_panel.manifest is None:
            is_valid, _messages = validate_bundle(self.bundle_dir)
            if is_valid:
                with open(os.path.join(self.bundle_dir, "manifest.json"),
                          "r", encoding="utf-8") as handle:
                    self.device_panel.load_bundle(self.bundle_dir, json.load(handle))
        # Device health is measured when the Deploy view is first shown with
        # a panel to measure. It used to be its own tab, opened on purpose;
        # Deploy is also where code lands to show a live preview, and an SSH
        # measurement started then, with nothing connected, outlived the
        # window it reported to. Refresh still measures on demand.
        if (self._right_tabs.currentWidget() is self._profile_page and not self.memory_profile
                and getattr(self, "_link_state", "idle") == "connected"):
            self.refresh_memory_profile()

    def show_preview_tab(self) -> None:
        """Select a workspace where the bezel preview actually runs.

        The Studio opens on the Designer, which hides the runtime preview and
        suspends its renderers -- so anything that needs a live preview has to
        ask for a tab that shows one. The bezel capture is the case that
        matters: `device_panel.grab()` on the Designer tab returns an empty
        panel, which reads in CI as the application having failed to render.
        """
        hidden_preview = (self.designer_workspace, self._ai_tab, self._code_tab)
        for index in range(self._right_tabs.count()):
            if self._right_tabs.widget(index) not in hidden_preview:
                self._right_tabs.setCurrentIndex(index)
                return

    def _set_refresh_busy(self, busy: bool) -> None:
        """Show, and hold, the engaged state on the Refresh profile button.

        Args:
            busy: True from the click until the remote profile command exits.

        Qt does not re-evaluate a stylesheet when a property changes, so the
        unpolish/polish pair is what actually puts the new state on screen.
        """
        button = self.btn_refresh_profile
        button.setProperty("busy", "true" if busy else "false")
        button.setEnabled(not busy)
        button.setText("Refreshing…" if busy else "Refresh profile")
        button.style().unpolish(button)
        button.style().polish(button)
        self._refresh_beam.set_active(busy)

    def refresh_memory_profile(self):
        """Read the active release and capacity profile from the connected SOM.

        The SSH command runs off the UI thread, so recompressing a large active
        release cannot freeze the Studio window.
        """
        self.save_settings()
        self.memory_profile = {}
        # Clear the previous snapshot off the screen at the moment of the click.
        # Leaving the last run's numbers up until the first line arrives made a
        # refresh indistinguishable from nothing having happened.
        self._render_memory_profile()
        self._profile_values["STATUS"].setText("Refreshing from connected SOM…")
        self._set_refresh_busy(True)
        self.log("Refreshing current SOM memory profile...")
        cmd = build_ssh_cmd(
            self.inp_host.text().strip(),
            self.inp_user.text().strip(),
            self.ssh_port(),
            self.inp_key.text().strip(),
            MEMORY_PROFILE_COMMAND,
        )

        def on_finished(code):
            self._set_refresh_busy(False)
            if code == 0:
                self._profile_values["STATUS"].setText("Current SOM snapshot")
            else:
                self._profile_values["STATUS"].setText(
                    "Profile incomplete — see Console Output"
                )

        self.run_ssh_worker(
            cmd,
            "Memory Profile",
            callback=on_finished,
            timeout_s=MEMORY_PROFILE_TIMEOUT_S,
            line_hook=self._record_memory_profile_line,
        )

    def on_toggle_motion(self, enabled: bool) -> None:
        """The Animations switch: every ui.python.fx effect moves, or shows
        its still frame (and no effect timer runs)."""
        from ui.python import fx
        fx.set_animations_enabled(enabled)
        self.btn_motion.setToolTip("Animations: on (click to use still effects)" if enabled
                                   else "Animations: off (click to animate)")

    def on_toggle_theme(self):
        self.theme = "dark" if self.theme == "light" else "light"
        self._icon_names[self.btn_theme] = "sun" if self.theme == "dark" else "moon"
        self.apply_theme()
        self._style_footer()

        # Keep the preview in step with the chrome (CONTRACT 11.2). This must go
        # through the panel: a bare engine.evaluate("Theme.mode = ...") has no
        # QML imports in scope and fails silently.
        self.device_panel.set_preview_theme(self.theme)

    def on_open_bundle(self):
        dir_path = QFileDialog.getExistingDirectory(self, "Select App Bundle Directory", self.bundle_dir)
        if dir_path:
            self.load_bundle(dir_path)

    def on_new_app(self):
        dir_path = QFileDialog.getExistingDirectory(self, "Select Directory to Scaffold", "")
        if dir_path:
            target = os.path.join(dir_path, "new-app")
            try:
                create_bundle(target)
                self.load_bundle(target)
                QMessageBox.information(self, "Success", f"App scaffolded at {target}")
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to scaffold: {e}")

    def load_bundle(self, dir_path):
        # An existing Qt application will not have a manifest - it was never
        # written for this platform. Rather than refusing it, infer one and ask.
        # This is the difference between a tool that only accepts bundles it
        # produced and one that can adopt an app somebody already has.
        if not os.path.isfile(os.path.join(dir_path, "manifest.json")):
            proposed = detect_bundle(dir_path)
            if not proposed:
                self.val_label.setText(
                    "No manifest.json, and no entry point could be detected.\n"
                    "Expected one of: main.qml, Main.qml, app.qml, main.py, app.py."
                )
                self.val_label.setStyleSheet("color: #ef4444;")
                self.btn_deploy.setEnabled(False)
                self._bundle_is_valid = False
                self._refresh_readiness()
                return
            kind = "Qt Quick (QML)" if proposed["runtime"] == "qml" else "Python (Qt Widgets)"
            answer = QMessageBox.question(
                self,
                "Create manifest?",
                f"This folder has no manifest.json.\n\n"
                f"Detected a {kind} application with entry '{proposed['entry']}'.\n\n"
                f"Create a manifest.json so it can be deployed?\n"
                f"  name:    {proposed['name']}\n"
                f"  version: {proposed['version']}\n"
                f"  screen:  {proposed['screen']['width']}x{proposed['screen']['height']}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if answer != QMessageBox.Yes:
                self.val_label.setText("Import cancelled: no manifest.json.")
                self.val_label.setStyleSheet("color: #ef4444;")
                self.btn_deploy.setEnabled(False)
                self._bundle_is_valid = False
                self._refresh_readiness()
                return
            try:
                written = write_manifest(dir_path, proposed)
                self.log(f"Created {written}")
            except OSError as exc:
                QMessageBox.critical(self, "Error", f"Could not write manifest.json:\n{exc}")
                return

        is_valid, msgs = validate_bundle(dir_path)
        if is_valid:
            self.bundle_dir = dir_path
            self.settings.setValue("last_bundle", dir_path)
            self._sync_link_chrome()
            with open(os.path.join(dir_path, "manifest.json"), "r", encoding="utf-8") as f:
                manifest = json.load(f)

            # Manifests written before qt_binding existed do not say which Qt
            # binding the app needs. The panel can sniff it, but recording it
            # here means the deployed bundle states it outright and the two
            # sides cannot disagree.
            if manifest.get("runtime") == "python" and "qt_binding" not in manifest:
                manifest["qt_binding"] = detect_qt_binding(dir_path, manifest.get("entry", ""))
                if manifest["qt_binding"] == "pyside2" and manifest.get("qt", "").startswith(">=6"):
                    # Inferred by an importer that only knew about Qt6; leaving
                    # it would have the bundle advertise a Qt it cannot use.
                    manifest["qt"] = ">=5.15"
                try:
                    write_manifest(dir_path, manifest)
                    self.log(
                        f"Recorded qt_binding={manifest['qt_binding']} in manifest.json"
                    )
                except OSError as exc:
                    self.log(f"Could not update manifest.json: {exc}")

            # Remember it: the panel picker's "Custom" entry reads this, and the
            # caption strip reports the geometry the bundle actually declares.
            self.current_manifest = manifest
            screen = manifest.get("screen", {})
            if self.cmb_panel.currentIndex() >= len(PANEL_PRESETS):
                self.device_panel.set_target_resolution(
                    int(screen.get("width", 1280)), int(screen.get("height", 800))
                )
            self.lbl_resolution.setText(self.device_panel.resolution_text())

            runtime = manifest.get("runtime", "qml")
            if runtime == "edsui":
                kind = "Studio design"
            elif runtime == "qml":
                kind = "QML"
            else:
                # Name the binding: it decides which runtime the panel starts,
                # and it is the difference between the app rendering and dying
                # on its first import.
                kind = "Python / " + (
                    "PySide2 (Qt5)"
                    if manifest.get("qt_binding", "pyside6") == "pyside2"
                    else "PySide6 (Qt6)"
                )
            self.val_label.setText(
                f"Bundle Valid: {manifest.get('name')} v{manifest.get('version')}  [{kind}]"
            )
            self.val_label.setStyleSheet("color: #22c55e;")  # success
            self.btn_deploy.setEnabled(True)
            self.btn_live_preview.setEnabled(manifest.get("runtime", "qml") in ("qml", "edsui"))

            if self._right_tabs.currentWidget() in (self.designer_workspace, self._ai_tab):
                # Loading the last bundle happens after the initial tab-change
                # hook. Do not accidentally restart its hidden Quick renderer.
                self.device_panel.manifest = None
                self.device_panel.bundle_dir = dir_path
                self.device_panel.suspend_preview()
            elif self.device_panel.bundle_dir == dir_path:
                # Bundle already loaded — only refresh if manifest differs.
                self.device_panel.manifest = manifest
                self.device_panel.update_geometry()
            else:
                self.device_panel.load_bundle(dir_path, manifest)
            tags = manifest.get("tags_required", [])
            self.start_simulator(tags)

            # Bind the bundle's tags into Tag Lab so the user can inject signals
            # for any tag the app declares.
            self.taglab_panel.bind_tags(tags)
            self.designer_workspace.set_bundle(dir_path, manifest)
            # A bundle opened after Connect still targets the real panel: the
            # manifest's screen is only a default for an unknown display.
            if self.detected_resolution:
                self.designer_workspace.apply_target_resolution(*self.detected_resolution)
            self._bundle_is_valid = True
            self._refresh_readiness()
        else:
            err_text = "\n".join(msgs)
            self.val_label.setText(f"Validation Failed:\n{err_text}")
            self.val_label.setStyleSheet("color: #ef4444;")  # destructive
            self.btn_deploy.setEnabled(False)
            self._bundle_is_valid = False
            self._refresh_readiness()

    def _preview_designed_bundle(self, bundle_dir: str) -> None:
        """Reload generated QML through the established in-process preview,
        and run it in the live preview window so it can be operated."""
        self.load_bundle(bundle_dir)
        self.log("Designer preview loaded.")
        self.open_live_preview()

    def toggle_panel_mirror(self, on: bool):
        """Show the connected panel's own screen in the bezel, or stop.

        The runtime writes what it is displaying on SIGUSR1; the mirror
        signals, copies and paints that at a frame a second.
        """
        mirror = self.device_panel.mirror
        if not on:
            if mirror.is_running():
                mirror.stop()
                self.log("Panel mirror stopped.")
            return
        host = self.inp_host.text().strip()
        if not host:
            self.btn_mirror.setChecked(False)
            QMessageBox.information(self, "Mirror the panel",
                                    "Connect to a panel first.")
            return
        rate = int(self.mirror_combo.currentData() or 1)
        interval_ms = 1000 // max(rate, 1)
        self.log(f"Mirroring {host} at {rate} fps from the panel.")
        mirror.start(host, self.inp_user.text().strip(),
                      self.ssh_port(), self.inp_key.text().strip(),
                      interval_ms=interval_ms)

    def _sync_mirror_rate(self, on: bool):
        """Enable the rate only while the mirror is on, so it is not ignored."""
        self.mirror_combo.setEnabled(on)

    def _on_mirror_stopped(self):
        if self.btn_mirror.isChecked():
            self.btn_mirror.setChecked(False)

    def _on_mirror_failed(self, message: str):
        self.log(f"Panel mirror: {message}")

    def open_live_preview(self) -> None:
        """Run the loaded bundle in its own window on the Studio's tag engine.

        One window is kept and reloaded; closing it lets the next Preview
        open a fresh one. A python-runtime bundle has no QML to host, so the
        button stays disabled for it.
        """
        panel = self.device_panel
        bundle_dir = panel.bundle_dir or self.bundle_dir
        if not bundle_dir:
            return
        # With the Designer tab in front the bezel is suspended and holds no
        # manifest; the file on disk is the truth either way.
        manifest = panel.manifest
        if manifest is None:
            try:
                with open(os.path.join(bundle_dir, "manifest.json"), encoding="utf-8") as handle:
                    manifest = json.load(handle)
            except (OSError, ValueError) as exc:
                self.log(f"Live preview: cannot read manifest: {exc}")
                return
        if manifest.get("runtime", "qml") not in ("qml", "edsui"):
            self.log("Live preview: only QML and Studio bundles run in the live preview window.")
            return
        tag_engine = panel.ensure_tag_engine(manifest.get("tags_required", []))
        if self._live_preview is None:
            self._live_preview = LivePreviewWindow(self)
            self._live_preview.closed.connect(self._on_live_preview_closed)
            self._live_preview.problem.connect(lambda text: self.log(f"Live preview: {text}"))
        try:
            from hmi_loader.tagengine import expose_to_qml
        except ImportError:
            expose_to_qml = None
        self._live_preview.load(bundle_dir, manifest, tag_engine if expose_to_qml else None,
                                expose_to_qml or (lambda *_: None))
        self._live_preview.show()
        self._live_preview.raise_()
        self._live_preview.activateWindow()

    def _on_live_preview_closed(self) -> None:
        window, self._live_preview = self._live_preview, None
        if window is not None:
            window.deleteLater()

    def _deploy_designed_bundle(self, bundle_dir: str) -> None:
        """Generate first, then enter the existing validated deploy pipeline."""
        self.load_bundle(bundle_dir)
        if self.btn_deploy.isEnabled():
            self.on_deploy()

    def _stop_all_senders(self) -> None:
        """
        Stop simulator, relay, and Tag Lab sender.

        Enforces mutual exclusion: only one source may drive TagEngine at a time.
        Called before starting any new source.
        """
        if self.simulator:
            self.simulator.stop()
            self.simulator = None
        if self.relay:
            self.relay.stop()
            self.relay = None
        if self._panel_catalogue is not None:
            # The panel's tags leave with the link; the design's own stay.
            self._panel_catalogue = None
            workspace = getattr(self, "designer_workspace", None)
            if workspace is not None:
                workspace.bindings.set_tags(workspace.project.required_tags())
                if hasattr(workspace, "actions"):
                    workspace.actions.set_tags(workspace.bindings.tags)
        self._shutdown_cmd_sink()
        if self.taglab_sender:
            self.taglab_sender.stop()
            self.taglab_sender = None
        if hasattr(self, "taglab_panel"):
            self.taglab_panel.set_sending(False)

    def tag_rx_port(self) -> int:
        """The port the preview's tag engine is actually listening on.

        Not always 5001: a stale process holding it makes the engine fall back
        to an ephemeral port, and a sender still aimed at 5001 would deliver
        every frame to nobody. Falls back to the documented port when there is
        no engine yet, which is the right guess for the first bundle.
        """
        engine = getattr(self.device_panel, "tag_engine", None)
        port = getattr(engine, "rx_port", 0) if engine is not None else 0
        return int(port) or 5001

    def start_simulator(self, expected_tags):
        self._stop_all_senders()
        self.simulator = TelemetrySimulator(
            expected_tags, self, udp_port=self.tag_rx_port()
        )
        self.simulator.error.connect(self.log)
        self.simulator.start()

    def start_relay(self):
        self._stop_all_senders()

        host = self.inp_host.text().strip()
        user = self.inp_user.text().strip()
        key = self.inp_key.text().strip()
        self.relay = TelemetryRelay(
            host, user, self.ssh_port(), key, self, udp_port=self.tag_rx_port()
        )
        self.relay.error.connect(self.log)
        self.relay.catalogueReceived.connect(self._on_catalogue)
        self.relay.start()

    # ------------------------------------------------------------------
    # Tag Lab sender lifecycle (mutual exclusion enforced here)
    # ------------------------------------------------------------------

    def _on_taglab_start(self) -> None:
        """Slot: TagLabPanel requested start.  Enforce mutual exclusion."""
        self._stop_all_senders()
        model = self.taglab_panel.model()
        self.taglab_sender = TagLabSender(
            model, parent=self, port=self.tag_rx_port()
        )
        self.taglab_sender.error.connect(self.log)
        self.taglab_sender.start()
        self.taglab_panel.set_sending(True)
        # Offline, Tag Lab is the daemon: it answers the preview's commands
        # on the daemon's port so a button in the bezel changes a tag here.
        self._init_cmd_sink(model)

    def _on_taglab_stop(self) -> None:
        """Slot: TagLabPanel requested stop."""
        self._shutdown_cmd_sink()
        if self.taglab_sender:
            self.taglab_sender.stop()
            self.taglab_sender = None
        self.taglab_panel.set_sending(False)
        # Resume the offline simulator using the last known tags so the
        # preview does not go dark after Tag Lab is stopped.
        tags = (self.current_manifest or {}).get("tags_required", [])
        if tags:
            self.start_simulator(tags)

    # ------------------------------------------------------------------
    # CommandSink lifecycle (Phase B)
    # ------------------------------------------------------------------

    def _init_cmd_sink(self, model) -> None:
        """Answer daemon commands from the preview with the Tag Lab model."""
        if self._cmd_sink is not None:
            return
        from .taglab import CommandSink

        self._cmd_sink = CommandSink(model, parent=self)
        if not self._cmd_sink.online:
            self.log("Tag Lab: port 5000 is held by another process (a local "
                     "hmi-hwd?); commands from the preview will go there instead.")
        # Wire the sink to the Tag Lab panel for command logging
        self.taglab_panel.sink = self._cmd_sink
        # Start a QTimer to poll for incoming datagrams
        if not getattr(self, "_cmd_poll_timer", None):
            self._cmd_poll_timer = QTimer(self)
            self._cmd_poll_timer.setInterval(50)  # 50 ms polling
            self._cmd_poll_timer.timeout.connect(self._process_cmds)
        self._cmd_poll_timer.start()

    def _shutdown_cmd_sink(self) -> None:
        """Release the CommandSink port and stop polling."""
        if self._cmd_poll_timer is not None:
            self._cmd_poll_timer.stop()
            self._cmd_poll_timer = None
        if self._cmd_sink is not None:
            self._cmd_sink.release()
            self._cmd_sink = None
            self.taglab_panel.sink = None

    def _process_cmds(self) -> None:
        """Poll the CommandSink for pending datagrams and log them."""
        self.taglab_panel.process_commands()

    # ------------------------------------------------------------------
    # Tag catalogue from the panel
    # ------------------------------------------------------------------

    def _on_catalogue(self, tags) -> None:
        """Offer the daemon's real tags in the Designer's binding inspector.

        Merged with the design's own tags, so nothing already bound
        disappears from the list; the project-only list returns when the
        relay stops (see _stop_all_senders).
        """
        workspace = getattr(self, "designer_workspace", None)
        if workspace is None:
            return
        self._panel_catalogue = list(tags)
        merged = sorted(set(workspace.project.required_tags()) | set(tags))
        workspace.bindings.set_tags(merged)
        if hasattr(workspace, "actions"):
            workspace.actions.set_tags(merged)
        self.log(f"Panel tag catalogue: {len(tags)} tag(s) offered in the Designer.")

    # ------------------------------------------------------------------
    # Deployment progress
    # ------------------------------------------------------------------

    def _progress_begin(self) -> None:
        """Shows the bar at zero, in its neutral colour, for a new deploy."""
        self._deploy_beam.set_active(True)
        self.progress.setVisible(True)
        self.progress.setRange(0, 100)
        self.progress.setFormat("%p%")
        self.progress.setStyleSheet("")
        self.progress.setValue(0)
        self.lbl_stage.setVisible(True)
        self.lbl_stage.setStyleSheet("color: #a1a1aa;")
        self.lbl_stage.setText("Preparing...")
        self._deploy_failed = False
        if hasattr(self, "deploy_steps"):
            self.deploy_steps.reset()
            self.deploy_steps.advance_to(0, "Preparing...")

    def _progress_busy(self, stage: str) -> None:
        """
        Puts the bar in its indeterminate state for work of unknown length.

        Args:
            stage: caption shown under the bar.

        Packaging cannot report a percentage -- the cost is dominated by files
        the packer has not looked at yet -- but it can report that it is
        running. A bar sweeping under a stage line is the difference between a
        tool that is working and a window that has stopped answering.
        """
        self.progress.setRange(0, 0)
        self.progress.setFormat("")
        self.lbl_stage.setText(stage)
        if hasattr(self, "deploy_steps"):
            # Checking imports and the panel's packages is validation;
            # building the archive is packaging.
            self.deploy_steps.advance_to(1 if "Packag" in stage else 0, stage)

    def _progress_cancel(self, reason: str) -> None:
        """
        Stand the bar down without calling it a failure.

        Args:
            reason: caption shown under the bar.

        A deploy the operator called off is not a fault, and painting it red
        would teach them to ignore red.
        """
        self._deploy_beam.set_active(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setFormat("%p%")
        self.progress.setStyleSheet("")
        self.lbl_stage.setStyleSheet("color: #a1a1aa;")
        self.lbl_stage.setText(reason)
        if hasattr(self, "deploy_steps"):
            self.deploy_steps.reset(reason)

    def _progress_set(self, percent: int, stage: str = "") -> None:
        """
        Moves the bar forward.

        Args:
            percent: absolute value, 0-100.
            stage: caption shown under the bar; blank leaves it unchanged.

        Never moves backwards, and never overwrites a failure: once a deploy
        has failed the bar must keep saying so until the next attempt.
        """
        if self._deploy_failed:
            return
        if self.progress.maximum() == 0:
            # Leaving the indeterminate state: a real percentage has arrived.
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
        self.progress.setValue(max(self.progress.value(), int(percent)))
        if stage:
            self.lbl_stage.setText(stage)
        if hasattr(self, "deploy_steps"):
            if percent >= PROGRESS_INSTALL_START:
                self.deploy_steps.advance_to(3, stage)
            elif percent >= PROGRESS_UPLOAD_START:
                self.deploy_steps.advance_to(2, stage)
            elif percent >= PROGRESS_PACKAGED:
                self.deploy_steps.set_state(0, "done")
                self.deploy_steps.set_state(1, "done", stage)

    def _progress_fail(self, reason: str) -> None:
        """
        Marks the deployment failed: red bar, the reason kept on screen.

        A failed deploy that merely stops leaves the operator reading a
        half-filled bar and guessing. The panel itself is safe either way --
        the installer rolls back on its own -- but the tool still has to say
        plainly that this attempt did not land.
        """
        self._deploy_beam.set_active(False)
        self._deploy_failed = True
        self.progress.setVisible(True)
        if self.progress.maximum() == 0:
            # A failure during an indeterminate stage: stop the sweep, and fill
            # the bar so the red says plainly that this attempt is over.
            self.progress.setRange(0, 100)
            self.progress.setValue(100)
        self.progress.setFormat("Failed")
        self.progress.setStyleSheet(
            "QProgressBar::chunk { background-color: #ef4444; }"
        )
        self.lbl_stage.setVisible(True)
        self.lbl_stage.setStyleSheet("color: #ef4444;")
        self.lbl_stage.setText(reason)
        if hasattr(self, "deploy_steps"):
            self.deploy_steps.fail_current(reason)
        self.log(f"DEPLOY FAILED: {reason}")
        self.device_panel.set_led_state(3)

    HOST_KEY_MISMATCH = ("Host key verification failed", "REMOTE HOST IDENTIFICATION HAS CHANGED")

    def _record_transport_line(self, line: str) -> None:
        """Remember the last thing an SSH/SCP step said, for failure messages."""
        text = line.strip()
        if text:
            self._last_transport_line = text
            if any(marker in text for marker in self.HOST_KEY_MISMATCH):
                self._host_key_mismatch = True

    def _transport_failure(self, what: str, code: int) -> str:
        """
        Describe a failed SSH/SCP step by what actually went wrong.

        Args:
            what: the step, named for a sentence ("the bundle upload").
            code: its exit code; -1 is this tool's watchdog, not the panel's.

        Returns:
            A sentence for the progress bar and the console.

        ssh reports its own failures as 255, and the remote command never ran
        at all in that case -- an unreachable panel, a refused key, or a panel
        already holding its 64 SSH sessions all arrive that way. Blaming those
        on whatever the step was trying to do sent people looking at the panel
        filesystem for a problem that was never there.
        """
        detail = self._last_transport_line
        if code == -1:
            return (
                f"The panel stopped responding during {what}"
                + (f": {detail}" if detail else ".")
            )
        if code == 255:
            return (
                "Could not reach the panel over SSH: "
                + (detail or "ssh exited 255 without saying why")
            )
        return (
            f"{what.capitalize()} failed on the panel (exit {code})"
            + (f": {detail}" if detail else ".")
        )

    def _progress_succeed(self) -> None:
        """Marks the deployment complete: full green bar."""
        self.progress.setValue(100)
        self.progress.setFormat("Deployed")
        self.progress.setStyleSheet(
            "QProgressBar::chunk { background-color: #22c55e; }"
        )
        self.lbl_stage.setStyleSheet("color: #22c55e;")
        self.lbl_stage.setText("Running on the panel, and set as the boot default.")
        if hasattr(self, "deploy_steps"):
            self.deploy_steps.finish("Running, and the boot default")

    def _on_install_line(self, line: str) -> None:
        """
        Advances the bar from the installer's machine-readable STEP output.

        The installer prints `STEP <tag> <ok|fail> [detail]` for every stage it
        completes (CONTRACT section 6), which is a far better progress source
        than a timer: it reports what the panel has actually done. A `fail`
        marks the deployment failed and names the step.
        """
        if not line.startswith("STEP "):
            return
        parts = line.split(None, 3)
        if len(parts) < 3:
            return
        tag, status = parts[1], parts[2]
        detail = parts[3] if len(parts) > 3 else ""

        self._last_install_step = INSTALL_STEP_LABEL.get(tag, tag)
        if status == "fail":
            self._progress_fail(
                f"{INSTALL_STEP_LABEL.get(tag, tag)} failed: {detail}".strip()
            )
            return
        if tag in INSTALL_STEP_PROGRESS:
            self._progress_set(INSTALL_STEP_PROGRESS[tag],
                               INSTALL_STEP_LABEL.get(tag, tag))

    def log(self, text):
        """Append one console line with a semantic transport colour."""
        message = str(text)
        lowered = message.lower()
        if any(token in lowered for token in (
            "error", "failed", "failure", "denied", "traceback", "fault",
        )):
            colour = "#f31260"  # error / failed operation
        elif any(token in lowered for token in (
            "warning", "warn", "incomplete", "could not", "timeout",
        )):
            colour = "#f5a524"  # warning / incomplete result
        elif any(token in lowered for token in (
            "success", "complete", "ready", "ssh ok", "exited with 0",
            "landed",
        )):
            colour = "#17c964"  # completed / healthy result
        else:
            colour = "#a1a1aa"  # ordinary transport information

        cursor = self.console.textCursor()
        cursor.movePosition(QTextCursor.End)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(colour))
        cursor.setCharFormat(fmt)
        cursor.insertText(message + "\n")
        # scroll to bottom
        vbar = self.console.verticalScrollBar()
        vbar.setValue(vbar.maximum())

    def ssh_port(self) -> int:
        """Return the SSH port to use, falling back to 22.

        Returns:
            The port from the connection form, or 22 when the field is empty
            or not a number.

        Every call site used to pass a literal 22 even though build_ssh_cmd
        takes a port and the host CLI exposes -P, so a panel reachable only on
        a non-standard port could not be deployed to from this tool at all.
        """
        raw = self.inp_port.text().strip()
        if not raw.isdigit():
            return 22
        port = int(raw)
        return port if 1 <= port <= 65535 else 22

    def save_settings(self):
        self.settings.setValue("host", self.inp_host.text().strip())
        self.settings.setValue("user", self.inp_user.text().strip())
        self.settings.setValue("port", self.ssh_port())
        self.settings.setValue("key", self.inp_key.text().strip())

    def on_test_conn(self):
        self.save_settings()
        self.log("Testing connection...")
        self.device_panel.set_led_state(2)  # deploying (amber)
        self._set_link_state("connecting")
        # The geometry on screen belongs to the previous panel until this
        # attempt reports one of its own. Saying so beats showing a resolution
        # that may belong to a board no longer on the other end of the cable.
        self.lbl_target_resolution.setText("Probing the connected display...")
        cmd = build_ssh_cmd(
            self.inp_host.text().strip(),
            self.inp_user.text().strip(),
            self.ssh_port(),
            self.inp_key.text().strip(),
            # Status already reports the active release and GUI readiness. Keep
            # this connection survey short; disk details live in Memory Profile.
            "echo 'SSH OK'; hmi-install status; " + DISPLAY_PROBE_COMMAND
        )

        def on_test_finished(code):
            # Only when the operator is looking at the profile. Measuring the
            # compressed size of a release means re-compressing it, which on
            # this hardware is a minute of one core at 100% for a 300 MB app --
            # long enough that the next Test Connection times out behind it.
            # Nobody asked for that by pressing Connect.
            if code == 0 and self._right_tabs.currentWidget() is self._profile_page:
                self.refresh_memory_profile()

        self.run_ssh_worker(
            cmd,
            "Test Connection",
            callback=on_test_finished,
            timeout_s=SSH_TEST_TIMEOUT_S,
            line_hook=self._record_detected_resolution,
        )

    def run_upload_worker(self, cmd, local_path, total_bytes, desc, callback=None,
                          timeout_s=DEFAULT_SSH_TIMEOUT_S):
        """
        Streams a file to the panel, driving the progress bar from bytes sent.

        Args:
            cmd: argv that consumes the file on stdin (build_upload_cmd).
            local_path: the file to send.
            total_bytes: its size, for the percentage.
            desc: label used in the console.
            callback: called with the exit code on completion.
            timeout_s: watchdog for the whole transfer.

        Side effects: same worker-lifetime handling as run_ssh_worker.
        """
        self.btn_deploy.setEnabled(False)
        started = time.monotonic()
        worker = UploadWorker(cmd, local_path, timeout_s=timeout_s, parent=self)
        self._ssh_workers.append(worker)
        self._last_transport_line = ""
        self._host_key_mismatch = False
        worker.outputLine.connect(self.log)
        worker.outputLine.connect(self._record_transport_line)
        worker.error.connect(self._record_transport_line)

        span = PROGRESS_UPLOAD_END - PROGRESS_UPLOAD_START

        def on_progress(sent, total):
            if not total:
                return
            fraction = sent / total
            self._progress_set(
                PROGRESS_UPLOAD_START + fraction * span,
                f"Uploading {sent / (1024 * 1024):.1f} / "
                f"{total / (1024 * 1024):.1f} MB "
                f"({sent / max(time.monotonic() - started, 1e-6) / 1024:.0f} KB/s)",
            )

        worker.progress.connect(on_progress)

        def on_finished(code):
            elapsed = time.monotonic() - started
            self.log(f"{desc} exited with {code} ({elapsed:.0f}s)")
            if code != 0:
                self.device_panel.set_led_state(3)
            self.btn_deploy.setEnabled(self.bundle_dir is not None)
            worker.wait(2000)
            if worker in self._ssh_workers:
                self._ssh_workers.remove(worker)
            if callback:
                callback(code)

        worker.finished.connect(on_finished)
        worker.error.connect(self.log)
        worker.start()

    def run_ssh_worker(self, cmd, desc, callback=None, timeout_s=DEFAULT_SSH_TIMEOUT_S,
                       heartbeat_s=0, line_hook=None):
        """
        Runs one SSH/SCP command off the UI thread and reports its exit code.

        Args:
            cmd: the argv list to execute.
            desc: human label used in the console and in the LED logic.
            callback: called with the exit code once the command completes,
                after the console line has been written. A deploy is a chain of
                these, so a step that drops its callback silently ends the
                deployment -- see on_deploy.
            timeout_s: watchdog for this specific command. One value cannot fit
                every step: a mkdir answers instantly, an scp of a large bundle
                takes minutes, and `hmi-install install` deliberately blocks for
                up to GUI_READY_TIMEOUT (25 s) waiting for the panel to render.
            heartbeat_s: when non-zero, write a console line every this many
                seconds for as long as the command runs. scp prints its progress
                meter only to a terminal, so a multi-minute upload through a
                pipe produces no output at all until it finishes -- which reads
                as a hang, and has been reported as one. A step that says how
                long it has been running is the difference between "working"
                and "frozen".
            line_hook: called with every output line, in addition to the
                console. The install step uses it to drive the progress bar
                from the installer's own STEP output.

        Side effects: disables the deploy button for the duration, keeps the
        worker referenced until its thread has actually finished.
        """
        self.btn_deploy.setEnabled(False)
        started = time.monotonic()
        worker = SshWorker(cmd, timeout_s=timeout_s, parent=self)
        # Hold a strong reference for the lifetime of the thread. Overwriting a
        # single self.ssh_worker attribute -- which is what the chained deploy
        # does, four times in a row -- dropped the last reference to a QThread
        # that had emitted finished() but not yet returned from run(), and Qt
        # aborts the process when a running QThread is destroyed.
        self._ssh_workers.append(worker)
        self.ssh_worker = worker
        self._last_transport_line = ""
        worker.outputLine.connect(self.log)
        worker.outputLine.connect(self._record_transport_line)
        worker.error.connect(self._record_transport_line)
        if line_hook is not None:
            worker.outputLine.connect(line_hook)

        pulse = None
        if heartbeat_s > 0:
            pulse = QTimer(self)
            pulse.setInterval(heartbeat_s * 1000)
            pulse.timeout.connect(
                lambda: self.log(
                    f"  {desc}: {time.monotonic() - started:.0f}s elapsed"
                    f"{self._heartbeat_detail(desc)}..."
                )
            )
            pulse.start()

        def on_finished(code):
            if pulse is not None:
                pulse.stop()
            elapsed = time.monotonic() - started
            self.log(f"{desc} exited with {code} ({elapsed:.0f}s)")
            if code == 0:
                self.device_panel.set_led_state(1)  # Link up
                if desc == "Test Connection":
                    self._set_link_state("connected")
                if hasattr(self, "lbl_connection"):
                    self.lbl_connection.setText("●  LINK ESTABLISHED")
                    self.lbl_connection.setProperty("state", "connected")
                    self.lbl_connection.style().unpolish(self.lbl_connection)
                    self.lbl_connection.style().polish(self.lbl_connection)
                if desc == "Test Connection":
                    self.start_relay()
            else:
                self.device_panel.set_led_state(3)  # Fault
                if desc == "Test Connection":
                    self._set_link_state("fault")
                    if getattr(self, "_host_key_mismatch", False):
                        QTimer.singleShot(0, self._offer_to_forget_host_key)
                    # Nothing answered, so nothing reported a display. Leaving
                    # the previous panel's geometry up reads as a live value.
                    if self.detected_resolution is None:
                        self.lbl_target_resolution.setText("Not detected")
                    else:
                        width, height = self.detected_resolution
                        self.lbl_target_resolution.setText(
                            f"{width} x {height} px (last seen; not connected)"
                        )
                if hasattr(self, "lbl_connection"):
                    self.lbl_connection.setText("●  CONNECTION FAULT")
                    self.lbl_connection.setProperty("state", "fault")
                    self.lbl_connection.style().unpolish(self.lbl_connection)
                    self.lbl_connection.style().polish(self.lbl_connection)
            self.btn_deploy.setEnabled(self.bundle_dir is not None)
            # run() emits this as its last act, so the thread is at most
            # microseconds from returning; the bounded wait keeps the object
            # alive across that window without stalling the UI.
            worker.wait(2000)
            if worker in self._ssh_workers:
                self._ssh_workers.remove(worker)
            if callback:
                callback(code)

        worker.finished.connect(on_finished)
        worker.error.connect(self.log)
        worker.start()

    def _heartbeat_detail(self, desc: str) -> str:
        """
        Name what the panel last reported, so a long wait is not a blank one.

        Args:
            desc: the step label the worker was given.

        Returns:
            A clause for the heartbeat line, or "" when there is nothing to add.

        An install that takes two minutes on a loaded panel used to print
        nothing but a rising number, which reads as a hang -- especially once
        the application is visibly up on the panel and the tool still appears
        to be waiting for something.
        """
        if desc != "Install":
            return ""
        step = getattr(self, "_last_install_step", "")
        return f" (last step: {step})" if step else ""

    def _discard_packaging_dir(self, path: str = "") -> None:
        """Remove the temp directory holding a deployment's tarball.

        Args:
            path: the directory to remove. Defaults to the one this window
                currently records, which is only correct when the caller knows
                no newer deploy has started.

        Returns: nothing
        Side effects: deletes the directory tree, and forgets it if it is the
            one on record.
        Never raises: failing to tidy up must not fail or interrupt a deploy.

        Every deploy names the directory it created. A deploy step that
        finishes late -- an install whose watchdog fired minutes ago, say --
        used to delete whatever directory was on record at the moment it ran,
        which by then belonged to the deploy that replaced it: the tarball
        uploaded, and its checksum was gone before it could follow.
        """
        target = path or getattr(self, "_packaging_dir", None)
        if not target:
            return
        if getattr(self, "_packaging_dir", None) == target:
            self._packaging_dir = None
        try:
            import shutil
            shutil.rmtree(target, ignore_errors=True)
        except Exception:
            pass

    def on_deploy(self):
        """
        Packages the loaded bundle and installs it on the panel.

        Packaging runs on a worker thread; the rest is three SSH/SCP steps
        chained through completion callbacks: upload tarball (which creates the
        landing directory) -> scp checksum -> hmi-install install. Each step
        only starts once the previous one has exited 0, so a failure anywhere
        stops the deployment with the failing step named in the console.
        """
        from designer.ide.project_handoff import deployment_issues
        issues = deployment_issues(self.bundle_dir) if self.bundle_dir else ["Open a project first"]
        workspace = getattr(self, "designer_workspace", None)
        if workspace is not None and getattr(workspace, "_external_design_conflict", False):
            issues.append("Resolve the coding agent's external design changes before deploying.")
        if issues:
            self.log("Deployment blocked: " + "; ".join(issues))
            QMessageBox.warning(self, "Project not ready to deploy", "\n".join(issues))
            return
        self.save_settings()
        self.log(f"Deploying {self.bundle_dir}...")
        # _progress_begin() bumps the generation, so everything below belongs
        # to this attempt.
        self._progress_begin()
        # Nothing else disables the button until the first SSH step starts, and
        # the checks before it take seconds.
        self.btn_deploy.setEnabled(False)
        # A Qt application first makes sure the panel can run it at all (see
        # qt_deploy.py); that stage goes on to the dependency scan itself.
        if not self._start_qt_runtime_stage():
            self._start_dependency_scan()

    # ------------------------------------------------------------------
    # Dependency pre-flight
    # ------------------------------------------------------------------

    def _start_dependency_scan(self) -> None:
        """Read what the application imports, off the UI thread."""
        self._progress_busy("Reading the application's imports...")
        worker = DependencyWorker(self.bundle_dir, parent=self)
        self._dep_worker = worker
        worker.done.connect(self._on_deps_scanned)
        worker.failed.connect(self._on_dep_scan_failed)
        worker.start()

    def _release_dep_worker(self) -> None:
        """Let go of the scanning thread once it has reported."""
        worker = getattr(self, "_dep_worker", None)
        if worker is not None:
            worker.wait(2000)
            self._dep_worker = None

    def _qt_binding(self) -> str:
        """Return the binding this bundle runs under, defaulting to PySide6."""
        return (self.current_manifest or {}).get("qt_binding", "pyside6")

    def _on_dep_scan_failed(self, message: str) -> None:
        """A scan is a convenience; never let it stop a deploy that would work."""
        self._release_dep_worker()
        self.log(f"Could not read the application's imports: {message}")
        self._begin_packaging()

    def _on_deps_scanned(self, pairs) -> None:
        """Ask the panel whether it can import everything the bundle needs."""
        self._release_dep_worker()
        self._dependencies = [(str(m), str(d)) for m, d in pairs]
        if not self._dependencies:
            self.log("Dependencies: nothing beyond the standard library and Qt.")
            self._begin_packaging()
            return

        listed = ", ".join(
            module if module == distribution else f"{module} ({distribution})"
            for module, distribution in self._dependencies
        )
        self.log(f"Dependencies this app imports: {listed}")
        self._progress_busy("Checking dependencies on the panel...")
        self._deps_missing = []
        self.run_ssh_worker(
            build_ssh_cmd(
                self.inp_host.text().strip(), self.inp_user.text().strip(),
                self.ssh_port(), self.inp_key.text().strip(),
                build_dep_check_command(
                    [module for module, _ in self._dependencies], self._qt_binding()
                ),
            ),
            "Dependencies", self._on_deps_checked, timeout_s=SSH_TEST_TIMEOUT_S,
            line_hook=self._note_dep_line,
        )

    def _note_dep_line(self, line: str) -> None:
        """Collect the per-module verdicts from the panel's reply."""
        parts = line.split()
        if len(parts) == 3 and parts[0] == "DEP" and parts[2] == "missing":
            self._deps_missing.append(parts[1])

    def _on_deps_checked(self, code: int) -> None:
        """Decide what to do about anything the panel could not import."""
        if code != 0:
            # An unreachable panel will be reported again, in the same words,
            # by the upload; there is nothing useful to add here.
            self.log("Could not check the panel's packages; continuing anyway.")
            self._begin_packaging()
            return

        if not self._deps_missing:
            self.log("Dependencies: the panel has all of them.")
            self._begin_packaging()
            return

        wanted = [
            distribution
            for module, distribution in self._dependencies
            if module in self._deps_missing
        ]
        self.log(f"Dependencies missing on the panel: {', '.join(wanted)}")

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("Packages missing on the panel")
        box.setText(
            f"The panel cannot import {len(wanted)} package(s) this application "
            "needs:\n\n    " + "\n    ".join(wanted) + "\n\n"
            "Deployed as it is, the application will fail on its first import "
            "and the panel will roll back."
        )
        box.setInformativeText("Install them on the panel now?")
        install = box.addButton("Install and deploy", QMessageBox.AcceptRole)
        anyway = box.addButton("Deploy anyway", QMessageBox.DestructiveRole)
        box.addButton("Cancel", QMessageBox.RejectRole)
        box.setDefaultButton(install)
        box.exec()
        clicked = box.clickedButton()

        if clicked is anyway:
            self.log("Deploying without the missing packages, at your request.")
            self._begin_packaging()
            return
        if clicked is not install:
            self.log("Deployment cancelled.")
            self._progress_cancel("Cancelled -- packages missing on the panel.")
            self.btn_deploy.setEnabled(self.bundle_dir is not None)
            return

        self._pip_failed = []
        self._pip_done = 0
        self._pip_total = len(wanted)
        self.log(f"Installing on the panel: {', '.join(wanted)}")
        # The panel has no route to an index, so the wheels are fetched here
        # and installed there with pip --no-index (qt_deploy.py).
        self._start_offline_dep_install(wanted)

    def _note_pip_line(self, line: str) -> None:
        """Drive the stage line from pip's progress through the list."""
        text = line.strip()
        if text.startswith("PIP_START "):
            self._pip_done += 1
            name = text.split(None, 1)[1]
            self._progress_busy(
                f"Installing {name} ({self._pip_done} of {self._pip_total})..."
            )
        elif text.startswith("PIP_FAIL "):
            self._pip_failed.append(text.split(None, 1)[1])

    def _on_deps_installed(self, code: int) -> None:
        """Re-import packages after pip; installed does not mean loadable."""
        if code == 0 and not self._pip_failed:
            self.log("Package installation finished; verifying imports...")
            self._deps_missing = []
            self.run_ssh_worker(
                build_ssh_cmd(
                    self.inp_host.text().strip(), self.inp_user.text().strip(),
                    self.ssh_port(), self.inp_key.text().strip(),
                    build_dep_check_command(
                        [module for module, _ in self._dependencies], self._qt_binding()
                    ),
                ),
                "Verify packages", self._on_deps_rechecked,
                timeout_s=SSH_TEST_TIMEOUT_S, line_hook=self._note_dep_line,
            )
            return

        names = ", ".join(self._pip_failed) or "the packages"
        self._progress_fail(f"Could not install {names} on the panel.")
        self.log(
            "The console above has pip's own output. Deploying without them "
            "would only crash-loop and roll back."
        )
        self.btn_deploy.setEnabled(self.bundle_dir is not None)

    def _on_deps_rechecked(self, code: int) -> None:
        """Package only when every dependency imports after installation."""
        if code == 0 and not self._deps_missing:
            self.log(f"Installed and verified {self._pip_total} package(s) on the panel.")
            self._begin_packaging()
            return
        names = ", ".join(self._deps_missing) or "the installed packages"
        self._progress_fail(f"The panel still cannot import {names} after installation.")
        self.log(
            "Installation did not make the package importable. This usually means "
            "a native shared library required by the Python package is absent."
        )
        self.btn_deploy.setEnabled(self.bundle_dir is not None)

    def _begin_packaging(self) -> None:
        """Pack the bundle for upload, on a worker thread."""
        import tempfile

        try:
            out_dir = tempfile.mkdtemp(prefix="hmi-deploy-")
        except Exception as e:
            self._progress_fail(f"Could not start the deployment: {e}")
            self.btn_deploy.setEnabled(self.bundle_dir is not None)
            return


        # The previous deploy's tarball is discarded by the same worker rather
        # than here: it is up to 500 MB, and deleting it inline is one more
        # stall on the thread that has to keep the window alive. Every deploy
        # used to leave its tarball behind, and a working session is many
        # deploys.
        discard = getattr(self, "_packaging_dir", None) or ""
        self._packaging_dir = out_dir
        self._packaging_generation = self._deploy_generation

        self._package_started = time.monotonic()
        self._progress_busy("Packaging bundle...")
        self.log("Packaging bundle (large applications take a few seconds)...")
        self._package_pulse = QTimer(self)
        self._package_pulse.setInterval(1000)
        self._package_pulse.timeout.connect(self._on_package_tick)
        self._package_pulse.start()

        worker = PackageWorker(self.bundle_dir, out_dir, discard, parent=self)
        self._package_worker = worker
        worker.done.connect(self._on_packaged)
        worker.failed.connect(self._on_package_failed)
        worker.start()

    def _on_package_tick(self) -> None:
        """Keep the stage line counting, so a long pack still looks alive."""
        elapsed = time.monotonic() - self._package_started
        self.lbl_stage.setText(f"Packaging bundle... ({elapsed:.0f}s)")

    def _release_package_worker(self) -> None:
        """Stop the elapsed counter and let go of the packaging thread."""
        pulse = getattr(self, "_package_pulse", None)
        if pulse is not None:
            pulse.stop()
            self._package_pulse = None
        worker = getattr(self, "_package_worker", None)
        if worker is not None:
            # Emitted as run()'s last act, so the thread is microseconds from
            # returning; Qt aborts the process if it is destroyed still running.
            worker.wait(2000)
            self._package_worker = None

    def _on_packaged(self, tar_path: str, sha256_path: str) -> None:
        """Packaging succeeded: report the artefact and start the upload."""
        self._release_package_worker()
        if self._packaging_generation != self._deploy_generation:
            # A newer deploy owns the window; this tarball is nobody's.
            self._discard_packaging_dir(os.path.dirname(tar_path))
            return
        tar_size = os.path.getsize(tar_path)
        self.log(
            f"Packaged to {tar_path} ({tar_size / (1024 * 1024):.1f} MB) "
            f"in {time.monotonic() - self._package_started:.0f}s"
        )
        self._progress_set(
            PROGRESS_PACKAGED,
            f"Packaged {tar_size / (1024 * 1024):.1f} MB",
        )
        self._start_upload(tar_path, sha256_path, tar_size)

    def _on_package_failed(self, kind: str, message: str) -> None:
        """Packaging failed: say why, and leave nothing behind."""
        self._release_package_worker()
        if self._packaging_generation != self._deploy_generation:
            return
        self._discard_packaging_dir()
        if kind == "too-large":
            self._progress_fail("Bundle is too large for the panel.")
            self.log(message)
            QMessageBox.critical(self, "Bundle too large", message)
        else:
            self._progress_fail(f"Could not package the bundle: {message}")
        self.btn_deploy.setEnabled(self.bundle_dir is not None)

    def _start_upload(self, tar_path: str, sha256_path: str, tar_size: int) -> None:
        """
        Sends the packaged bundle to the panel and installs it.

        Args:
            tar_path: the packaged bundle.
            sha256_path: its checksum sidecar.
            tar_size: the tarball's size, for the timeout and the throughput
                line.
        """
        try:
            host = self.inp_host.text().strip()
            user = self.inp_user.text().strip()
            key = self.inp_key.text().strip()

            # This attempt's own state, captured rather than read back later:
            # by the time a step returns, the window may belong to a newer one.
            generation = self._deploy_generation
            packaging_dir = os.path.dirname(tar_path)

            def superseded() -> bool:
                """True once a later deploy has taken over the window."""
                return generation != self._deploy_generation

            # Upload allowance scaled to the payload. A slow panel link moving a
            # large bundle is normal, not a hang; a fixed short timeout would
            # kill the transfer partway and leave a truncated file in the tmpfs.
            scp_timeout = SCP_BASE_TIMEOUT_S + int(tar_size / SCP_MIN_BYTES_PER_S)

            # Step 1: upload the bundle. The upload command creates
            # /tmp/hmi_upload itself, so the transfer is the first thing that
            # touches the panel.
            from .ssh import build_scp_cmd
            tar_name = os.path.basename(tar_path)

            def on_upload(code):
                if superseded():
                    return
                if code != 0:
                    self._discard_packaging_dir(packaging_dir)
                    self._progress_fail(self._transport_failure("the bundle upload", code))
                    return
                elapsed = max(time.monotonic() - self._upload_started, 1e-6)
                self.log(
                    f"Uploaded {tar_size / (1024 * 1024):.1f} MB in {elapsed:.0f}s "
                    f"({tar_size / elapsed / 1024:.0f} KB/s)."
                )
                self._progress_set(PROGRESS_UPLOAD_END, "Uploading checksum...")
                cmd_scp2 = build_scp_cmd(host, user, self.ssh_port(), key, sha256_path, "/tmp/hmi_upload/")
                self.run_ssh_worker(cmd_scp2, "SCP sha256", on_scp2, timeout_s=SSH_SHORT_TIMEOUT_S)

            def on_scp2(code):
                if superseded():
                    return
                if code != 0:
                    self._discard_packaging_dir(packaging_dir)
                    self._progress_fail(self._transport_failure("the checksum upload", code))
                    return
                self._progress_set(PROGRESS_INSTALL_START, "Installing on the panel...")
                cmd_install = build_ssh_cmd(host, user, self.ssh_port(), key, f"hmi-install install /tmp/hmi_upload/{tar_name}")
                # The installer blocks for up to its own GUI_READY_TIMEOUT
                # waiting for the panel to render, then may roll back and
                # restart again, so it needs far more headroom than a shell
                # command that answers immediately.
                self.run_ssh_worker(
                    cmd_install, "Install", on_install,
                    timeout_s=INSTALL_TIMEOUT_S, heartbeat_s=5,
                    line_hook=self._on_install_line,
                )

            def on_install(code):
                if superseded():
                    # Still clean up after ourselves; just do not report.
                    self._discard_packaging_dir(packaging_dir)
                    return
                self._discard_packaging_dir(packaging_dir)
                if code == 0 and not self._deploy_failed:
                    self.log("Deployment complete.")
                    self._deploy_beam.set_active(False)
                    self._progress_succeed()
                    self.start_relay()
                    return
                if not self._deploy_failed:
                    # A non-zero exit with no failing STEP line: either the
                    # installer died before it could report which stage broke,
                    # or the connection carrying it did.
                    if code in (-1, 255):
                        self._progress_fail(self._transport_failure("the install", code))
                    else:
                        self._progress_fail(
                            f"hmi-install exited {code}. See the console for the last step reached."
                        )
                if code in (-1, 255):
                    # The installer did not get to say what it did. It may have
                    # finished, and it may have swapped the symlink and died
                    # before the health check could undo it. The panel knows.
                    self._recover_interrupted_install(
                        host, user, key, tar_name[: -len(".tar.gz")]
                    )
                    return
                self.start_relay()

            self.log(
                f"Uploading {tar_size / (1024 * 1024):.1f} MB to {user}@{host} "
                f"(allowing up to {scp_timeout}s)..."
            )
            self._progress_set(PROGRESS_UPLOAD_START, "Uploading bundle...")
            self._upload_started = time.monotonic()
            self.run_upload_worker(
                build_upload_cmd(host, user, self.ssh_port(), key, f"/tmp/hmi_upload/{tar_name}"),
                tar_path, tar_size, "Upload", on_upload, timeout_s=scp_timeout,
            )

        except Exception as e:
            self._discard_packaging_dir(os.path.dirname(tar_path))
            self._progress_fail(f"Could not start the deployment: {e}")
            self.btn_deploy.setEnabled(self.bundle_dir is not None)

    def _recover_interrupted_install(
        self, host: str, user: str, key: str, release: str = ""
    ) -> None:
        """
        Find out what a cut-off install actually left on the panel.

        Args:
            host, user, key: the same target the install was sent to.
            release: the release directory this deploy was creating, so the
                answer can distinguish "it landed" from "something landed".

        The panel decides. If its GUI is up on the release we sent, the deploy
        succeeded and only the reporting was lost -- which is what a busy panel
        plus a client-side watchdog produces, and telling the operator it
        failed would send them to re-deploy something already running. If the
        GUI is not up, the panel rolls itself back.
        """
        self.log("Install was cut off -- asking the panel what state it is in...")
        self._recovered = ""
        self._recovered_release = ""

        def note(line: str) -> None:
            if "HMI_RECOVER=" in line:
                self._recovered = line.split("HMI_RECOVER=", 1)[1].strip()
            elif "HMI_CURRENT=" in line:
                self._recovered_release = line.split("HMI_CURRENT=", 1)[1].strip()

        def done(code: int) -> None:
            landed = release and self._recovered_release == release
            if self._recovered == "ok" and landed:
                self.log(
                    f"The panel is running {self._recovered_release} and is ready: "
                    "the deployment landed, only its final report was lost."
                )
                self._deploy_failed = False
                self._progress_succeed()
            elif self._recovered == "ok":
                self.log(
                    f"The panel is running and ready on {self._recovered_release or 'its current release'}; "
                    "nothing to undo."
                )
            elif self._recovered == "rollback":
                self.log("The panel was rolled back to the previous release.")
                self._progress_fail(
                    "Install did not finish; the panel was rolled back to the "
                    "previous release."
                )
            else:
                self.log(
                    "Could not confirm the panel's state. Check it with "
                    "Connect / Test before deploying again."
                )
            self.start_relay()

        self.run_ssh_worker(
            build_ssh_cmd(host, user, self.ssh_port(), key, INSTALL_RECOVERY_COMMAND),
            "Recover", done, timeout_s=INSTALL_TIMEOUT_S, line_hook=note,
        )

    def on_rollback(self):
        self.save_settings()
        self.log("Rolling back to previous release...")
        host = self.inp_host.text().strip()
        user = self.inp_user.text().strip()
        key = self.inp_key.text().strip()
        cmd = build_ssh_cmd(host, user, self.ssh_port(), key, "hmi-install rollback")
        # Rollback restarts the GUI on its way out, so it is not instant.
        self.run_ssh_worker(cmd, "Rollback", timeout_s=INSTALL_TIMEOUT_S)

    # ------------------------------------------------------------------
    # Panel logs
    # ------------------------------------------------------------------

    def on_toggle_logs(self) -> None:
        """Start or stop following the panel's journal."""
        if self._log_worker is not None:
            self.stop_logs()
            return

        self.save_settings()
        self._log_lines = []
        self.logs_view.setPlaceholderText("Waiting for the panel...")
        self._render_logs()

        cmd = build_ssh_cmd(
            self.inp_host.text().strip(), self.inp_user.text().strip(),
            self.ssh_port(), self.inp_key.text().strip(),
            build_logs_command(LOG_HISTORY_LINES, follow=True),
        )
        # A follow has no natural end, so the ordinary watchdog would kill it
        # mid-stream. SshWorker is used directly rather than through
        # run_ssh_worker: this must not disable the deploy button, must not
        # touch the link badge, and must not write the journal into the deploy
        # console.
        worker = SshWorker(cmd, timeout_s=LOG_FOLLOW_TIMEOUT_S, parent=self)
        self._log_worker = worker
        worker.outputLine.connect(self._on_log_line)
        worker.error.connect(self._on_log_error)
        worker.finished.connect(self._on_logs_finished)
        worker.start()

        self.btn_logs_follow.setText("Stop Following")
        self.log("Following the panel's journal.")

    def stop_logs(self) -> None:
        """Cancel the follow, if one is running."""
        worker = self._log_worker
        if worker is None:
            return
        self._log_worker = None
        try:
            worker.cancel()
            worker.wait(2000)
        except RuntimeError:
            pass
        self.btn_logs_follow.setText("Start Following")

    def _on_log_line(self, line: str) -> None:
        """Keep one journal line, bounded so a long follow cannot grow forever.

        The repaint is coalesced: a follow opens with LOG_HISTORY_LINES at
        once, and rewriting the whole view per line made that burst O(n^2)
        and froze the window for seconds.
        """
        self._log_lines.append(line)
        if len(self._log_lines) > LOG_BUFFER_LINES:
            del self._log_lines[: len(self._log_lines) - LOG_BUFFER_LINES]
        if not getattr(self, "_log_render_pending", False):
            self._log_render_pending = True
            QTimer.singleShot(LOG_RENDER_DELAY_MS, self._flush_log_render)

    def _flush_log_render(self) -> None:
        self._log_render_pending = False
        self._render_logs()

    def _on_log_error(self, message: str) -> None:
        """Report a follow that could not run, in the log view itself."""
        self._log_lines.append(f"[studio] {message}")
        self._render_logs()

    def _on_logs_finished(self, code: int) -> None:
        """The stream ended: the panel dropped, or the user stopped it.

        The thread is waited on before the reference is let go. run() emits
        this as its last act, so it is microseconds from returning -- but
        dropping the last reference inside that window destroys a QThread that
        is still running, and Qt aborts the process when that happens. Every
        other worker in this window is released the same way; this one was not,
        which made it the one shaped like the crash the codebase already
        documents.
        """
        worker = self._log_worker
        if worker is not None:
            self._log_lines.append(f"[studio] journal stream ended (exit {code})")
            self._render_logs()
            worker.wait(2000)
        self._log_worker = None
        self.btn_logs_follow.setText("Start Following")

    def on_clear_logs(self) -> None:
        """Empty the view without stopping the follow."""
        self._log_lines = []
        self._render_logs()

    def _render_logs(self) -> None:
        """Paint the buffer through the filter, staying pinned to the tail.

        Rewriting the whole document keeps filtering and following the same
        operation: typing a filter re-reads history rather than only applying
        to lines that arrive next.
        """
        needle = self.inp_log_filter.text().strip().lower()
        lines = (
            [line for line in self._log_lines if needle in line.lower()]
            if needle else self._log_lines
        )
        scrollbar = self.logs_view.verticalScrollBar()
        at_tail = scrollbar.value() >= scrollbar.maximum() - 4
        self.logs_view.setPlainText("\n".join(lines))
        if at_tail:
            scrollbar.setValue(scrollbar.maximum())

    # ------------------------------------------------------------------
    # Installed releases
    # ------------------------------------------------------------------

    def refresh_releases(self) -> None:
        """Ask the panel which releases it still holds."""
        self.save_settings()
        self._releases = []
        self.btn_refresh_releases.setEnabled(False)
        self.log("Listing releases on the panel...")
        cmd = build_ssh_cmd(
            self.inp_host.text().strip(), self.inp_user.text().strip(),
            self.ssh_port(), self.inp_key.text().strip(),
            build_release_list_command(),
        )

        def on_finished(code):
            self.btn_refresh_releases.setEnabled(True)
            self._render_releases(code == 0)

        self.run_ssh_worker(
            cmd, "List Releases", callback=on_finished,
            timeout_s=SSH_SHORT_TIMEOUT_S,
            line_hook=self._record_release_line,
        )

    def _record_release_line(self, line: str) -> None:
        """Collect one release row from the panel's listing."""
        release = parse_release_line(line)
        if release is not None:
            self._releases.append(release)

    def _render_releases(self, ok: bool) -> None:
        """Put the panel's releases in the picker, newest first.

        The listing arrives in directory order; release names carry a UTC
        timestamp suffix, so sorting by name descending is newest first and
        puts the release most likely to be wanted at the top.
        """
        self.cmb_releases.clear()
        if not ok or not self._releases:
            self.cmb_releases.addItem(
                "No releases listed" if ok else "Could not list releases"
            )
            self.cmb_releases.setEnabled(False)
            self.btn_activate.setEnabled(False)
            return

        for release in sorted(self._releases, key=lambda r: r.name, reverse=True):
            self.cmb_releases.addItem(release.label(), release.name)
            if release.is_current:
                self.cmb_releases.setCurrentIndex(self.cmb_releases.count() - 1)

        self.cmb_releases.setEnabled(True)
        self.btn_activate.setEnabled(True)
        self.log(f"Panel holds {len(self._releases)} release(s).")

    def on_activate_release(self) -> None:
        """Re-point the panel at the selected release."""
        release = self.cmb_releases.currentData()
        if not release:
            return

        current = next((r.name for r in self._releases if r.is_current), "")
        if release == current:
            self.log(f"{release} is already running on the panel.")
            return

        answer = QMessageBox.question(
            self,
            "Activate release?",
            f"Point the panel at this release and restart the GUI?\n\n"
            f"  {release}\n\n"
            f"The release running now ({current or 'none'}) becomes the "
            f"rollback target, so this is undoable with Rollback.\n\n"
            f"Unlike a deploy, an activated release is not health-checked: it "
            f"is not rolled back automatically if it fails to render.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            self.log("Activation cancelled.")
            return

        self.save_settings()
        self.log(f"Activating {release}...")
        cmd = build_ssh_cmd(
            self.inp_host.text().strip(), self.inp_user.text().strip(),
            self.ssh_port(), self.inp_key.text().strip(),
            build_activate_command(release),
        )
        # Activation restarts the GUI on its way out, as rollback does.
        self.run_ssh_worker(
            cmd, "Activate Release",
            callback=lambda code: self.refresh_releases() if code == 0 else None,
            timeout_s=INSTALL_TIMEOUT_S,
        )

    def on_restart(self):
        self.save_settings()
        self.log("Restarting GUI...")
        host = self.inp_host.text().strip()
        user = self.inp_user.text().strip()
        key = self.inp_key.text().strip()
        cmd = build_ssh_cmd(host, user, self.ssh_port(), key, "systemctl restart hmi-ui.service")
        self.run_ssh_worker(cmd, "Restart GUI", timeout_s=SSH_SHORT_TIMEOUT_S)

    def _shutdown_transport(self) -> None:
        """
        End every SSH session this window owns.

        Stopping the senders covers the telemetry relay; the rest of the list
        is whatever deploy or diagnostic step was still in flight. Each one is
        a live session on the panel, and the panel's socket-activated dropbear
        serves 64 at a time and drops every connection past that, so sessions
        left running by a closing window are eventually paid for by a deploy
        that cannot connect at all.

        Never raises: this runs on the way out, and a failure here would only
        replace a clean exit with a crash.
        """
        # The journal follow is a live ssh session like any other, and it is
        # the one most likely to still be open: it runs until stopped.
        try:
            self.stop_logs()
        except Exception:
            pass
        try:
            self._stop_all_senders()
        except Exception:
            pass
        for worker in list(self._ssh_workers):
            try:
                worker.cancel()
                if worker.isRunning():
                    worker.wait(2000)
            except Exception:
                pass
        # Packaging cannot be interrupted safely part-way through a tarball, so
        # it is waited out rather than cancelled; Qt aborts the process if the
        # thread is destroyed while it still runs.
        for name, grace in (("_package_worker", 10000), ("_dep_worker", 10000)):
            worker = getattr(self, name, None)
            if worker is None:
                continue
            try:
                if worker.isRunning():
                    worker.wait(grace)
            except Exception:
                pass

    def closeEvent(self, event):
        """Release every local/remote telemetry source before closing."""
        ai_tab = getattr(self, "_ai_tab", None)
        ai_worker = getattr(ai_tab, "_worker", None)
        if (ai_worker is not None and getattr(ai_worker, "reference_target", None)
                and ai_worker.isRunning()):
            # OCR/native rendering have bounded subprocess calls. Let them
            # return and observe interruption before Qt destroys their thread.
            # Retrying close from finished keeps the UI responsive meanwhile.
            event.ignore()
            if not getattr(self, "_closing_reference_worker", False):
                self._closing_reference_worker = True
                ai_worker.finished.connect(self._finish_reference_close)
                ai_tab.stop_generation()
            return
        if hasattr(self, "_code_tab"):
            if not self._code_tab.confirm_close():
                event.ignore()
                return
            self._code_tab.shutdown()
        self._shutdown_transport()
        self._discard_packaging_dir()
        self.device_panel.stop_preview()
        # Closed, not just destroyed with this window: its closeEvent cuts the
        # QML warnings hook before the engine tears its items down.
        if getattr(self, "_live_preview", None) is not None:
            self._live_preview.close()
        super().closeEvent(event)

    def _finish_reference_close(self):
        self._closing_reference_worker = False
        self.close()
