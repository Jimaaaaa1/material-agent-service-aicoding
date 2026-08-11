from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from typing import Any


DEFAULT_MESSAGE = "请解析 ACQJ40X125-30SB"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Test client for Material Agent Service HTTP and SSE APIs."
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("AGENT_TEST_BASE_URL", "http://192.168.96.139:8090"),
        help="Agent service base URL. Env: AGENT_TEST_BASE_URL.",
    )
    parser.add_argument(
        "--api-key",
        default=os.getenv("AGENT_TEST_API_KEY", ""),
        help="Optional X-API-Key. Env: AGENT_TEST_API_KEY.",
    )
    parser.add_argument(
        "--message",
        default=os.getenv("AGENT_TEST_MESSAGE", DEFAULT_MESSAGE),
        help="User message to send. Env: AGENT_TEST_MESSAGE.",
    )
    parser.add_argument(
        "--session-id",
        default=os.getenv("AGENT_TEST_SESSION_ID", f"test-session-{uuid.uuid4().hex[:8]}"),
        help="Session id. Env: AGENT_TEST_SESSION_ID.",
    )
    parser.add_argument(
        "--task-id",
        default=os.getenv("AGENT_TEST_TASK_ID", f"test-task-{uuid.uuid4().hex[:8]}"),
        help="Task id for stream mode. Env: AGENT_TEST_TASK_ID.",
    )
    parser.add_argument(
        "--mode",
        choices=["stream", "chat", "health", "all"],
        default=os.getenv("AGENT_TEST_MODE", "stream"),
        help="Test mode. Default: stream.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=float(os.getenv("AGENT_TEST_TIMEOUT", "300")),
        help="Request timeout seconds. Env: AGENT_TEST_TIMEOUT.",
    )
    parser.add_argument(
        "--show-raw-events",
        action="store_true",
        help="Print full SSE event JSON payloads.",
    )
    return parser


def headers(api_key: str, *, stream: bool = False) -> dict[str, str]:
    result = {"Content-Type": "application/json"}
    if stream:
        result["Accept"] = "text/event-stream"
    if api_key:
        result["X-API-Key"] = api_key
    return result


def print_json(title: str, payload: Any) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def load_httpx() -> Any:
    try:
        import httpx
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "缺少依赖 httpx。请先在 Agent conda 环境中执行：python -m pip install -r requirements-dev.txt"
        ) from exc
    return httpx


def check_response(response: Any) -> None:
    if response.status_code >= 400:
        print(f"HTTP {response.status_code}")
        print(response.text)
        response.raise_for_status()


def test_health(client: Any, base_url: str) -> None:
    print("\n[health] checking /health/live and /health/ready")
    for path in ("/health/live", "/health/ready"):
        response = client.get(f"{base_url}{path}")
        check_response(response)
        print_json(path, response.json())


def test_chat(
    client: Any,
    base_url: str,
    api_key: str,
    message: str,
    session_id: str,
) -> dict[str, Any]:
    print("\n[chat] calling /api/v1/agent/chat")
    payload = {
        "message": message,
        "sessionId": session_id,
    }
    started = time.perf_counter()
    response = client.post(
        f"{base_url}/api/v1/agent/chat",
        headers=headers(api_key),
        json=payload,
    )
    elapsed = time.perf_counter() - started
    check_response(response)
    result = response.json()
    print(f"[chat] completed in {elapsed:.2f}s")
    print_json("chat response", result)
    return result


def parse_sse_data(line: str) -> Any:
    data = line[len("data:") :].strip()
    if data == "[DONE]":
        return "[DONE]"
    return json.loads(data)


def describe_event(event: dict[str, Any]) -> str:
    event_type = event.get("type", "")
    event_type_detail = event.get("eventType", "")
    status = event.get("status", "")
    event_id = event.get("eventId", "")
    title = event.get("title") or event.get("info") or ""
    description = event.get("description") or event.get("info") or ""
    task_id = event.get("taskId", "")
    prefix = f"eventId={event_id} type={event_type}"
    if event_type_detail and event_type_detail != event_type:
        prefix += f" eventType={event_type_detail}"
    prefix += f" status={status} taskId={task_id}"
    suffix = f"title={title}"
    if description and description != title:
        suffix += f" description={description}"
    return f"{prefix} | {suffix}"


