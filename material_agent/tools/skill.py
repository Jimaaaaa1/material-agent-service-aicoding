from __future__ import annotations

from typing import Any

from material_agent.skills import SkillRegistry
from material_agent.tools.base import Tool, ToolContext


class LoadSkillTool(Tool):
    name = "load_skill"
    description = (
        "按名称加载一项受信任的物料业务 Skill 全文。"
        "执行物料查询、纠错、生成或资料检索工具前必须先调用；单任务最多加载两项。"
    )

    def __init__(self, skill_registry: SkillRegistry, max_skills_per_task: int = 2) -> None:
        self.skill_registry = skill_registry
        self.max_skills_per_task = max_skills_per_task
        self.parameters = {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "enum": skill_registry.names(),
                    "description": "从系统提示词的 Skill 摘要目录中选择名称",
                }
            },
            "required": ["skill_name"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        skill_name: str,
        *,
        context: ToolContext | None = None,
    ) -> dict[str, Any]:
        if context is None or context.loaded_skills is None:
            return {
                "ok": False,
                "error_code": "skill_context_missing",
                "error_message": "缺少 task 级 Skill 加载上下文",
            }
        if skill_name not in self.skill_registry.names():
            return {
                "ok": False,
                "error_code": "unknown_skill",
                "error_message": f"未知 Skill：{skill_name}",
                "available_skills": self.skill_registry.names(),
            }
        if skill_name in context.loaded_skills:
            return {
                "ok": True,
                "skill_name": skill_name,
                "already_loaded": True,
                "loaded_skills": sorted(context.loaded_skills),
            }
        if len(context.loaded_skills) >= self.max_skills_per_task:
            return {
                "ok": False,
                "error_code": "skill_limit_reached",
                "error_message": f"单任务最多加载 {self.max_skills_per_task} 项 Skill",
                "loaded_skills": sorted(context.loaded_skills),
            }

        loaded = self.skill_registry.load(skill_name)
        context.loaded_skills.add(skill_name)
        await context.publish(
            "skill_loaded",
            title=f"已加载：{loaded.metadata.title}",
            description=f"后续步骤将遵循 {loaded.metadata.title} 的业务流程和约束。",
            data={
                "skillName": loaded.metadata.name,
                "skillDescription": loaded.metadata.description,
                "loadedSkills": sorted(context.loaded_skills),
            },
        )
        return {
            "ok": True,
            "skill_name": loaded.metadata.name,
            "description": loaded.metadata.description,
            "instructions": loaded.instructions,
            "already_loaded": False,
            "loaded_skills": sorted(context.loaded_skills),
        }
