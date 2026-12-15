"""Run blocking filesystem work without releasing the caller's locks on cancellation."""
import asyncio


async def file_io(function, /, *args, **kwargs):
    # Cancelling to_thread does not stop its worker. Wait for it to finish before
    # another operation can replace the same file or close a shared descriptor.
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    cancelled = None
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError as exc:
            cancelled = exc
    result = worker.result()
    if cancelled is not None:
        raise cancelled
    return result
