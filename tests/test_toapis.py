import json
import unittest
from unittest.mock import patch
import socket
import tempfile
from pathlib import Path
from unittest.mock import patch

from workbench.toapis import (
    ToAPIsMCPClient, ToAPIsError, _parse_response, _public_https_url,
    documented_parameter_names, generation_fields, model_count, model_options,
    note_image_params, tool_text, validate_params_against_docs,
)


class FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self.payload = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.status = status
        self.headers = {"Content-Type": "application/json", **(headers or {})}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        if size < 0:
            value, self.payload = self.payload, b""
            return value
        value, self.payload = self.payload[:size], self.payload[size:]
        return value


class FakeMCPTransport:
    def __init__(self):
        self.calls = []

    def open(self, request, timeout=None):
        if request.get_method() == "DELETE":
            self.calls.append({"request": {"method": "DELETE"}, "headers": dict(request.header_items())})
            return FakeResponse(None, status=200)
        body = json.loads(request.data.decode("utf-8"))
        self.calls.append({"request": body, "headers": dict(request.header_items())})
        method = body["method"]
        if method == "notifications/initialized":
            return FakeResponse(None, status=202, headers={"Content-Length": "0"})
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "mock", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [
                {"name": "list_models", "inputSchema": {
                    "type": "object", "properties": {"type": {"type": "string", "enum": ["image", "video"]}},
                    "required": ["type"],
                }},
                {"name": "get_balance", "inputSchema": {"type": "object", "properties": {}}},
                {"name": "get_model_docs", "inputSchema": {"type": "object", "properties": {"model": {"type": "string"}}}},
                {"name": "generate_image", "inputSchema": {"type": "object", "properties": {"model": {}, "params": {"type": "object"}, "client_request_id": {}}}},
                {"name": "get_generation", "inputSchema": {"type": "object", "properties": {"client_request_id": {}}}},
            ]}
        elif method == "tools/call":
            name = body["params"]["name"]
            if name == "list_models":
                payload = {"models": [{"id": "gpt-image-2", "type": body["params"]["arguments"]["type"]}]}
            else:
                results = {
                    "get_model_docs": "| Parameter | Required | Type |\n|---|---|---|\n| prompt | yes | string |\n| size | no | string |",
                    "generate_image": {"state": "running", "task_id": "task-123", "poll_after_seconds": 3},
                    "get_generation": {"state": "completed", "task_id": "task-123", "result": {"image_url": "https://files.toapis.example/result.png"}},
                    "get_balance": {"credits": 100},
                }
                payload = results[name]
            result = {"content": [{"type": "text", "text": json.dumps(payload) if not isinstance(payload, str) else payload}]}
        else:
            raise AssertionError("unexpected method " + method)
        return FakeResponse(
            {"jsonrpc": "2.0", "id": body.get("id"), "result": result},
            headers={"Mcp-Session-Id": "mock-session"},
        )


class FakeCatalogClient:
    def __init__(self, listed, exact=None, lookup_error=None):
        self.listed = listed
        self.exact = {"models": []} if exact is None else exact
        self.lookup_error = lookup_error
        self.lookups = []
        self.generated = []
        self.docs_read = []

    def list_models_schema(self):
        return {"properties": ["type", "model"]}

    def list_models(self, media_type, model=None):
        self.lookups.append((media_type, model))
        if model is not None and self.lookup_error:
            raise self.lookup_error
        return self.listed if model is None else self.exact

    def get_model_docs(self, model):
        self.docs_read.append(model)
        return "| Parameter | Required |\n|---|---|\n| prompt | yes |"

    def generate(self, media_type, model, params, request_id):
        self.generated.append((media_type, model, params, request_id))
        return {"state": "running", "task_id": "task-catalog", "poll_after_seconds": 2}

    def close(self):
        pass


