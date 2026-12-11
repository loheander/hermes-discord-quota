import asyncio
import json
import threading
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from discord_quota.artifacts import ArtifactTracker, _in_output_dir
from discord_quota.config import Limits, QuotaConfig
from discord_quota.guard import MidTurnGuard
from discord_quota.resolver import UserResolver

NOW = datetime(2026, 10, 26, 15, 0, tzinfo=timezone.utc)


class Ledger:
    def __init__(self, spent="2"):
        self.spent = Decimal(spent)

    def spend_since(self, user, start, end=None):
        return self.spent


class FakeAdapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, content, metadata=None, **kw):
        self.sent.append(("text", chat_id, content, metadata))

    async def send_image_file(self, chat_id, image_path, metadata=None, **kw):
        self.sent.append(("image_file", chat_id, image_path, metadata))

    async def send_image(self, chat_id, image_url, metadata=None, **kw):
        self.sent.append(("image_url", chat_id, image_url, metadata))

    async def send_video(self, chat_id, video_path, metadata=None, **kw):
        self.sent.append(("video", chat_id, video_path, metadata))

    async def send_voice(self, chat_id, audio_path, metadata=None, is_voice=True, **kw):
        self.sent.append(("voice", chat_id, audio_path, metadata, is_voice))

    async def send_document(self, chat_id, file_path, metadata=None, **kw):
        self.sent.append(("document", chat_id, file_path, metadata))


@pytest.fixture
def loop():
    lp = asyncio.new_event_loop()
    t = threading.Thread(target=lp.run_forever, daemon=True)
    t.start()
    yield lp
    lp.call_soon_threadsafe(lp.stop)
    t.join(5)
    lp.close()


def make_env(loop, spent="2", user="42", adapter=None):
    cfg = QuotaConfig(enabled=True, default=Limits(1.0, 5.0))
    resolver = UserResolver(context_getter=lambda: ("", ""))
    if user:
        resolver.bind_turn("t1", "discord", user)
        resolver.bind_session("discord", user, session_id="s1")
    adapter = adapter or FakeAdapter()
    gw = SimpleNamespace(
        _running_agents={},
        _adapter_for_source=lambda src: adapter,
    )
    guard = MidTurnGuard(lambda: cfg, Ledger(spent), resolver, gateway_getter=lambda: gw, clock=lambda: NOW)
    tracker = ArtifactTracker(lambda: cfg, Ledger(spent), resolver, guard=guard, clock=lambda: NOW)
    source = SimpleNamespace(chat_id="chan1", thread_id="thr9")
    tracker.observe_dispatch(gw, source, "skey1", loop=loop)
    tracker.bind_turn("s1", "t1", "skey1")
    return tracker, guard, adapter, resolver


def settle(tracker):
    for fut in list(tracker._pending):
        fut.result(5)


QUOTA = "interrupted_by_system(quota_exhausted)"


def end(tracker, sid="s1", tid="t1", **kw):
    kw.setdefault("interrupted", True)
    kw.setdefault("turn_exit_reason", QUOTA)
    tracker.on_session_end(session_id=sid, turn_id=tid, **kw)
    settle(tracker)


def touch(tmp_path, name):
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")
    return str(p)


def tool(tracker, name, result, args=None, sid="s1", tid="t1"):
    tracker.post_tool_call(tool_name=name, args=args, result=result, session_id=sid, turn_id=tid)


def test_delivers_all_media_and_notice_on_quota_interrupt(loop, tmp_path):
    tracker, _, adapter, _ = make_env(loop)
    png, mp4, ogg, md = (touch(tmp_path, n) for n in ("a.png", "v.mp4", "a.ogg", "story.md"))
    tool(tracker, "image_generate", json.dumps({"success": True, "image": png}))
    tool(tracker, "image_generate", json.dumps({"success": True, "image": "https://example.com/b.png"}))
    tool(tracker, "video_generate", json.dumps({"success": True, "video": mp4}))
    tool(tracker, "text_to_speech",
         json.dumps({"success": True, "file_paths": [ogg], "voice_compatible": False}))
    tool(tracker, "write_file", {"success": True}, args={"path": md})
    tool(tracker, "write_file", {"success": True}, args={"path": touch(tmp_path, "helper.py")})
    end(tracker)
    m = {"thread_id": "thr9"}
    assert adapter.sent[:5] == [
        ("image_file", "chan1", png, m),
        ("image_url", "chan1", "https://example.com/b.png", m),
        ("video", "chan1", mp4, m),
        ("voice", "chan1", ogg, m, False),
        ("document", "chan1", md, m),
    ]
    assert len(adapter.sent) == 6
    assert adapter.sent[5][0] == "text" and "Pengarna är slut" in adapter.sent[5][2]