def test_stream(
    client: Any,
    base_url: str,
    api_key: str,
    message: str,
    session_id: str,
    task_id: str,
    *,
    show_raw_events: bool,
) -> list[dict[str, Any]]:
    print("\n[stream] calling /api/v1/agent/chat/stream")
    payload = {
        "message": message,
        "sessionId": session_id,
        "taskId": task_id,
    }
    events: list[dict[str, Any]] = []
    answer = ""
    final_payload: dict[str, Any] = {}
    started = time.perf_counter()

    with client.stream(
        "POST",
        f"{base_url}/api/v1/agent/chat/stream",
        headers=headers(api_key, stream=True),
        json=payload,
    ) as response:
        check_response(response)
        print(
            "[stream] response headers:",
            {
                "x-task-id": response.headers.get("x-task-id"),
                "x-session-id": response.headers.get("x-session-id"),
                "content-type": response.headers.get("content-type"),
            },
        )
        for line in response.iter_lines():
            if not line:
                continue
            if line.startswith(":"):
                print(f"[stream] heartbeat {line}")
                continue
            if not line.startswith("data:"):
                print(f"[stream] ignored line: {line}")
                continue

            data = parse_sse_data(line)
            if data == "[DONE]":
                print("[stream] received [DONE]")
                break
            if not isinstance(data, dict):
                print(f"[stream] unexpected data: {data!r}")
                continue

            events.append(data)
            event_data = data.get("data") if isinstance(data.get("data"), dict) else {}
            if data.get("type") == "done":
                final_payload = event_data
                answer = str(event_data.get("answer", answer))
            if data.get("type") == "content":
                answer += str(data.get("content") or event_data.get("content") or "")

            print(f"[stream] {describe_event(data)}")
            if show_raw_events:
                print_json("raw event", data)

    elapsed = time.perf_counter() - started
    print(f"[stream] completed in {elapsed:.2f}s, events={len(events)}")
    if answer:
        print_json("final answer", {"answer": answer})
    if final_payload:
        sources = final_payload.get("sources") or []
        warnings = final_payload.get("warnings") or []
        tool_trace = final_payload.get("toolTrace") or []
        print_json(
            "final metadata",
            {
                "resultType": final_payload.get("resultType"),
                "sourceCount": len(sources) if isinstance(sources, list) else 0,
                "sources": sources,
                "warnings": warnings,
                "toolTrace": tool_trace,
            },
        )
    return events


def main() -> int:
    args = build_parser().parse_args()
    base_url = args.base_url.rstrip("/")

    print("Material Agent Service test client")
    print(f"base_url={base_url}")
    print(f"mode={args.mode}")
    print(f"session_id={args.session_id}")
    print(f"task_id={args.task_id}")
    print(f"message={args.message}")

    try:
        httpx = load_httpx()
    except RuntimeError as exc:
        print(f"\n[error] {exc}", file=sys.stderr)
        return 1

    timeout = httpx.Timeout(args.timeout, connect=min(10.0, args.timeout))
    try:
        with httpx.Client(timeout=timeout) as client:
            if args.mode in {"health", "all"}:
                test_health(client, base_url)
            if args.mode in {"chat", "all"}:
                test_chat(client, base_url, args.api_key, args.message, args.session_id)
            if args.mode in {"stream", "all"}:
                test_stream(
                    client,
                    base_url,
                    args.api_key,
                    args.message,
                    args.session_id,
                    args.task_id,
                    show_raw_events=args.show_raw_events,
                )
    except httpx.HTTPError as exc:
        print(f"\n[error] HTTP request failed: {exc}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"\n[error] failed to parse JSON/SSE payload: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[error] interrupted by user", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
