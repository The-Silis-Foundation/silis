import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.mcp.protocol import SilisMCPServer
from core.mcp.registry import SilisMCPContext


class TestPass22McpSessionResilience(unittest.TestCase):
    def test_initialize_with_stale_session_id_succeeds_and_issues_new_sid(self):
        ctx = SilisMCPContext(ide=None)
        srv = SilisMCPServer(context=ctx, port=0)
        port = srv.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/mcp",
                data=json.dumps({
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                }).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": "old-dead-sid-12345678",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                new_sid = resp.headers.get("Mcp-Session-Id")
                self.assertTrue(new_sid)
                self.assertNotEqual(new_sid, "old-dead-sid-12345678")
                body = json.loads(resp.read().decode("utf-8"))
                self.assertIn("result", body)
        finally:
            srv.stop()

    def test_remote_mode_logs_delete_404_and_initialize_and_rehydrates_unknown_sid(self):
        ctx = SilisMCPContext(ide=None, remote_mode=True)
        srv = SilisMCPServer(context=ctx, port=0, token="test-tok", remote_mode=True)
        port = srv.start()
        logs = []
        try:
            with patch("core.mcp.protocol._emit_term_line", side_effect=lambda m: logs.append(str(m))):
                # 1. initialize logs new sid
                init_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}',
                    headers={"Content-Type": "application/json", "Authorization": "Bearer test-tok"},
                    method="POST",
                )
                with urllib.request.urlopen(init_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    sid = resp.headers.get("Mcp-Session-Id")
                self.assertTrue(any("initialize" in ln and "-> 200" in ln for ln in logs))

                # 2. Unknown stale Mcp-Session-Id from prior server restart rehydrates cleanly in remote_mode
                rehyd_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=b'{"jsonrpc":"2.0","id":2,"method":"ping"}',
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer test-tok",
                        "Mcp-Session-Id": "deadbeef11223344",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(rehyd_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(resp.headers.get("Mcp-Session-Id"))
                self.assertTrue(any("rehydrated" in ln and "deadbeef" in ln for ln in logs))

                # 3. DELETE terminates active session and logs 204; subsequent POST with deleted sid returns 404 and logs it
                del_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    headers={"Authorization": "Bearer test-tok", "Mcp-Session-Id": sid},
                    method="DELETE",
                )
                with urllib.request.urlopen(del_req, timeout=5) as del_resp:
                    self.assertEqual(del_resp.status, 204)
                self.assertTrue(any("DELETE /mcp" in ln and "-> 204" in ln for ln in logs))

                dead_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=b'{"jsonrpc":"2.0","id":3,"method":"ping"}',
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer test-tok",
                        "Mcp-Session-Id": sid,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(dead_req, timeout=5)
                self.assertEqual(cm.exception.code, 404)
                self.assertTrue(any("-> 404 (session_not_found)" in ln for ln in logs))
                # Never leak bearer token in logs
                self.assertFalse(any("test-tok" in ln for ln in logs))
        finally:
            srv.stop()

    def test_remote_sync_ide_project_skips_eager_webengine_boot(self):
        calls = []

        class _FakeIDE:
            cwd = "/tmp/other"
            project_config = {"top_module": "counter8"}
            active_pdk = None

            def open_project(self, p):
                calls.append(("open_project", p))

            def switch_world(self, w):
                calls.append(("switch_world", w))

            def set_active_pdk(self, pdk):
                calls.append(("set_active_pdk", pdk))

            def _discover_latest_schematic(self, r, t):
                return "/tmp/x.json"

            def load_and_show_schematic(self):
                calls.append(("load_and_show_schematic",))

            def _discover_latest_waveform(self, r):
                return "/tmp/x.vcd"

            def load_and_show_waveform(self):
                calls.append(("load_and_show_waveform",))

        ctx = SilisMCPContext(ide=_FakeIDE(), remote_mode=True)
        ctx._sync_ide_project("/tmp/proj", "sky130A")
        names = [c[0] for c in calls]
        self.assertIn("open_project", names)
        self.assertNotIn("load_and_show_schematic", names)
        self.assertNotIn("load_and_show_waveform", names)


if __name__ == "__main__":
    unittest.main()
