"""Assistant-facing patrol task control and report endpoints."""

from __future__ import annotations

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from ..patrol_reports import (
    ensure_sample_reports,
    generate_task_report,
    list_reports,
    report_root,
)
from ..patrol_task_control import (
    TASK_SCENES,
    detect_assistant_intent,
    get_task_state,
    list_task_scenes,
    mark_task_finished,
    start_task,
    update_task_status,
)
from ..rosbridge_diagnostics import write_rosbridge_diagnostic
from .common import _get_request_data, _parse_int, require_auth_view


@csrf_exempt
@require_auth_view(allow_dashboard=True)
@require_http_methods(["POST"])
def patrol_rosbridge_log(request):
    payload = _get_request_data(request)
    try:
        write_rosbridge_diagnostic(payload)
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)
    return JsonResponse({"success": True})


@require_auth_view(allow_dashboard=True)
@require_http_methods(["GET"])
def patrol_task_status(request):
    ensure_sample_reports()
    task = get_task_state()
    task["gaugeRecords"] = [
        {key: value for key, value in record.items() if key != "capture_image_base64"}
        for record in task.get("gaugeRecords") or []
    ]
    task["routeMapBase64"] = ""
    task["findings"] = [
        {key: value for key, value in finding.items() if key != "imageBase64"}
        for finding in task.get("findings") or []
    ]
    return JsonResponse(
        {
            "success": True,
            "task": task,
            "reports": list_reports(limit=12),
            "reportRoot": str(report_root()),
        }
    )


@csrf_exempt
@require_auth_view(allow_dashboard=True)
@require_http_methods(["POST"])
def patrol_task_start(request):
    payload = _get_request_data(request)
    scene = str(payload.get("scene") or payload.get("task") or "").strip()
    dry_run = bool(payload.get("dryRun"))
    # Framework default: avoid accidental SSH while scaffolding the assistant flow.
    if "dryRun" not in payload:
        dry_run = True
    result = start_task(scene, dry_run=dry_run)
    status = 200 if result.get("success") else 400
    if result.get("error") in {"NOT_CONFIGURED", "CONFIG_MISSING"}:
        status = 503
    return JsonResponse(result, status=status)


@csrf_exempt
@require_auth_view(allow_dashboard=True)
@require_http_methods(["POST"])
def patrol_task_finish(request):
    payload = _get_request_data(request)
    status_value = str(payload.get("status") or "success").strip().lower()
    message = str(payload.get("message") or "").strip() or None
    result = mark_task_finished(status_value, message=message)
    return JsonResponse(result, status=200 if result.get("success") else 400)


@csrf_exempt
@require_auth_view(allow_dashboard=True)
@require_http_methods(["POST"])
def patrol_task_sync(request):
    """Optional sync endpoint so frontend ROS state can refresh assistant task memory."""
    payload = _get_request_data(request)
    task = update_task_status(
        scene=payload.get("scene"),
        status=payload.get("status"),
        progress_label=payload.get("progressLabel"),
        finding_count=_parse_int(payload.get("findingCount")),
        latest_finding=payload.get("latestFinding"),
        finding=payload.get("finding") if isinstance(payload.get("finding"), dict) else None,
        gauge_records=payload.get("gaugeRecords") if isinstance(payload.get("gaugeRecords"), list) else None,
        route_points=payload.get("routePoints") if isinstance(payload.get("routePoints"), list) else None,
        route_map_base64=payload.get("routeMapBase64"),
        message=payload.get("message"),
        run_id=payload.get("runId"),
    )
    task["gaugeRecords"] = [
        {key: value for key, value in record.items() if key != "capture_image_base64"}
        for record in task.get("gaugeRecords") or []
    ]
    task["routeMapBase64"] = ""
    task["findings"] = [
        {key: value for key, value in finding.items() if key != "imageBase64"}
        for finding in task.get("findings") or []
    ]
    return JsonResponse({"success": True, "task": task})


@require_auth_view(allow_dashboard=True)
@require_http_methods(["GET"])
def patrol_report_list(request):
    ensure_sample_reports()
    limit = _parse_int(request.GET.get("limit")) or 50
    return JsonResponse(
        {
            "success": True,
            "items": list_reports(limit=limit),
            "reportRoot": str(report_root()),
        }
    )


@csrf_exempt
@require_auth_view(allow_dashboard=True)
@require_http_methods(["POST"])
def patrol_report_generate(request):
    payload = _get_request_data(request)
    allow_running = bool(payload.get("allowRunning"))
    source = str(payload.get("source") or "assistant").strip() or "assistant"
    scene_key = str(payload.get("scene") or request.GET.get("scene") or "").strip()
    result = generate_task_report(source=source, allow_running=allow_running, scene_key=scene_key)
    return JsonResponse(result, status=200 if result.get("success") else 400)


