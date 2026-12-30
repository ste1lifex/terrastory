"""配音任务的生命周期。用假子进程验证，无需模型、显卡或真实数据。"""
import asyncio
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import app


class DubJobTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(__file__).resolve().parent / "_artifacts"
        root.mkdir(exist_ok=True)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=root)))
        for sid in ("a", "b"):
            (self.root / (sid + ".json")).write_text("{}", encoding="utf-8")
        stack.enter_context(patch.multiple(app.config, ROOT=self.root, SCENE=self.root, AUDIO=self.root))
        stack.enter_context(patch.object(app, "JOBS", {}))
        stack.enter_context(patch.object(app.setup_mod, "missing_dub", return_value=[]))
        stack.enter_context(patch.object(app.setup_mod, "updating_dub", return_value=False))
        self.engine = stack.enter_context(patch.object(app.engines, "ACTIVE"))
        self.engine.command.return_value = ["fake-python"]
        self.engine.model.worker_env.return_value = {"TERRASTORY_GLM_HOME": "test-only"}
        self.proc = Mock(stdout=["[glm] ready", "  1/1 ok"], pid=42, returncode=0)
        self.proc.poll.return_value = None
        self.spawn = stack.enter_context(patch.object(app.subprocess, "Popen", return_value=self.proc))
        self.thread = stack.enter_context(patch.object(app.threading, "Thread"))

    def submit(self, scene="a", **body):
        return asyncio.run(app.start_dub(scene, payload=body))

    def run_worker(self):
        call = self.thread.call_args.kwargs
        call["target"](*call["args"])
        return app.job_status(call["args"][0])

    def test_same_scene_reuses_other_scene_waits(self):
        job = self.submit()
        self.assertEqual(self.submit()["jobId"], job["jobId"])
        with self.assertRaises(app.HTTPException) as conflict:
            self.submit("b")
        self.assertEqual(conflict.exception.status_code, 409)
        self.thread.assert_called_once()
        self.assertEqual(self.run_worker()["status"], "done")
        self.assertNotEqual(self.submit("b")["jobId"], job["jobId"])

    def test_cancel_queued(self):
        job = self.submit()
        app.cancel_job(job["jobId"])
        self.assertEqual(self.run_worker()["status"], "cancelled")
        self.engine.command.assert_not_called()
        self.spawn.assert_not_called()

    def test_cancel_during_setup(self):
        job = self.submit(cast={"旁白": "_npc"})
        self.engine.model.worker_env.side_effect = lambda: (app.cancel_job(job["jobId"]), {})[1]
        self.assertEqual(self.run_worker()["status"], "cancelled")
        self.spawn.assert_not_called()
        self.assertFalse(list((self.root / "_cache/cast").glob("*.json")))

    def test_cancel_during_popen(self):
        job = self.submit()
        def spawn(*args, **kwargs):
            app.cancel_job(job["jobId"])
            return self.proc
        self.spawn.side_effect = spawn
        result = self.run_worker()
        self.proc.terminate.assert_called_once()
        self.proc.wait.assert_called_once()
        self.assertEqual(result["phase"], "已取消")
        self.assertFalse(app.cancel_job(job["jobId"])["cancelRequested"])

    def test_cancel_running(self):
        job = self.submit()
        def output():
            yield "[glm] ready"
            app.cancel_job(job["jobId"])
            yield "[cast] 结束"
        self.proc.stdout = output()
        self.assertEqual(self.run_worker()["status"], "cancelled")
        self.proc.terminate.assert_called_once()

    def test_setup_failure(self):
        self.submit()
        self.engine.command.side_effect = RuntimeError("环境不可用")
        result = self.run_worker()
        self.assertEqual(result["error"], "环境不可用")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["phase"], "生成失败")
        self.assertIn("finishedAt", result)
        self.spawn.assert_not_called()
        self.assertEqual(app.jobs_list()["count"], 0)

    def test_cast_creation_failure(self):
        self.submit(cast={"旁白": "_npc"})
        (self.root / "_cache").mkdir()
        (self.root / "_cache/cast").touch()
        self.assertEqual(self.run_worker()["status"], "failed")
        self.spawn.assert_not_called()
        self.assertEqual(app.jobs_list()["count"], 0)

    def test_process_failure(self):
        self.submit()
        self.proc.returncode = 1
        d = self.run_worker()
        self.assertEqual((d["status"], d["phase"]), ("failed", "生成失败"))
        self.assertEqual(d["returncode"], 1)
        self.assertNotIn("_proc", app.JOBS[d["id"]])

    def test_thread_failure(self):
        self.thread.return_value.start.side_effect = RuntimeError("无法启动线程")
        with self.assertRaises(app.HTTPException) as err:
            self.submit()
        self.assertEqual(err.exception.status_code, 500)
        self.assertEqual(app.jobs_list()["count"], 0)

    def test_environment_and_progress(self):
        self.submit()
        env = {k: "1" for k in app._DUB_ENV_KEYS}
        env.update(CUDA_VISIBLE_DEVICES="", NVIDIA_VISIBLE_DEVICES="none",
                   TEMP=str(self.root), TMP=str(self.root))
        with patch.dict(os.environ, {**env, "PRIVATE_SENTINEL": "no"}):
            d = self.run_worker()
        sent = self.spawn.call_args.kwargs["env"]
        self.assertEqual({k: sent[k] for k in env}, env)
        self.assertNotIn("PRIVATE_SENTINEL", sent)
        self.assertEqual(sent["TERRASTORY_GLM_HOME"], "test-only")
        self.assertEqual((d["done"], d["total"], d["phase"]), (1, 1, "完成"))
