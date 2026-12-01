import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from workbench.runtime import RuntimeConfigManager
from workbench.store import Repository
from workbench.toapis import ToAPIsError


class ImageWorkflowTests(unittest.TestCase):
    def run_flow(self, uncertain=False):
        import app

        with tempfile.TemporaryDirectory(prefix="toapis-rest-workflow-") as temp:
            repo = Repository(Path(temp) / "data")
            repo.save_account("AI 测试", {
                "content_lane": "AI", "positioning": "分享实用 AI 知识",
                "audience": "职场人", "tone": "具体自然",
            })
            runtime = RuntimeConfigManager([], False, {
                "region": "com", "api_key": "test-only-rest-key", "image_model": "gpt-image-2",
            })
            docs = MagicMock()
            docs.get_model_docs.return_value = "**prompt (string, required)**\n文字描述\n\n**size (string)**\n允许 `1:1`、`2:3`。"
            docs.list_models.side_effect = AssertionError("REST image submission must not depend on the broken MCP catalog")
            rest = MagicMock()
            rest.__enter__.return_value = rest
            rest.generate_image.return_value = {"state": "running", "task_id": "task_img_test", "poll_after_seconds": 5}
            if uncertain:
                rest.generate_image.side_effect = ToAPIsError("connection lost", uncertain=True)
            rest.get_generation.return_value = {
                "state": "completed", "task_id": "task_img_test",
                "result": {"data": [{"url": "https://files.toapis.com/generated/example.png"}]},
            }
            png = b"\x89PNG\r\n\x1a\nfixture"
            with patch.object(app, "DATA", repo), patch.object(app, "RUNTIME", runtime), \
                    patch.object(app, "toapis_client", return_value=docs), \
                    patch.object(app, "ToAPIsRESTClient", return_value=rest), \
                    patch.object(app, "download_result", return_value=(png, "image/png")):
                server = ThreadingHTTPServer(("127.0.0.1", 0), app.WorkbenchHandler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = "http://127.0.0.1:{}".format(server.server_port)

                def request(path, payload=None):
                    data = json.dumps(payload).encode() if payload is not None else None
                    req = urllib.request.Request(base + path, data=data, headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=5) as response:
                        return response.status, json.load(response)

                try:
                    payload = {"client_request_id": "toapis-rest-http-flow-123456", "prompt": "A cover", "aspect_ratio": "2:3"}
                    status, record = request("/api/note-images/generate", payload)
                    self.assertEqual(status, 202)
                    self.assertEqual(record["transport"], "rest")
                    self.assertNotIn("test-only-rest-key", json.dumps(record))
                    # Repeating the same local request cannot create another paid submission.
                    _, repeated = request("/api/note-images/generate", payload)
                    self.assertEqual(repeated["client_request_id"], record["client_request_id"])
                    rest.generate_image.assert_called_once_with("gpt-image-2", {"prompt": "A cover", "size": "2:3"})
                    _, final = request("/api/toapis/generations/" + record["client_request_id"])
                    if uncertain:
                        self.assertEqual(final["state"], "unknown")
                        self.assertEqual(final["task_id"], "")
                        rest.get_generation.assert_not_called()
                    else:
                        self.assertEqual(final["state"], "completed")
                        self.assertEqual(final["transport"], "rest")
                        self.assertEqual(final["asset"]["media_type"], "image")
                        self.assertNotIn("path", final["asset"])
                        rest.get_generation.assert_called_once_with("task_img_test")
                        with urllib.request.urlopen(base + final["asset"]["url"], timeout=5) as response:
                            self.assertEqual(response.read(), png)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

    def test_rest_image_submission_polling_and_local_media_delivery(self):
        self.run_flow()

    def test_uncertain_rest_submission_is_never_resubmitted_or_polled_without_task_id(self):
        self.run_flow(uncertain=True)
