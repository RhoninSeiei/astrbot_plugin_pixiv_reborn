"""Offline, synthetic input. Run in a fresh process at either revision."""

import asyncio
import gc
import json
import sys
import tempfile
import tracemalloc
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import test_multi_page_delivery as media
from tests import test_random_push_retry as jobs
from utils.delivery_guard import DeliveryLedger


def sql_probe(root):
    selects = []

    class Trace(DeliveryLedger):
        @contextmanager
        def _connection(self):
            with super()._connection() as db:
                db.set_trace_callback(lambda s: selects.append(1) if s.startswith("SELECT") else None)
                yield db

    ledger = Trace(root / "synthetic.db")
    ledger.begin("demo", range(1, 901))
    selects.clear()
    assert len(ledger.status("demo", range(1, 901))) == 900
    return len(selects)


async def pagination(root):
    jobs.install_import_stubs(root)
    from utils import random_search as mod

    service = jobs.RandomPushRetryTest()._make_service(mod)
    service.client = jobs.FakeSearchClient(30)
    service.client_wrapper = jobs.FakeClientWrapper()
    service.pixiv_config = jobs.RandomPushRetryTest()._make_pixiv_config()
    visits = []

    def reject(items, cfg):
        visits.append(len(items))
        return [], []

    with patch.object(mod, "filter_illusts_with_reason", reject), patch.object(
        mod, "filter_sent_illusts", lambda items, *_: items
    ), patch.object(mod, "get_random_search_group_config", return_value=None), patch.object(
        mod.asyncio, "sleep", AsyncMock()
    ):
        gc.collect()
        tracemalloc.start()
        result = await service._execute_tag_search("1", Obj(tag="sample", session_id="demo:GroupMessage:1"))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert result.completed and not result.had_sendable_candidates
    assert service.client.calls == list(range(1, 31))
    jobs.remove_import_stubs()
    return dict(filter_visits=sum(visits), peak_candidates=max(visits), search_peak=peak)


async def download(root):
    media.install_import_stubs()
    from utils import pixiv_utils as mod

    size = 16 * 1024**2

    class Body:
        status = 200
        content_length = size

        async def read(self):
            return b"x" * size

        async def iter_chunked(self, chunk):
            for offset in range(0, size, chunk):
                yield b"x" * min(chunk, size - offset)

    @asynccontextmanager
    async def get(*args, **kwargs):
        body = Body()
        body.content = body
        yield body

    mod._temp_dir = root
    mod._config = Obj(image_quality="original", image_send_method="file", proxy="", use_image_proxy=False)
    with patch.object(mod, "observed_get", get):
        gc.collect()
        tracemalloc.start()
        image = await mod._prepare_image_component(object(), Obj(original="fixture"))
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        path = Path(image.path)
        assert path.stat().st_size == size
        with path.open("rb") as f:
            while chunk := f.read(65536):
                assert chunk == b"x" * len(chunk)
        await mod.cleanup_pixiv_temp_files([image])
        assert not path.exists()
    return peak


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        print("PIXIV_MEMORY=" + json.dumps(dict(
            selects=sql_probe(root), **await pagination(root), file_peak=await download(root)
        )))


if __name__ == "__main__":
    asyncio.run(main())
