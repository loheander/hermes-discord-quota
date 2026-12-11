"""Deliver generated media/documents when a mid-turn quota interrupt aborts a turn.

When ``MidTurnGuard`` hard-interrupts a Discord turn (``reason=interrupted_by_system(quota_exhausted)``),
``agent`` breaks out of the tool loop with ``final_response=None`` (``response_len=0``) so the
gateway sends nothing to Discord — even if ``image_generate``, ``video_generate``,
``text_to_speech``, or ``write_file`` already produced an output in that turn.

``ArtifactTracker`` captures:
1. Originating Discord ``(gateway, source, loop)`` from ``pre_gateway_dispatch`` / ``pre_llm_call``.
2. Generated artifacts from ``post_tool_call`` for photo, video, audio, and document tools.
3. On ``on_session_end``, if the turn was interrupted by quota exhaustion, deterministically
   attaches every generated artifact to the originating Discord conversation and posts the
   Swedish quota-exhausted notice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from .messages import is_blocked, blocked_reply, quota_exceeded_reply
from .status import evaluate

logger = logging.getLogger("hermes_discord_quota")

_MAX_ENTRIES = 512
_MAX_PARENT_HOPS = 8
OUTPUT_DIR_NAMES = frozenset({"output", "outputs"})

VIDEO_TOOLS = frozenset({"video_generate", "xai_video_edit", "xai_video_extend"})
IMAGE_TOOLS = frozenset({"image_generate"})
AUDIO_TOOLS = frozenset({"text_to_speech"})
DOCUMENT_EXTS = frozenset({
    ".md", ".txt", ".pdf", ".docx", ".doc", ".odt", ".rtf",
    ".csv", ".tsv", ".html", ".htm", ".epub", ".xlsx", ".pptx",
})


@dataclass(frozen=True)
class Artifact:
    kind: str  # "image" | "video" | "audio" | "document"
    path: str
    voice_compatible: bool = True


def _parse_json(value: Any) -> dict | None:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)):
        try:
            data = json.loads(value)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None
    return None


def _is_url(path: str) -> bool:
    return path.startswith("http://") or path.startswith("https://")


def _extract_artifacts(tool_name: str, args: Any, result: Any) -> list[Artifact]:
    payload = _parse_json(result)
    if tool_name in IMAGE_TOOLS:
        if payload is None or payload.get("success") is not True or payload.get("error"):
            return []
        out: list[Artifact] = []
        img = payload.get("image")
        if isinstance(img, str) and img.strip():
            out.append(Artifact("image", img.strip()))
        imgs = payload.get("images")
        if isinstance(imgs, list):
            for item in imgs:
                if isinstance(item, str) and item.strip():
                    out.append(Artifact("image", item.strip()))
                elif isinstance(item, dict):
                    u = item.get("url") or item.get("path") or item.get("image")
                    if isinstance(u, str) and u.strip():
                        out.append(Artifact("image", u.strip()))
        return out

    if tool_name in VIDEO_TOOLS:
        if payload is None or payload.get("success") is not True or payload.get("error"):
            return []
        vid = payload.get("video")
        if isinstance(vid, str) and vid.strip():
            return [Artifact("video", vid.strip())]
        return []

    if tool_name in AUDIO_TOOLS:
        if payload is None or payload.get("success") is not True or payload.get("error"):
            return []
        voice_ok = bool(payload.get("voice_compatible", True))
        paths = payload.get("file_paths")
        if isinstance(paths, list) and paths:
            return [Artifact("audio", str(p).strip(), voice_compatible=voice_ok)
                    for p in paths if isinstance(p, str) and p.strip()]
        fp = payload.get("file_path")
        if isinstance(fp, str) and fp.strip():
            return [Artifact("audio", fp.strip(), voice_compatible=voice_ok)]
        return []

    if tool_name == "write_file":
        if payload is not None and (payload.get("error") or payload.get("success") is False):
            return []
        path = None
        if isinstance(args, dict):
            path = args.get("path") or args.get("file_path")
        if not path and payload is not None:
            path = payload.get("path") or payload.get("file_path")
        if isinstance(path, str) and path.strip():
            clean = path.strip()
            _, ext = os.path.splitext(clean.lower())
            if ext in DOCUMENT_EXTS:
                return [Artifact("document", clean)]
        return []

    return []


def _in_output_dir(path: str) -> bool:
    """True for a local path with an ``output``/``outputs`` directory component."""
    if _is_url(path):
        return False
    parts = os.path.normpath(path).split(os.sep)[:-1]
    return any(part.lower() in OUTPUT_DIR_NAMES for part in parts)


def _put_lru(cache: OrderedDict, key: Any, value: Any, max_entries: int = _MAX_ENTRIES) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > max_entries:
        cache.popitem(last=False)


class ArtifactTracker:
    def __init__(self, config_getter: Callable[[], Any], ledger: Any, resolver: Any,
                 guard: Any = None, clock: Callable[[], datetime] | None = None) -> None:
        self._config = config_getter
        self._ledger = ledger
        self._resolver = resolver
        self._guard = guard
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._sources_by_key: OrderedDict[str, tuple[Any, Any, Any]] = OrderedDict()
        self._sources_by_turn: OrderedDict[tuple[str, str], tuple[Any, Any, Any]] = OrderedDict()
        self._sources_by_session: OrderedDict[str, tuple[Any, Any, Any]] = OrderedDict()
        self._artifacts: OrderedDict[tuple[str, str], list[Artifact]] = OrderedDict()
        self._children: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._interrupted_roots: OrderedDict[tuple[str, str], bool] = OrderedDict()
        self._delivered: OrderedDict[tuple[str, str], bool] = OrderedDict()
        self._pending: set[Any] = set()

    # -- target tracking --------------------------------------------------
    def observe_dispatch(self, gateway: Any, source: Any, session_key: str,
                         loop: Any = None) -> None:
        if not session_key or gateway is None or source is None:
            return
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        with self._lock:
            _put_lru(self._sources_by_key, str(session_key), (gateway, source, loop))

    def bind_turn(self, session_id: str, turn_id: str, session_key: str) -> None:
        sid = str(session_id or "").strip()
        tid = str(turn_id or "").strip()
        key = str(session_key or "").strip()
        if not sid or not key:
            return
        with self._lock:
            target = self._sources_by_key.get(key)
            if target is None:
                return
            _put_lru(self._sources_by_session, sid, target)
            if tid:
                _put_lru(self._sources_by_turn, (sid, tid), target)

    def bind_child(self, child_session_id: str, parent_session_id: str = "",
                   parent_turn_id: str = "") -> None:
        child = str(child_session_id or "").strip()
        psid = str(parent_session_id or "").strip()
        ptid = str(parent_turn_id or "").strip()
        if not child or not psid:
            return
        with self._lock:
            _put_lru(self._children, child, (psid, ptid))

    def _root_turn(self, session_id: str, turn_id: str) -> tuple[str, str]:
        sid = str(session_id or "").strip()
        tid = str(turn_id or "").strip()
        seen: set[str] = set()
        for _ in range(_MAX_PARENT_HOPS):
            if sid in seen or sid not in self._children:
                break
            seen.add(sid)
            psid, ptid = self._children[sid]
            sid = psid
            tid = ptid  # an empty parent turn id must not leave a child-keyed bucket behind
        return sid, tid

    # -- artifact recording -----------------------------------------------
    def post_tool_call(self, tool_name: str = "", args: Any = None, result: Any = None,
                       session_id: str = "", turn_id: str = "", **_: Any) -> None:
        try:
            items = _extract_artifacts(str(tool_name or ""), args, result)
            if not items:
                return
            sid = str(session_id or "").strip()
            tid = str(turn_id or "").strip()
            if not self._resolver.resolve(session_id=sid or None, turn_id=tid or None):
                return  # not a Discord user
            with self._lock:
                root_sid, root_tid = self._root_turn(sid, tid)
                key = (root_sid, root_tid)
                bucket = self._artifacts.get(key)
                if bucket is None:
                    bucket = []
                    _put_lru(self._artifacts, key, bucket)
                for item in items:
                    if item.kind == "document" and not _in_output_dir(item.path):
                        # Scratch documents: only the most recently written one survives.
                        bucket[:] = [a for a in bucket
                                     if a.kind != "document" or _in_output_dir(a.path)]
                    if item not in bucket:
                        bucket.append(item)
        except Exception:
            logger.warning("discord_quota: failed to record generated artifact", exc_info=True)

    # -- delivery on quota-interrupted turn end ---------------------------
    def on_session_end(self, session_id: str = "", turn_id: str = "",
                       interrupted: bool = False, turn_exit_reason: str = "",
                       completed: bool = False, **_: Any) -> None:
        try:
            sid = str(session_id or "").strip()
            tid = str(turn_id or "").strip()
            guard_hit = (
                self._guard is not None
                and callable(getattr(self._guard, "consume_interrupted", None))
                and self._guard.consume_interrupted(sid, tid or None)
            )
            hit = guard_hit or (bool(interrupted) and "quota_exhausted" in str(turn_exit_reason or ""))
            with self._lock:
                root = self._root_turn(sid, tid)
                if root != (sid, tid):
                    # Subagent: the interrupt belongs to the root turn, which delivers.
                    if hit:
                        _put_lru(self._interrupted_roots, root, True)
                    return
                hit = self._interrupted_roots.pop(root, False) or hit
                artifacts = self._artifacts.pop((sid, tid), [])
                if not artifacts and tid:
                    artifacts = self._artifacts.pop((sid, ""), [])
                target = self._sources_by_turn.pop((sid, tid), None) if tid else None
                if target is None and sid:
                    target = self._sources_by_session.get(sid)
                already = tid and (sid, tid) in self._delivered
                if hit and tid and not already:
                    _put_lru(self._delivered, (sid, tid), True)

            # A completed turn reached the user through the normal reply path (which
            # carries the footer); delivering here would duplicate it.
            if not hit or completed or already:
                return
            if target is None:
                logger.warning("discord_quota: no Discord target to deliver interrupted turn %s", sid)
                return

            gateway, source, loop = target
            notice = self._build_notice(sid, tid)
            if not artifacts and not notice:
                return
            self._schedule_delivery(gateway, source, loop, artifacts, notice)
        except Exception:
            logger.warning("discord_quota: failed to deliver interrupted turn artifacts", exc_info=True)

    def _build_notice(self, session_id: str, turn_id: str) -> str | None:
        config = self._config()
        if not getattr(config, "enabled", False):
            return None
        user = self._resolver.resolve(session_id=session_id or None, turn_id=turn_id or None)
        if not user:
            return None
        now = self._clock()
        status = evaluate(user, config, self._ledger, now)
        if is_blocked(status):
            return blocked_reply()
        return quota_exceeded_reply(status, now, config.timezone)

    def _schedule_delivery(self, gateway: Any, source: Any, loop: Any,
                           artifacts: list[Artifact], notice: str | None) -> None:
        try:
            adapter = gateway._adapter_for_source(source)
        except Exception:
            logger.warning("discord_quota: failed to resolve adapter for interrupted delivery", exc_info=True)
            return
        if adapter is None:
            logger.warning("discord_quota: no adapter for interrupted delivery")
            return

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is None or not getattr(loop, "is_running", lambda: False)():
            loop = running
        if loop is None:
            # Running a fresh event loop here would block the hook and the adapter
            # is bound to the gateway loop, so the send would fail anyway.
            logger.warning("discord_quota: no running event loop; interrupted delivery dropped")
            return
        coro = self._deliver(adapter, source, artifacts, notice)
        if running is loop:
            fut: Any = loop.create_task(coro)
        else:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        self._pending.add(fut)
        fut.add_done_callback(self._pending.discard)

    @staticmethod
    async def _deliver(adapter: Any, source: Any, artifacts: list[Artifact],
                       notice: str | None) -> None:
        chat_id = source.chat_id
        thread_id = getattr(source, "thread_id", None)
        metadata = {"thread_id": thread_id} if thread_id is not None else None
        for art in artifacts:
            if not _is_url(art.path) and not os.path.isfile(art.path):
                logger.warning("discord_quota: skipping missing %s artifact %s", art.kind, art.path)
                continue
            try:
                await _send_artifact(adapter, chat_id, art, metadata)
            except Exception:
                logger.warning("discord_quota: failed sending %s artifact %s",
                               art.kind, art.path, exc_info=True)
        if notice:
            try:
                await adapter.send(chat_id, notice, metadata=metadata)
            except Exception:
                logger.warning("discord_quota: failed sending quota-exhausted notice", exc_info=True)


async def _send_artifact(adapter: Any, chat_id: str, art: Artifact, metadata: dict | None) -> None:
    if art.kind == "image":
        if _is_url(art.path) and hasattr(adapter, "send_image"):
            await adapter.send_image(chat_id=chat_id, image_url=art.path, metadata=metadata)
            return
        if hasattr(adapter, "send_image_file"):
            await adapter.send_image_file(chat_id=chat_id, image_path=art.path, metadata=metadata)
            return
    elif art.kind == "video":
        if _is_url(art.path):
            await adapter.send(chat_id, art.path, metadata=metadata)
            return
        if hasattr(adapter, "send_video"):
            await adapter.send_video(chat_id=chat_id, video_path=art.path, metadata=metadata)
            return
    elif art.kind == "audio":
        if hasattr(adapter, "send_voice"):
            await adapter.send_voice(chat_id=chat_id, audio_path=art.path,
                                     metadata=metadata, is_voice=art.voice_compatible)
            return
    if hasattr(adapter, "send_document") and not _is_url(art.path):
        await adapter.send_document(chat_id=chat_id, file_path=art.path, metadata=metadata)
        return
    await adapter.send(chat_id, art.path, metadata=metadata)
