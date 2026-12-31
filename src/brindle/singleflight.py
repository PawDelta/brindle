"""Share the outcome of an in-flight call among concurrent callers."""

import threading


class SingleFlight:
    """One call per key at a time: callers asking while one is under way wait
    for it and share its outcome, a result or the exception it raised alike.
    Nothing is kept once it has ended: a caller after that calls again (what a
    caller caches, and for how long, is its own)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._under_way: dict = {}

    def call(self, key, fn):
        from concurrent.futures import Future

        with self._lock:
            shared = self._under_way.get(key)
            if shared is None:
                shared = self._under_way[key] = Future()
                mine = True
            else:
                mine = False
        if not mine:
            return shared.result()
        try:
            result = fn()
        except BaseException as e:
            shared.set_exception(e)
            raise
        else:
            shared.set_result(result)
            return result
        finally:
            with self._lock:
                self._under_way.pop(key, None)
