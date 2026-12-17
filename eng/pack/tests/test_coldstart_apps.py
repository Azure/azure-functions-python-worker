# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License.
"""Exercise the benchmark apps against the selected Python Functions SDK."""

import asyncio
import importlib.util
import json
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[3]
APPS = ROOT / "workers" / "tests" / "perf" / "apps"


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ColdstartAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import azure.functions as functions
        except ImportError as exc:
            raise unittest.SkipTest("azure-functions SDK is not installed") from exc
        cls.functions = functions

    def assert_response(self, handler):
        for method in ("GET", "POST"):
            with self.subTest(method=method):
                request = self.functions.HttpRequest(
                    method=method, url="http://localhost/api/Hello", body=b"")
                response = handler(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_body(), b"Hello, World!")

    def test_v2_anonymous_get_and_post(self):
        module = load_module("coldstart_hello_v2", APPS / "HelloHttp" / "function_app.py")
        functions = module.app.get_functions()
        self.assertEqual(len(functions), 1)
        bindings = json.loads(functions[0].get_function_json())["bindings"]
        trigger = next(binding for binding in bindings if binding["type"] == "httpTrigger")
        self.assertEqual(trigger["authLevel"].lower(), "anonymous")
        self.assertEqual(trigger["route"], "Hello")
        self.assertEqual({method.lower() for method in trigger["methods"]}, {"get", "post"})
        self.assert_response(module.hello)

    def test_streaming_anonymous_get_and_post(self):
        try:
            import azurefunctions.extensions.http.fastapi  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest("http-fastapi extension is not installed") from exc
        module = load_module("coldstart_hello_stream",
                             APPS / "HelloHttpStream" / "function_app.py")
        functions = module.app.get_functions()
        self.assertEqual(len(functions), 1)
        bindings = json.loads(functions[0].get_function_json())["bindings"]
        trigger = next(binding for binding in bindings if binding["type"] == "httpTrigger")
        self.assertEqual(trigger["authLevel"].lower(), "anonymous")
        self.assertEqual(trigger["route"], "Hello")
        self.assertEqual({method.lower() for method in trigger["methods"]}, {"get", "post"})

        async def body():
            response = await module.hello(None)
            return b"".join([chunk async for chunk in response.body_iterator])

        self.assertEqual(asyncio.run(body()), b"Hello, World!")


if __name__ == "__main__":
    unittest.main()
