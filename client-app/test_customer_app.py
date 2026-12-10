import contextlib
import io
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import customer_app


class TokenLimitTests(unittest.TestCase):
    def test_demo_sends_completion_limits_with_rest_and_sdk(self):
        dataset = customer_app.ROOT / "client-app" / "datasets" / "contoso_support.jsonl"
        items = customer_app.load_items(str(dataset))
        for mode, client_class in (("http", "HttpClient"), ("sdk", "SdkClient")):
            for style in ("azure", "openai"):
                with self.subTest(client=mode, style=style), tempfile.TemporaryDirectory() as tmp:
                    client = Mock()
                    client.chat.return_value = (200, {"choices": [{"message": {"content": "OK"}}]})
                    settings = {
                        "APP_API_STYLE": style, "APP_ENDPOINT": "https://gateway.example",
                        "APP_API_KEY": "test-key", "APP_MODEL": "gpt54-prod",
                    }
                    argv = ["customer_app.py", "--client", mode, "--dataset", str(dataset), "--concurrency", "1"]
                    with patch.dict(os.environ, settings, clear=True), \
                            patch.object(customer_app, "load_env"), \
                            patch.object(customer_app, "ROOT", pathlib.Path(tmp)), \
                            patch.object(customer_app, client_class, return_value=client), \
                            patch.object(sys, "argv", argv), \
                            contextlib.redirect_stdout(io.StringIO()), \
                            self.assertRaises(SystemExit) as result:
                        customer_app.main()
                    self.assertEqual(result.exception.code, 0)
                    self.assertEqual(client.chat.call_count, len(items))
                    for item, call in zip(items, client.chat.call_args_list):
                        body, headers = call.args
                        expected = {k: item[k] for k in customer_app.PASSTHROUGH if k in item}
                        expected["max_completion_tokens"] = expected.pop("max_tokens")
                        self.assertEqual(body, {"messages": item["messages"], **expected})
                        self.assertEqual(headers["x-eval-item-id"], item["id"])

    def test_explicit_and_legacy_limits_preserve_the_budget_without_mutating_items(self):
        for target in ("max_completion_tokens", "max_tokens"):
            for source in ("max_completion_tokens", "max_tokens"):
                with self.subTest(source=source, target=target):
                    item = {"id": "test", "messages": [], source: 1234}
                    self.assertEqual(customer_app.request_body(item, target), {"messages": [], target: 1234})
                    self.assertEqual(item, {"id": "test", "messages": [], source: 1234})
        self.assertEqual(customer_app.request_body({"messages": []}, "max_completion_tokens"), {"messages": []})

    def test_ambiguous_limits_fail_before_sending(self):
        item = {"id": "ambiguous", "messages": [], "max_tokens": 600, "max_completion_tokens": 1200}
        with self.assertRaisesRegex(ValueError, "ambiguous: specify only one"):
            customer_app.request_body(item, "max_completion_tokens")


if __name__ == "__main__":
    unittest.main()
