"""The "iPhone over AFC" source - Apple's own protocol, via pymobiledevice3.

This is the preferred backend: it sees the original files in /DCIM, supports
partial reads (so duplicates are detected without downloading the whole photo)
and is much faster than MTP. It needs the Apple Mobile Device service installed
on Windows (it ships with the "Apple Devices" app from the Microsoft Store, or
with iTunes) and the phone unlocked with "Trust This Computer" accepted.

pymobiledevice3 is optional: the imports are lazy so the tool still starts
without it.
"""
from __future__ import annotations

import asyncio
import inspect
import posixpath
import threading
import time
from pathlib import Path
from typing import Iterator

from .base import Source, SourceItem, SourceLost, accepts_kind

DEFAULT_ROOTS = ("/DCIM",)
MAX_DEPTH = 6
CHUNK = 4 * 1024 * 1024
ANSWER_SECONDS = 120  # also the time to accept "Trust This Computer"


class AfcUnavailable(RuntimeError):
    pass


class _Runner:
    """Calls pymobiledevice3 and waits for the answer.

    Since version 8 its calls are async. They run on a loop in a thread of its
    own, which also answers the phone's heartbeat while we convert a photo: a
    phone that gets no answer closes the connection. Older versions return
    plain values and need no loop.
    """

    def __init__(self):
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._silent = False

    def __call__(self, func, *args, **kwargs):
        if self._silent:
            raise SourceLost("the phone does not answer")
        result = func(*args, **kwargs)
        if not inspect.isawaitable(result):
            return result
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
            self._thread.start()

        async def wait():
            return await result

        future = asyncio.run_coroutine_threadsafe(wait(), self._loop)
        deadline = time.monotonic() + ANSWER_SECONDS
        while True:
            try:
                return future.result(timeout=0.5)  # Ctrl+C gets through in between
            except TimeoutError:
                if future.done():
                    return future.result()  # finished meanwhile, or its own timeout
                if time.monotonic() > deadline:
                    self._silent = True
                    future.cancel()
                    raise SourceLost(
                        f"the phone did not answer for {ANSWER_SECONDS} seconds")
            except KeyboardInterrupt:
                future.cancel()
                raise

    def close(self) -> None:
        if self._loop is None:
            return

        async def cancel_the_rest():
            tasks = asyncio.all_tasks() - {asyncio.current_task()}
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(cancel_the_rest(), self._loop).result(5)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        if not self._thread.is_alive():
            self._loop.close()
        self._loop = None


def _import_pymobiledevice3():
    try:
        from pymobiledevice3.lockdown import create_using_usbmux  # type: ignore
        from pymobiledevice3.services.afc import AfcService  # type: ignore
    except ImportError as exc:  # pragma: no cover - depinde de mediu
        raise AfcUnavailable(
            "pymobiledevice3 is not installed. Run: pip install pymobiledevice3"
        ) from exc
    return create_using_usbmux, AfcService


def list_devices() -> list[dict]:
    """The phones visible over USB, for the `devices` command."""
    try:
        from pymobiledevice3.usbmux import list_devices as _list  # type: ignore
    except ImportError as exc:
        raise AfcUnavailable(
            "pymobiledevice3 is not installed. Run: pip install pymobiledevice3"
        ) from exc
    run = _Runner()
    try:
        devices = run(_list)
    finally:
        run.close()
    out = []
    for device in devices:
        out.append({
            "serial": getattr(device, "serial", None),
            "connection": getattr(device, "connection_type", None),
            "device_id": getattr(device, "devid", None),
        })
    return out


