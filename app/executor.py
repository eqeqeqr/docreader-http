"""One bounded worker owns the parser iterator until it is fully closed."""

import asyncio
from concurrent.futures import TimeoutError as FutureTimeout
from contextvars import copy_context
import logging
import threading
import time

from fastapi import HTTPException
from starlette.responses import StreamingResponse
from docreader.utils.request_memory import RequestThreadPoolExecutor

logger = logging.getLogger(__name__)


class Job:
    def __init__(self, timeout):
        self.stopped = threading.Event()
        self.deadline = time.monotonic() + timeout
        self.queue = asyncio.Queue(maxsize=1)
        self.loop = asyncio.get_running_loop()

    def time_remaining(self):
        return max(0, self.deadline - time.monotonic())

    def is_active(self):
        return not self.stopped.is_set()

    def until_stopped(self, items):
        # JSON and ZIP assemble the entire result before sending headers.
        # Check cancellation before requesting the next expensive page render.
        while self.is_active() and self.time_remaining():
            try:
                item = next(items)
            except StopIteration:
                return
            yield item
        raise HTTPException(504, "解析已停止")

    def send(self, chunk):
        if not self.is_active():
            return False
        pending = asyncio.run_coroutine_threadsafe(self.queue.put(chunk), self.loop)
        while self.is_active() and self.time_remaining():
            try:
                pending.result(timeout=min(0.2, self.time_remaining()))
                return True
            except FutureTimeout:
                continue
        pending.cancel()
        return False

    def produce(self, factory, slots):
        try:
            stream = factory(self)
            try:
                for chunk in stream:
                    if not self.send(chunk):
                        return
            finally:
                stream.close()
            self.send(None)
        except HTTPException as exc:
            self.send(exc)
        except Exception:
            logger.exception("Document processing failed")
            self.send(HTTPException(422, "文档解析失败，请检查内容及文件格式"))
        finally:
            slots.release()

    async def receive(self):
        try:
            chunk = await asyncio.wait_for(self.queue.get(), self.time_remaining())
        except TimeoutError as exc:
            raise HTTPException(504, "解析超时") from exc
        if isinstance(chunk, Exception):
            raise chunk
        return chunk


class JobResponse(StreamingResponse):
    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.job.stopped.set()


class Workers:
    def __init__(self, count, timeout):
        self.pool = RequestThreadPoolExecutor(max_workers=count)
        self.slots = threading.BoundedSemaphore(count)
        self.timeout = timeout

    async def execute(self, request, factory, media_type="application/json", headers=None):
        if not self.slots.acquire(blocking=False):
            raise HTTPException(429, "解析任务已满，请稍后重试")
        job = Job(self.timeout)
        self.pool.submit(copy_context().run, job.produce, factory, self.slots)
        first = asyncio.create_task(job.receive())
        try:
            while not first.done():
                await asyncio.wait([first], timeout=0.2)
                if not first.done() and await request.is_disconnected():
                    raise HTTPException(499, "客户端已断开")
            head = first.result()  # Can still return a proper HTTP error before sending headers.
        except BaseException:
            job.stopped.set()
            first.cancel()
            raise

        async def body():
            yield head
            try:
                while (chunk := await job.receive()) is not None:
                    yield chunk
            except HTTPException as exc:
                # No completion part / ZIP central directory means incomplete delivery.
                logger.warning("Stream interrupted: %s", exc.detail)

        response = JobResponse(body(), media_type=media_type, headers=headers)
        response.job = job
        return response

    def close(self):
        self.pool.shutdown(wait=True)
