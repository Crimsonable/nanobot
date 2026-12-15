"""Bounded intake queue. Jobs and credentials live only for this process."""
import asyncio
from fastapi import HTTPException


class IntakeQueue:
    def __init__(self, submit, capacity, workers):
        self.submit = submit
        self.queue = asyncio.Queue(maxsize=capacity)
        self.worker_count = workers
        self.tasks = []
        self.closed = False

    async def put(self, frontend, body):
        if self.closed:
            raise HTTPException(503, "Gateway is shutting down")
        if not self.tasks:
            self.tasks = [asyncio.create_task(self.run()) for _ in range(self.worker_count)]
        future = asyncio.get_running_loop().create_future()
        try:
            self.queue.put_nowait((frontend, body, future))
        except asyncio.QueueFull:
            raise HTTPException(503, "Gateway intake queue is full", headers={"Retry-After": "1"}) from None
        try:
            return await future
        except asyncio.CancelledError:
            # A job not yet dispatched is abandoned with its caller.
            future.cancel()
            raise

    async def run(self):
        while True:
            frontend, body, future = await self.queue.get()
            result = None
            try:
                if future.cancelled():
                    continue
                result = await self.submit(frontend, body)
                if not future.done():
                    future.set_result(result)
            except asyncio.CancelledError:
                future.cancel()
                raise
            except Exception as exc:
                if not future.done():
                    future.set_exception(exc)
            finally:
                self.queue.task_done()
                # Workers must not retain the last submitted content or model key.
                del frontend, body, future, result

    async def close(self):
        self.closed = True
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        while not self.queue.empty():
            _, _, future = self.queue.get_nowait()
            future.cancel()
            self.queue.task_done()