def test_normal_turn_does_not_deliver_and_clears_bucket(loop, tmp_path):
    tracker, _, adapter, _ = make_env(loop)
    tool(tracker, "video_generate", json.dumps({"success": True, "video": touch(tmp_path, "v.mp4")}))
    end(tracker, interrupted=False, turn_exit_reason="stop", completed=True)
    assert adapter.sent == []
    end(tracker)  # a later interrupted end must not re-send the stale artifact
    assert [x[0] for x in adapter.sent] == ["text"]


def test_completed_turn_never_duplicates_reply(loop, tmp_path):
    tracker, guard, adapter, _ = make_env(loop)
    tool(tracker, "video_generate", json.dumps({"success": True, "video": touch(tmp_path, "v.mp4")}))
    with guard._lock:
        guard._interrupted[("s1", "t1")] = True
    end(tracker, completed=True)
    assert adapter.sent == []


def test_repeated_session_end_delivers_once(loop):
    tracker, _, adapter, _ = make_env(loop)
    end(tracker)
    end(tracker)
    assert [x[0] for x in adapter.sent] == ["text"]


def test_only_last_scratch_document_is_delivered(loop, tmp_path):
    tracker, _, adapter, _ = make_env(loop)
    for n in ("a.md", "b.txt", "out/report.md", "outputs/data.csv", "c.md"):
        tool(tracker, "write_file", {"success": True}, args={"path": touch(tmp_path, n)})
    end(tracker)
    docs = [x[2].replace(str(tmp_path) + "/", "") for x in adapter.sent if x[0] == "document"]
    assert docs == ["outputs/data.csv", "c.md"]


def test_output_dir_detection():
    assert _in_output_dir("/w/output/a.md") and _in_output_dir("/w/Outputs/x/a.md")
    assert not _in_output_dir("/w/a.md") and not _in_output_dir("/w/out/output.md")
    assert not _in_output_dir("https://x/output/a.md")


def test_missing_file_is_skipped_but_notice_sent(loop, tmp_path):
    tracker, _, adapter, _ = make_env(loop)
    tool(tracker, "write_file", {"success": True}, args={"path": str(tmp_path / "gone.md")})
    tool(tracker, "video_generate", json.dumps({"success": True, "video": touch(tmp_path, "v.mp4")}))
    end(tracker)
    assert [x[0] for x in adapter.sent] == ["video", "text"]


@pytest.mark.parametrize("name,result", [
    ("image_generate", {"success": False, "image": "/x.png"}),
    ("image_generate", {"success": True, "error": "boom", "image": "/x.png"}),
    ("video_generate", "not json"),
    ("text_to_speech", {"success": False, "file_path": "/x.ogg"}),
    ("write_file", {"success": False, "error": "denied"}),
    ("write_file", {"error": "denied"}),
])
def test_failed_tool_results_record_nothing(loop, name, result):
    tracker, _, adapter, _ = make_env(loop)
    tool(tracker, name, result, args={"path": "/x.md"})
    end(tracker)
    assert [x[0] for x in adapter.sent] == ["text"]


def test_subagent_artifact_routes_to_parent_turn_and_guard_consume(loop, tmp_path):
    tracker, guard, adapter, resolver = make_env(loop)
    resolver.bind_child("child1", "s1", "t1")
    tracker.bind_child("child1", "s1", "t1")
    mp4 = touch(tmp_path, "sub.mp4")
    tool(tracker, "video_generate", {"success": True, "video": mp4}, sid="child1", tid="ct1")
    with guard._lock:
        guard._interrupted[("s1", "t1")] = True
    end(tracker, interrupted=True, turn_exit_reason="")
    assert adapter.sent[0] == ("video", "chan1", mp4, {"thread_id": "thr9"})
    assert adapter.sent[1][0] == "text"


