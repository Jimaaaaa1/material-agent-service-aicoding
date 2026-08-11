from __future__ import annotations

import asyncio

from material_agent.agent import AgentRuntime
from material_agent.config import get_settings
from material_agent.logging_config import configure_logging


async def run() -> None:
    settings = get_settings()
    configure_logging(settings)
    runtime = AgentRuntime.build(settings)
    session_id = None
    print("Material Agent 已启动。输入 exit 退出。")
    while True:
        question = input("你: ").strip()
        if question.lower() in {"exit", "quit"}:
            return
        if not question:
            continue
        response = await runtime.chat(question, session_id=session_id)
        session_id = response.sessionId
        print(f"Agent: {response.answer}\n")


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
