import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_unload import plamo


class LocalTranslation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        plamo.active = asyncio.Lock()
        self.opts = SimpleNamespace(**{plamo.PREFIX + key: value for key, value in plamo.DEFAULTS.items()})
        for patcher in (patch.object(plamo.shared, "opts", self.opts, create=True),
                        patch.object(plamo, "idle_models", {})):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_local_route_does_not_require_an_lm_studio_connection(self):
        result = {"status": "translated", "text": "A blue chair."}
        request = {"mode": "local", "action": "translate", "source": "青い椅子", "target": "en", "timeout": 60}
        with patch.object(plamo.backend, "prepare_model", new_callable=AsyncMock) as lm, \
             patch.object(plamo.local_model, "translate", return_value=result) as local:
            self.assertEqual(await plamo.handle(request), result)
            local.assert_called_once()
            lm.assert_not_awaited()
            self.assertEqual(await plamo.handle({**request, "source": "<lora:test:1>"}), {"status": "syntax"})
            local.assert_called_once()

    async def test_both_engines_keep_their_settings(self):
        saved = None

        def save(config):
            nonlocal saved
            saved = dict(config)
            for key, value in config.items():
                setattr(self.opts, plamo.PREFIX + key, value)

        folder = str(Path(__file__).resolve().parent)
        request = {**plamo.DEFAULTS, "action": "save", "model": "my-lm-model",
                   "url": "http://127.0.0.1:4567", "mode": "local", "local_path": folder}
        with patch.object(plamo, "save_defaults", side_effect=save):
            self.assertEqual((await plamo.handle(request))["status"], "saved")
            self.assertEqual((await plamo.handle({"action": "defaults"}))["config"], saved)
            self.assertEqual((await plamo.handle({**saved, "action": "save", "mode": "lm"}))["status"], "saved")
        self.assertEqual((saved["url"], saved["model"], saved["local_path"]), (request["url"], request["model"], folder))

    async def test_local_status_is_read_only_and_rejects_relative_path(self):
        with TemporaryDirectory() as directory, \
             patch.object(plamo.local_model, "path", return_value=Path(directory) / "missing") as path, \
             patch.object(plamo.local_backend, "requirements", return_value=[]), \
             patch.object(plamo.local_model, "download") as download:
            request = {"mode": "local", "action": "status"}
            self.assertEqual((await plamo.handle(request))["status"], "localMissing")
            self.assertFalse(path.return_value.exists())
            self.assertEqual(await plamo.handle({**request, "local_path": "relative"}), {"status": "localPath"})
            download.assert_not_called()

    async def test_local_auto_unload_only_releases_the_local_model(self):
        self.opts.plamo_translator_auto_unload = True
        self.opts.plamo_translator_idle_seconds = 0.01
        request = {"mode": "local", "action": "translate", "source": "blue chair", "target": "ja", "timeout": 60}
        with patch.object(plamo.local_model, "loaded", ("cached",)), \
             patch.object(plamo.local_model, "translate", return_value={"status": "localFailed"}), \
             patch.object(plamo.local_model, "unload") as local, \
             patch.object(plamo.backend, "unload", new_callable=AsyncMock) as lm:
            await plamo.handle(request)
            task = plamo.idle_models[plamo.LOCAL_KEY].task
            await asyncio.wait_for(task, timeout=3)
            local.assert_called_once()
            lm.assert_not_called()
