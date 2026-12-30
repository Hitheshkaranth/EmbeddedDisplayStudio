"""
tools/hmi_deployer/deploy_flow.py
Layer: 3 (Host Deployer)
Purpose: the deploy sequence, from a loaded bundle to a release running on the
         panel.

    Qt runtime (Qt bundles only, qt_deploy.py)
      -> dependency check -> package -> upload -> checksum -> hmi-install

Each step starts the next from its completion callback, so a failure anywhere
ends the deploy with that step named. The flow owns the state of one attempt.
It reaches the panel through PanelTransport, shows itself through
DeployProgress, and tells the window the rest by signal.
"""
import os
import shutil
import tempfile
import time

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QMessageBox

from .deploy_progress import (
    PROGRESS_INSTALL_START, PROGRESS_PACKAGED, PROGRESS_UPLOAD_END,
    PROGRESS_UPLOAD_START,
)
from .deployer import DependencyWorker, PackageWorker
from .panel_transport import (
    INSTALL_TIMEOUT_S, SSH_SHORT_TIMEOUT_S, SSH_TEST_TIMEOUT_S, Connection,
)
from .qt_deploy import QtRuntimeDeployMixin
from .ssh import (
    build_dep_check_command, build_scp_cmd, build_ssh_cmd, build_upload_cmd,
)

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