def test_child_interrupt_is_delivered_once_by_root_turn(loop, tmp_path):
    tracker, guard, adapter, resolver = make_env(loop)
    resolver.bind_child("child1", "s1", "t1")
    tracker.bind_child("child1", "s1", "t1")
    mp4 = touch(tmp_path, "sub.mp4")
    tool(tracker, "video_generate", {"success": True, "video": mp4}, sid="child1", tid="ct1")
    with guard._lock:  # key-less interrupt recorded against the child session
        guard._interrupted_sessions["child1"] = True
    end(tracker, sid="child1", tid="ct1", turn_exit_reason="")  # child ends first
    assert adapter.sent == []
    end(tracker, interrupted=False, turn_exit_reason="")  # root ends, flag carried over
    assert [x[0] for x in adapter.sent] == ["video", "text"]


def test_child_without_parent_turn_id_still_reaches_root_bucket(loop, tmp_path):
    tracker, _, adapter, resolver = make_env(loop)
    resolver.bind_child("child1", "s1", "t1")
    tracker.bind_child("child1", "s1", "")
    tool(tracker, "video_generate", {"success": True, "video": touch(tmp_path, "s.mp4")},
         sid="child1", tid="ct1")
    assert ("s1", "") in tracker._artifacts and ("s1", "ct1") not in tracker._artifacts
    end(tracker)
    assert [x[0] for x in adapter.sent] == ["video", "text"]


def test_session_key_less_guard_interrupt_is_consumed(loop):
    tracker, guard, adapter, _ = make_env(loop)
    with guard._lock:
        guard._interrupted_sessions["s1"] = True
    end(tracker, interrupted=False, turn_exit_reason="")
    assert [x[0] for x in adapter.sent] == ["text"]
    assert "s1" not in guard._interrupted_sessions


def test_adapter_failure_does_not_block_remaining_artifacts_or_notice(loop, tmp_path):
    class Flaky(FakeAdapter):
        async def send_video(self, *a, **kw):
            raise RuntimeError("upload failed")

    tracker, _, adapter, _ = make_env(loop, adapter=Flaky())
    tool(tracker, "video_generate", {"success": True, "video": touch(tmp_path, "v.mp4")})
    tool(tracker, "image_generate", {"success": True, "image": touch(tmp_path, "a.png")})
    end(tracker)
    assert [x[0] for x in adapter.sent] == ["image_file", "text"]


def test_delivery_from_running_loop_thread(loop):
    tracker, _, adapter, _ = make_env(loop)

    async def run():
        tracker.on_session_end(session_id="s1", turn_id="t1", interrupted=True,
                               turn_exit_reason=QUOTA)  # on the gateway loop itself
        for fut in list(tracker._pending):
            await fut

    asyncio.run_coroutine_threadsafe(run(), loop).result(5)
    assert [x[0] for x in adapter.sent] == ["text"]


def test_no_event_loop_drops_delivery_without_blocking(loop):
    tracker, _, adapter, _ = make_env(loop)
    stopped = asyncio.new_event_loop()  # known loop that is not running
    tracker.observe_dispatch(SimpleNamespace(_adapter_for_source=lambda s: adapter),
                             SimpleNamespace(chat_id="c", thread_id=None), "skey1", loop=stopped)
    tracker.bind_turn("s1", "t1", "skey1")
    tracker.on_session_end(session_id="s1", turn_id="t1", interrupted=True, turn_exit_reason=QUOTA)
    assert adapter.sent == [] and not tracker._pending
    stopped.close()


def test_non_discord_ignored(loop, tmp_path):
    tracker, _, adapter, _ = make_env(loop, user=None)
    tool(tracker, "video_generate", {"success": True, "video": touch(tmp_path, "v.mp4")})
    end(tracker)
    assert adapter.sent == []
