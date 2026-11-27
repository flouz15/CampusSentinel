"""Filesystem-backed patrol inspection reports under repo/report."""

from __future__ import annotations

import json
import re
import base64
import binascii
import html
from datetime import datetime
from pathlib import Path
from typing import Any

from django.conf import settings as django_settings
from django.utils import timezone

from .patrol_task_control import (
    TASK_SCENES,
    get_task_state,
    normalize_progress_label,
    normalize_task_text,
    resolve_task_scene,
)


def _normalize_report_placeholders(value: Any) -> Any:
    """Recursively replace unknown-only strings before a report is persisted."""
    if isinstance(value, dict):
        return {key: _normalize_report_placeholders(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_report_placeholders(item) for item in value]
    if isinstance(value, str):
        if not value.strip():
            return value
        return normalize_task_text(value, "--")
    return value


def _report_coordinates(item: dict[str, Any]) -> dict[str, float]:
    try:
        lng, lat = float(item.get("lng")), float(item.get("lat"))
    except (TypeError, ValueError):
        return {}
    if not (-180 <= lng <= 180 and -90 <= lat <= 90) or (lng == 0 and lat == 0):
        return {}
    return {"lng": lng, "lat": lat}


def _gauge_summary(records: list[dict[str, Any]]) -> str:
    lines = []
    for index, item in enumerate(records, 1):
        reading = item.get("meter_reading", item.get("meter_reading_value", item.get("reading", item.get("value", "未回传"))))
        state = item.get("state") or item.get("status") or ("识别异常" if item.get("meter_reader_error") else "已识别")
        lines.append(f"仪表{index}: 读数={reading}; 状态={state}")
    if not lines:
        return "本轮没有收到仪表读数，无法对设备状态作出判断。"
    try:
        from .views.common import DEEPSEEK_API_KEY, DEEPSEEK_COMPAT_BASE_URL, DEEPSEEK_MODEL, DEEPSEEK_TIMEOUT_SECONDS
        import requests

        if not DEEPSEEK_API_KEY:
            return "；".join(lines) + "。DeepSeek 未配置，以上为原始巡检结果摘要。"
        response = requests.post(
            f"{DEEPSEEK_COMPAT_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": DEEPSEEK_MODEL,
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": "你是仪表巡检报告撰写助手。只根据提供的真实读数和状态，用简体中文写一段简洁总结；不要编造阈值、单位、设备信息或结论。读数或状态缺失时，直接给出人工复核建议。"},
                    {"role": "user", "content": "请总结本轮仪表巡检结果：\n" + "\n".join(lines)},
                ],
            },
            timeout=DEEPSEEK_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        choices = response.json().get("choices") or []
        content = (choices[0].get("message") or {}).get("content") if choices else ""
        if isinstance(content, str) and content.strip():
            return content.strip()
    except Exception:
        pass
    return "；".join(lines) + "。DeepSeek 总结暂不可用，请结合逐项读数和抓拍图人工复核。"


def _save_gauge_images(records: list[dict[str, Any]], run_id: str) -> list[dict[str, Any]]:
    image_root = ensure_report_root() / "gauge-images"
    saved = []
    for index, item in enumerate(records, 1):
        record = dict(item)
        raw = str(record.get("capture_image_base64") or "").strip()
        if raw:
            mime = "image/jpeg"
            match = re.match(r"^data:(image/(?:jpeg|png|webp));base64,", raw, re.I)
            if match:
                mime = match.group(1).lower()
                raw = raw[match.end():]
            if len(raw) > 16 * 1024 * 1024:
                record.pop("capture_image_base64", None)
                record["reportIndex"] = index
                saved.append(record)
                continue
            try:
                image_bytes = base64.b64decode(raw, validate=True)
                if image_bytes and len(image_bytes) <= 12 * 1024 * 1024:
                    suffix = {"image/png": "png", "image/webp": "webp"}.get(mime, "jpg")
                    image_root.mkdir(parents=True, exist_ok=True)
                    safe_run = re.sub(r"[^0-9A-Za-z_-]", "-", run_id or "task")[:48]
                    image_name = f"{safe_run}-{index}.{suffix}"
                    (image_root / image_name).write_bytes(image_bytes)
                    record["imageUrl"] = f"/report/gauge-images/{image_name}"
            except (binascii.Error, ValueError):
                pass
        record.pop("capture_image_base64", None)
        record["reportIndex"] = index
        saved.append(record)
    return saved


