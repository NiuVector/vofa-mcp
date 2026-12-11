"""Verify MCP schemas and the real stdio transport without issuing board commands."""
import json
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import struct
import tempfile
import unittest
from unittest.mock import patch

import mcp_server
from bridge import Bridge


class McpTest(unittest.TestCase):
    def setUp(self):
        self.server = mcp_server.Server()
        self.server.handle({"jsonrpc":"2.0","id":1,"method":"initialize",
                            "params":{"protocolVersion":"2025-11-25"}})

    def invoke(self, name, arguments=None):
        return self.server.handle({
            "jsonrpc":"2.0","id":4,"method":"tools/call",
            "params":{"name":name,"arguments":arguments or {}},
        })

    def test_tools_and_validation(self):
        reply = self.server.handle({"jsonrpc":"2.0","id":2,"method":"tools/list"})
        self.assertEqual(len(reply["result"]["tools"]), 7)
        for name, args in [
            ("vofa_send_command", {"command":"s=150!"}),
            ("vofa_read_frames", {"limit":1001}),
            ("vofa_read_frames", {"after":True}),
            ("vofa_status", {"extra":"x"}),
            ([], {}),
        ]:
            self.assertEqual(self.invoke(name,args)["error"]["code"], -32602)
        self.assertIsNone(self.server.handle({
            "jsonrpc":"2.0","method":"notifications/initialized"}))

    def test_tool_routes_use_shared_api(self):
        with patch.object(mcp_server, "client_api", return_value={"status":"written"}) as api:
            value = self.invoke("vofa_send_command", {
                "command":"filter=1!", "request_id":"once-01"})["result"]
            self.assertFalse(value["isError"])
            api.assert_called_once_with("/send", {"command":"filter=1!", "id":"once-01"})
        with patch.object(mcp_server, "client_api", return_value={"status":"rejected"}) as api:
            self.assertTrue(self.invoke("vofa_send_command", {
                "command":"filter=1!", "request_id":"once-02"})["result"]["isError"])
        with patch.object(mcp_server, "client_api", return_value={
            "frames":[{"seq":7,"values":[1]},{"seq":8,"values":[2]}],
            "next":8, "dropped":False}):
            value=self.invoke("vofa_read_frames",{"after":6,"limit":1})["result"]["structuredContent"]
            self.assertEqual(value["next"],7)
            self.assertEqual(len(value["frames"]),1)
        with patch.object(mcp_server, "client_api", side_effect=mcp_server.BridgeError("disconnected",409)):
            self.assertTrue(self.invoke("vofa_status")["result"]["isError"])

    def test_stdio_initialize_discovery_and_unavailable_bridge(self):
        rows = [
            {"jsonrpc":"2.0","id":1,"method":"initialize",
             "params":{"protocolVersion":"2025-06-18","capabilities":{},
                       "clientInfo":{"name":"bridge-test","version":"1"}}},
            {"jsonrpc":"2.0","method":"notifications/initialized"},
            {"jsonrpc":"2.0","id":2,"method":"tools/list"},
            {"jsonrpc":"2.0","id":3,"method":"tools/call",
             "params":{"name":"vofa_status","arguments":{}}},
            {"jsonrpc":"2.0","id":4,"method":"tools/call",
             "params":{"name":"vofa_commands","arguments":{}}},
        ]
        with tempfile.TemporaryDirectory() as folder:
            env={**os.environ,"VOFA_BRIDGE_STATE":str(Path(folder)/"missing-runtime.json")}
            result=subprocess.run(
                [sys.executable,str(Path(__file__).with_name("mcp_server.py"))],
                input="".join(json.dumps(r)+"\n" for r in rows),
                text=True,capture_output=True,encoding="utf-8",check=True,env=env,
            )
        replies=[json.loads(r) for r in result.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies],[1,2,3,4])
        self.assertEqual(replies[0]["result"]["protocolVersion"],"2025-06-18")
        self.assertEqual(len(replies[1]["result"]["tools"]),7)
        status=replies[2]["result"]
        self.assertTrue(status["isError"])
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertEqual(result.stderr,"")


class EndToEndMcpTest(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_to_http_to_pyserial_to_two_tcp_readers(self):
        bridge=await Bridge(interval=.02).start(0,0)
        peers=[]
        process=None
        try:
            await bridge.open("loop://")
            for _ in range(2):
                peers.append(await asyncio.open_connection("127.0.0.1",bridge.data_port))
            await asyncio.sleep(.02)
            with tempfile.TemporaryDirectory() as folder:
                state=Path(folder)/"runtime.json"
                state.write_text(json.dumps({"api":f"http://127.0.0.1:{bridge.api_port}","key":bridge.token}))
                env={**os.environ,"VOFA_BRIDGE_STATE":str(state)}
                process=await asyncio.create_subprocess_exec(
                    sys.executable,str(Path(__file__).with_name("mcp_server.py")),
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,env=env)
                async def rpc(number,method,params=None):
                    message={"jsonrpc":"2.0","id":number,"method":method}
                    if params is not None:message["params"]=params
                    process.stdin.write((json.dumps(message)+"\n").encode())
                    await process.stdin.drain()
                    return json.loads(await asyncio.wait_for(process.stdout.readline(),2))
                await rpc(1,"initialize",{"protocolVersion":"2025-11-25"})
                status=await rpc(10,"tools/call",{"name":"vofa_status","arguments":{}})
                self.assertTrue(status["result"]["structuredContent"]["connected"])
                self.assertEqual(status["result"]["structuredContent"]["tcp_clients"],2)
                result=await rpc(2,"tools/call",{"name":"vofa_send_command","arguments":{
                    "command":"filter=1!","request_id":"full-stack-once"}})
                self.assertEqual(result["result"]["structuredContent"]["status"],"written")
                for reader,_ in peers:
                    self.assertEqual(await asyncio.wait_for(reader.readexactly(9),1),b"filter=1!")
                # End the echoed ASCII fragment before delivering a mock board frame.
                frame=struct.pack("<21f",*range(21))+bytes.fromhex("0000807f")
                await asyncio.to_thread(bridge.serial.write,bytes.fromhex("0000807f")+frame)
                for reader,_ in peers:
                    await asyncio.wait_for(reader.readexactly(4+len(frame)),1)
                result=await rpc(3,"tools/call",{"name":"vofa_read_frames","arguments":{"limit":1}})
                self.assertEqual(result["result"]["structuredContent"]["frames"][0]["values"],list(range(21)))
                again=await rpc(4,"tools/call",{"name":"vofa_send_command","arguments":{
                    "command":"filter=1!","request_id":"full-stack-once"}})
                self.assertEqual(again["result"]["structuredContent"]["status"],"written")
                self.assertEqual(bridge.tx_bytes,9)
                process.stdin.close()
                await process.wait()
                self.assertEqual(await process.stderr.read(),b"")
        finally:
            if process and process.returncode is None:
                process.kill()
                await process.wait()
            for _,writer in peers:
                writer.close()
                await writer.wait_closed()
            await bridge.shutdown()


if __name__=="__main__":
    unittest.main(verbosity=2)