class ToAPIsTests(unittest.TestCase):
    def test_mcp_tools_use_bearer_auth_locale_and_parse_tool_text(self):
        transport = FakeMCPTransport()
        with patch("workbench.toapis.urllib.request.build_opener", return_value=transport):
            client = ToAPIsMCPClient("https://api.toapis.com/mcp", "test-only-key")
            models = client.list_models("image")
            video_models = client.list_models("video")
            balance = client.get_balance()
            docs = client.get_model_docs("gpt-image-2")
            generation = client.generate("image", "gpt-image-2", {"prompt": "A clean cover"}, "toapis-test-id")
            checked = client.get_generation("toapis-test-id")
            client.close()
        self.assertEqual(models["models"][0]["id"], "gpt-image-2")
        self.assertEqual(video_models["models"][0]["type"], "video")
        self.assertEqual(client.list_models_type_options(), ["image", "video"])
        self.assertEqual(balance["credits"], 100)
        self.assertIn("prompt", docs["text"])
        self.assertEqual(generation["task_id"], "task-123")
        self.assertEqual(checked["state"], "completed")
        call = next(item for item in transport.calls if item["request"]["method"] == "tools/call")
        self.assertEqual(call["headers"]["Authorization"], "Bearer test-only-key")
        self.assertEqual(call["headers"]["X-locale"], "zh")
        generation_args = [item["request"]["params"]["arguments"] for item in transport.calls
                           if item["request"].get("params", {}).get("name") == "generate_image"]
        self.assertEqual(generation_args[0]["client_request_id"], "toapis-test-id")
        model_args = [item["request"]["params"]["arguments"] for item in transport.calls
                      if item["request"].get("params", {}).get("name") == "list_models"]
        self.assertEqual(model_args, [{"type": "image"}, {"type": "video"}])
        self.assertEqual(transport.calls[-1]["request"]["method"], "DELETE")

    def test_model_types_follow_nested_schema_alternatives(self):
        client = object.__new__(ToAPIsMCPClient)
        client.api_key = "test-only-key"
        client._tool_map = {"list_models": {"inputSchema": {
            "type": "object", "required": ["type"], "properties": {"type": {
                "anyOf": [
                    {"oneOf": [{"const": "image-generation"}, {"enum": ["video_generation"]}]},
                    {"type": "null"},
                ],
            }},
        }}}
        with patch.object(client, "_call", return_value={"models": []}) as call:
            client.list_models("image")
            client.list_models("video")
        self.assertEqual([item.args for item in call.call_args_list], [
            ("list_models", {"type": "image-generation"}),
            ("list_models", {"type": "video_generation"}),
        ])
        self.assertEqual(client.list_models_type_options(), ["image-generation", "video_generation"])

    def test_exact_model_lookup_passes_only_schema_supported_filter(self):
        client = object.__new__(ToAPIsMCPClient)
        client.api_key = "test-only-key"
        properties = {"type": {"type": "string"}, "model": {"type": "string"}}
        client._tool_map = {"list_models": {"inputSchema": {
            "type": "object", "required": ["type"], "properties": properties,
        }}}
        with patch.object(client, "_call", return_value={"models": []}) as call:
            client.list_models("image", model="gpt-image-2")
        call.assert_called_once_with("list_models", {"type": "image", "model": "gpt-image-2"})
        properties.pop("model")
        with patch.object(client, "_call", return_value={"models": []}) as call:
            client.list_models("image", model="gpt-image-2")
        call.assert_called_once_with("list_models", {"type": "image"})

    def test_model_types_use_description_literals_without_probing(self):
        client = object.__new__(ToAPIsMCPClient)
        client.api_key = "test-only-key"
        type_schema = {"type": "string", "description": "Allowed values: `image-generation` or `video_generation`."}
        client._tool_map = {"list_models": {"inputSchema": {
            "type": "object", "required": ["type"], "properties": {"type": type_schema},
        }}}
        with patch.object(client, "_call", return_value={"models": []}) as call:
            client.list_models("image")
            client.list_models("video")
        self.assertEqual([item.args for item in call.call_args_list], [
            ("list_models", {"type": "image-generation"}),
            ("list_models", {"type": "video_generation"}),
        ])
        # An unrelated or partial word is not evidence for changing the value.
        type_schema["description"] = "Media type; image-generation-custom is not a supported literal."
        with patch.object(client, "_call", return_value={"models": []}) as call:
            client.list_models("image")
        call.assert_called_once_with("list_models", {"type": "image"})

    def test_model_schema_diagnostics_preserve_definition_and_redact_credentials(self):
        client = object.__new__(ToAPIsMCPClient)
        client.api_key = "test-only-key"
        schema = {"type": "object", "required": ["type"], "properties": {"type": {
            "type": "string", "description": "Allowed values: image-generation, video-generation. test-only-key",
            "oneOf": [{"const": "image-generation"}, {"const": "video-generation"}],
        }, "limit": {"type": "integer", "default": 20}}}
        client._tool_map = {"list_models": {"description": "Current key models: test-only-key", "inputSchema": schema}}
        diagnostic = client.list_models_schema()
        self.assertEqual(diagnostic["type_enum"], ["image-generation", "video-generation"])
        self.assertIn("image-generation", diagnostic["type_description"])
        self.assertEqual(diagnostic["input_schema"]["properties"]["limit"], {"type": "integer", "default": 20})
        self.assertIn("[已隐藏]", diagnostic["tool_description"])
        self.assertNotIn(client.api_key, json.dumps(diagnostic))
        self.assertIn(client.api_key, schema["properties"]["type"]["description"])

    def test_mcp_sse_response_and_documented_parameter_allowlist(self):
        result = _parse_response(
            b"event: message\ndata: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"ok\":true}}\n\n",
            "text/event-stream",
        )
        self.assertTrue(result["result"]["ok"])
        docs = "| Parameter | Required |\n|---|---|\n| prompt | yes |\n| duration | no |"
        self.assertEqual(documented_parameter_names(docs), {"prompt", "duration"})
        structured_docs = {"model": "example", "markdown": docs}
        self.assertEqual(tool_text(structured_docs), docs)
        self.assertEqual(documented_parameter_names(tool_text(structured_docs)), {"prompt", "duration"})
        self.assertEqual(validate_params_against_docs({"prompt": "portrait"}, docs)["prompt"], "portrait")
        with self.assertRaisesRegex(ValueError, "没有找到"):
            validate_params_against_docs({"unexpected": True}, docs)
        self.assertEqual(model_count({"models": []}), 0)
        self.assertEqual(model_count({"models": [{"id": "one"}]}), 1)

    def test_image_models_are_normalized_for_selection(self):
        options = model_options({"models": [
            {"id": "gpt-image-2", "name": "Image 2"},
            {"model_id": "image-fast", "display_name": "Fast image"},
            {"id": "gpt-image-2", "name": "duplicate"},
        ]})
        self.assertEqual(options, [
            {"id": "gpt-image-2", "label": "Image 2"},
            {"id": "image-fast", "label": "Fast image"},
        ])
        self.assertEqual(model_options(
            "| Model ID | Name |\n|---|---|\n| image2 | Image 2 |\n| image-fast | Fast |"
        ), [
            {"id": "image2", "label": "Image 2"},
            {"id": "image-fast", "label": "Fast"},
        ])

    def test_note_image_parameters_follow_model_documentation(self):
        docs = (
            "| Parameter | Required | Type |\n|---|---|---|\n"
            "| prompt | yes | string |\n| aspect_ratio | no | enum |\n"
            "| size | no | string |\n允许比例：2:3、1:1、3:2"
        )
        self.assertEqual(note_image_params("A cover", "1:1", docs), {
            "prompt": "A cover", "aspect_ratio": "1:1",
        })
        with self.assertRaisesRegex(ValueError, "没有 prompt 字段"):
            note_image_params("A cover", "2:3", "| Parameter | Required |\n|---|---|\n| seed | no |")

    def test_note_image_size_prefers_documented_ratio_over_pixel_reference_table(self):
        docs = (
            "# GPT-Image-2 图像生成\n\n## Body\n\n"
            "**prompt (string, required)**\n\n图像生成的文本描述\n\n"
            "**size (string)**\n\nDefault: \"1:1\"\n\n输出图像比例\n\n"
            "目前支持以下全部比例：\n\n`1:1`、`3:2`、`2:3`、`4:3`\n\n"
            "**resolution (string)**\n\nDefault: \"1k\"\n\n支持值：`1k`、`2k`、`4k`\n\n"
            "### 尺寸对照表\n\n| size | 1k | 2k |\n|---|---|---|\n"
            "| `1:1` | `1024x1024` | `2048x2048` |\n"
            "| `2:3` | `1024x1536` | `1360x2048` |\n\n"
            "**n (integer)**\n\nDefault: 1\n"
        )
        self.assertIn("resolution", documented_parameter_names(docs))
        self.assertEqual(note_image_params("AI cover", "2:3", docs), {
            "prompt": "AI cover", "size": "2:3",
        })

    def test_note_image_size_keeps_explicit_pixel_values_and_ignores_other_fields(self):
        docs = (
            "**prompt (string, required)**\nDescription\n\n"
            "**size (string)**\nAllowed sizes: `1024x1024`, `1024x1536`, `1536x1024`.\n\n"
            "**resolution (string)**\nThe display can use aspect ratios 1:1, 2:3 or 3:2.\n"
        )
        self.assertEqual(note_image_params("AI cover", "2:3", docs), {
            "prompt": "AI cover", "size": "1024x1536",
        })
        docs = docs.replace("Allowed sizes: `1024x1024`, `1024x1536`, `1536x1024`.", "Optional image size.")
        docs += "\nPixel reference: 1024x1536.\n"
        self.assertEqual(note_image_params("AI cover", "2:3", docs), {"prompt": "AI cover"})

        table_docs = "| Parameter | Values |\n|---|---|\n| prompt | text |\n| size | 1024x1024, 1024x1536 |"
        self.assertEqual(note_image_params("AI cover", "2:3", table_docs), {
            "prompt": "AI cover", "size": "1024x1536",
        })

    def test_note_image_generation_uses_selected_toapis_model_and_documented_params(self):
        import app as workbench_app
        from workbench.store import Repository

        docs = (
            "| Parameter | Required | Type |\n|---|---|---|\n"
            "| prompt | yes | string |\n| aspect_ratio | no | enum |\n"
            "可选比例：2:3、1:1、3:2"
        )

        class FakeClient:
            def __init__(self):
                self.arguments = None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def close(self):
                return None

            def list_models(self, media_type):
                self.asserted_media_type = media_type
                return {"models": [{"id": "image2", "name": "Image 2"}]}

            def get_model_docs(self, model):
                self.asserted_model = model
                return docs

            def generate(self, media_type, model, params, request_id):
                self.arguments = (media_type, model, params, request_id)
                return {"state": "running", "task_id": "task-image", "poll_after_seconds": 2}

        client = FakeClient()
        with tempfile.TemporaryDirectory(prefix="toapis-note-image-") as temp:
            repository = Repository(Path(temp) / "data")
            with patch.object(workbench_app, "DATA", repository), \
                    patch.object(workbench_app, "toapis_client", return_value=client):
                record = workbench_app.start_toapis_generation(
                    "image", "image2", None, "toapis-note-image-123456",
                    params_factory=lambda model_docs: note_image_params("AI cover", "2:3", model_docs),
                )

        self.assertEqual(client.asserted_media_type, "image")
        self.assertEqual(client.asserted_model, "image2")
        self.assertEqual(client.arguments, (
            "image", "image2", {"prompt": "AI cover", "aspect_ratio": "2:3"},
            "toapis-note-image-123456",
        ))
        self.assertEqual(record["state"], "running")
        self.assertEqual(record["task_id"], "task-image")

    def test_empty_catalog_allows_one_documented_generation_and_preserves_idempotency(self):
        import app as workbench_app
        from workbench.store import Repository

        client = FakeCatalogClient({"models": [], "has_more": False})
        with tempfile.TemporaryDirectory(prefix="toapis-empty-catalog-") as temp:
            repository = Repository(Path(temp) / "data")
            with patch.object(workbench_app, "DATA", repository), \
                    patch.object(workbench_app, "toapis_client", return_value=client):
                args = ("image", "gpt-image-2", {"prompt": "A cover"}, "toapis-empty-catalog-123456")
                first = workbench_app.start_toapis_generation(*args)
                repeated = workbench_app.start_toapis_generation(*args)
        self.assertEqual(first["state"], "running")
        self.assertEqual(repeated["task_id"], first["task_id"])
        self.assertEqual(client.lookups, [("image", None), ("image", "gpt-image-2")])
        self.assertEqual(client.docs_read, ["gpt-image-2"])
        self.assertEqual(len(client.generated), 1)
        self.assertEqual(client.generated[0][1:3], ("gpt-image-2", {"prompt": "A cover"}))

    def test_nonempty_catalog_missing_model_is_rejected_before_generation(self):
        import app as workbench_app
        from workbench.store import Repository

        client = FakeCatalogClient({"models": [{"id": "different-model"}]})
        with tempfile.TemporaryDirectory(prefix="toapis-missing-model-") as temp:
            repository = Repository(Path(temp) / "data")
            with patch.object(workbench_app, "DATA", repository), \
                    patch.object(workbench_app, "toapis_client", return_value=client):
                with self.assertRaisesRegex(ValueError, "没有该模型"):
                    workbench_app.start_toapis_generation(
                        "image", "gpt-image-2", {"prompt": "A cover"}, "toapis-missing-model-123456",
                    )
                self.assertEqual(repository.get_toapis_generation("toapis-missing-model-123456")["state"], "failed")
        self.assertEqual(client.generated, [])
        self.assertEqual(client.docs_read, [])

    def test_exact_model_lookup_errors_are_not_treated_as_empty_catalogs(self):
        import app as workbench_app
        from workbench.store import Repository

        client = FakeCatalogClient({"models": []}, lookup_error=ToAPIsError("catalog lookup denied"))
        with tempfile.TemporaryDirectory(prefix="toapis-catalog-error-") as temp:
            repository = Repository(Path(temp) / "data")
            with patch.object(workbench_app, "DATA", repository), \
                    patch.object(workbench_app, "toapis_client", return_value=client):
                with self.assertRaisesRegex(ToAPIsError, "catalog lookup denied"):
                    workbench_app.start_toapis_generation(
                        "image", "gpt-image-2", {"prompt": "A cover"}, "toapis-catalog-error-123456",
                    )
        self.assertEqual(client.generated, [])
        self.assertEqual(client.docs_read, [])

    def test_empty_catalog_still_validates_documented_parameters_before_generation(self):
        import app as workbench_app
        from workbench.store import Repository

        client = FakeCatalogClient({"models": []})
        with tempfile.TemporaryDirectory(prefix="toapis-catalog-params-") as temp:
            repository = Repository(Path(temp) / "data")
            with patch.object(workbench_app, "DATA", repository), \
                    patch.object(workbench_app, "toapis_client", return_value=client):
                with self.assertRaisesRegex(ValueError, "没有找到"):
                    workbench_app.start_toapis_generation(
                        "image", "gpt-image-2", {"unsupported": True}, "toapis-catalog-params-123456",
                    )
        self.assertEqual(client.docs_read, ["gpt-image-2"])
        self.assertEqual(client.generated, [])

    def test_generation_states_and_private_result_hosts_are_checked(self):
        self.assertEqual(generation_fields({"status": "succeeded", "output": [{"url": "https://cdn.example/image.png"}]})["state"], "completed")
        self.assertEqual(generation_fields({"status": "pending", "task_id": "t1"})["state"], "running")
        with self.assertRaises(ToAPIsError):
            _public_https_url("http://127.0.0.1/secret")
        with patch("workbench.toapis.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("10.0.0.2", 443))]):
            with self.assertRaisesRegex(ToAPIsError, "非公网"):
                _public_https_url("https://media.example/result.mp4")
        with self.assertRaisesRegex(ToAPIsError, "标准端口"):
            _public_https_url("https://media.example:9443/result.mp4")

    def test_media_download_connects_to_the_validated_public_ip(self):
        class FakeDownloadResponse:
            status = 200

            def __init__(self):
                self.payload = b"media"

            def getheader(self, name):
                return {"Content-Length": "5", "Content-Type": "image/png"}.get(name)

            def read(self, size=-1):
                payload, self.payload = self.payload[:size], self.payload[size:]
                return payload

        class FakeConnection:
            def __init__(self, host, port, timeout, context):
                self.host, self.port = host, port
                self.response = FakeDownloadResponse()
                self.pinned_address = None

            def request(self, method, target, headers):
                self.method, self.target, self.headers = method, target, headers
                self.pinned_address = self._create_connection((self.host, self.port), 5, None)

            def getresponse(self):
                return self.response

            def close(self):
                pass

        connection = FakeConnection("media.example", 443, 180, None)
        with patch("workbench.toapis.socket.getaddrinfo", return_value=[(0, 0, 0, "", ("93.184.216.34", 443))]), \
             patch("workbench.toapis.socket.create_connection", return_value="pinned-socket") as connect, \
             patch("workbench.toapis.http.client.HTTPSConnection", return_value=connection):
            from workbench.toapis import download_result
            body, mime_type = download_result("https://media.example/path?token=1", 1024)
        self.assertEqual(body, b"media")
        self.assertEqual(mime_type, "image/png")
        self.assertEqual(connection.pinned_address, "pinned-socket")
        self.assertEqual(connect.call_args.args[0], ("93.184.216.34", 443))
        self.assertEqual(connection.target, "/path?token=1")


if __name__ == "__main__":
    unittest.main()
