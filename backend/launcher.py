"""Chrome Native Messaging host for the two local FishHelper services (Windows)."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]
HOME = ROOT / "data" / "launcher"
NAME = "com.fishhelper.launcher"
REGISTRY = r"Software\Google\Chrome\NativeMessagingHosts" + "\\" + NAME
MANIFEST = HOME / (NAME + ".json")
SERVICES = {
    "bge": (8766, "fishhelper-embeddings", "start-bge-m3.cmd"),
    "app": (8765, "fishhelper", "start-fishhelper-bge.cmd"),
}
MODEL = "BAAI/bge-m3"


def extension_id(root):
    # Chromium hashes the UTF-16 Windows path for unpacked extensions without a key.
    path = str(root)
    digest = hashlib.sha256((path[0].upper() + path[1:]).encode("utf-16le")).hexdigest()
    return digest[:32].translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))


def register(identifier):
    import winreg
    if not re.fullmatch("[a-p]{32}", identifier):
        raise ValueError("Invalid Chrome extension ID")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REGISTRY) as key:
            if Path(winreg.QueryValue(key, "")) != MANIFEST:
                raise RuntimeError("A different FishHelper launcher is already registered")
    except FileNotFoundError:
        pass
    HOME.mkdir(parents=True, exist_ok=True)
    wrapper = HOME / "host.cmd"
    # Only Chrome's origin is passed to Python. No browser-provided shell commands.
    wrapper.write_text('@echo off\n"' + sys.executable + '" -I -B "%~dp0..\\..\\backend\\launcher.py" "%~1"\n',
                       encoding="mbcs")
    MANIFEST.write_text(json.dumps({
        "name": NAME, "type": "stdio", "description": "FishHelper local launcher",
        "path": str(wrapper), "allowed_origins": [f"chrome-extension://{identifier}/"],
    }), encoding="utf-8")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REGISTRY) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(MANIFEST))
    print("FishHelper launcher registered for", identifier)


def probe(key):
    port, name, _ = SERVICES[key]
    # Windows loopback may take slightly over two seconds to report a refused port.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        info = json.loads(response.read(2048))
        if response.status != 200 or not isinstance(info, dict) or info.get("service") != name:
            return "occupied"
        if info.get("status") != "ok" or info.get("model") != MODEL:
            return "other"
        return "ready"
    except ConnectionRefusedError:
        return "off"
    except (OSError, ValueError, http.client.HTTPException):
        return "occupied"
    finally:
        conn.close()


def snapshot():
    return {key: probe(key) for key in SERVICES}


@contextmanager
def start_lock():
    import msvcrt
    with (HOME / "start.lock").open("a+b") as lock:
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def spawn(key):
    # Fixed launchers only. Redirect all handles so closing the tab does not close the services.
    script = SERVICES[key][2]
    if not (ROOT / "data" / script).is_file():
        raise FileNotFoundError(script)
    cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    with (HOME / (key + ".log")).open("wb") as log:
        return subprocess.Popen([str(cmd), "/d", "/c", "data\\" + script], cwd=ROOT, env=env,
                                stdout=log, stderr=log, stdin=subprocess.DEVNULL, close_fds=True,
                                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


def handle(request, send):
    if request == {"action": "status"}:
        send({"state": snapshot(), "done": True})
        return
    if request != {"action": "start"}:
        send({"error": "invalid", "done": True})
        return
    with start_lock() as acquired:
        state = snapshot()
        if not acquired:
            send({"state": state, "error": "busy", "done": True})
            return
        if any(value not in ("ready", "off") for value in state.values()):
            send({"state": state, "error": "occupied", "done": True})
            return
        for key in SERVICES:
            if state[key] == "ready":
                continue
            state[key] = "starting"
            send({"state": state, "done": False})
            try:
                proc = spawn(key)
            except OSError:
                state[key] = "failed"
                send({"state": state, "error": "launch", "done": True})
                return
            deadline = time.monotonic() + 180
            while probe(key) != "ready":
                if proc.poll() is not None or time.monotonic() >= deadline:
                    state[key] = "failed"
                    send({"state": state, "error": "launch", "done": True})
                    return
                time.sleep(1)
            state[key] = "ready"
        state = snapshot()
        send({"state": state, "done": True, "error": None if all(v == "ready" for v in state.values()) else "launch"})


def send_message(message):
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(struct.pack("<I", len(body)) + body)
    sys.stdout.buffer.flush()


def native(origin):
    import msvcrt
    if origin not in json.loads(MANIFEST.read_text(encoding="utf-8"))["allowed_origins"]:
        return 1
    for stream in (sys.stdin, sys.stdout):
        msvcrt.setmode(stream.fileno(), os.O_BINARY)
    header = sys.stdin.buffer.read(4)
    if len(header) != 4:
        return 1
    size, = struct.unpack("<I", header)
    if not 1 <= size <= 128:
        return 1
    body = sys.stdin.buffer.read(size)
    if len(body) != size:
        return 1
    try:
        handle(json.loads(body), send_message)
    except (ValueError, OSError):
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--register"]:
        register(sys.argv[2] if len(sys.argv) == 3 else extension_id(ROOT))
    elif len(sys.argv) > 1 and sys.argv[1].startswith("chrome-extension://"):
        sys.exit(native(sys.argv[1]))
    else:
        sys.exit(1)
