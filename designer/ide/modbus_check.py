"""Exercise a project's actual daemon against an isolated TCP PLC simulator.

The production hwd.json is never modified. Both sockets use ephemeral local
ports, so testing cannot send commands to the configured physical PLC.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def fingerprint(root):
    digest = hashlib.sha256()
    for name in ("project.edsui", "hwd.json"):
        digest.update(name.encode())
        digest.update((Path(root) / name).read_bytes())
    return digest.hexdigest()


def check_project(root, timeout=15):
    from daemon.plc_sim import Handler, Plc, Server
    from designer.ide.modbus_map import daemon_main_path

    root = Path(root)
    report = root / ".studio" / "modbus-test.json"
    # A failed rerun must not leave a previous success looking current.
    report.unlink(missing_ok=True)
    before = fingerprint(root)
    cfg = json.loads((root / "hwd.json").read_text(encoding="utf-8"))
    tags = cfg.get("modbus", {}).get("tags", {})
    if not tags:
        raise ValueError("Generate a Modbus map before testing")
    plc = Server(("127.0.0.1", 0), Handler)
    plc.plc = Plc(tags)
    thread = threading.Thread(target=plc.serve_forever, daemon=True)
    thread.start()
    proc = None
    temporary = tempfile.TemporaryDirectory(prefix="studio-modbus-")
    scratch = temporary.name
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(0.25)
            # Reserve a separate command port until just before the child starts.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as command:
                command.bind(("127.0.0.1", 0))
                command_port = command.getsockname()[1]
            cfg["modbus"].update(host="127.0.0.1", port=plc.server_address[1],
                                  poll_interval_ms=50, timeout_s=1)
            cfg.setdefault("daemon", {}).update(
                cmd_port=command_port, telemetry_sink=f"127.0.0.1:{receiver.getsockname()[1]}",
                poll_interval_ms=50)
            config = Path(scratch) / "hwd.json"
            config.write_text(json.dumps(cfg), encoding="utf-8")
            with open(Path(scratch) / "daemon.log", "w+", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    [sys.executable, daemon_main_path(), "--config", str(config), "--sim", "--modbus-live"],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                deadline = time.monotonic() + timeout

                def receive(predicate):
                    while time.monotonic() < deadline:
                        if proc.poll() is not None:
                            log.seek(0)
                            raise RuntimeError("Modbus daemon exited: " + log.read()[-2000:])
                        try:
                            frame = json.loads(receiver.recv(65535))
                        except socket.timeout:
                            continue
                        if predicate(frame):
                            return frame
                    raise TimeoutError("Modbus test timed out waiting for valid telemetry/write acknowledgement")

                frame = receive(lambda f: f.get("t") == "tags" and f.get("tags", {}).get("sys.modbus_online") is True and all(
                    f.get("tags", {}).get(tag) is not None and
                    f.get("q", {}).get(tag, "good") not in ("bad", "stale") for tag in tags))
                writes = []
                for tag, spec in tags.items():
                    if not spec.get("writable"):
                        continue
                    old = frame["tags"][tag]
                    value = (not old if spec.get("type") == "bool" else
                             spec.get("enum", [])[0] if spec.get("enum") else
                             7 * spec.get("scale", 1) + spec.get("offset", 0))
                    request_id = "studio-test-" + str(len(writes))
                    receiver.sendto(json.dumps({"cmd": "set", "id": request_id,
                                                "tag": tag, "value": value}).encode(),
                                    ("127.0.0.1", command_port))
                    ack = receive(lambda f: f.get("t") == "ack" and f.get("id") == request_id)
                    if not ack.get("ok"):
                        raise RuntimeError(f"Write failed for {tag}: {ack.get('err')}")
                    receive(lambda f: f.get("t") == "tags" and f.get("tags", {}).get(tag) == value)
                    writes.append(tag)
                if before != fingerprint(root):
                    raise RuntimeError("Project changed during the test; run it again")
                result = {"status": "passed", "fingerprint": before, "timestamp": time.time(),
                          "transport": "Modbus TCP via local PLC simulator and hmi-hwd",
                          "tags": {tag: frame["tags"][tag] for tag in tags}, "writes": writes}
                report.parent.mkdir(exist_ok=True)
                report.write_text(json.dumps(result, indent=2), encoding="utf-8")
                return result
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        plc.shutdown()
        plc.server_close()
        thread.join(timeout=2)
        temporary.cleanup()


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", help="project bundle directory")
    args = parser.parse_args()
    print(json.dumps(check_project(args.project), indent=2))
