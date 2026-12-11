"""Integration tests use a simulated serial device; never touch a COM port."""
import asyncio
import json
from pathlib import Path
import queue
import struct
import tempfile
import threading
import time
import unittest

from bridge import Bridge, BridgeError, command_bytes, load_profile


class FakeSerial:
    def __init__(self):
        self.incoming = queue.Queue()
        self.writes = []
        self.closed = False
        self.writes_lock = threading.Lock()

    def read(self, count):
        try:
            return self.incoming.get(timeout=.03)
        except queue.Empty:
            return b""

    def write(self, data):
        if self.closed:
            raise OSError("disconnected")
        with self.writes_lock:
            self.writes.append(bytes(data))
        return len(data)

    def cancel_read(self):
        self.incoming.put(b"")

    def close(self):
        self.closed = True
        self.cancel_read()


async def http(port, path, body=None, key=None, origin=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    payload = json.dumps(body).encode() if body is not None else b""
    lines = [f"{'POST' if body is not None else 'GET'} {path} HTTP/1.1",
             "Host: 127.0.0.1", f"Content-Length: {len(payload)}"]
    if key:
        lines.append("X-Bridge-Key: " + key)
    if origin:
        lines.append("Origin: " + origin)
    writer.write(("\r\n".join(lines)+"\r\n\r\n").encode()+payload)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), 3)
    writer.close()
    await writer.wait_closed()
    head, data = raw.split(b"\r\n\r\n", 1)
    return int(head.split()[1]), json.loads(data)


class SharedBridgeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.devices = []
        def factory(port, baud):
            self.assertEqual(port, "SIMULATED")
            device = FakeSerial()
            self.devices.append(device)
            return device
        self.bridge = await Bridge(factory=factory, interval=.03).start(0, 0)
        await self.bridge.open("SIMULATED")
        self.device = self.devices[0]
        self.sockets = []

    async def asyncTearDown(self):
        for _, writer in self.sockets:
            writer.close()
            await writer.wait_closed()
        await self.bridge.shutdown()

    async def client(self):
        pair = await asyncio.open_connection("127.0.0.1", self.bridge.data_port)
        self.sockets.append(pair)
        await asyncio.sleep(.01)
        return pair

    async def api(self, path, body=None, key=True, origin=None):
        return await http(self.bridge.api_port, path, body,
                          self.bridge.token if key else None, origin)

    async def test_two_readers_share_one_serial_and_frames(self):
        r1, _ = await self.client()
        r2, _ = await self.client()
        frame = struct.pack("<21f", *range(21)) + bytes.fromhex("0000807f")
        self.device.incoming.put(frame[:11])
        self.device.incoming.put(frame[11:77])
        self.device.incoming.put(frame[77:])
        self.assertEqual(await asyncio.wait_for(r1.readexactly(len(frame)), 1), frame)
        self.assertEqual(await asyncio.wait_for(r2.readexactly(len(frame)), 1), frame)
        code, data = await self.api("/frames")
        self.assertEqual(code, 200)
        self.assertEqual(data["frames"][0]["values"], list(range(21)))
        self.assertEqual(len(self.devices), 1)
        await self.bridge.open("SIMULATED")
        self.assertEqual(len(self.devices), 1)

    async def test_complete_commands_cannot_interleave(self):
        _, vofa = await self.client()
        vofa.write(b"s=1")
        await vofa.drain()
        code, data = await self.api("/send", {"command": "filter=1!", "id": "api-1"})
        self.assertEqual((code, data["status"]), (200, "written"))
        vofa.write(b"50!\r\np=0.0013!")
        await vofa.drain()
        await asyncio.sleep(.15)
        self.assertEqual(self.device.writes, [b"filter=1!", b"s=150!", b"p=0.0013!"])
        # Retrying an API request returns the original result, without replay.
        _, retry = await self.api("/send", {"command": "filter=1", "id": "api-1"})
        self.assertEqual(retry, data)
        self.assertEqual(len(self.device.writes), 3)
        code, _ = await self.api("/send", {"command": "m=2", "id": "api-1"})
        self.assertEqual(code, 409)

    async def test_pending_commands_discarded_on_disconnect(self):
        self.bridge.last_write = time.monotonic()
        self.bridge.interval = .15
        first = self.bridge.enqueue(b"s=100!", "test", "old")
        second = self.bridge.enqueue(b"m=2!", "test")
        await self.bridge.close_serial()
        await self.bridge.open("SIMULATED")
        self.assertEqual((await first)["status"], "rejected")
        self.assertEqual((await second)["status"], "rejected")
        await asyncio.sleep(.2)
        self.assertEqual(self.devices[-1].writes, [])
        result = await self.bridge.enqueue(b"filter=1!", "new")
        self.assertEqual(result["status"], "written")
        self.assertEqual(self.devices[-1].writes, [b"filter=1!"])

    async def test_read_loss_is_visible_and_does_not_reconnect(self):
        class Broken:
            def read(self, n):
                raise OSError("USB unplugged")
            def close(self):
                pass
        await self.bridge.close_serial()
        self.bridge.factory = lambda *_: Broken()
        await self.bridge.open("SIMULATED")
        await asyncio.sleep(.05)
        self.assertFalse(self.bridge.serial)
        self.assertIn("USB unplugged", self.bridge.error)
        with self.assertRaises(BridgeError):
            self.bridge.enqueue(b"m=2!", "test")

    async def test_unfinished_tcp_command_is_discarded(self):
        _, writer = await self.client()
        writer.write(b"m=")
        await writer.drain()
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(.05)
        self.assertEqual(self.device.writes, [])

    async def test_native_profiles_reload_without_ui(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"cmds.json"
            def profile(value):
                return {"type":"cmds", "vnumber":100, "ctx":{
                    "name":"test", "is_group":True, "subCmds":[{
                        "name":value, "cmd_hex":value.encode().hex(),
                        "is_group":False, "hex_on":False}]}}
            path.write_text(json.dumps(profile("filter=0!")))
            code, data = await self.api("/profile", {"path":str(path)})
            self.assertEqual(code, 200)
            old_revision = data["revision"]
            path.write_text(json.dumps(profile("filter=1!")))
            _, data = await self.api("/profile")
            self.assertNotEqual(data["revision"], old_revision)
            self.assertEqual(data["commands"][0]["command"], "filter=1!")
            self.assertEqual(self.device.writes, [])

    async def test_write_api_requires_key_and_rejects_browser_origin(self):
        code, _ = await self.api("/send", {"command":"s=150!"}, key=False)
        self.assertEqual(code, 403)
        code, _ = await self.api("/send", {"command":"s=150!"}, origin="http://other-site")
        self.assertEqual(code, 403)
        for bad in ["m=2!s=150!", "s=150\n", "s=%f!", "x"*32]:
            code, _ = await self.api("/send", {"command":bad})
            self.assertEqual(code, 400)
        self.assertEqual(self.device.writes, [])

    async def test_slow_client_is_disconnected_and_other_client_receives_all(self):
        r1, _ = await self.client()
        await self.client()
        server_writers = list(self.bridge.clients)
        target = server_writers[1]
        backlog = asyncio.Queue(maxsize=1)
        backlog.put_nowait(b"old")
        self.bridge.clients[target] = backlog
        frame = struct.pack("<14f", *range(14))+bytes.fromhex("0000807f")
        self.bridge.receive(frame)
        self.assertEqual(await asyncio.wait_for(r1.readexactly(len(frame)), 1), frame)
        self.assertTrue(target.is_closing())
        self.assertNotIn(target, self.bridge.clients)


class PySerialLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_pyserial_loopback_and_two_network_clients(self):
        bridge = await Bridge(interval=.02).start(0, 0)
        pairs = []
        try:
            await bridge.open("loop://", 115200)
            for _ in range(2):
                pairs.append(await asyncio.open_connection("127.0.0.1", bridge.data_port))
            await asyncio.sleep(.02)
            # Loop transport echoes serial writes as board RX. No COM device is opened.
            frame = struct.pack("<21f", *range(21)) + bytes.fromhex("0000807f")
            await asyncio.to_thread(bridge.serial.write, frame)
            for reader, _ in pairs:
                self.assertEqual(await asyncio.wait_for(reader.readexactly(len(frame)), 1), frame)
            code, result = await http(bridge.api_port, "/send", {"command":"filter=1!","id":"real-loop"}, bridge.token)
            self.assertEqual((code, result["status"]), (200,"written"))
            for reader, _ in pairs:
                self.assertEqual(await asyncio.wait_for(reader.readexactly(9), 1), b"filter=1!")
            self.assertEqual(bridge.frames[-1]["values"], tuple(range(21)))
        finally:
            for _, writer in pairs:
                writer.close()
                await writer.wait_closed()
            await bridge.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
