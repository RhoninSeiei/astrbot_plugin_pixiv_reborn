import asyncio
import tempfile
import unittest

from tests.test_random_push_retry import install_import_stubs, remove_import_stubs


class RandomSearchQueueConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_mid_claim_releases_only_its_own_lease(self):
        from unittest.mock import patch
        import threading
        with tempfile.TemporaryDirectory() as root:
            install_import_stubs(root)
            from utils import random_search
            service = self._make_service(random_search)
            begin, finish = threading.Event(), threading.Event()

            def acquire(group):
                begin.set()
                finish.wait(3)
                return "delayed-owner"

            service._claim_execution = acquire
            with patch.object(random_search, "release_random_search_execution") as release:
                task = asyncio.create_task(service._acquire_claim("sample"))
                self.assertTrue(await asyncio.to_thread(begin.wait, 2))
                task.cancel()
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                release.assert_called_once_with("sample", "delayed-owner")

    async def test_repeated_start_and_stop_rejects_duplicate_and_full_queue(self):
        from types import SimpleNamespace as Obj
        with tempfile.TemporaryDirectory() as root:
            install_import_stubs(root)
            from utils import random_search
            service = random_search.RandomSearchService(Obj(client_api=object()),
                                                       Obj(random_search_max_concurrent_jobs=1), None)
            service._load_existing_schedules = lambda: None
            for _ in range(2):
                service.start()
                service.start()
                self.assertTrue(await service.force_execute_group("one"))
                self.assertFalse(await service.force_execute_group("one"))
                for n in range(3):
                    self.assertTrue(await service.force_execute_group(str(n)))
                self.assertFalse(await service.force_execute_group("overflow"))
                await service.stop()
                self.assertFalse(await service.force_execute_group("late"))
                self.assertFalse(service.execution_locks)
                await asyncio.wait_for(service.task_queue.join(), 1)

    async def test_shutdown_drains_unstarted_claims_and_joins_workers(self):
        from unittest.mock import Mock, patch
        with tempfile.TemporaryDirectory() as root:
            install_import_stubs(root)
            from utils import random_search
            service = self._make_service(random_search, 2)
            service.scheduler = Mock(running=False)
            service.max_concurrent_random_jobs = 2
            ready = asyncio.Event()
            started, released = [], []

            async def run(group):
                started.append(group)
                if len(started) == 2:
                    ready.set()
                await asyncio.Event().wait()

            service.execute_search_for_group = run
            with patch.object(random_search, "release_random_search_execution",
                              side_effect=lambda group, token: released.append((group, token))):
                expected = [(str(i), f"token-{i}") for i in range(18)]
                for item in expected:
                    service.task_queue.put_nowait(item)
                service._queue_processor_task = asyncio.create_task(service._task_queue_processor())
                await asyncio.wait_for(ready.wait(), 2)
                active = len(service._active_queue_tasks)
                await service.stop()
                await service.stop()
                self.assertEqual(len(started), 2)
                self.assertCountEqual(released, expected)
                self.assertLessEqual(active, 2)
                await asyncio.wait_for(service.task_queue.join(), 1)

    async def asyncTearDown(self):
        remove_import_stubs()

    def _make_service(self, random_search, max_concurrent_jobs=2):
        service = object.__new__(random_search.RandomSearchService)
        service.task_queue = asyncio.Queue()
        service.is_queue_processor_running = True
        service._is_running = True
        service.execution_locks = {}
        service.group_locks = {}
        service._active_queue_tasks = set()
        service.max_concurrent_random_jobs = max_concurrent_jobs
        service._schedule_next_run_from_now = lambda chat_id, now, reason: now
        service._claim_execution = lambda chat_id: f"claim-{chat_id}"
        return service

    async def test_queue_processor_runs_different_groups_concurrently(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_import_stubs(temp_dir)
            from utils import random_search

            service = self._make_service(random_search)
            started = []
            both_started = asyncio.Event()

            async def execute_search_for_group(chat_id):
                started.append(chat_id)
                if len(started) == 2:
                    both_started.set()
                await asyncio.sleep(0.05)
                return 1

            service.execute_search_for_group = execute_search_for_group

            processor = asyncio.create_task(service._task_queue_processor())
            try:
                await service.task_queue.put(("group-a", "claim-a"))
                await service.task_queue.put(("group-b", "claim-b"))

                await asyncio.wait_for(both_started.wait(), timeout=1)
                self.assertEqual(set(started), {"group-a", "group-b"})
                await asyncio.wait_for(service.task_queue.join(), timeout=1)
            finally:
                processor.cancel()
                await processor

    async def test_queue_processor_skips_duplicate_group_while_running(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_import_stubs(temp_dir)
            from utils import random_search

            service = self._make_service(random_search)
            started = []
            first_started = asyncio.Event()
            allow_finish = asyncio.Event()
            released = []
            original_release = random_search.release_random_search_execution
            random_search.release_random_search_execution = (
                lambda chat_id, token: released.append((chat_id, token))
            )

            async def execute_search_for_group(chat_id):
                started.append(chat_id)
                first_started.set()
                await allow_finish.wait()
                return 1

            service.execute_search_for_group = execute_search_for_group

            processor = asyncio.create_task(service._task_queue_processor())
            try:
                await service.task_queue.put(("group-a", "claim-a"))
                await service.task_queue.put(("group-a", "claim-b"))

                await asyncio.wait_for(first_started.wait(), timeout=1)
                await asyncio.sleep(0.05)
                self.assertEqual(started, ["group-a"])
                self.assertIn(("group-a", "claim-b"), released)

                allow_finish.set()
                await asyncio.wait_for(service.task_queue.join(), timeout=1)
                self.assertIn(("group-a", "claim-a"), released)
            finally:
                random_search.release_random_search_execution = original_release
                processor.cancel()
                await processor

    async def test_queue_item_schedules_next_run_after_executor_error(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_import_stubs(temp_dir)
            from utils import random_search

            service = self._make_service(random_search)
            scheduled = []
            released = []
            original_release = random_search.release_random_search_execution
            random_search.release_random_search_execution = (
                lambda chat_id, token: released.append((chat_id, token))
            )
            service._schedule_next_run_from_now = (
                lambda chat_id, now, reason: scheduled.append((chat_id, reason))
                or now
            )

            async def execute_search_for_group(chat_id):
                raise RuntimeError("pixiv failed")

            service.execute_search_for_group = execute_search_for_group

            try:
                await service.task_queue.put(("group-a", "claim-a"))
                await service.task_queue.get()
                await service._process_queue_item("group-a", "claim-a")
            finally:
                random_search.release_random_search_execution = original_release

            self.assertEqual(len(scheduled), 1)
            self.assertEqual(scheduled[0][0], "group-a")
            self.assertEqual(released, [("group-a", "claim-a")])


if __name__ == "__main__":
    unittest.main()
