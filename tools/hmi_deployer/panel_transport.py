"""
tools/hmi_deployer/panel_transport.py
Layer: 3 (Host Deployer)
Purpose: runs SSH commands and uploads off the UI thread, and keeps each worker
         alive until its thread has ended.

It holds no widgets. The window follows `commandFinished` to show the state of
the link; whoever started a command follows its callback.
"""
import time
from typing import NamedTuple

from PySide6.QtCore import QObject, QTimer, Signal

from .ssh import SshWorker, UploadWorker

# ---- SSH step budgets -------------------------------------------------------
# One timeout cannot serve every step of a deploy: the commands differ in cost
# by three orders of magnitude. Each is a watchdog, not an expectation.

# Commands that answer immediately (mkdir, a checksum file, rollback, restart).
SSH_SHORT_TIMEOUT_S = 30

# A connection survey invokes systemd and hmi-install status on the SOM. Those
# are normally quick, but a busy target may need longer than a filesystem mkdir.
SSH_TEST_TIMEOUT_S = 60

# Fallback for callers that do not say what they are running.
DEFAULT_SSH_TIMEOUT_S = 60

# `hmi-install install` waits up to GUI_READY_TIMEOUT (25 s) for the panel to
# render, and on failure rolls back and restarts again before it exits. On an
# idle panel the whole thing measures 14 s; the allowance is for a panel that
# is busy running the application it is about to replace, where every step --
# extraction, two systemctl calls, the readiness wait, the rollback path --
# competes with it for the same cores.
INSTALL_TIMEOUT_S = 300

# What ssh prints when known_hosts holds another key for this address.
HOST_KEY_MISMATCH = ("Host key verification failed", "REMOTE HOST IDENTIFICATION HAS CHANGED")


class Connection(NamedTuple):
    """Where a panel is and how to log in, in the order build_ssh_cmd takes it."""
    host: str
    user: str
    port: int
    key: str


class PanelTransport(QObject):
    """Every command and upload the Studio sends to the panel."""

    #: One line for the Studio's own console.
    message = Signal(str)
    #: A command or an upload is about to start.
    started = Signal()
    #: A command ended: its label and exit code. Emitted before its callback.
    commandFinished = Signal(str, int)
    #: An upload ended: its exit code. Emitted before its callback.
    uploadFinished = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        # Every worker still running. A deploy chains several, and a QThread
        # destroyed while running takes the process down with it.
        self.workers = []
        # Last line any step printed, so a failure can name its cause.
        self.last_line = ""
        self.host_key_mismatch = False

    def _track(self, worker) -> None:
        """Hold a worker for the life of its thread, and listen to it."""
        # Keeping only the newest worker dropped the last reference to a
        # QThread that had emitted finished() but not yet returned from run(),
        # and Qt aborts the process when a running QThread is destroyed.
        self.workers.append(worker)
        self.last_line = ""
        self.host_key_mismatch = False
        worker.outputLine.connect(self.message)
        worker.outputLine.connect(self.record_line)
        worker.error.connect(self.record_line)

    def _release(self, worker) -> None:
        """Let go of a worker that has reported its end."""
        # run() emits this as its last act, so the thread is at most
        # microseconds from returning; the bounded wait keeps the object
        # alive across that window without stalling the UI.
        worker.wait(2000)
        if worker in self.workers:
            self.workers.remove(worker)

    def upload(self, cmd, local_path, total_bytes, desc, callback=None,
               timeout_s=DEFAULT_SSH_TIMEOUT_S, progress_hook=None):
        """
        Streams a file to the panel.

        Args:
            cmd: argv that consumes the file on stdin (build_upload_cmd).
            local_path: the file to send.
            total_bytes: its size, for the percentage.
            desc: label used in the console.
            callback: called with the exit code on completion.
            timeout_s: watchdog for the whole transfer.
            progress_hook: called with (bytes sent, total) as it goes.
        """
        self.started.emit()
        started = time.monotonic()
        worker = UploadWorker(cmd, local_path, timeout_s=timeout_s, parent=self)
        self._track(worker)
        if progress_hook is not None:
            worker.progress.connect(progress_hook)

        def on_finished(code):
            elapsed = time.monotonic() - started
            self.message.emit(f"{desc} exited with {code} ({elapsed:.0f}s)")
            self.uploadFinished.emit(code)
            self._release(worker)
            if callback:
                callback(code)

        worker.finished.connect(on_finished)
        worker.error.connect(self.message)
        worker.start()

    def run(self, cmd, desc, callback=None, timeout_s=DEFAULT_SSH_TIMEOUT_S,
            heartbeat_s=0, heartbeat_detail=None, line_hook=None):
        """
        Runs one SSH/SCP command off the UI thread and reports its exit code.

        Args:
            cmd: the argv list to execute.
            desc: human label used in the console and in the LED logic.
            callback: called with the exit code once the command completes,
                after the console line has been written. A deploy is a chain of
                these, so a step that drops its callback silently ends the
                deployment -- see DeployFlow.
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
            heartbeat_detail: returns a clause to add to each heartbeat line.
            line_hook: called with every output line, in addition to the
                console. The install step uses it to drive the progress bar
                from the installer's own STEP output.

        Emits `started` now and `commandFinished` before the callback.
        """
        self.started.emit()
        started = time.monotonic()
        worker = SshWorker(cmd, timeout_s=timeout_s, parent=self)
        self._track(worker)
        if line_hook is not None:
            worker.outputLine.connect(line_hook)

        pulse = None
        if heartbeat_s > 0:
            pulse = QTimer(self)
            pulse.setInterval(heartbeat_s * 1000)
            pulse.timeout.connect(
                lambda: self.message.emit(
                    f"  {desc}: {time.monotonic() - started:.0f}s elapsed"
                    f"{heartbeat_detail() if heartbeat_detail else ''}..."
                )
            )
            pulse.start()

        def on_finished(code):
            if pulse is not None:
                pulse.stop()
            elapsed = time.monotonic() - started
            self.message.emit(f"{desc} exited with {code} ({elapsed:.0f}s)")
            self.commandFinished.emit(desc, code)
            self._release(worker)
            if callback:
                callback(code)

        worker.finished.connect(on_finished)
        worker.error.connect(self.message)
        worker.start()

    def record_line(self, line: str) -> None:
        """Remember the last thing an SSH/SCP step said, for failure messages."""
        text = line.strip()
        if text:
            self.last_line = text
            if any(marker in text for marker in HOST_KEY_MISMATCH):
                self.host_key_mismatch = True

    def describe_failure(self, what: str, code: int) -> str:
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
        detail = self.last_line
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

    def cancel_running(self) -> None:
        """Stop whatever is in flight."""
        for worker in list(self.workers):
            if getattr(worker, "isRunning", lambda: False)():
                worker.cancel()

    def shutdown(self) -> None:
        """
        End every session, and wait for its thread.

        Each worker is a live session on the panel, and the panel's
        socket-activated dropbear serves 64 at a time and drops every
        connection past that, so sessions left running by a closing window are
        eventually paid for by a deploy that cannot connect at all.

        Never raises: this runs on the way out, and a failure here would only
        replace a clean exit with a crash.
        """
        for worker in list(self.workers):
            try:
                worker.cancel()
                if worker.isRunning():
                    worker.wait(2000)
            except Exception:
                pass
