"""Clipboard sharing.

Windows has no reliable "clipboard changed" event without owning a window with
``AddClipboardFormatListener``, so we poll ``GetClipboardSequenceNumber`` - the
same cheap trick most clipboard tools use.  The sequence number increments on
*any* write, which lets us notice changes without reading the contents.

Two hashes prevent the obvious echo loop:

    sent_hash    text we last put on the wire
    applied_hash text we last took from the wire and put in the clipboard

When our own write is observed locally it matches ``sent_hash``; when a remote
write lands locally it matches ``applied_hash``.  Neither is echoed back.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

log = logging.getLogger("mwob.clip")

MAX_CLIP_CHARS = 1_000_000


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ClipboardSync:
    def __init__(self, backend, broadcast, *, interval: float = 0.25) -> None:
        self._backend = backend
        self._broadcast = broadcast
        self._interval = interval
        self._sent_hash: str | None = None
        self._applied_hash: str | None = None
        self._seen_seq = 0
        self._task: asyncio.Task | None = None
        self._enabled = True

    def start(self) -> None:
        self._seen_seq = self._backend.clipboard_seq()
        self._task = asyncio.get_running_loop().create_task(self._run(), name="mwob-clip")

    def stop(self) -> None:
        if self._task:
            self._task.cancel()
            self._task = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                self._poll()
            except Exception:
                log.exception("clipboard poll failed")

    def _poll(self) -> None:
        seq = self._backend.clipboard_seq()
        if seq == self._seen_seq:
            return
        self._seen_seq = seq
        text = self._backend.clipboard_text()
        if not text:
            return
        if len(text) > MAX_CLIP_CHARS:
            return
        h = _hash(text)
        if h == self._sent_hash or h == self._applied_hash:
            return
        self._sent_hash = h
        self._broadcast({"t": "clip", "k": "text", "d": text})
        log.debug("clipboard sent (%d chars)", len(text))

    def on_remote(self, kind: str, data: str) -> None:
        if kind != "text" or not data:
            return
        if len(data) > MAX_CLIP_CHARS:
            return
        h = _hash(data)
        if h == self._sent_hash:
            return  # our own text coming back
        self._applied_hash = h
        self._sent_hash = h
        try:
            self._backend.set_clipboard_text(data)
        except Exception:
            log.exception("failed to write clipboard")
            return
        self._seen_seq = self._backend.clipboard_seq()
        log.debug("clipboard applied (%d chars)", len(data))
