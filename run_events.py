"""Thread-safe in-process run event fanout for workers and WebSockets."""
import asyncio
import threading
from collections import defaultdict


class RunEventHub:
    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers = defaultdict(set)
        self._screenshots = defaultdict(set)

    def register_screenshot(self, run_id, filename):
        with self._lock:
            self._screenshots[run_id].add(filename)

    def owns_screenshot(self, run_id, filename):
        with self._lock:
            return filename in self._screenshots.get(run_id, set())

    def subscribe(self, run_id, loop, queue):
        with self._lock:
            self._subscribers[run_id].add((loop, queue))

    def unsubscribe(self, run_id, loop, queue):
        with self._lock:
            self._subscribers[run_id].discard((loop, queue))
            if not self._subscribers[run_id]:
                self._subscribers.pop(run_id, None)

    def publish(self, run_id, event):
        with self._lock:
            targets = tuple(self._subscribers.get(run_id, ()))
        for loop, queue in targets:
            def deliver(target=queue, value=dict(event)):
                if target.full():
                    try:
                        target.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                target.put_nowait(value)
            try:
                loop.call_soon_threadsafe(deliver)
            except RuntimeError:
                self.unsubscribe(run_id, loop, queue)


hub = RunEventHub()
