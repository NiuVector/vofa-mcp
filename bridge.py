"""Local serial owner, JustFloat fan-out and a live VOFA+ command profile.

Python 3.10+, pyserial. No serial port is opened until explicitly requested.
All listeners bind to loopback. No motor command is issued on connect/close.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import struct
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from urllib import request, error, parse

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "runtime.json"
TAIL = bytes.fromhex("0000807f")
MAX_BODY = 256_000


class BridgeError(Exception):
    def __init__(self, message: str, code: int = 400):
        super().__init__(message)
        self.code = code


def command_bytes(value: str) -> bytes:
    if not isinstance(value, str):
        raise BridgeError("command must be ASCII text")
    value = value.removesuffix("!")
    if not value or len(value) > 31 or any(ord(c) < 32 or ord(c) > 126 or c == "!" for c in value):
        raise BridgeError("send one printable ASCII command, up to 31 characters")
    if "%" in value:
        raise BridgeError("replace the control's parameter placeholder with a number")
    return (value + "!").encode("ascii")


def load_profile(path: Path) -> dict:
    """Validate native .cmds.json and give every individual command a stable id."""
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_BODY:
            raise ValueError("profile too large")
        doc = json.loads(raw.decode("utf-8-sig"))
        if doc.get("type") != "cmds" or doc.get("vnumber") != 100:
            raise ValueError("expected VOFA+ 1.3 .cmds.json, vnumber 100")
        groups = []
        rows = []

        def walk(node, prefix=()):
            if not isinstance(node, dict):
                raise ValueError("invalid command node")
            name = str(node.get("name", ""))[:120]
            names = (*prefix, name)
            children = node.get("subCmds", [])
            if node.get("is_group"):
                if not isinstance(children, list):
                    raise ValueError("invalid command group")
                groups.append(" / ".join(names))
                for child in children:
                    walk(child, names)
                return
            if node.get("hex_on"):
                raise ValueError("this motor bridge supports ASCII command profiles")
            text = bytes.fromhex(node.get("cmd_hex", "")).decode("ascii")
            template = "%f" in text
            command_bytes(text.replace("%f", "0"))
            rows.append({
                "id": str(len(rows)),
                "name": name,
                "group": " / ".join(names[:-1]),
                "command": text,
                "template": template,
                "note": str(node.get("intro", ""))[:600],
            })
            if len(rows) > 512:
                raise ValueError("too many commands")

        walk(doc["ctx"])
        return {
            "name": str(doc["ctx"].get("name", "")),
            "revision": hashlib.sha256(raw).hexdigest(),
            "commands": rows,
        }
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise BridgeError(f"profile cannot be loaded: {exc}") from exc


@dataclass
class Write:
    number: int
    epoch: int
    deadline: float
    data: bytes
    source: str
    future: asyncio.Future


class Bridge:
    def __init__(self, *, token=None, factory=None, interval=.10):
        self.token = token or secrets.token_urlsafe(32)
        self.factory = factory
        self.interval = interval
        self.serial = None
        self.port = None
        self.baud = 115200
        self.epoch = 0
        self.error = None
        self.read_task = None
        self.worker = None
        self.lock = asyncio.Lock()
        self.pending = asyncio.Queue(maxsize=64)
        self.clients = {}
        self.frames = deque(maxlen=10_000)
        self.events = deque(maxlen=256)
        self.dedupe = OrderedDict()
        self.frame_sequence = 0
        self.write_sequence = 0
        self.rx_bytes = 0
        self.tx_bytes = 0
        self.bad_frames = 0
        self.frame_buffer = bytearray()
        self.profile_path = None
        self.last_write = 0.0
        self.data_server = None
        self.api_server = None
        self.shutting_down = False
        self.stop_event = asyncio.Event()

    async def start(self, data_port=8765, api_port=8766):
        self.data_server = await asyncio.start_server(self.tcp_client, "127.0.0.1", data_port, limit=4096)
        try:
            self.api_server = await asyncio.start_server(self.http_client, "127.0.0.1", api_port, limit=8192)
        except BaseException:
            self.data_server.close()
            await self.data_server.wait_closed()
            raise
        self.worker = asyncio.create_task(self.write_loop())
        return self

    @property
    def data_port(self):
        return self.data_server.sockets[0].getsockname()[1]

    @property
    def api_port(self):
        return self.api_server.sockets[0].getsockname()[1]

    def event(self, kind, **fields):
        self.events.append({"time": time.time(), "kind": kind, **fields})

    async def open(self, port, baud=115200):
        if not isinstance(port, str) or not port or not isinstance(baud, int) or not 300 <= baud <= 3_000_000:
            raise BridgeError("invalid serial port or baud rate")
        async with self.lock:
            if self.serial:
                if self.port == port and self.baud == baud:
                    return self.status()
                raise BridgeError("close the current port before changing it", 409)

            def create():
                if self.factory:
                    return self.factory(port, baud)
                import serial
                obj = serial.serial_for_url(port, do_not_open=True)
                obj.baudrate = baud
                obj.timeout = .05
                obj.write_timeout = .5
                obj.dtr = False
                obj.rts = False
                obj.open()
                return obj

            try:
                self.serial = await asyncio.to_thread(create)
            except Exception as exc:
                self.error = str(exc)
                raise BridgeError(f"serial open failed: {exc}", 409) from exc
            self.epoch += 1
            self.port, self.baud, self.error = port, baud, None
            self.frame_buffer.clear()
            self.read_task = asyncio.create_task(self.read_loop(self.serial, self.epoch))
            self.event("serial_open", port=port, baud=baud, epoch=self.epoch)
            return self.status()

    def fail_pending(self, reason):
        while not self.pending.empty():
            item = self.pending.get_nowait()
            if not item.future.done():
                item.future.set_result({"id": item.number, "status": "rejected", "reason": reason})
            self.pending.task_done()

    async def close_serial(self):
        async with self.lock:
            obj, task = self.serial, self.read_task
            self.serial = None
            self.read_task = None
            self.epoch += 1
            self.fail_pending("serial connection closed; command discarded")
            if obj:
                try:
                    cancel = getattr(obj, "cancel_read", None)
                    if cancel:
                        cancel()
                except Exception:
                    pass
                if task and task is not asyncio.current_task():
                    await asyncio.gather(task, return_exceptions=True)
                await asyncio.to_thread(obj.close)
                self.event("serial_close", port=self.port)
            self.port = None

    async def read_loop(self, obj, epoch):
        try:
            while self.serial is obj and epoch == self.epoch:
                data = await asyncio.to_thread(obj.read, 4096)
                if data and self.serial is obj and epoch == self.epoch:
                    self.receive(data)
        except Exception as exc:
            if self.serial is obj:
                self.error = str(exc)
                self.serial = None
                self.port = None
                self.epoch += 1
                self.fail_pending("serial read failed; reconnect explicitly")
                await asyncio.to_thread(obj.close)
                self.event("serial_error", reason=str(exc))

    def receive(self, data):
        self.rx_bytes += len(data)
        for writer, queue in list(self.clients.items()):
            try:
                queue.put_nowait(data)
            except asyncio.QueueFull:
                # A slow consumer is disconnected, so no bytes are silently skipped.
                writer.close()
                self.clients.pop(writer, None)
                self.event("slow_client_disconnected")
        self.frame_buffer.extend(data)
        while (at := self.frame_buffer.find(TAIL)) >= 0:
            frame = bytes(self.frame_buffer[:at])
            del self.frame_buffer[:at + 4]
            if not frame or len(frame) % 4 or len(frame) > 256:
                self.bad_frames += 1
                continue
            values = struct.unpack("<" + "f" * (len(frame) // 4), frame)
            if not all(math.isfinite(x) for x in values):
                self.bad_frames += 1
                continue
            self.frame_sequence += 1
            self.frames.append({
                "seq": self.frame_sequence, "epoch": self.epoch,
                "time": time.time(), "values": values,
            })
        if len(self.frame_buffer) > 4096:
            self.frame_buffer.clear()
            self.bad_frames += 1

    def enqueue(self, data, source, request_id=None):
        if request_id:
            if not isinstance(request_id, str) or len(request_id) > 120:
                raise BridgeError("invalid request id")
            old = self.dedupe.get(request_id)
            if old:
                if old[0] != data:
                    raise BridgeError("request id was already used for another command", 409)
                return old[1]
        if not self.serial:
            raise BridgeError("serial is disconnected", 409)
        if self.pending.full():
            raise BridgeError("command queue is full", 429)
        future = asyncio.get_running_loop().create_future()
        self.write_sequence += 1
        self.pending.put_nowait(Write(
            self.write_sequence, self.epoch, time.monotonic() + 2,
            data, source, future,
        ))
        if request_id:
            self.dedupe[request_id] = (data, future)
            if len(self.dedupe) > 1024:
                self.dedupe.popitem(last=False)
        return future

    async def write_loop(self):
        while True:
            item = await self.pending.get()
            result = {"id": item.number, "status": "rejected"}
            try:
                delay = self.interval - (time.monotonic() - self.last_write)
                if delay > 0:
                    await asyncio.sleep(delay)
                async with self.lock:
                    if item.epoch != self.epoch or not self.serial:
                        result["reason"] = "connection changed; command discarded"
                    elif time.monotonic() > item.deadline:
                        result["reason"] = "queued command expired"
                    else:
                        try:
                            count = await asyncio.to_thread(self.serial.write, item.data)
                            if count != len(item.data):
                                raise IOError(f"partial write, {count}/{len(item.data)} bytes")
                            self.tx_bytes += count
                            self.last_write = time.monotonic()
                            result["status"] = "written"
                            # 'written' means delivered to the OS serial driver.
                            # MCU acceptance is separately observed in firmware telemetry.
                        except Exception as exc:
                            result["reason"] = f"serial write failed, delivery uncertain: {exc}"
                            self.error = result["reason"]
                            obj = self.serial
                            self.serial, self.port = None, None
                            self.epoch += 1
                            self.fail_pending("write failed; commands discarded")
                            if obj:
                                await asyncio.to_thread(obj.close)
                self.event("command", source=item.source, command=item.data.decode("ascii"), **result)
                if not item.future.done():
                    item.future.set_result(result)
            except asyncio.CancelledError:
                if not item.future.done():
                    item.future.set_result({"id": item.number, "status": "rejected", "reason": "bridge stopped"})
                raise
            finally:
                self.pending.task_done()

    async def tcp_client(self, reader, writer):
        queue = asyncio.Queue(maxsize=128)
        self.clients[writer] = queue

        async def pump():
            while True:
                data = await queue.get()
                writer.write(data)
                await asyncio.wait_for(writer.drain(), 1.0)
                queue.task_done()

        sender = asyncio.create_task(pump())
        buffer = bytearray()
        discard = False
        try:
            while data := await reader.read(2048):
                for byte in data:
                    if byte in (33, 10, 13):
                        if buffer and not discard:
                            try:
                                raw = command_bytes(buffer.decode("ascii"))
                                self.enqueue(raw, "vofa-tcp")
                            except (BridgeError, UnicodeError) as exc:
                                self.event("tcp_command_rejected", reason=str(exc))
                        elif discard:
                            self.event("tcp_command_rejected", reason="invalid or oversized command")
                        buffer.clear()
                        discard = False
                    elif byte < 32 or byte > 126 or len(buffer) >= 31:
                        discard = True
                    elif not discard:
                        buffer.append(byte)
        except (ConnectionError, OSError):
            pass
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            self.clients.pop(writer, None)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    def profile(self):
        if not self.profile_path:
            return {"name": "", "revision": "", "commands": []}
        return load_profile(self.profile_path)

    def status(self):
        latest = self.frames[-1] if self.frames and self.frames[-1]["epoch"] == self.epoch else None
        return {
            "connected": bool(self.serial), "port": self.port, "baud": self.baud,
            "epoch": self.epoch, "tcp_clients": len(self.clients),
            "pending": self.pending.qsize(), "rx_bytes": self.rx_bytes,
            "tx_bytes": self.tx_bytes, "latest": latest, "invalid_frames": self.bad_frames,
            "frame_sequence": self.frame_sequence,
            "profile": str(self.profile_path) if self.profile_path else None,
            "error": self.error, "events": list(self.events)[-12:],
        }

    async def route(self, method, target, body):
        url = parse.urlsplit(target)
        path, query = url.path, parse.parse_qs(url.query)
        if method == "GET":
            if path == "/status":
                return self.status()
            if path == "/profile":
                return self.profile()
            if path == "/frames":
                try:
                    after = int(query.get("after", ["0"])[0])
                except ValueError:
                    raise BridgeError("invalid frame cursor")
                rows = [x for x in self.frames if x["seq"] > after][:2000]
                return {
                    "frames": rows, "next": rows[-1]["seq"] if rows else after,
                    "dropped": bool(self.frames and after and after < self.frames[0]["seq"]-1),
                }
        if method == "POST":
            if path == "/send":
                future = self.enqueue(command_bytes(body.get("command")), "api", body.get("id"))
                return await asyncio.shield(future)
            if path == "/serial/open":
                return await self.open(body.get("port"), body.get("baud", 115200))
            if path == "/serial/close":
                await self.close_serial()
                return self.status()
            if path == "/profile":
                raw = body.get("path")
                if not isinstance(raw, str):
                    raise BridgeError("profile path is required")
                file = Path(raw).expanduser().resolve()
                result = load_profile(file)
                self.profile_path = file
                self.event("profile", path=str(file))
                return result
            if path == "/shutdown":
                self.stop_event.set()
                return {"status": "stopping"}
        raise BridgeError("unknown endpoint", 404)

    async def http_client(self, reader, writer):
        code, response = 200, None
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            lines = header.decode("ascii").split("\r\n")
            method, target, version = lines[0].split()
            headers = {}
            for line in lines[1:]:
                if line:
                    k, v = line.split(":", 1)
                    headers[k.lower()] = v.strip()
            if headers.get("transfer-encoding"):
                raise BridgeError("chunked requests unsupported")
            length = int(headers.get("content-length", "0"))
            if not 0 <= length <= MAX_BODY:
                raise BridgeError("body too large", 413)
            if method != "GET":
                if headers.get("origin"):
                    raise BridgeError("browser-origin write requests are disabled", 403)
                if not secrets.compare_digest(headers.get("x-bridge-key", ""), self.token):
                    raise BridgeError("invalid local API key", 403)
            raw = await asyncio.wait_for(reader.readexactly(length), 3) if length else b"{}"
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise BridgeError("expected JSON object")
            response = await self.route(method, target, body)
        except BridgeError as exc:
            code, response = exc.code, {"error": str(exc)}
        except (ValueError, UnicodeError, KeyError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError) as exc:
            code, response = 400, {"error": f"invalid request: {exc}"}
        except Exception as exc:
            code, response = 500, {"error": str(exc)}
        try:
            raw = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")
            writer.write((
                f"HTTP/1.1 {code} Response\r\nContent-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(raw)}\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n"
            ).encode("ascii") + raw)
            await writer.drain()
        except (OSError, ConnectionError):
            pass
        finally:
            writer.close()

    async def shutdown(self):
        self.shutting_down = True
        for server in [self.data_server, self.api_server]:
            if server:
                server.close()
                await server.wait_closed()
        await self.close_serial()
        for writer in list(self.clients):
            writer.close()
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)


def client_api(path, body=None, state_file=STATE):
    try:
        state = json.loads(state_file.read_text("utf-8"))
        data = json.dumps(body).encode() if body is not None else None
        req = request.Request(
            state["api"] + path, data=data,
            headers={"Content-Type": "application/json", "X-Bridge-Key": state["key"]},
        )
        with request.urlopen(req, timeout=5) as result:
            return json.load(result)
    except error.HTTPError as exc:
        raise BridgeError(exc.read().decode(), exc.code) from exc


async def serve(args):
    bridge = await Bridge().start(args.tcp, args.api)
    if args.profile:
        bridge.profile_path = Path(args.profile).resolve()
        bridge.profile()
    state = {"api": f"http://127.0.0.1:{bridge.api_port}", "tcp": bridge.data_port,
             "pid": os.getpid(), "key": bridge.token}
    # Binding both ports succeeds before writing state. A second instance cannot
    # replace this instance's key or touch the hardware port.
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE)
    print(json.dumps({k: v for k, v in state.items() if k != "key"}), flush=True)
    try:
        if args.serial:
            await bridge.open(args.serial, args.baud)
        await bridge.stop_event.wait()
    finally:
        await bridge.shutdown()
        try:
            if json.loads(STATE.read_text())["pid"] == os.getpid():
                STATE.unlink()
        except (FileNotFoundError, ValueError):
            pass


def record(args):
    cursor = client_api("/status")["frame_sequence"]
    end = time.monotonic() + args.seconds
    with Path(args.output).open("x", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        width = None
        epoch = None
        while time.monotonic() < end:
            result = client_api(f"/frames?after={cursor}")
            if result["dropped"]:
                raise BridgeError("capture fell behind; frames expired")
            for row in result["frames"]:
                values = row["values"]
                if width is None:
                    width, epoch = len(values), row["epoch"]
                    writer.writerow(["seq", "epoch", "host_time", *[f"I{i}" for i in range(width)]])
                if len(values) != width or row["epoch"] != epoch:
                    raise BridgeError("serial connection or channel layout changed during capture")
                writer.writerow([row["seq"], row["epoch"], row["time"], *values])
            cursor = result["next"]
            file.flush()
            time.sleep(.1)


def install_widget(args):
    source = ROOT / "SharedSerial" / "SharedSerial.qml"
    target = Path(args.vofa).resolve().parent / "plugins" / "widgets" / "SharedSerial"
    target.mkdir(exist_ok=True, parents=True)
    destination = target / source.name
    if destination.exists() and destination.read_bytes() != source.read_bytes():
        backup = destination.with_suffix(f".qml.bak-{time.time_ns()}")
        shutil.copy2(destination, backup)
    shutil.copy2(source, destination)
    print(f"Installed {destination}")
    print("Restart VOFA+ when convenient, then add SharedSerial once from the widgets panel.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--serial")
    p.add_argument("--baud", type=int, default=115200)
    p.add_argument("--tcp", type=int, default=8765)
    p.add_argument("--api", type=int, default=8766)
    p.add_argument("--profile")
    sub.add_parser("status")
    p = sub.add_parser("connect")
    p.add_argument("port")
    p.add_argument("--baud", type=int, default=115200)
    sub.add_parser("disconnect")
    sub.add_parser("stop-service")
    p = sub.add_parser("send")
    p.add_argument("command")
    p.add_argument("--id", help="idempotency key, reuse only when retrying the same command")
    p = sub.add_parser("profile")
    p.add_argument("file")
    p = sub.add_parser("record")
    p.add_argument("output")
    p.add_argument("--seconds", type=float, default=10)
    p = sub.add_parser("install-widget")
    p.add_argument("--vofa", required=True, help="path to the installed VOFA+ executable")
    args = parser.parse_args()
    try:
        if args.action == "serve":
            asyncio.run(serve(args))
        elif args.action == "record":
            record(args)
        elif args.action == "install-widget":
            install_widget(args)
        else:
            endpoint, body = {
                "status": ("/status", None),
                "connect": ("/serial/open", {"port": getattr(args, "port", None), "baud": getattr(args, "baud", 115200)}),
                "disconnect": ("/serial/close", {}),
                "stop-service": ("/shutdown", {}),
                "send": ("/send", {"command": getattr(args, "command", ""), "id": getattr(args, "id", None) or secrets.token_hex(12)}),
                "profile": ("/profile", {"path": str(Path(getattr(args, "file", ".")).resolve())}),
            }[args.action]
            print(json.dumps(client_api(endpoint, body), ensure_ascii=False, indent=2))
    except (BridgeError, OSError, error.URLError) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