class DeployFlow(QtRuntimeDeployMixin, QObject):
    """One deploy at a time, started with `start()`."""

    #: One line for the Studio's own console.
    message = Signal(str)
    #: The attempt ended before it reached the installer, or was called off.
    stopped = Signal()
    #: The installer has run, whatever came of it: the panel can be asked again.
    settled = Signal()

    def __init__(self, transport, progress, dialog_parent=None):
        """
        Args:
            transport: PanelTransport that runs the commands and uploads.
            progress: DeployProgress to report on.
            dialog_parent: the widget that questions are asked over.
        """
        super().__init__(dialog_parent)
        self.transport = transport
        self.progress = progress
        self._dialog_parent = dialog_parent

        # What this attempt deploys, and where. Fixed at start(): loading
        # another project or editing the address does not redirect it.
        self.bundle_dir = ""
        self.manifest = {}
        self.connection = Connection("", "", 22, "")

        # True from start() until `stopped` or `settled`. The steps in between
        # have gaps where no command runs, so nothing else can tell.
        self.active = False

        # Bumped by every start(). A callback carrying an older number belongs
        # to a deployment that is over, and must not touch the bar, the
        # console, or the temporary files of the one running now.
        self._generation = 0
        self._packaging_generation = 0
        self._packaging_dir = None
        self._package_worker = None
        self._package_pulse = None
        self._package_started = 0.0
        self._dep_worker = None
        self._dependencies = []
        self._deps_missing = []
        self._pip_failed = []
        self._pip_done = 0
        self._pip_total = 0
        # When the bundle upload began, for the throughput line.
        self._upload_started = 0.0
        self._last_install_step = ""

    def start(self, bundle_dir: str, manifest: dict, connection: Connection) -> None:
        """Deploy a bundle that the caller has already found fit to deploy."""
        self.bundle_dir = bundle_dir
        self.manifest = manifest or {}
        self.connection = connection
        self._generation += 1
        self.active = True
        self._last_install_step = ""
        self.progress.begin()
        # A Qt application first makes sure the panel can run it at all (see
        # qt_deploy.py); that stage goes on to the dependency scan itself.
        if not self._start_qt_runtime_stage():
            self._start_dependency_scan()

    def _end(self, signal) -> None:
        """Finish the attempt. Every way out of a deploy goes through here."""
        self.active = False
        signal.emit()

    def log(self, text) -> None:
        """Say one line on the Studio's console."""
        self.message.emit(str(text))

    def shutdown(self) -> None:
        """Wait out the host-side threads. Never raises: this runs on exit.

        Packaging cannot be interrupted safely part-way through a tarball, so
        it is waited out rather than cancelled; Qt aborts the process if the
        thread is destroyed while it still runs.
        """
        for worker in (self._package_worker, self._dep_worker):
            if worker is None:
                continue
            try:
                if worker.isRunning():
                    worker.wait(10000)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Dependency pre-flight
    # ------------------------------------------------------------------

    def _start_dependency_scan(self) -> None:
        """Read what the application imports, off the UI thread."""
        self.progress.busy("Reading the application's imports...")
        worker = DependencyWorker(self.bundle_dir, parent=self)
        self._dep_worker = worker
        worker.done.connect(self._on_deps_scanned)
        worker.failed.connect(self._on_dep_scan_failed)
        worker.start()

    def _release_dep_worker(self) -> None:
        """Let go of the scanning thread once it has reported."""
        worker = self._dep_worker
        if worker is not None:
            worker.wait(2000)
            self._dep_worker = None

    def _qt_binding(self) -> str:
        """Return the binding this bundle runs under, defaulting to PySide6."""
        return self.manifest.get("qt_binding", "pyside6")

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
        self.progress.busy("Checking dependencies on the panel...")
        self._deps_missing = []
        self.transport.run(
            build_ssh_cmd(
                *self.connection,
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

        box = QMessageBox(self._dialog_parent)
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
            self.progress.cancel("Cancelled -- packages missing on the panel.")
            self._end(self.stopped)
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
            self.progress.busy(
                f"Installing {name} ({self._pip_done} of {self._pip_total})..."
            )
        elif text.startswith("PIP_FAIL "):
            self._pip_failed.append(text.split(None, 1)[1])

    def _on_deps_installed(self, code: int) -> None:
        """Re-import packages after pip; installed does not mean loadable."""
        if code == 0 and not self._pip_failed:
            self.log("Package installation finished; verifying imports...")
            self._deps_missing = []
            self.transport.run(
                build_ssh_cmd(
                    *self.connection,
                    build_dep_check_command(
                        [module for module, _ in self._dependencies], self._qt_binding()
                    ),
                ),
                "Verify packages", self._on_deps_rechecked,
                timeout_s=SSH_TEST_TIMEOUT_S, line_hook=self._note_dep_line,
            )
            return

        names = ", ".join(self._pip_failed) or "the packages"
        self.progress.fail(f"Could not install {names} on the panel.")
        self.log(
            "The console above has pip's own output. Deploying without them "
            "would only crash-loop and roll back."
        )
        self._end(self.stopped)

    def _on_deps_rechecked(self, code: int) -> None:
        """Package only when every dependency imports after installation."""
        if code == 0 and not self._deps_missing:
            self.log(f"Installed and verified {self._pip_total} package(s) on the panel.")
            self._begin_packaging()
            return
        names = ", ".join(self._deps_missing) or "the installed packages"
        self.progress.fail(f"The panel still cannot import {names} after installation.")
        self.log(
            "Installation did not make the package importable. This usually means "
            "a native shared library required by the Python package is absent."
        )
        self._end(self.stopped)

    # ------------------------------------------------------------------
    # Packaging
    # ------------------------------------------------------------------

    def _begin_packaging(self) -> None:
        """Pack the bundle for upload, on a worker thread."""
        try:
            out_dir = tempfile.mkdtemp(prefix="hmi-deploy-")
        except Exception as e:
            self.progress.fail(f"Could not start the deployment: {e}")
            self._end(self.stopped)
            return

        # The previous deploy's tarball is discarded by the same worker rather
        # than here: it is up to 500 MB, and deleting it inline is one more
        # stall on the thread that has to keep the window alive. Every deploy
        # used to leave its tarball behind, and a working session is many
        # deploys.
        discard = self._packaging_dir or ""
        self._packaging_dir = out_dir
        self._packaging_generation = self._generation

        self._package_started = time.monotonic()
        self.progress.busy("Packaging bundle...")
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
        self.progress.caption(f"Packaging bundle... ({elapsed:.0f}s)")

    def _release_package_worker(self) -> None:
        """Stop the elapsed counter and let go of the packaging thread."""
        pulse = self._package_pulse
        if pulse is not None:
            pulse.stop()
            self._package_pulse = None
        worker = self._package_worker
        if worker is not None:
            # Emitted as run()'s last act, so the thread is microseconds from
            # returning; Qt aborts the process if it is destroyed still running.
            worker.wait(2000)
            self._package_worker = None

    def _on_packaged(self, tar_path: str, sha256_path: str) -> None:
        """Packaging succeeded: report the artefact and start the upload."""
        self._release_package_worker()
        if self._packaging_generation != self._generation:
            # A newer deploy owns the window; this tarball is nobody's.
            self.discard_packaging_dir(os.path.dirname(tar_path))
            return
        tar_size = os.path.getsize(tar_path)
        self.log(
            f"Packaged to {tar_path} ({tar_size / (1024 * 1024):.1f} MB) "
            f"in {time.monotonic() - self._package_started:.0f}s"
        )
        self.progress.advance(
            PROGRESS_PACKAGED,
            f"Packaged {tar_size / (1024 * 1024):.1f} MB",
        )
        self._start_upload(tar_path, sha256_path, tar_size)

    def _on_package_failed(self, kind: str, message: str) -> None:
        """Packaging failed: say why, and leave nothing behind."""
        self._release_package_worker()
        if self._packaging_generation != self._generation:
            return
        self.discard_packaging_dir()
        if kind == "too-large":
            self.progress.fail("Bundle is too large for the panel.")
            self.log(message)
            QMessageBox.critical(self._dialog_parent, "Bundle too large", message)
        else:
            self.progress.fail(f"Could not package the bundle: {message}")
        self._end(self.stopped)

    def discard_packaging_dir(self, path: str = "") -> None:
        """Remove the temp directory holding a deployment's tarball.

        Args:
            path: the directory to remove. Defaults to the one this flow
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
        target = path or self._packaging_dir
        if not target:
            return
        if self._packaging_dir == target:
            self._packaging_dir = None
        try:
            shutil.rmtree(target, ignore_errors=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Upload and install
    # ------------------------------------------------------------------

    def _upload(self, cmd, local_path, total_bytes, desc, callback, timeout_s) -> None:
        """Send one file, moving the bar by the bytes that have left."""
        started = time.monotonic()
        self.transport.upload(
            cmd, local_path, total_bytes, desc, callback, timeout_s=timeout_s,
            progress_hook=lambda sent, total: self.progress.uploading(
                sent, total, time.monotonic() - started
            ),
        )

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
            host, user, port, key = self.connection

            # This attempt's own state, captured rather than read back later:
            # by the time a step returns, the window may belong to a newer one.
            generation = self._generation
            packaging_dir = os.path.dirname(tar_path)

            def superseded() -> bool:
                """True once a later deploy has taken over the window."""
                return generation != self._generation

            # Upload allowance scaled to the payload. A slow panel link moving a
            # large bundle is normal, not a hang; a fixed short timeout would
            # kill the transfer partway and leave a truncated file in the tmpfs.
            scp_timeout = SCP_BASE_TIMEOUT_S + int(tar_size / SCP_MIN_BYTES_PER_S)

            # Step 1: upload the bundle. The upload command creates
            # /tmp/hmi_upload itself, so the transfer is the first thing that
            # touches the panel.
            tar_name = os.path.basename(tar_path)

            def on_upload(code):
                if superseded():
                    return
                if code != 0:
                    self.discard_packaging_dir(packaging_dir)
                    self.progress.fail(self.transport.describe_failure("the bundle upload", code))
                    self._end(self.stopped)
                    return
                elapsed = max(time.monotonic() - self._upload_started, 1e-6)
                self.log(
                    f"Uploaded {tar_size / (1024 * 1024):.1f} MB in {elapsed:.0f}s "
                    f"({tar_size / elapsed / 1024:.0f} KB/s)."
                )
                self.progress.advance(PROGRESS_UPLOAD_END, "Uploading checksum...")
                cmd_scp2 = build_scp_cmd(host, user, port, key, sha256_path, "/tmp/hmi_upload/")
                self.transport.run(cmd_scp2, "SCP sha256", on_scp2, timeout_s=SSH_SHORT_TIMEOUT_S)

            def on_scp2(code):
                if superseded():
                    return
                if code != 0:
                    self.discard_packaging_dir(packaging_dir)
                    self.progress.fail(self.transport.describe_failure("the checksum upload", code))
                    self._end(self.stopped)
                    return
                self.progress.advance(PROGRESS_INSTALL_START, "Installing on the panel...")
                cmd_install = build_ssh_cmd(host, user, port, key, f"hmi-install install /tmp/hmi_upload/{tar_name}")
                # The installer blocks for up to its own GUI_READY_TIMEOUT
                # waiting for the panel to render, then may roll back and
                # restart again, so it needs far more headroom than a shell
                # command that answers immediately.
                self.transport.run(
                    cmd_install, "Install", on_install,
                    timeout_s=INSTALL_TIMEOUT_S, heartbeat_s=5,
                    heartbeat_detail=self._last_step_clause,
                    line_hook=self._on_install_line,
                )

            def on_install(code):
                if superseded():
                    # Still clean up after ourselves; just do not report.
                    self.discard_packaging_dir(packaging_dir)
                    return
                self.discard_packaging_dir(packaging_dir)
                if code == 0 and not self.progress.failed:
                    self.log("Deployment complete.")
                    self.progress.succeed()
                    self._end(self.settled)
                    return
                if not self.progress.failed:
                    # A non-zero exit with no failing STEP line: either the
                    # installer died before it could report which stage broke,
                    # or the connection carrying it did.
                    if code in (-1, 255):
                        self.progress.fail(self.transport.describe_failure("the install", code))
                    else:
                        self.progress.fail(
                            f"hmi-install exited {code}. See the console for the last step reached."
                        )
                if code in (-1, 255):
                    # The installer did not get to say what it did. It may have
                    # finished, and it may have swapped the symlink and died
                    # before the health check could undo it. The panel knows.
                    self._recover_interrupted_install(tar_name[: -len(".tar.gz")])
                    return
                self._end(self.settled)

            self.log(
                f"Uploading {tar_size / (1024 * 1024):.1f} MB to {user}@{host} "
                f"(allowing up to {scp_timeout}s)..."
            )
            self.progress.advance(PROGRESS_UPLOAD_START, "Uploading bundle...")
            self._upload_started = time.monotonic()
            self._upload(
                build_upload_cmd(host, user, port, key, f"/tmp/hmi_upload/{tar_name}"),
                tar_path, tar_size, "Upload", on_upload, timeout_s=scp_timeout,
            )

        except Exception as e:
            self.discard_packaging_dir(os.path.dirname(tar_path))
            self.progress.fail(f"Could not start the deployment: {e}")
            self._end(self.stopped)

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
            self.progress.fail(
                f"{INSTALL_STEP_LABEL.get(tag, tag)} failed: {detail}".strip()
            )
            return
        if tag in INSTALL_STEP_PROGRESS:
            self.progress.advance(INSTALL_STEP_PROGRESS[tag],
                                  INSTALL_STEP_LABEL.get(tag, tag))

    def _recover_interrupted_install(self, release: str = "") -> None:
        """
        Find out what a cut-off install actually left on the panel.

        Args:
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
                self.progress.failed = False
                self.progress.succeed()
            elif self._recovered == "ok":
                self.log(
                    f"The panel is running and ready on {self._recovered_release or 'its current release'}; "
                    "nothing to undo."
                )
            elif self._recovered == "rollback":
                self.log("The panel was rolled back to the previous release.")
                self.progress.fail(
                    "Install did not finish; the panel was rolled back to the "
                    "previous release."
                )
            else:
                self.log(
                    "Could not confirm the panel's state. Check it with "
                    "Connect / Test before deploying again."
                )
            self._end(self.settled)

        self.transport.run(
            build_ssh_cmd(*self.connection, INSTALL_RECOVERY_COMMAND),
            "Recover", done, timeout_s=INSTALL_TIMEOUT_S, line_hook=note,
        )

    def _last_step_clause(self) -> str:
        """
        Name what the panel last reported, so a long wait is not a blank one.

        An install that takes two minutes on a loaded panel used to print
        nothing but a rising number, which reads as a hang -- especially once
        the application is visibly up on the panel and the tool still appears
        to be waiting for something.
        """
        step = self._last_install_step
        return f" (last step: {step})" if step else ""