def _save_finding_images(findings: list[dict[str, Any]], run_id: str, scene_key: str) -> list[dict[str, Any]]:
    image_root = ensure_report_root() / "patrol-images"
    saved = []
    safe_run = re.sub(r"[^0-9A-Za-z_-]", "-", run_id or "task")[:48]
    safe_scene = _safe_slug(scene_key)
    for index, item in enumerate(findings, 1):
        record = dict(item)
        raw = str(record.pop("imageBase64", "") or "").strip()
        if raw:
            mime = "image/jpeg"
            match = re.match(r"^data:(image/(?:jpeg|png|webp));base64,", raw, re.I)
            if match:
                mime = match.group(1).lower()
                raw = raw[match.end():]
            try:
                image_bytes = base64.b64decode(raw, validate=True) if len(raw) <= 16 * 1024 * 1024 else b""
                if len(image_bytes) <= 12 * 1024 * 1024:
                    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                        suffix = "png"
                    elif image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
                        suffix = "webp"
                    elif image_bytes.startswith(b"\xff\xd8\xff"):
                        suffix = "jpg"
                    else:
                        suffix = ""
                    if suffix:
                        image_root.mkdir(parents=True, exist_ok=True)
                        image_name = f"{safe_scene}-{safe_run}-{index}.{suffix}"
                        (image_root / image_name).write_bytes(image_bytes)
                        record["imageUrl"] = f"/report/patrol-images/{image_name}"
            except (binascii.Error, ValueError):
                pass
        saved.append(record)
    return saved


def _save_route_snapshot(raw_image: str, run_id: str, scene_key: str) -> str:
    """Persist the browser-captured real-map image without redrawing a fake map."""
    raw = str(raw_image or "").strip()
    match = re.match(r"^data:(image/(?:jpeg|png|webp));base64,", raw, re.I)
    if not match or len(raw) > 16 * 1024 * 1024:
        return ""
    mime = match.group(1).lower()
    encoded = raw[match.end():]
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return ""
    if not image_bytes or len(image_bytes) > 12 * 1024 * 1024:
        return ""
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        suffix = "png"
    elif image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        suffix = "webp"
    elif image_bytes.startswith(b"\xff\xd8\xff"):
        suffix = "jpg"
    else:
        return ""
    image_root = ensure_report_root() / "patrol-images"
    image_root.mkdir(parents=True, exist_ok=True)
    safe_run = re.sub(r"[^0-9A-Za-z_-]", "-", run_id or "task")[:48]
    image_name = f"{_safe_slug(scene_key)}-{safe_run}-route.{suffix}"
    (image_root / image_name).write_bytes(image_bytes)
    return f"/report/patrol-images/{image_name}"


def _finding_summary(scene_title: str, findings: list[dict[str, Any]]) -> str:
    if not findings:
        return f"本轮{scene_title}未发现需要处置的问题。"
    if "违停" in scene_title:
        labels = "、".join(str(item.get("title") or "违停车辆") for item in findings)
        return f"本轮{scene_title}发现{len(findings)}处违停（{labels}），需人工处置。"

    finding_text = " ".join(str(item.get("text") or "") for item in findings)
    defect_types = [
        defect_type
        for defect_type in ("裂缝", "坑槽", "网裂", "破损")
        if defect_type in finding_text
    ]
    labels = "、".join(str(item.get("title") or "道路缺陷") for item in findings)
    details = "；".join(
        part
        for part in (
            f"类型：{'、'.join(defect_types)}" if defect_types else "",
            labels,
        )
        if part
    )
    return f"本轮{scene_title}发现{len(findings)}处道路缺陷（{details}），需人工处置。"


