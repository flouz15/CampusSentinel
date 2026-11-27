import json
import tempfile
from unittest.mock import Mock, patch
from pathlib import Path

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import views
from .assistant_skill import (
    _redact_sensitive_text,
    execute_repository_tool,
    load_assistant_skill,
)
from .models import ApiToken, DetectionRecord, Report, SecurityTicket, UserProfile
from .patrol_reports import (
    _finding_summary,
    _apply_scene_report_tone,
    build_report_from_task,
    write_report_files,
)
from .patrol_task_control import normalize_progress_label, start_task
from .views.assistant import _assistant_call_deepseek
from .views.patrol_assistant import handle_assistant_task_command


class PatrolReportPlaceholderTests(TestCase):
    def test_unknown_progress_label_uses_status_fallback(self):
        self.assertEqual(normalize_progress_label("??", "success"), "现场执行已完成")
        self.assertEqual(normalize_progress_label("？？", "failure"), "现场执行异常结束")
        self.assertEqual(normalize_progress_label("", "running"), "执行进度未回传")

    def test_parking_report_uses_direct_action_wording(self):
        findings = _apply_scene_report_tone(
            "ev-parking",
            [{"title": "违停发现", "text": "检测到疑似违停车辆，建议现场核查。"}],
        )
        summary = _finding_summary("电动车违停巡检", findings)
        self.assertEqual(findings[0]["text"], "发现违停车辆，需人工处置。")
        self.assertEqual(
            summary,
            "本轮电动车违停巡检发现1处违停（违停车辆A），需人工处置。",
        )
        self.assertNotIn("疑似", summary)
        self.assertNotIn("建议", summary)

    def test_road_report_uses_direct_action_wording(self):
        findings = _apply_scene_report_tone(
            "road-defect",
            [{"title": "缺陷 #1", "text": "裂缝，建议人工复核。"}],
        )
        summary = _finding_summary("道路缺陷巡检", findings)
        self.assertEqual(findings[0]["text"], "发现裂缝，需人工处置。")
        self.assertEqual(
            summary,
            "本轮道路缺陷巡检发现1处道路缺陷（类型：裂缝；缺陷 #1），需人工处置。",
        )
        self.assertNotIn("疑似", summary)
        self.assertNotIn("建议", summary)

    @patch("api.patrol_reports._finding_summary", return_value="本轮未发现异常。")
    def test_report_timeline_never_contains_question_mark_placeholder(self, _summary):
        payload = build_report_from_task(
            {
                "scene": "ev-parking",
                "status": "success",
                "runId": "placeholder-test",
                "startedAt": "2026-11-11 11:27:31",
                "finishedAt": "2026-11-11 11:27:52",
                "progressLabel": "??",
                "findingCount": 0,
                "latestFinding": "",
                "findings": [],
                "routePoints": [],
            }
        )

        progress = next(
            item["text"] for item in payload["timeline"] if item["title"] == "现场执行"
        )
        self.assertEqual(progress, "现场执行已完成")
        self.assertNotIn("?", progress)

    def test_report_persists_real_map_snapshot_and_trajectory(self):
        png_base64 = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
            "/x8AAusB9Wl2n1cAAAAASUVORK5CYII="
        )
        payload = {
            "scene": "ev-parking",
            "sceneTitle": "电动车违停巡检",
            "title": "电动车违停巡检任务报告",
            "status": "success",
            "summary": "测试",
            "runId": "map-snapshot-test",
            "routePoints": [[109.1855, 34.3664], [109.1857, 34.3666]],
            "routeMapBase64": f"data:image/png;base64,{png_base64}",
            "findings": [
                {
                    "title": "违停车辆A",
                    "text": "检测到疑似违停车辆",
                    "lng": 109.1856,
                    "lat": 34.3665,
                    "imageUrl": "",
                }
            ],
        }
        with tempfile.TemporaryDirectory() as temp_dir, self.settings(PATROL_REPORT_ROOT=temp_dir):
            result = write_report_files(payload, filename_stem="map-snapshot-test")
            report = result["report"]
            self.assertEqual(report["routeMapUrl"], "/report/patrol-images/ev-parking-map-snapshot-test-route.png")
            self.assertNotIn("routePoints", report)
            self.assertEqual(report["findings"][0]["text"], "发现违停车辆，需人工处置。")
            self.assertNotIn("routeMapBase64", report)
            self.assertTrue((Path(temp_dir) / "patrol-images" / "ev-parking-map-snapshot-test-route.png").exists())
            self.assertFalse(list(Path(temp_dir).rglob("*-route.svg")))

    def test_report_does_not_generate_fake_map_without_snapshot(self):
        payload = {
            "scene": "ev-parking",
            "sceneTitle": "电动车违停巡检",
            "title": "测试报告",
            "status": "success",
            "summary": "测试",
            "runId": "no-map-test",
            "routePoints": [[109.1855, 34.3664], [109.1857, 34.3666]],
            "findings": [],
        }
        with tempfile.TemporaryDirectory() as temp_dir, self.settings(PATROL_REPORT_ROOT=temp_dir):
            result = write_report_files(payload, filename_stem="no-map-test")
            self.assertNotIn("routeMapUrl", result["report"])
            self.assertFalse(list(Path(temp_dir).rglob("*.svg")))


