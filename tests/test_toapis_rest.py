import io
import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from workbench.toapis import ToAPIsError, extract_result_url, generation_fields
from workbench.toapis_rest import MAX_RESPONSE_BYTES, ToAPIsRESTClient


class FakeResponse:
    def __init__(self, value):
        self.body = value if isinstance(value, bytes) else json.dumps(value).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass

    def read(self, size=-1):
        return self.body[:size] if size >= 0 else self.body


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return FakeResponse(value)


class ToAPIsRESTTests(unittest.TestCase):
    def client(self, transport, region="com"):
        with patch("workbench.toapis_rest.urllib.request.build_opener", return_value=transport):
            return ToAPIsRESTClient(region, "test-only-key")

    def test_submission_uses_official_region_endpoint_auth_and_exact_parameters(self):
        for region, endpoint in (("com", "https://toapis.com"), ("cn", "https://toapis.cn")):
            with self.subTest(region=region):
                transport = FakeTransport({"id": "task_img_123", "status": "queued"})
                params = {"prompt": "AI cover", "size": "2:3", "n": 1, "resolution": "1k"}
                with self.client(transport, region) as client:
                    result = client.generate_image("gpt-image-2", params)
                request = transport.requests[0]
                self.assertEqual(request.full_url, endpoint + "/v1/images/generations")
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("Authorization"), "Bearer test-only-key")
                self.assertEqual(json.loads(request.data), {"model": "gpt-image-2", **params})
                self.assertNotIn("model", params)
                self.assertEqual(result["state"], "running")
                self.assertEqual(result["task_id"], "task_img_123")
                self.assertGreaterEqual(result["poll_after_seconds"], 5)
                self.assertEqual(len(transport.requests), 1)
        with self.assertRaises(ValueError):
            ToAPIsRESTClient("https://untrusted.example", "test-only-key")

    def test_query_maps_completed_task_and_preserves_image_and_billing(self):
        payload = {
            "id": "task_img_123", "status": "completed",
            "result": {"type": "image", "data": [{"url": "https://files.toapis.com/generated/image.png"}]},
            "billing": {"status": "settled", "credits": "3", "cost_usd": "0.015"},
        }
        transport = FakeTransport(payload)
        result = self.client(transport).get_generation("task_img_123")
        self.assertEqual(transport.requests[0].get_method(), "GET")
        self.assertEqual(transport.requests[0].full_url, "https://toapis.com/v1/images/generations/task_img_123")
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["billing"], payload["billing"])
        self.assertEqual(extract_result_url(result), payload["result"]["data"][0]["url"])
        self.assertEqual(generation_fields(result)["task_id"], "task_img_123")

    def test_status_mapping_and_failure_errors_hide_key(self):
        for status, expected in (("queued", "running"), ("in_progress", "running"),
                                 ("completed", "completed"), ("failed", "failed")):
            with self.subTest(status=status):
                transport = FakeTransport({"id": "task_img_123", "status": status,
                                           "error": {"message": "rejected test-only-key"}})
                result = self.client(transport).get_generation("task_img_123")
                self.assertEqual(result["state"], expected)
                self.assertNotIn("test-only-key", json.dumps(result))

    def test_invalid_identifiers_and_reserved_generation_fields_never_send_requests(self):
        transport = FakeTransport()
        client = self.client(transport)
        for task_id in ("../secret", "task/123", "task?token=1", "task#fragment", "", "a" * 201):
            with self.subTest(task_id=task_id), self.assertRaises(ValueError):
                client.get_generation(task_id)
        for field in ("model", "client_request_id", "stream"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                client.generate_image("gpt-image-2", {"prompt": "cover", field: "forbidden"})
        self.assertEqual(transport.requests, [])

    def test_http_errors_are_redacted_and_submission_uncertainty_is_preserved(self):
        for status, uncertain in ((401, False), (403, False), (429, False), (500, True), (503, True)):
            with self.subTest(status=status):
                error = urllib.error.HTTPError(
                    "https://toapis.com/v1/images/generations", status, "failed", {},
                    io.BytesIO(json.dumps({"error": {"message": "rejected test-only-key"}}).encode()),
                )
                transport = FakeTransport(error)
                with self.assertRaises(ToAPIsError) as captured:
                    self.client(transport).generate_image("gpt-image-2", {"prompt": "cover"})
                self.assertEqual(captured.exception.uncertain, uncertain)
                self.assertNotIn("test-only-key", str(captured.exception))
                self.assertEqual(len(transport.requests), 1)

    def test_timeout_and_invalid_submission_response_are_not_retried(self):
        for response in (TimeoutError("timeout test-only-key"), b"not-json",
                         {"status": "queued"}, b"x" * (MAX_RESPONSE_BYTES + 1)):
            with self.subTest(response_type=type(response).__name__):
                transport = FakeTransport(response)
                with self.assertRaises(ToAPIsError) as captured:
                    self.client(transport).generate_image("gpt-image-2", {"prompt": "cover"})
                self.assertTrue(captured.exception.uncertain)
                self.assertNotIn("test-only-key", str(captured.exception))
                self.assertEqual(len(transport.requests), 1)
        transport = FakeTransport(TimeoutError("timeout test-only-key"))
        with self.assertRaises(ToAPIsError) as captured:
            self.client(transport).get_generation("task_img_123")
        self.assertFalse(captured.exception.uncertain)
        self.assertNotIn("test-only-key", str(captured.exception))

    def test_redirect_does_not_forward_authorization_to_destination(self):
        paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                if self.path == "/source":
                    self.send_response(302)
                    self.send_header("Location", "/destination")
                else:
                    self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = ToAPIsRESTClient("com", "test-only-key")
            request = urllib.request.Request(
                "http://127.0.0.1:{}/source".format(server.server_port),
                headers={"Authorization": "Bearer test-only-key"},
            )
            with self.assertRaises(urllib.error.HTTPError) as captured:
                client._opener.open(request, timeout=2)
            self.assertEqual(captured.exception.code, 302)
            self.assertEqual(paths, ["/source"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