def _apply_scene_report_tone(scene_key: str, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [dict(item) for item in findings]
    if scene_key == "ev-parking":
        for index, finding in enumerate(normalized):
            finding["title"] = f"违停车辆{chr(65 + index % 26)}"
            finding["text"] = "发现违停车辆，需人工处置。"
        return normalized
    if scene_key == "road-defect":
        for finding in normalized:
            raw = str(finding.get("text") or "").strip()
            raw = re.sub(r"^(发现|检测到)", "", raw).strip()
            raw = re.sub(
                r"[，,；;。]?\s*(需人工处置|建议.*|疑似.*|待人工复核.*|暂可观察.*)。?$",
                "",
                raw,
            ).strip(" ，,；;。")
            if not raw or raw == "已回传缺陷检测结果":
                finding["text"] = "发现道路缺陷，需人工处置。"
            elif "发现" in raw:
                finding["text"] = f"{raw}，需人工处置。"
            else:
                finding["text"] = f"发现{raw}，需人工处置。"
        return normalized
    return normalized


def report_root() -> Path:
    configured = getattr(django_settings, "PATROL_REPORT_ROOT", None)
    if configured:
        return Path(configured).resolve()
    return (Path(django_settings.BASE_DIR).resolve().parent / "report").resolve()


def ensure_report_root() -> Path:
    root = report_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _safe_slug(value: str) -> str:
    text = re.sub(r"[^0-9A-Za-z一-鿿_-]+", "-", str(value or "").strip())
    text = re.sub(r"-{2,}", "-", text).strip("-_")
    return text or "report"


def public_report_url(filename: str) -> str:
    name = Path(filename).name
    return f"/report/{name}"


def _sample_payload(scene_key: str) -> dict[str, Any]:
    scene = TASK_SCENES[scene_key]
    stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M:%S")
    common = {
        "scene": scene_key,
        "sceneTitle": scene["title"],
        "status": "success",
        "generatedAt": stamp,
        "source": "sample",
        "runId": f"SAMPLE-{scene_key.upper()}",
    }
    if scene_key == "ev-parking":
        return {
            **common,
            "title": "电动车违停巡检示例报告",
            "summary": "本轮电动车违停巡检发现3处违停，均需人工处置。",
            "metrics": [
                {"label": "巡检场景", "value": scene["title"]},
                {"label": "发现数量", "value": "3"},
                {"label": "执行时段", "value": "08:10 - 08:42"},
                {"label": "处置要求", "value": "人工处置"},
            ],
            "timeline": [
                {"title": "任务启动", "text": "08:10 启动电动车违停巡检"},
                {"title": "现场执行", "text": "08:18 进入宿舍区主干道"},
                {"title": "结果回传", "text": "08:35 累计回传 3 条违停抓拍"},
                {"title": "任务完成", "text": "08:42 任务正常结束"},
            ],
            "findings": [
                {"title": "违停车辆A", "text": "发现违停车辆，需人工处置。"},
                {"title": "违停车辆B", "text": "发现违停车辆，需人工处置。"},
                {"title": "违停车辆C", "text": "发现违停车辆，需人工处置。"},
            ],
        }
    if scene_key == "road-defect":
        return {
            **common,
            "title": "道路缺陷巡检示例报告",
            "summary": "本轮道路缺陷巡检发现4处道路缺陷（裂缝、坑槽），均需人工处置。",
            "metrics": [
                {"label": "巡检场景", "value": scene["title"]},
                {"label": "发现数量", "value": "4"},
                {"label": "执行时段", "value": "09:05 - 09:40"},
                {"label": "风险等级", "value": "中"},
            ],
            "timeline": [
                {"title": "任务启动", "text": "09:05 启动道路缺陷巡检"},
                {"title": "现场执行", "text": "09:16 完成南门至实验楼路段"},
                {"title": "结果回传", "text": "09:33 回传裂缝/坑槽检测结果"},
                {"title": "任务完成", "text": "09:40 任务正常结束"},
            ],
            "findings": [
                {"title": "缺陷 #1", "text": "南门内侧慢车道发现纵向裂缝，需人工处置。"},
                {"title": "缺陷 #2", "text": "实验楼路口发现坑槽，需人工处置。"},
                {"title": "缺陷 #3", "text": "体育馆旁人行道发现网裂，需人工处置。"},
                {"title": "缺陷 #4", "text": "停车场入口发现破损，需人工处置。"},
            ],
        }
    return {
        **common,
        "title": "仪表巡检示例报告",
        "summary": "示例报告：本轮仪表巡检完成机房与配电间关键表计读取，读数整体正常，1 处需人工复核。",
        "metrics": [
            {"label": "巡检场景", "value": scene["title"]},
            {"label": "读数条数", "value": "5"},
            {"label": "执行时段", "value": "10:20 - 10:48"},
            {"label": "异常项", "value": "1"},
        ],
        "timeline": [
            {"title": "任务启动", "text": "10:20 启动仪表巡检"},
            {"title": "现场执行", "text": "10:28 完成配电间第一组表计"},
            {"title": "结果回传", "text": "10:41 回传 5 条仪表识别结果"},
            {"title": "任务完成", "text": "10:48 任务正常结束"},
        ],
        "findings": [
            {"title": "仪表 #A1", "text": "电压表读数 220.4V，状态正常"},
            {"title": "仪表 #A2", "text": "电流表读数 12.8A，状态正常"},
            {"title": "仪表 #B1", "text": "温度表读数偏高，建议人工复核"},
            {"title": "仪表 #B2", "text": "压力表读数 0.42MPa，状态正常"},
            {"title": "仪表 #C1", "text": "液位计读数稳定，状态正常"},
        ],
    }


def render_report_html(payload: dict[str, Any]) -> str:
    metrics = payload.get("metrics") or []
    timeline = payload.get("timeline") or []
    findings = payload.get("findings") or []
    metric_html = "".join(
        f"<div class='metric'><span>{html.escape(str(item.get('label', '')))}</span><strong>{html.escape(str(item.get('value', '')))}</strong></div>"
        for item in metrics
    )
    timeline_html = "".join(
        f"<li><strong>{html.escape(str(item.get('title', '')))}</strong><span>{html.escape(str(item.get('text', '')))}</span></li>"
        for item in timeline
    )
    finding_items = []
    for item in findings:
        image = ""
        if item.get("imageUrl"):
            image = f'<img class="finding-image" src="{html.escape(str(item["imageUrl"]), quote=True)}" alt="巡检抓拍图" loading="lazy">'
        finding_items.append(
            f'<li><strong>{html.escape(str(item.get("title", "")))}</strong>'
            f'<span>{html.escape(str(item.get("text", "")))}</span>{image}</li>'
        )
    findings_html = "".join(finding_items)
    route_map_html = ""
    if payload.get("routeMapUrl"):
        route_map_html = (
            "<h2>本轮真实地图轨迹</h2>"
            f'<img class="route-map" src="{html.escape(str(payload["routeMapUrl"]), quote=True)}" alt="巡检机器人真实地图轨迹与异常点截图" loading="lazy">'
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(str(payload.get('title') or '巡检报告'))}</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #07111f;
      --card: rgba(12, 28, 48, 0.92);
      --line: rgba(120, 170, 220, 0.28);
      --text: #e8f3ff;
      --muted: #9bb4cc;
      --accent: #3dbbff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      background: radial-gradient(circle at top, #123255 0%, var(--bg) 55%);
      color: var(--text);
      padding: 32px 18px 48px;
    }}
    .wrap {{
      max-width: 920px;
      margin: 0 auto;
      background: var(--card);
      border: 1px solid var(--line);
      border-radius: 18px;
      padding: 28px;
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.35);
    }}
    .eyebrow {{
      color: var(--accent);
      font-size: 13px;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }}
    h1 {{
      margin: 8px 0 6px;
      font-size: 28px;
    }}
    .meta, .summary, li span {{
      color: var(--muted);
      line-height: 1.6;
    }}
    .metrics {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 12px;
      margin: 22px 0;
    }}
    .metric {{
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 14px;
      background: rgba(255,255,255,0.03);
    }}
    .metric span {{
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 8px;
    }}
    .metric strong {{
      font-size: 18px;
    }}
    h2 {{
      margin: 28px 0 12px;
      font-size: 18px;
    }}
    ul {{
      list-style: none;
      padding: 0;
      margin: 0;
      display: grid;
      gap: 10px;
    }}
    li {{
      border: 1px solid var(--line);
      border-radius: 12px;
      padding: 12px 14px;
      background: rgba(255,255,255,0.025);
      display: grid;
      gap: 4px;
    }}
    .footer {{
      margin-top: 28px;
      font-size: 12px;
      color: var(--muted);
    }}
    .finding-image {{ display: block; width: min(100%, 520px); max-height: 360px; object-fit: contain; object-position: left center; margin-top: 8px; border: 1px solid var(--line); border-radius: 6px; background: #03080d; }}
    .route-map {{ display:block; width:100%; max-height:620px; object-fit:contain; margin-top:12px; border:1px solid var(--line); border-radius:6px; background:#f3f6f4; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="eyebrow">Campus Patrol Report</div>
    <h1>{html.escape(str(payload.get('title') or '巡检报告'))}</h1>
    <div class="meta">场景：{html.escape(str(payload.get('sceneTitle') or '--'))} · 任务号：{html.escape(str(payload.get('runId') or '--'))} · 生成时间：{html.escape(str(payload.get('generatedAt') or '--'))}</div>
    <p class="summary">{html.escape(str(payload.get('summary') or ''))}</p>
    <div class="metrics">{metric_html}</div>
    {route_map_html}
    <h2>执行时间线</h2>
    <ul>{timeline_html or '<li><strong>暂无时间线</strong><span>本轮未记录执行节点。</span></li>'}</ul>
    <h2>关键发现</h2>
    <ul>{findings_html or '<li><strong>暂无关键发现</strong><span>本轮未回传检测结果。</span></li>'}</ul>
    <div class="footer">文件由校园智能巡检助手自动生成，可从首页智能巡检助手下方的「巡检报告」入口打开报告记录页。</div>
  </div>
</body>
</html>
"""


def write_report_files(payload: dict[str, Any], *, filename_stem: str | None = None) -> dict[str, Any]:
    root = ensure_report_root()
    scene = str(payload.get("scene") or "patrol")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = _safe_slug(filename_stem or f"{scene}-{stamp}")
    html_name = f"{stem}.html"
    json_name = f"{stem}.json"
    html_path = root / html_name
    json_path = root / json_name

    payload = _normalize_report_placeholders(dict(payload))
    payload.pop("routePoints", None)
    route_map_base64 = payload.pop("routeMapBase64", "")
    payload.pop("routeMapUrl", None)
    route_map_url = _save_route_snapshot(
        route_map_base64,
        str(payload.get("runId") or stem),
        scene,
    )
    if route_map_url:
        payload["routeMapUrl"] = route_map_url
    if scene in {"ev-parking", "road-defect"}:
        payload["findings"] = _apply_scene_report_tone(scene, payload.get("findings") or [])
    payload.setdefault("generatedAt", timezone.localtime().strftime("%Y-%m-%d %H:%M:%S"))
    payload["filename"] = html_name
    payload["jsonFilename"] = json_name
    payload["url"] = public_report_url(html_name)

    html_path.write_text(render_report_html(payload), encoding="utf-8")
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "success": True,
        "report": payload,
        "path": str(html_path),
        "jsonPath": str(json_path),
        "url": payload["url"],
    }


def build_report_from_task(task: dict[str, Any] | None = None, *, source: str = "assistant") -> dict[str, Any]:
    state = task or get_task_state()
    scene_key = str(state.get("scene") or "").strip()
    scene = TASK_SCENES.get(scene_key) or resolve_task_scene(scene_key)
    if not scene:
        raise ValueError("NO_TASK_SCENE")

    status = str(state.get("status") or "idle")
    status_text = {
        "success": "已完成",
        "failure": "异常结束",
        "running": "执行中",
        "idle": "待命",
    }.get(status, status)
    gauge_records = _save_gauge_images(state.get("gaugeRecords") or [], str(state.get("runId") or "task")) if scene["key"] == "gauge" else []
    if scene["key"] == "gauge":
        findings = []
        for index, record in enumerate(gauge_records, 1):
            reading = record.get("meter_reading", record.get("meter_reading_value", record.get("reading", record.get("value", "未回传"))))
            status_value = record.get("state") or record.get("status") or ("识别异常" if record.get("meter_reader_error") else "已识别")
            text = f"读数：{reading}；状态：{status_value}"
            if record.get("meter_reader_error"):
                text += f"；异常：{record['meter_reader_error']}"
            findings.append({"title": f"仪表{index}", "text": text, "imageUrl": record.get("imageUrl", "")})
        if not findings:
            findings = [{"title": "本轮结果", "text": "未收到仪表识别结果。"}]
    else:
        findings = _save_finding_images(
            state.get("findings") or [],
            str(state.get("runId") or "task"),
            scene["key"],
        )
        findings = _apply_scene_report_tone(scene["key"], findings)
    if scene["key"] == "ev-parking":
        latest_finding = (
            f"{findings[0].get('title')}：{findings[0].get('text')}"
            if findings
            else "本轮未发现违停车辆"
        )
        state = {**state, "latestFinding": latest_finding}

    duration = " -- "
    if state.get("startedAt") and state.get("finishedAt"):
        duration = f"{state['startedAt']} 至 {state['finishedAt']}"
    elif state.get("startedAt"):
        duration = str(state["startedAt"])
    progress_text = normalize_progress_label(state.get("progressLabel"), status)

    payload = {
        "scene": scene["key"],
        "sceneTitle": scene["title"],
        "title": f"{scene['title']}任务报告",
        "summary": _gauge_summary(gauge_records) if scene["key"] == "gauge" else _finding_summary(scene["title"], findings),
        "status": status,
        "runId": state.get("runId") or "",
        "generatedAt": timezone.localtime().strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "routePoints": state.get("routePoints") or [],
        "routeMapBase64": state.get("routeMapBase64") or "",
        "metrics": [
            {"label": "任务场景", "value": scene["title"]},
            {"label": "发现数量", "value": str(int(state.get("findingCount") or 0))},
            {"label": "执行时段", "value": duration},
            {"label": "当前状态", "value": status_text},
        ],
        "timeline": [
            {"title": "任务启动", "text": f"启动于 {state.get('startedAt')}" if state.get("startedAt") else "已启动"},
            {"title": "现场执行", "text": progress_text},
            {
                "title": "结果回传",
                "text": (
                    f"累计回传 {int(state.get('findingCount') or 0)} 条，最近：{state.get('latestFinding') or '--'}"
                    if int(state.get("findingCount") or 0)
                    else "本轮无新增发现"
                ),
            },
            {
                "title": "任务完成",
                "text": f"完成于 {state.get('finishedAt')}" if state.get("finishedAt") else "已结束",
            },
        ],
        "findings": [
            {
                "title": item.get("title") or "关键发现",
                "text": item.get("text") or "",
                **({"imageUrl": item["imageUrl"]} if item.get("imageUrl") else {}),
                **_report_coordinates(item),
            }
            for item in findings
        ]
        or [{"title": "暂无关键发现", "text": "本轮任务未回传检测结果。"}],
    }
    payload["gaugeRecords"] = gauge_records
    return payload


def generate_task_report(*, source: str = "assistant", allow_running: bool = False, scene_key: str = "") -> dict[str, Any]:
    state = get_task_state()
    requested_scene = resolve_task_scene(scene_key) if scene_key else None
    if scene_key and not requested_scene:
        return {"success": False, "error": "UNKNOWN_SCENE", "message": "未知的巡检报告场景。", "task": state}
    if requested_scene and state.get("scene") != requested_scene["key"]:
        return {"success": False, "error": "SCENE_MISMATCH", "message": "报告场景与当前任务不一致，请刷新任务状态后重试。", "task": state}
    if not state.get("scene"):
        return {
            "success": False,
            "error": "NO_ACTIVE_TASK",
            "message": "当前没有可生成报告的巡检任务，请先完成一轮巡检。",
            "task": state,
        }
    if state.get("status") == "running" and not allow_running:
        return {
            "success": False,
            "error": "TASK_RUNNING",
            "message": f"{state.get('sceneTitle') or '巡检任务'}仍在执行中，完成后可再生成报告。",
            "task": state,
        }
    if state.get("status") not in {"success", "failure"} and not allow_running:
        return {
            "success": False,
            "error": "TASK_NOT_FINISHED",
            "message": "当前任务尚未结束，暂不能生成巡检报告。",
            "task": state,
        }

    payload = build_report_from_task(state, source=source)
    result = write_report_files(payload)
    result["task"] = state
    result["message"] = f"已生成{payload['sceneTitle']}报告"
    return result


def list_reports(limit: int = 50) -> list[dict[str, Any]]:
    root = ensure_report_root()
    items: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.html"), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.name.lower() == "index.html":
            continue
        meta: dict[str, Any] = {
            "filename": path.name,
            "title": path.stem,
            "url": public_report_url(path.name),
            "updatedAt": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        json_path = path.with_suffix(".json")
        if json_path.exists():
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
                meta.update(
                    {
                        "title": data.get("title") or meta["title"],
                        "scene": data.get("scene") or "",
                        "sceneTitle": data.get("sceneTitle") or "",
                        "runId": data.get("runId") or "",
                        "status": data.get("status") or "",
                        "generatedAt": data.get("generatedAt") or meta["updatedAt"],
                        "source": data.get("source") or "",
                    }
                )
            except Exception:
                pass
        items.append(meta)
        if len(items) >= max(1, min(limit, 200)):
            break
    return items


def ensure_sample_reports() -> list[dict[str, Any]]:
    ensure_report_root()
    created: list[dict[str, Any]] = []
    for scene_key, stem in (
        ("ev-parking", "sample-ev-parking"),
        ("road-defect", "sample-road-defect"),
        ("gauge", "sample-gauge"),
    ):
        html_path = report_root() / f"{stem}.html"
        if html_path.exists():
            created.append(
                {
                    "filename": html_path.name,
                    "url": public_report_url(html_path.name),
                    "scene": scene_key,
                    "existed": True,
                }
            )
            continue
        result = write_report_files(_sample_payload(scene_key), filename_stem=stem)
        created.append(
            {
                "filename": result["report"]["filename"],
                "url": result["url"],
                "scene": scene_key,
                "existed": False,
            }
        )
    return created
