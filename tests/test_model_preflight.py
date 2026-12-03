"""Exercise the real LangChain and OpenAI request path without paying for model calls."""

import json
import unittest
from unittest.mock import patch

import httpx2
from langchain_core.messages import HumanMessage

from inventory_agent.service import InventoryService
from inventory_agent.session import create_openai_model, validate_model
from inventory_agent.tools import build_tools


def completion(*, arguments="{}"):
    return httpx2.Response(200, json={
        "id": "chatcmpl-test", "object": "chat.completion", "created": 1, "model": "gpt-4o-mini",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{"id": "call_test", "type": "function", "function": {
                "name": "list_inventory", "arguments": arguments,
            }}],
        }}],
    })


class ModelPreflightTests(unittest.TestCase):
    def setUp(self):
        # A probe may bind tools, but calling this service would fail.
        self.service = InventoryService(None)

    def model(self, handler):
        http = httpx2.Client(transport=httpx2.MockTransport(handler))
        self.addCleanup(http.close)
        model = create_openai_model("gpt-4o-mini", "test-key-placeholder", http_client=http)
        self.addCleanup(model.root_client.close)
        return model

    def test_named_probe_and_normal_binding_use_compatible_payloads(self):
        requests = []

        def mocked(request):
            self.assertEqual(request.url.host, "api.openai.com")
            self.assertEqual(request.url.path, "/v1/chat/completions")
            requests.append(json.loads(request.content))
            return completion()

        with patch.dict("os.environ", {"OPENAI_API_BASE": "https://unexpected.example.invalid"}):
            model = self.model(mocked)
            validate_model(model, self.service)
            model.bind_tools(build_tools(self.service)).invoke([HumanMessage(content="Continue normally.")])

        probe, normal = requests
        self.assertEqual(probe["model"], "gpt-4o-mini")
        self.assertEqual(probe["tool_choice"], {
            "type": "function", "function": {"name": "list_inventory"},
        })
        self.assertEqual(probe["tools"][0]["function"]["parameters"]["type"], "object")
        self.assertEqual(len(probe["tools"]), 1)
        self.assertEqual(len(normal["tools"]), 14)
        self.assertNotIn("tool_choice", normal)
        for body in requests:
            self.assertTrue({"temperature", "reasoning_effort", "response_format"}.isdisjoint(body))

    def test_diagnostics_keep_http_status_and_allowlisted_fields_only(self):
        def rejected(_):
            return httpx2.Response(400, headers={"x-request-id": "req_mock123"}, json={
                "error": {"message": "SECRET_FROM_SERVER", "type": "invalid_request_error",
                          "code": "unsupported_value", "param": "tool_choice"},
            })

        with self.assertRaises(RuntimeError) as caught:
            validate_model(self.model(rejected), self.service)
        details = str(caught.exception)
        for expected in ("OpenAIInvalidRequestError", "BadRequestError", "HTTP status=400",
                         "API code=unsupported_value", "parameter=tool_choice", "req_mock123"):
            self.assertIn(expected, details)
        self.assertNotIn("SECRET_FROM_SERVER", details)
        self.assertNotIn("test-key-placeholder", details)

    def test_transport_failure_and_invalid_tool_response_are_distinct(self):
        def unreachable(request):
            raise httpx2.ConnectError("SECRET_FROM_TRANSPORT", request=request)

        with self.assertRaises(RuntimeError) as caught:
            validate_model(self.model(unreachable), self.service)
        self.assertIn("HTTP status=unavailable", str(caught.exception))
        self.assertIn("ConnectError", str(caught.exception))
        self.assertNotIn("SECRET_FROM_TRANSPORT", str(caught.exception))

        with self.assertRaisesRegex(RuntimeError, "parsed calls=0, invalid calls=1"):
            validate_model(self.model(lambda _: completion(arguments="not JSON")), self.service)

