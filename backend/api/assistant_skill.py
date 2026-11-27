"""Repository-backed skill and read-only tools for the campus assistant."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from django.conf import settings

from .patrol_reports import list_reports, report_root

_MAX_FILE_BYTES = 2 * 1024 * 1024
_MAX_READ_LINES = 220
_EXCLUDED_PARTS = {
    ".git",
    ".venv",
    "__pycache__",
    "log",
    "logs",
    "media",
    "node_modules",
    "staticfiles",
}
_EXCLUDED_FILES = {
    ".env",
    "patrol_ssh.json",
}
_TEXT_SUFFIXES = {
    ".bat",
    ".css",
    ".html",
    ".js",
    ".json",
    ".md",
    ".py",
    ".sql",
    ".txt",
    ".yaml",
    ".yml",
}
_QUERY_STOPWORDS = {
    "一个",
    "为什么",
    "什么",
    "怎么",
    "如何",
    "是否",
    "可以",
    "没有",
    "现在",
    "这个",
    "那个",
}
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(\b(?:[a-z0-9_]*api[_-]?key|password|passwd|secret|token|"
    r"private[_-]?key(?:[_-]?path)?|passphrase)\b\s*[:=]\s*)"
    r"([\"']?)([^\"'\r\n,;}]+)"
)
_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+")
_URL_CREDENTIAL_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://[^:/@\s]+:)[^@\s]+(@)")

REPOSITORY_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "repo_search",
            "description": (
                "Search read-only text files in the patrol dashboard repository. "
                "Use this before answering questions about implementation, configuration, "
                "operating behavior, or troubleshooting."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural-language or keyword search query.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Optional repository-relative directory or file to search.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of matching lines, from 1 to 12.",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "repo_read",
            "description": "Read a line range from a read-only repository text file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Repository-relative file path.",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "First line to read, starting at 1.",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Last line to read; at most 220 lines are returned.",
                    },
                },
                "required": ["path", "start_line", "end_line"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_reports",
            "description": "List current patrol report files and metadata from the repository report directory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "scene": {
                        "type": "string",
                        "description": "Optional patrol scene key such as ev-parking, road-defect, or gauge.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of reports, from 1 to 100.",
                    },
                },
                "required": [],
                "additionalProperties": False,
            },
        },
    },
]


def repository_root() -> Path:
    return Path(settings.BASE_DIR).resolve().parent


def skill_path() -> Path:
    configured = getattr(settings, "ASSISTANT_SKILL_PATH", "")
    if configured:
        return Path(configured).resolve()
    return (repository_root() / "skills" / "patrol-assistant" / "SKILL.md").resolve()


def load_assistant_skill() -> dict[str, str]:
    path = skill_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {
            "name": "patrol-assistant",
            "description": "Inspect the repository before answering patrol questions.",
            "body": (
                "Use repo_search and repo_read before answering patrol questions. "
                "Cite repository paths and line numbers where possible."
            ),
            "path": str(path.relative_to(repository_root())),
        }

    name = "patrol-assistant"
    description = ""
    body = text
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) == 3:
            frontmatter, body = parts[1], parts[2].lstrip()
            for line in frontmatter.splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip() or name
                elif line.startswith("description:"):
                    description = line.split(":", 1)[1].strip()
    try:
        display_path = path.relative_to(repository_root()).as_posix()
    except ValueError:
        display_path = path.name
    return {
        "name": name,
        "description": description,
        "body": body,
        "path": display_path,
    }


def _is_excluded(path: Path, root: Path) -> bool:
    relative = path.resolve().relative_to(root)
    lowered_parts = {part.lower() for part in relative.parts}
    if lowered_parts & _EXCLUDED_PARTS:
        return True
    name = path.name.lower()
    return name in _EXCLUDED_FILES or (name.startswith(".env.") and name != ".env.example")


def _redact_sensitive_text(text: str) -> str:
    redacted = _SENSITIVE_VALUE_RE.sub(r"\1\2[REDACTED]", str(text or ""))
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)
    return _URL_CREDENTIAL_RE.sub(r"\1[REDACTED]\2", redacted)


def _safe_repository_path(raw_path: str = ".") -> Path:
    root = repository_root()
    candidate = Path(str(raw_path or ".").strip())
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("PATH_OUTSIDE_REPOSITORY") from exc
    if _is_excluded(candidate, root):
        raise ValueError("PATH_EXCLUDED")
    return candidate


def _iter_text_files(base: Path):
    if base.is_file():
        if base.suffix.lower() in _TEXT_SUFFIXES and base.stat().st_size <= _MAX_FILE_BYTES:
            yield base
        return
    if not base.is_dir() or not base.exists():
        return
    for current_dir, dir_names, file_names in os.walk(base):
        dir_names[:] = [
            name
            for name in dir_names
            if name.lower() not in _EXCLUDED_PARTS
        ]
        for file_name in file_names:
            path = Path(current_dir) / file_name
            try:
                if _is_excluded(path, repository_root()):
                    continue
                if path.suffix.lower() not in _TEXT_SUFFIXES:
                    continue
                if path.stat().st_size > _MAX_FILE_BYTES:
                    continue
            except (OSError, ValueError):
                continue
            yield path


def _query_terms(query: str) -> list[str]:
    text = str(query or "").strip().lower()
    terms = []
    for token in re.findall(r"[a-z0-9_.:/-]+|[\u4e00-\u9fff]+", text):
        if re.fullmatch(r"[\u4e00-\u9fff]+", token):
            if token not in _QUERY_STOPWORDS:
                terms.append(token)
            terms.extend(
                token[index:index + 2]
                for index in range(len(token) - 1)
                if token[index:index + 2] not in _QUERY_STOPWORDS
            )
        elif len(token) >= 2:
            terms.append(token)
    return list(dict.fromkeys(term for term in terms if len(term) >= 2))


def _search_repository(query: str, path: str = ".", max_results: int = 8) -> list[dict[str, Any]]:
    terms = _query_terms(query)
    if not terms:
        return []
    base = _safe_repository_path(path)
    root = repository_root()
    hits: list[tuple[int, dict[str, Any]]] = []
    whole_query = str(query or "").strip().lower()

    for file_path in _iter_text_files(base):
        try:
            lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        relative = file_path.relative_to(root).as_posix()
        relative_lower = relative.lower()
        for line_number, line in enumerate(lines, 1):
            line_lower = line.lower()
            matched = [term for term in terms if term in line_lower]
            if not matched:
                continue
            score = sum(min(len(term), 8) for term in matched)
            if whole_query and whole_query in line_lower:
                score += 12
            score += sum(3 for term in terms if term in relative_lower)
            if relative_lower.endswith("/tests.py") or "/tests/" in relative_lower:
                score -= 8
            if relative_lower.startswith("backend/api/") and relative_lower.endswith(".py"):
                score += 2
            snippet = _redact_sensitive_text(line.strip())
            if len(snippet) > 320:
                snippet = snippet[:317] + "..."
            hits.append((score, {
                "path": relative,
                "line": line_number,
                "snippet": snippet,
            }))

    hits.sort(key=lambda item: (-item[0], item[1]["path"], item[1]["line"]))
    return [hit for _, hit in hits[:max(1, min(int(max_results or 8), 12))]]


def _read_repository_file(path: str, start_line: int = 1, end_line: int = 120) -> dict[str, Any]:
    file_path = _safe_repository_path(path)
    if not file_path.is_file():
        raise ValueError("FILE_NOT_FOUND")
    if file_path.suffix.lower() not in _TEXT_SUFFIXES:
        raise ValueError("UNSUPPORTED_FILE_TYPE")
    start = max(1, int(start_line or 1))
    end = max(start, int(end_line or start + 119))
    end = min(end, start + _MAX_READ_LINES - 1)
    lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    end = min(end, len(lines))
    content = "\n".join(
        f"{line_number}: {_redact_sensitive_text(lines[line_number - 1])}"
        for line_number in range(start, end + 1)
    )
    return {
        "path": file_path.relative_to(repository_root()).as_posix(),
        "startLine": start,
        "endLine": end,
        "content": content[:30_000],
    }


def _list_reports_tool(scene: str = "", limit: int = 50) -> dict[str, Any]:
    requested_limit = max(1, min(int(limit or 50), 100))
    reports = list_reports(limit=100)
    scene_key = str(scene or "").strip()
    if scene_key:
        reports = [
            item
            for item in reports
            if item.get("scene") == scene_key or scene_key in str(item.get("filename") or "")
        ]
    return {
        "reportRoot": str(report_root()),
        "count": len(reports),
        "reports": reports[:requested_limit],
    }


def execute_repository_tool(name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments if isinstance(arguments, dict) else {}
    try:
        if name == "repo_search":
            hits = _search_repository(
                query=str(args.get("query") or ""),
                path=str(args.get("path") or "."),
                max_results=int(args.get("max_results") or 8),
            )
            return {"version": "v1", "success": True, "results": hits}
        if name == "repo_read":
            return {
                "version": "v1",
                "success": True,
                **_read_repository_file(
                    path=str(args.get("path") or ""),
                    start_line=int(args.get("start_line") or 1),
                    end_line=int(args.get("end_line") or 120),
                ),
            }
        if name == "list_reports":
            return {
                "version": "v1",
                "success": True,
                **_list_reports_tool(
                    scene=str(args.get("scene") or ""),
                    limit=int(args.get("limit") or 50),
                ),
            }
        return {"version": "v1", "success": False, "error": "UNKNOWN_TOOL"}
    except (OSError, TypeError, ValueError) as exc:
        return {"version": "v1", "success": False, "error": str(exc)}


def serialize_repository_tool(name: str, arguments: dict[str, Any] | None) -> str:
    return json.dumps(
        execute_repository_tool(name, arguments),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def build_repository_context(question: str, limit: int = 6) -> list[dict[str, str]]:
    result = execute_repository_tool(
        "repo_search",
        {"query": question, "max_results": limit},
    )
    docs = []
    for hit in result.get("results") or []:
        docs.append({
            "id": f"{hit['path']}:{hit['line']}",
            "type": "repo_file",
            "title": f"{hit['path']}:{hit['line']}",
            "content": hit["snippet"],
            "time": "",
            "url": "",
        })
    return docs


def repository_fallback_answer(question: str, contexts: list[dict] | None = None) -> str:
    sources = [item for item in contexts or [] if item.get("type") == "repo_file"]
    if sources:
        references = "；".join(item["title"] for item in sources[:4])
        return (
            f"先从仓库中的 {references} 看，当前可优先核对任务状态、机器人连接、"
            "摄像头/ROS 服务与 report 目录。建议按“复现现象 → 对照相关实现和配置 → "
            "检查运行日志 → 重新同步任务”的顺序处理，再根据实际结果决定是否重启对应服务。"
        )
    return (
        "建议先查看首页任务号和进度，再核对机器人网络、电量、定位和 ROS 连接，"
        "随后检查相机、检测服务与 report 目录。若问题仍存在，记录页面提示和对应时间点的后端日志后重试。"
    )