def format_task_status_answer(task: dict | None = None) -> str:
    state = task or get_task_state()
    scene_title = state.get("sceneTitle") or "未指定场景"
    status = state.get("status") or "idle"
    if status == "idle" or not state.get("scene"):
        return "当前没有正在执行的巡检任务。你可以直接让我启动电动车违停巡检、道路缺陷巡检或仪表巡检。"
    status_text = {
        "running": "执行中",
        "success": "已完成",
        "failure": "异常结束",
    }.get(status, status)
    parts = [
        f"当前巡检任务：{scene_title}",
        f"状态：{status_text}",
    ]
    if state.get("runId"):
        parts.append(f"任务号：{state['runId']}")
    if state.get("progressLabel"):
        parts.append(f"进度：{state['progressLabel']}")
    parts.append(f"关键发现：{int(state.get('findingCount') or 0)} 条")
    if state.get("latestFinding"):
        parts.append(f"最近发现：{state['latestFinding']}")
    if status == "success":
        parts.append("任务已完成，可让我生成巡检报告，或点击首页智能巡检助手下方的「巡检报告」打开报告页。")
    elif status == "failure":
        parts.append("任务异常结束，如需可让我基于当前结果生成报告。")
    return "；".join(parts) + "。"


def format_task_catalog_answer() -> str:
    scenes = list_task_scenes()
    lines = [f"当前支持 {len(scenes)} 个巡检项目："]
    for index, scene in enumerate(scenes, 1):
        lines.append(f"{index}. {scene['title']}")
    lines.append("直接告诉我要执行的巡检类型即可启动任务，例如“开始道路缺陷巡检”。")
    return "\n".join(lines)


def format_report_list_answer(scene_key: str = "") -> tuple[str, list[dict]]:
    reports = list_reports(limit=200)
    requested_scene = TASK_SCENES.get(scene_key) if scene_key else None
    if requested_scene:
        reports = [
            item
            for item in reports
            if item.get("scene") == requested_scene["key"]
            or requested_scene["key"] in str(item.get("filename") or "")
        ]

    root = report_root()
    scene_label = requested_scene["title"] if requested_scene else "巡检"
    if not reports:
        return (
            f"在 report 目录（{root}）中暂未查询到{scene_label}报告。"
            "完成巡检任务后可以让我生成报告。",
            [],
        )

    lines = [f"在 report 目录（{root}）中查询到 {len(reports)} 份现有{scene_label}报告："]
    for index, item in enumerate(reports[:20], 1):
        scene_title = (
            item.get("sceneTitle")
            or (TASK_SCENES.get(item.get("scene") or "") or {}).get("title")
            or "巡检"
        )
        generated_at = item.get("generatedAt") or item.get("updatedAt") or "--"
        lines.append(
            f"{index}. {scene_title} | {generated_at} | {item.get('filename') or '--'} | "
            f"{item.get('url') or '--'}"
        )
    if len(reports) > 20:
        lines.append(f"其余 {len(reports) - 20} 份报告可在首页「巡检报告」入口查看。")
    return "\n".join(lines), reports


def handle_assistant_task_command(question: str) -> dict | None:
    intent = detect_assistant_intent(question)
    if not intent:
        return None

    action = intent.get("action")
    if action == "list_tasks":
        return {
            "handled": True,
            "answer": format_task_catalog_answer(),
            "action": action,
            "task": get_task_state(),
        }

    if action == "list_reports":
        answer, reports = format_report_list_answer(intent.get("scene") or "")
        return {
            "handled": True,
            "answer": answer,
            "action": action,
            "task": get_task_state(),
            "reports": reports,
            "reportRoot": str(report_root()),
        }

    if action == "clarify_start":
        return {
            "handled": True,
            "answer": intent.get("message")
            or "请指定要启动的巡检任务：电动车违停巡检、道路缺陷巡检或仪表巡检。",
            "action": action,
            "task": get_task_state(),
        }

    if action == "start_task":
        result = start_task(intent["scene"], dry_run=False)
        if not result.get("success"):
            return {
                "handled": True,
                "answer": result.get("message") or "巡检任务启动失败。",
                "action": action,
                "task": result.get("task") or get_task_state(),
                "result": result,
            }
        task = result["task"]
        scene_title = intent.get("sceneTitle") or intent["scene"]
        answer = (
            f"{scene_title}任务已开始执行。"
            f"任务号 {task.get('runId') or '--'}，当前状态：执行中。"
            "你可随时问我任务状态；完成后可让我生成巡检报告。"
        )
        return {
            "handled": True,
            "answer": answer,
            "action": action,
            "task": task,
            "result": result,
        }

    if action == "check_status":
        task = get_task_state()
        return {
            "handled": True,
            "answer": format_task_status_answer(task),
            "action": action,
            "task": task,
        }

    if action == "generate_report":
        result = generate_task_report(source="assistant")
        if not result.get("success"):
            return {
                "handled": True,
                "answer": result.get("message") or "暂时无法生成巡检报告。",
                "action": action,
                "task": result.get("task") or get_task_state(),
                "result": result,
            }
        report = result.get("report") or {}
        answer = (
            f"已生成{report.get('sceneTitle') or '巡检'}报告："
            f"{report.get('title') or report.get('filename')}。"
            f"可点击首页智能巡检助手下方的「巡检报告」打开，或直接访问 {report.get('url')}。"
        )
        return {
            "handled": True,
            "answer": answer,
            "action": action,
            "task": result.get("task") or get_task_state(),
            "result": result,
            "report": report,
        }

    return None