class AfcSource(Source):
    kind = "afc"
    supports_random_read = True

    def __init__(self, *, serial: str | None = None, roots=DEFAULT_ROOTS,
                 accept_kinds=None):
        super().__init__()
        create_using_usbmux, AfcService = _import_pymobiledevice3()
        self._run = _Runner()
        try:
            self.lockdown = self._run(create_using_usbmux, serial=serial)
        except Exception as exc:
            self._run.close()
            raise AfcUnavailable(
                "No connected iPhone found. Check: a data cable, the phone "
                "unlocked, and 'Trust This Computer' accepted. "
                f"({type(exc).__name__}: {exc})"
            ) from exc
        try:
            self.afc = AfcService(lockdown=self.lockdown)
        except TypeError:
            self.afc = AfcService(self.lockdown)

        name = None
        for attr in ("display_name", "device_name"):
            name = name or getattr(self.lockdown, attr, None)
        try:
            name = name or self.lockdown.all_values.get("DeviceName")
        except Exception:
            pass
        self.label = f"iPhone AFC ({name or 'unknown'})"
        self.roots = list(roots)
        self.accept_kinds = set(accept_kinds) if accept_kinds is not None else None
        self._supports_seek = all(
            hasattr(self.afc, attr) for attr in ("fopen", "fread", "fclose")
        )
        if not self._supports_seek:
            self.supports_random_read = False

    def _ask(self, func, *args):
        """Call the phone. When it fails, find out whether it is only this file."""
        try:
            return self._run(func, *args)
        except SourceLost:
            raise
        except Exception as exc:
            try:
                self._run(self.afc.stat, self.roots[0])
            except Exception:
                raise SourceLost("the connection to the phone was lost "
                                 f"({type(exc).__name__}: {exc})") from exc
            raise

    # --- enumeration -------------------------------------------------------

    def _stat(self, path: str) -> dict:
        try:
            info = self._ask(self.afc.stat, path)
        except SourceLost:
            raise
        except Exception as exc:
            self._skip(path, f"cannot stat: {type(exc).__name__}: {exc}")
            return {}
        if not info:
            self._skip(path, "stat returned nothing")
        return info or {}

    def _is_dir(self, info: dict) -> bool:
        return str(info.get("st_ifmt", "")).upper().endswith("IFDIR")

    def _accepts(self, name: str) -> bool:
        return accepts_kind(name, self.accept_kinds)

    def _walk(self, path: str, depth: int) -> Iterator[SourceItem]:
        if depth > MAX_DEPTH:
            self._skip(path, f"deeper than {MAX_DEPTH} levels")
            return
        try:
            names = sorted(self._ask(self.afc.listdir, path))
        except SourceLost:
            raise
        except Exception as exc:
            if depth == 0:
                raise SourceLost(f"{path} on the phone is not readable "
                                 f"({type(exc).__name__}: {exc})") from exc
            self._skip(path, f"folder not readable: {type(exc).__name__}: {exc}")
            return
        for name in names:
            if name in (".", ".."):
                continue
            child = posixpath.join(path, name)
            info = self._stat(child)
            if not info:
                continue  # _stat noted it
            if self._is_dir(info):
                yield from self._walk(child, depth + 1)
                continue
            if not self._accepts(name):
                self._ignore(name)
                continue
            size = int(info.get("st_size") or 0)
            if size <= 0:
                self._skip(child, "empty file")
                continue
            mtime = info.get("st_mtime")
            stamp = None
            if hasattr(mtime, "timestamp"):
                try:
                    stamp = mtime.timestamp()
                except Exception:
                    stamp = None
            elif isinstance(mtime, (int, float)):
                # AFC sometimes reports nanoseconds.
                stamp = float(mtime) / 1e9 if mtime > 1e12 else float(mtime)
            yield SourceItem(ref=child, name=name, rel_dir=path, size=size,
                             mtime=stamp, kind=self.kind)

    def iter_items(self) -> Iterator[SourceItem]:
        for root in self.roots:
            yield from self._walk(root, 0)

    # --- reading -----------------------------------------------------------

    def read_range(self, item: SourceItem, offset: int, length: int) -> bytes:
        if not self._supports_seek:
            data = self._ask(self.afc.get_file_contents, item.ref)
            return data[offset:offset + length]
        handle = self._ask(self.afc.fopen, item.ref, "r")
        try:
            if offset and hasattr(self.afc, "fseek"):
                self._ask(self.afc.fseek, handle, offset, 0)
                return self._ask(self.afc.fread, handle, length)
            data = self._ask(self.afc.fread, handle, offset + length)
            return data[offset:offset + length]
        finally:
            self._close_file(handle)

    def _close_file(self, handle) -> None:
        try:
            self._run(self.afc.fclose, handle)
        except Exception:
            pass

    def _fetch(self, item: SourceItem, target: Path) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not self._supports_seek:
            target.write_bytes(self._ask(self.afc.get_file_contents, item.ref))
            return
        # In pieces: a long video does not fit in memory.
        handle = self._ask(self.afc.fopen, item.ref, "r")
        try:
            left = item.size
            with target.open("wb") as out:
                while left > 0:
                    data = self._ask(self.afc.fread, handle, min(CHUNK, left))
                    if not data:
                        raise IOError(f"the phone sent {item.size - left} of "
                                      f"{item.size} bytes")
                    out.write(data)
                    left -= len(data)
            if self._ask(self.afc.fread, handle, 1):
                raise IOError("the file grew on the phone while it was read")
        finally:
            self._close_file(handle)

    def close(self) -> None:
        for obj in (getattr(self, "afc", None), getattr(self, "lockdown", None)):
            try:
                close = getattr(obj, "aclose", None) or getattr(obj, "close", None)
                if close is not None:
                    self._run(close)
            except Exception:
                pass
        self._run.close()
