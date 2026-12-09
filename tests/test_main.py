from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from travelbot import __main__ as entrypoint


class EntrypointTests(unittest.TestCase):
    def test_loads_local_settings_and_starts_uvicorn(self) -> None:
        settings = object()
        app = object()
        with (
            patch.object(entrypoint, "load_dotenv") as load_dotenv,
            patch.object(entrypoint, "load_settings", return_value=settings),
            patch.object(entrypoint, "create_app", return_value=app),
            patch.object(entrypoint.uvicorn, "run") as run_server,
            patch.dict(os.environ, {"HOST": "127.0.0.1", "PORT": "8123"}, clear=True),
        ):
            entrypoint.main()
        load_dotenv.assert_called_once_with()
        run_server.assert_called_once_with(
            app, host="127.0.0.1", port=8123, log_config=None
        )


if __name__ == "__main__":
    unittest.main()
