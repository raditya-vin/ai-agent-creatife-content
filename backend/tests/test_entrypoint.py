import unittest

from app.main import app as package_app
from main import app as backend_app


class EntrypointTests(unittest.TestCase):
    def test_documented_backend_entrypoint_exports_fastapi_app(self):
        self.assertIs(backend_app, package_app)
        self.assertEqual(backend_app.title, "Autonomous AI Content Creator API")
        paths = backend_app.openapi()["paths"]
        self.assertIn("/api/workflow/capabilities", paths)
        self.assertIn("/api/workflow/run", paths)


if __name__ == "__main__":
    unittest.main()