class PatrolAssistantTaskStartTests(TestCase):
    @patch("api.views.patrol_assistant.start_task")
    def test_assistant_starts_requested_scene_with_real_ssh_path(self, mocked_start):
        mocked_start.return_value = {
            "success": True,
            "task": {
                "runId": "20261111-123456-abcdef",
                "scene": "road-defect",
                "status": "running",
            },
        }

        result = handle_assistant_task_command("开始执行道路缺陷巡检")

        mocked_start.assert_called_once_with("road-defect", dry_run=False)
        self.assertEqual(result["action"], "start_task")
        self.assertIn("道路缺陷巡检任务已开始执行", result["answer"])

    @patch("api.patrol_task_control.run_remote_start_script")
    def test_all_scenes_use_the_common_ssh_start_script(self, mocked_ssh):
        mocked_ssh.return_value = {
            "success": True,
            "message": "命令已在机器人上执行完毕",
        }
        with self.settings(PATROL_SSH_CONFIG_PATH=Path("config/patrol_ssh.json")):
            result = start_task("ev-parking", dry_run=False)

        mocked_ssh.assert_called_once_with(Path("config/patrol_ssh.json"))
        self.assertTrue(result["success"])
        self.assertEqual(result["task"]["scene"], "ev-parking")


class PatrolAssistantCapabilityTests(TestCase):
    @patch("api.views.assistant._assistant_call_deepseek")
    def test_task_catalog_is_answered_without_calling_deepseek(self, mocked_deepseek):
        resp = self.client.post(
            reverse("assistant_ask"),
            {"question": "可以进行什么巡检任务"},
        )

        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["taskAction"], "list_tasks")
        self.assertIn("当前支持 3 个巡检项目", payload["answer"])
        self.assertIn("电动车违停巡检", payload["answer"])
        self.assertIn("道路缺陷巡检", payload["answer"])
        self.assertIn("仪表巡检", payload["answer"])
        mocked_deepseek.assert_not_called()

    @patch("api.views.assistant._assistant_call_deepseek")
    def test_report_query_lists_files_under_report_directory(self, mocked_deepseek):
        with tempfile.TemporaryDirectory() as temp_dir, self.settings(PATROL_REPORT_ROOT=temp_dir):
            report_path = Path(temp_dir) / "road-defect-20261127-120000.html"
            report_path.write_text("<html></html>", encoding="utf-8")

            resp = self.client.post(
                reverse("assistant_ask"),
                {"question": "查询现有的巡检报告"},
            )

            self.assertEqual(resp.status_code, 200)
            payload = resp.json()
            self.assertTrue(payload["success"])
            self.assertEqual(payload["taskAction"], "list_reports")
            self.assertEqual(payload["reportRoot"], str(Path(temp_dir).resolve()))
            self.assertEqual(len(payload["reports"]), 1)
            self.assertIn(report_path.name, payload["answer"])
            self.assertIn("查询到 1 份现有巡检报告", payload["answer"])
            mocked_deepseek.assert_not_called()

    @patch("api.views.patrol_assistant.start_task")
    @patch("api.views.assistant._assistant_call_deepseek")
    def test_howto_question_uses_skill_without_starting_a_task(self, mocked_deepseek, mocked_start):
        mocked_deepseek.return_value = {
            "answer": "根据巡检 Skill 和仓库实现，请在页面选择场景后启动。",
            "toolTrace": [],
        }
        resp = self.client.post(
            reverse("assistant_ask"),
            {"question": "可以开始道路缺陷巡检吗"},
        )

        payload = resp.json()
        self.assertTrue(payload["success"])
        self.assertIn("巡检 Skill", payload["answer"])
        mocked_start.assert_not_called()
        mocked_deepseek.assert_called_once()

    @patch("api.views.assistant._assistant_call_local_llm", side_effect=RuntimeError("offline"))
    @patch("api.views.assistant._assistant_call_lightrag", side_effect=RuntimeError("offline"))
    @patch("api.views.assistant._assistant_call_deepseek", return_value="根据当前系统数据不足以确认。")
    def test_refusal_text_is_replaced_with_best_effort_answer(
        self,
        _mocked_deepseek,
        _mocked_lightrag,
        _mocked_local,
    ):
        resp = self.client.post(
            reverse("assistant_ask"),
            {"question": "设备出现未知代码 E42，我该怎么处理？"},
        )

        payload = resp.json()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(payload["answer"].strip())
        self.assertNotIn("信息不足", payload["answer"])
        self.assertNotIn("数据不足", payload["answer"])
        self.assertNotIn("无法确认", payload["answer"])

    def test_repository_skill_is_loaded(self):
        skill = load_assistant_skill()

        self.assertEqual(skill["name"], "patrol-assistant")
        self.assertEqual(skill["path"], "skills/patrol-assistant/SKILL.md")
        self.assertIn("repo_search", skill["body"])
        self.assertIn("repo_read", skill["body"])
        self.assertIn("list_reports", skill["body"])

    def test_repository_search_finds_task_start_implementation(self):
        search = execute_repository_tool(
            "repo_search",
            {"query": "任务启动失败 SSH 连接", "path": "backend/api", "max_results": 12},
        )

        self.assertTrue(search["success"])
        paths = {item["path"] for item in search["results"]}
        self.assertTrue(
            "backend/api/patrol_ssh.py" in paths
            or "backend/api/patrol_task_control.py" in paths
        )

        read = execute_repository_tool(
            "repo_read",
            {"path": "backend/api/patrol_ssh.py", "start_line": 1, "end_line": 40},
        )
        self.assertTrue(read["success"])
        self.assertEqual(read["path"], "backend/api/patrol_ssh.py")
        self.assertTrue(read["content"].strip())

    def test_repository_tools_reject_secret_files(self):
        for path in ("backend/.env", "config/patrol_ssh.json"):
            with self.subTest(path=path):
                result = execute_repository_tool(
                    "repo_read",
                    {"path": path, "start_line": 1, "end_line": 20},
                )
                self.assertFalse(result["success"])
                self.assertIn(result["error"], {"PATH_EXCLUDED", "FILE_NOT_FOUND"})

    def test_repository_tool_output_redacts_secrets(self):
        text = (
            "DEEPSEEK_API_KEY=sk-example-secret\n"
            "password: hunter2\n"
            "Authorization: Bearer abc123\n"
            "rtsp://user:pass@example.test/live"
        )

        redacted = _redact_sensitive_text(text)

        self.assertNotIn("sk-example-secret", redacted)
        self.assertNotIn("hunter2", redacted)
        self.assertNotIn("Bearer abc123", redacted)
        self.assertNotIn("user:pass@", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_repository_report_tool_reads_report_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir, self.settings(PATROL_REPORT_ROOT=temp_dir):
            report_path = Path(temp_dir) / "gauge-20261127-130000.html"
            report_path.write_text("<html></html>", encoding="utf-8")

            result = execute_repository_tool("list_reports", {"scene": "gauge", "limit": 10})

            self.assertTrue(result["success"])
            self.assertEqual(result["count"], 1)
            self.assertEqual(result["reports"][0]["filename"], report_path.name)

    @patch("api.views.assistant.requests.post")
    def test_deepseek_can_call_repository_tools(self, mocked_post):
        first_response = Mock()
        first_response.raise_for_status.return_value = None
        first_response.json.return_value = {
            "choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{
                        "id": "call-search-1",
                        "type": "function",
                        "function": {
                            "name": "repo_search",
                            "arguments": json.dumps({
                                "query": "run_remote_start_script SSH",
                                "path": "backend/api",
                                "max_results": 5,
                            }, ensure_ascii=False),
                        },
                    }],
                },
            }],
        }
        second_response = Mock()
        second_response.raise_for_status.return_value = None
        second_response.json.return_value = {
            "choices": [{
                "message": {
                    "content": "请检查 backend/api/patrol_ssh.py 中的 SSH 启动链路。",
                },
            }],
        }
        mocked_post.side_effect = [first_response, second_response]

        result = _assistant_call_deepseek(
            "任务启动失败怎么办",
            contexts=[],
            return_trace=True,
        )

        self.assertIn("patrol_ssh.py", result["answer"])
        self.assertEqual(result["toolTrace"][0]["name"], "repo_search")
        self.assertTrue(result["toolTrace"][0]["result"]["success"])
        self.assertEqual(mocked_post.call_count, 2)
        second_messages = mocked_post.call_args_list[1].kwargs["json"]["messages"]
        self.assertEqual(second_messages[-1]["role"], "tool")
        self.assertIn("patrol_ssh.py", second_messages[-1]["content"])


