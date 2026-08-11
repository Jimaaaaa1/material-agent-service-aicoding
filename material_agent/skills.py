from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str
    path: Path

    @property
    def title(self) -> str:
        prefix = self.description.split("：", 1)[0].strip()
        return prefix if 1 <= len(prefix) <= 24 else self.name

    def public_dict(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description}


@dataclass(frozen=True)
class LoadedSkill:
    metadata: SkillMetadata
    instructions: str


class SkillRegistry:
    """Allowlisted skill catalog with metadata-first, lazy body loading."""

    def __init__(self, skill_dir: Path, *, max_body_chars: int = 12000) -> None:
        self.skill_dir = skill_dir.resolve()
        self.max_body_chars = max_body_chars
        self._metadata = self._discover()

    @staticmethod
    def _read_frontmatter(path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as handle:
            if handle.readline().strip() != "---":
                raise ValueError(f"skill frontmatter missing: {path}")
            header_lines: list[str] = []
            for line in handle:
                if line.strip() == "---":
                    break
                header_lines.append(line)
            else:
                raise ValueError(f"skill frontmatter is not closed: {path}")
        metadata = yaml.safe_load("".join(header_lines))
        if not isinstance(metadata, dict):
            raise ValueError(f"skill frontmatter must be an object: {path}")
        extra = set(metadata) - {"name", "description"}
        if extra:
            raise ValueError(f"unsupported skill metadata {sorted(extra)}: {path}")
        return metadata

    @staticmethod
    def _read_body(path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        match = re.match(r"^---\r?\n.*?\r?\n---\r?\n(.*)$", text, re.DOTALL)
        if not match:
            raise ValueError(f"invalid skill document: {path}")
        return match.group(1).strip()

    def _discover(self) -> dict[str, SkillMetadata]:
        if not self.skill_dir.exists():
            raise FileNotFoundError(f"skill directory not found: {self.skill_dir}")
        result: dict[str, SkillMetadata] = {}
        for path in sorted(self.skill_dir.glob("*/SKILL.md")):
            metadata = self._read_frontmatter(path)
            name = str(metadata.get("name", "")).strip()
            description = str(metadata.get("description", "")).strip()
            if not SKILL_NAME_PATTERN.fullmatch(name):
                raise ValueError(f"invalid skill name {name!r}: {path}")
            if path.parent.name != name:
                raise ValueError(f"skill folder must match name {name!r}: {path.parent}")
            if not description:
                raise ValueError(f"skill description is empty: {path}")
            if name in result:
                raise ValueError(f"duplicate skill name: {name}")
            result[name] = SkillMetadata(name=name, description=description, path=path)
        if not result:
            raise RuntimeError(f"no skills found in {self.skill_dir}")
        return result

    def names(self) -> list[str]:
        return list(self._metadata)

    def catalog(self) -> list[dict[str, str]]:
        return [item.public_dict() for item in self._metadata.values()]

    def catalog_prompt(self) -> str:
        lines = [
            "# 可用 Skills（仅摘要）",
            "",
            "处理物料业务前，先调用 `load_skill` 加载最相关的 Skill 全文；单任务最多加载两个。",
            "问候、能力说明和非物料闲聊无需加载 Skill。",
            "",
        ]
        for item in self._metadata.values():
            lines.append(f"- `{item.name}`：{item.description}")
        return "\n".join(lines)

    def load(self, name: str) -> LoadedSkill:
        metadata = self._metadata.get(name)
        if metadata is None:
            raise KeyError(f"unknown skill: {name}")
        instructions = self._read_body(metadata.path)
        if not instructions:
            raise ValueError(f"skill body is empty: {name}")
        if len(instructions) > self.max_body_chars:
            raise ValueError(
                f"skill body exceeds {self.max_body_chars} characters: {name}"
            )
        return LoadedSkill(metadata=metadata, instructions=instructions)
