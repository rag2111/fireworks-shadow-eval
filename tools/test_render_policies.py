import unittest

from render_policies import AUTH, check, render


class PolicyBackendTests(unittest.TestCase):
    def test_rejects_multiple_backend_policies(self):
        for backend in (
            '<set-variable name="llmBackendStartTicks" value="@(DateTime.UtcNow.Ticks)" />'
            '<choose><when condition="@(true)"><forward-request /></when></choose>',
            '<base /><forward-request />',
        ):
            with self.subTest(backend=backend):
                xml = (
                    f"<policies><inbound /><backend>{backend}</backend>"
                    "<outbound /><on-error /></policies>"
                )
                with self.assertRaisesRegex(ValueError, "backend section allows only one policy"):
                    check("api-test.xml", xml)

    def test_rendered_apis_keep_timing_and_streaming_with_one_backend_policy(self):
        models = [{"alias": "test-shadow", "modelId": "test-shadow"}]
        for auth in AUTH:
            for name, xml in render(models, auth, "fireworks", 47).items():
                if not name.startswith("api-"):
                    continue
                with self.subTest(auth=auth, policy=name):
                    root, _ = check(name, xml)
                    inbound = root.find("inbound")
                    self.assertEqual(inbound[-1].tag, "set-variable")
                    self.assertEqual(inbound[-1].get("name"), "llmBackendStartTicks")
                    backend = root.find("backend")
                    self.assertEqual(len(backend), 1)
                    streamed = backend.find("choose/when/forward-request")
                    buffered = backend.find("choose/otherwise/forward-request")
                    self.assertIsNotNone(streamed)
                    self.assertIsNotNone(buffered)
                    self.assertEqual(streamed.get("buffer-response"), "false")
                    self.assertEqual(buffered.get("buffer-response", "true"), "true")
                    timeout = "47" if name == "api-fireworks-openweight.xml" else "300"
                    self.assertEqual(streamed.get("timeout"), timeout)
                    self.assertEqual(buffered.get("timeout"), timeout)


if __name__ == "__main__":
    unittest.main()
