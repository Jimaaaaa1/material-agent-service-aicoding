import asyncio

from material_agent.sessions import SessionStore


def test_file_sessions_persist_and_delete(tmp_path):
    async def scenario():
        store = SessionStore(4, tmp_path)
        await store.begin_turn("session-1", "SFD800 是什么？")
        assert (tmp_path / "session-1" / "checkpoint.json").exists()

        await store.append_turn("session-1", "SFD800 是什么？", "这是测试回答。")
        assert not (tmp_path / "session-1" / "checkpoint.json").exists()

        reloaded = SessionStore(4, tmp_path)
        messages = await reloaded.get("session-1")
        assert messages[-1]["content"] == "这是测试回答。"
        assert (await reloaded.list())[0]["sessionId"] == "session-1"

        await reloaded.record_event("session-1", {"type": "final"})
        events = tmp_path / "session-1" / "runtime" / "events.jsonl"
        assert '"type": "final"' in events.read_text(encoding="utf-8")
        assert await reloaded.delete("session-1") is True
        assert not (tmp_path / "session-1").exists()

    asyncio.run(scenario())


def test_same_session_turns_are_serialized():
    async def scenario():
        store = SessionStore(4)
        events = []

        async def run_turn(name):
            async with store.turn("shared"):
                events.append(f"{name}:start")
                await asyncio.sleep(0.01)
                events.append(f"{name}:end")

        first = asyncio.create_task(run_turn("first"))
        await asyncio.sleep(0)
        second = asyncio.create_task(run_turn("second"))
        await asyncio.gather(first, second)
        assert events == ["first:start", "first:end", "second:start", "second:end"]

    asyncio.run(scenario())


def test_runtime_events_are_rotated(tmp_path):
    async def scenario():
        store = SessionStore(4, tmp_path, event_max_bytes=1)
        await store.record_event("session-1", {"type": "first"})
        await store.record_event("session-1", {"type": "second"})
        runtime_dir = tmp_path / "session-1" / "runtime"
        assert (runtime_dir / "events.1.jsonl").exists()
        assert '"type": "second"' in (runtime_dir / "events.jsonl").read_text(encoding="utf-8")

    asyncio.run(scenario())
