from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class SessionStore:
    """File-backed session store with atomic snapshots and runtime JSONL events."""

    def __init__(
        self,
        max_messages: int,
        root: Path | None = None,
        *,
        event_max_bytes: int = 10_000_000,
    ) -> None:
        self.max_messages = max_messages
        self.root = root
        self.event_max_bytes = event_max_bytes
        self._sessions: dict[str, list[dict[str, str]]] = {}
        self._lock = asyncio.Lock()
        self._turn_locks: dict[str, asyncio.Lock] = {}
        if self.root:
            self.root.mkdir(parents=True, exist_ok=True)

    def _dir(self, session_id: str) -> Path:
        if self.root is None:
            raise RuntimeError("persistent session root is not configured")
        return self.root / session_id

    def _history_path(self, session_id: str) -> Path:
        return self._dir(session_id) / "history.json"

    def _read(self, session_id: str) -> list[dict[str, str]]:
        if self.root is None:
            return list(self._sessions.get(session_id, []))
        path = self._history_path(session_id)
        if not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            messages = payload.get("messages", []) if isinstance(payload, dict) else []
            return [item for item in messages if isinstance(item, dict)][-self.max_messages :]
        except (OSError, json.JSONDecodeError):
            return []

    def _write(self, session_id: str, messages: list[dict[str, str]]) -> None:
        if self.root is None:
            self._sessions[session_id] = messages[-self.max_messages :]
            return
        directory = self._dir(session_id)
        directory.mkdir(parents=True, exist_ok=True)
        path = self._history_path(session_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {"session_id": session_id, "updated_at": _now(), "messages": messages[-self.max_messages :]},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        tmp.replace(path)

    async def get(self, session_id: str) -> list[dict[str, str]]:
        async with self._lock:
            return self._read(session_id)

    @asynccontextmanager
    async def turn(self, session_id: str):
        """Serialize turns in one session while allowing different sessions in parallel."""
        async with self._lock:
            lock = self._turn_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            yield

    async def begin_turn(self, session_id: str, user: str, task_id: str | None = None) -> None:
        if self.root is None:
            return
        async with self._lock:
            directory = self._dir(session_id)
            directory.mkdir(parents=True, exist_ok=True)
            checkpoint = directory / "checkpoint.json"
            tmp = checkpoint.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "session_id": session_id,
                        "task_id": task_id,
                        "started_at": _now(),
                        "user": user,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tmp.replace(checkpoint)

    async def append_turn(self, session_id: str, user: str, assistant: str) -> None:
        async with self._lock:
            messages = self._read(session_id)
            messages.extend(
                [
                    {"role": "user", "content": user},
                    {"role": "assistant", "content": assistant},
                ]
            )
            self._write(session_id, messages)
            if self.root:
                (self._dir(session_id) / "checkpoint.json").unlink(missing_ok=True)

    async def record_event(self, session_id: str, event: dict[str, Any]) -> None:
        if self.root is None:
            return
        async with self._lock:
            directory = self._dir(session_id) / "runtime"
            directory.mkdir(parents=True, exist_ok=True)
            payload = {"created_at": _now(), **event}
            event_path = directory / "events.jsonl"
            if event_path.exists() and event_path.stat().st_size >= self.event_max_bytes:
                event_path.replace(directory / "events.1.jsonl")
            with event_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    async def list(self) -> list[dict[str, Any]]:
        if self.root is None:
            async with self._lock:
                return [
                    {"sessionId": sid, "messageCount": len(messages)}
                    for sid, messages in self._sessions.items()
                ]
        async with self._lock:
            items = []
            for directory in self.root.iterdir():
                if not directory.is_dir():
                    continue
                path = directory / "history.json"
                if not path.exists():
                    continue
                messages = self._read(directory.name)
                stat = path.stat()
                items.append(
                    {
                        "sessionId": directory.name,
                        "messageCount": len(messages),
                        "updatedAt": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                        "preview": (messages[-1].get("content", "")[:120] if messages else ""),
                    }
                )
            return sorted(items, key=lambda item: item.get("updatedAt", ""), reverse=True)

    async def delete(self, session_id: str) -> bool:
        async with self._lock:
            turn_lock = self._turn_locks.setdefault(session_id, asyncio.Lock())
        async with turn_lock:
            async with self._lock:
                if self.root is None:
                    deleted = self._sessions.pop(session_id, None) is not None
                    self._turn_locks.pop(session_id, None)
                    return deleted
                directory = self._dir(session_id)
                if not directory.exists():
                    self._turn_locks.pop(session_id, None)
                    return False
                for path in sorted(directory.rglob("*"), reverse=True):
                    if path.is_file():
                        path.unlink()
                    elif path.is_dir():
                        path.rmdir()
                directory.rmdir()
                self._turn_locks.pop(session_id, None)
                return True