class PermissionMiddlewareTests(TestCase):
    def setUp(self):
        self._old_dashboard_key = views.DASHBOARD_API_KEY
        views.DASHBOARD_API_KEY = "test-dashboard-key"

        self.student_user = User.objects.create_user(username="student", password="pass12345")
        self.admin_user = User.objects.create_user(username="admin", password="pass12345")

        self.student_profile = UserProfile.objects.create(user=self.student_user, role=UserProfile.ROLE_STUDENT)
        self.admin_profile = UserProfile.objects.create(user=self.admin_user, role=UserProfile.ROLE_ADMIN)

        self.student_token = ApiToken.objects.create(user=self.student_user)
        self.admin_token = ApiToken.objects.create(user=self.admin_user)

    def tearDown(self):
        views.DASHBOARD_API_KEY = self._old_dashboard_key

    def _headers(self, token=None, dashboard=False):
        headers = {}
        if token:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        if dashboard:
            headers["HTTP_X_DASHBOARD_KEY"] = "test-dashboard-key"
        return headers

    def test_auth_required_for_report_upload(self):
        resp = self.client.post(reverse("report_upload"), data={"location": "A 区", "time": timezone.now().isoformat()})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json().get("error"), "AUTH_REQUIRED")

    def test_dashboard_key_does_not_bypass_non_dashboard_endpoint(self):
        resp = self.client.post(
            reverse("report_upload"),
            data={"location": "A 区", "time": timezone.now().isoformat()},
            **self._headers(dashboard=True),
        )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json().get("error"), "AUTH_REQUIRED")

    def test_dashboard_key_can_access_dashboard_allowed_endpoint(self):
        resp = self.client.get(reverse("alert_list"), **self._headers(dashboard=True))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json().get("success"))

    def test_student_forbidden_on_admin_endpoint(self):
        resp = self.client.get(reverse("ticket_list"), **self._headers(token=self.student_token.key))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json().get("error"), "FORBIDDEN")

    def test_admin_can_access_admin_endpoint(self):
        resp = self.client.get(reverse("ticket_list"), **self._headers(token=self.admin_token.key))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json().get("success"))

    def test_student_cannot_access_other_user_report_detail(self):
        report = Report.objects.create(
            created_by=self.admin_user,
            location="教学楼",
            time=timezone.now(),
            note="test",
            status="SUBMITTED",
            category="test",
            priority="P2",
            reporter_name="admin",
            reporter_role="admin",
        )

        resp = self.client.get(
            reverse("report_detail", kwargs={"report_id": report.id}),
            **self._headers(token=self.student_token.key),
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json().get("error"), "FORBIDDEN")

    def test_admin_can_access_any_report_detail(self):
        report = Report.objects.create(
            created_by=self.student_user,
            location="操场",
            time=timezone.now(),
            note="test",
            status="SUBMITTED",
            category="test",
            priority="P2",
            reporter_name="student",
            reporter_role="student",
        )

        resp = self.client.get(
            reverse("report_detail", kwargs={"report_id": report.id}),
            **self._headers(token=self.admin_token.key),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json().get("success"))

    def test_dashboard_key_can_access_detection_records(self):
        report = Report.objects.create(
            created_by=self.student_user,
            location="图书馆",
            time=timezone.now(),
            note="test",
            status="SUBMITTED",
            category="test",
            priority="P2",
            reporter_name="student",
            reporter_role="student",
        )
        DetectionRecord.objects.create(
            created_by=self.student_user,
            detect_type=DetectionRecord.TYPE_IMAGE,
            status=DetectionRecord.STATUS_SUCCESS,
            batch_id=str(report.id),
            source_file=SimpleUploadedFile("detect.jpg", b"test-image-bytes", content_type="image/jpeg"),
            original_name="detect.jpg",
            model_name="unit-test",
            label="违规停车",
            confidence=0.91,
            result_payload={"plateText": "陕A12345", "reportId": str(report.id)},
            file_size=16,
            file_ext=".jpg",
        )

        resp = self.client.get(
            reverse("detection_records"),
            {"reportId": str(report.id), "page": 1, "pageSize": 1},
            **self._headers(dashboard=True),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json().get("success"))
        self.assertEqual(resp.json().get("total"), 1)

    def test_dashboard_key_can_access_detection_plate_summary(self):
        report = Report.objects.create(
            created_by=self.student_user,
            location="北门",
            time=timezone.now(),
            note="test",
            status="SUBMITTED",
            category="test",
            priority="P2",
            reporter_name="student",
            reporter_role="student",
        )
        DetectionRecord.objects.create(
            created_by=self.student_user,
            detect_type=DetectionRecord.TYPE_IMAGE,
            status=DetectionRecord.STATUS_SUCCESS,
            batch_id=str(report.id),
            source_file=SimpleUploadedFile("plate.jpg", b"test-plate-bytes", content_type="image/jpeg"),
            original_name="plate.jpg",
            model_name="unit-test",
            label="车辆识别",
            confidence=0.95,
            result_payload={"plateText": "陕A12345", "reportId": str(report.id)},
            file_size=16,
            file_ext=".jpg",
        )

        resp = self.client.get(
            reverse("detection_plate_summary"),
            {"plateText": "陕A12345"},
            **self._headers(dashboard=True),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json().get("success"))
        self.assertEqual(resp.json().get("plateText"), "陕A12345")
