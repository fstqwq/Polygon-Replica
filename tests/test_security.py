from tests.db_helpers import (
    activate_test_verification,
    admit_test_verification,
    db_execute,
    db_fetch_one,
    verification_programs_for_tasks,
)

import asyncio
import io
import json
import os
import threading
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import HTTPException, UploadFile
from starlette.requests import Request

from tests.common import (
    E2ETestBase,
    override_config_values,
)
from tests.identity_helpers import canonical_test_verification_id
from app.main import app, runtime
from app.impl.problem.checker import checker_rename_source, checker_set_standard
from app.impl.problem.file import (
    files_create_template,
    files_delete,
    files_download,
    files_new,
    files_new_directory,
    files_rename,
    files_save,
    files_upload,
)
from app.impl.problem.generator import generator_rename_source, generator_save_source
from app.impl.problem.interactor import interactor_rename_source, interactor_save_source
from app.impl.problem.solution import (
    solutions_delete,
    solutions_rename,
    solutions_save_source,
    solutions_set_tag,
)
from app.impl.problem.validator import validator_rename_source, validator_save_source
from app.impl.run_export.artifact import artifact_file
from app.service.verification.artifact import artifact_virtual_path
from app.impl.run_export.run import run_cancel
from app.impl.root.auth_pages import auth_password_meta, login_page
from app.config import CONFIG_REGISTRY
from app.service.verification.lifecycle import PlannedTask, verification_task_id
from app.service.verification.types import VerificationTaskStatus
from tests.ui_support import AUTH_COOKIE_NAME, _extract_hidden_input_value, _register_with_password_envelope

db = runtime.db
workspace_service = runtime.workspace_service

TEXTAREA_MAX_BYTES = int(CONFIG_REGISTRY.defaults()["TEXTAREA_MAX_BYTES"])


def _request(
    path: str,
    query: str = "",
    *,
    method: str = "GET",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": method,
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query.encode("utf-8"),
            "headers": headers or [],
            "client": ("127.0.0.1", 0),
            "server": ("testserver", 80),
            "scheme": "http",
            "root_path": "",
            "app": app,
        }
    )


def _post_request(path: str, *, origin: str = "http://testserver") -> Request:
    return _request(path, method="POST", headers=[(b"origin", origin.encode("utf-8"))])


class TestSecurity(E2ETestBase):
    seed_default_workspace = True

    def _traversal_target(self, filename: str) -> Path:
        workspace = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        target = workspace.parent.parent / filename
        self.addCleanup(target.unlink, missing_ok=True)
        return target

    def test_auth_password_meta_ignores_sql_injection_style_username(self) -> None:
        username = self.random_id("secsql")
        password = "StrongPass123"
        registered = _register_with_password_envelope(username, password, next_path="/")
        self.assertEqual(registered.status_code, 303)

        row = db_fetch_one("SELECT password_salt FROM users WHERE username=?", [username])
        self.assertIsNotNone(row)
        real_salt = str(row["password_salt"] or "").strip().lower()
        self.assertRegex(real_salt, r"^[0-9a-f]{32}$")

        login_resp = login_page(_request("/login"))
        self.assertEqual(login_resp.status_code, 200)
        login_html = login_resp.body.decode("utf-8", errors="replace")
        csrf = _extract_hidden_input_value(login_html, "csrf_token")
        self.assertTrue(csrf)

        normal_meta = auth_password_meta(username=username, csrf_token=csrf)
        self.assertEqual(str(normal_meta.get("salt") or "").strip().lower(), real_salt)

        injected_username = f"{username}' OR 1=1 --"
        injected_meta = auth_password_meta(username=injected_username, csrf_token=csrf)
        injected_salt = str(injected_meta.get("salt") or "").strip().lower()
        self.assertRegex(injected_salt, r"^[0-9a-f]{32}$")
        self.assertNotEqual(injected_salt, real_salt)

    def test_problem_reader_can_download_indexed_foreign_workspace_artifact(self) -> None:
        workspace_service.grant_repo_access("alice/sample", "bob", "read")
        workspace_service.ensure_workspace("alice/sample", "bob")

        alice_ctx = workspace_service.workspace_context("alice/sample", "alice")
        problem_id = int(alice_ctx["problem"]["id"])
        alice_workspace_id = int(alice_ctx["workspace"]["id"])

        verification_id = canonical_test_verification_id(f"ver-sec-artifact-{uuid.uuid4().hex[:8]}")
        db_execute(
            """
            INSERT INTO verifications(id,problem_id,workspace_id,signature,kind,status,fail_reason,created_at,finished_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            [
                verification_id,
                problem_id,
                alice_workspace_id,
                "",
                "all",
                "ok",
                "",
                "2026-02-25T00:00:00Z",
                "2026-02-25T00:00:01Z",
            ],
        )
        token = (runtime.runtime_blob_store.put_bytes(b"visible-output\n").blob_ref or "")
        task_id = f"task-reader-artifact-{uuid.uuid4().hex[:8]}"
        db_execute(
            """
            INSERT INTO verification_tasks(
                id,verification_id,predecessor_task_id,task_kind,source_path,
                program_id,test_name,expected_behavior,final_status,result_json,
                finished_at,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                task_id,
                verification_id,
                None,
                "solution-run",
                "solutions/std.cpp",
                "solution-0",
                "001.in",
                "accepted",
                "done",
                "{}",
                "2026-02-25T00:00:01Z",
                "2026-02-25T00:00:00Z",
            ],
        )
        db_execute(
            """
            INSERT INTO verification_task_artifacts(
                verification_id,task_id,test_name,pass_number,role,
                artifact_ref,download_filename
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                verification_id,
                task_id,
                "001.in",
                1,
                "pass-output",
                token,
                "001.out",
            ],
        )

        response = artifact_file(
            "alice/sample",
            "bob",
            verification_id,
            artifact_virtual_path(token),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Path(response.path).read_bytes(), b"visible-output\n")

    def test_artifact_download_rejects_path_traversal(self) -> None:
        alice_ctx = workspace_service.workspace_context("alice/sample", "alice")
        problem_id = int(alice_ctx["problem"]["id"])
        alice_workspace_id = int(alice_ctx["workspace"]["id"])

        verification_id = canonical_test_verification_id(f"ver-sec-path-{uuid.uuid4().hex[:8]}")
        artifact_root = runtime.storage_layout.prepare_verification_root(verification_id)
        (artifact_root / "logs").mkdir(parents=True, exist_ok=True)
        (artifact_root / "logs" / "compile.log").write_text("ok\n", encoding="utf-8")
        db_execute(
            """
            INSERT INTO verifications(id,problem_id,workspace_id,signature,kind,status,fail_reason,created_at,finished_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            [
                verification_id,
                problem_id,
                alice_workspace_id,
                "",
                "all",
                "ok",
                "",
                "2026-02-25T00:00:00Z",
                "2026-02-25T00:00:01Z",
            ],
        )
        with self.assertRaises(HTTPException) as denied:
            artifact_file("alice/sample", "alice", verification_id, "../outside.txt")
        self.assertEqual(denied.exception.status_code, 400)
        self.assertIn("invalid artifact path", str(denied.exception.detail))

    def test_run_cancel_rejects_foreign_workspace_verification_id(self) -> None:
        workspace_service.grant_repo_access("alice/sample", "bob", "owner")
        workspace_service.ensure_workspace("alice/sample", "bob")

        alice_ctx = workspace_service.workspace_context("alice/sample", "alice")
        problem_id = int(alice_ctx["problem"]["id"])
        alice_workspace_id = int(alice_ctx["workspace"]["id"])

        verification_id = canonical_test_verification_id(f"ver-sec-cancel-{uuid.uuid4().hex[:8]}")
        run_id = f"r-sec-cancel-{uuid.uuid4().hex[:8]}"
        admission = admit_test_verification(
            verification_id=verification_id,
            problem_id=problem_id,
            workspace_id=alice_workspace_id,
            signature="",
            source_commit="",
            kind="all",
        )
        self.assertEqual(admission.outcome, "admitted")
        task_id = verification_task_id(
            verification_id,
            "accepted",
            "001.in",
        )
        tasks = [
            PlannedTask(
                task_id=task_id,
                predecessor_task_id=None,
                task_kind="main-correct",
                source_path="solutions/accepted.cpp",
                program_id="accepted",
                test_name="001.in",
                expected_behavior="accepted",
            )
        ]
        activation = activate_test_verification(
            verification_id,
            programs=verification_programs_for_tasks(tasks),
            tasks=tasks,
        )
        self.assertEqual(activation.outcome, "activated")
        self.assertTrue(
            runtime.verification_task_store.bind_and_expose_judgehost_runtime(
                task_id,
                expected_verification_id=verification_id,
                expected_program_id="accepted",
                expected_test_name="001.in",
                run_id=run_id,
                judgehost_task_id="jt-sec-cancel-1",
                expose=lambda: None,
            )
        )

        resp = run_cancel("alice/sample", "bob", verification_id=verification_id)

        self.assertEqual(resp.status_code, 303)
        verification_row = db_fetch_one("SELECT status,finished_at FROM verifications WHERE id=?", [verification_id])
        self.assertIsNotNone(verification_row)
        self.assertEqual(str(verification_row["status"] or "").lower(), "running")
        self.assertFalse(str(verification_row["finished_at"] or "").strip())
        task_rows = runtime.verification_task_store.list_rows(verification_id)
        self.assertEqual(len(task_rows), 1)
        self.assertEqual(str(task_rows[0]["status"] or ""), VerificationTaskStatus.QUEUED)

    def test_artifact_blob_download_rejects_foreign_cache_token(self) -> None:
        workspace_service.grant_repo_access("alice/sample", "bob", "owner")
        workspace_service.ensure_workspace("alice/sample", "bob")

        alice_ctx = workspace_service.workspace_context("alice/sample", "alice")
        bob_ctx = workspace_service.workspace_context("alice/sample", "bob")
        problem_id = int(alice_ctx["problem"]["id"])
        alice_workspace_id = int(alice_ctx["workspace"]["id"])
        bob_workspace_id = int(bob_ctx["workspace"]["id"])

        foreign_verification_id = canonical_test_verification_id(f"ver-sec-blob-a-{uuid.uuid4().hex[:8]}")
        local_verification_id = canonical_test_verification_id(f"ver-sec-blob-b-{uuid.uuid4().hex[:8]}")
        for verification_id, workspace_id in [
            (foreign_verification_id, alice_workspace_id),
            (local_verification_id, bob_workspace_id),
        ]:
            db_execute(
                """
                INSERT INTO verifications(id,problem_id,workspace_id,signature,kind,status,fail_reason,created_at,finished_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                """,
                [
                    verification_id,
                    problem_id,
                    workspace_id,
                    "",
                    "all",
                    "ok",
                    "",
                    "2026-04-13T00:00:00Z",
                    "2026-04-13T00:00:01Z",
                ],
            )

        token = (runtime.runtime_blob_store.put_bytes(b"secret-output\n").blob_ref or "")
        foreign_task_id = "task-foreign-artifact"
        db_execute(
            """
            INSERT INTO verification_tasks(
                id,verification_id,predecessor_task_id,task_kind,source_path,
                program_id,test_name,expected_behavior,final_status,result_json,
                finished_at,created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [
                foreign_task_id,
                foreign_verification_id,
                None,
                "solution-run",
                "solutions/std.cpp",
                "solution-0",
                "001.in",
                "accepted",
                "done",
                "{}",
                "2026-04-13T00:00:01Z",
                "2026-04-13T00:00:00Z",
            ],
        )
        db_execute(
            """
            INSERT INTO verification_task_artifacts(
                verification_id,task_id,test_name,pass_number,role,
                artifact_ref,download_filename
            ) VALUES(?,?,?,?,?,?,?)
            """,
            [
                foreign_verification_id,
                foreign_task_id,
                "001.in",
                1,
                "pass-output",
                token,
                "001.out",
            ],
        )
        with self.assertRaises(HTTPException) as denied:
            artifact_file(
                "alice/sample",
                "bob",
                local_verification_id,
                artifact_virtual_path(token),
            )
        self.assertEqual(denied.exception.status_code, 404)
        self.assertIn("artifact", str(denied.exception.detail).lower())
        self.assertIn("not found", str(denied.exception.detail).lower())

    def test_files_save_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"files-save-escape-{uuid.uuid4().hex[:8]}.txt")
        marker.unlink(missing_ok=True)
        resp = files_save(
            request=_request("/problems/alice/sample/files/save"),
            problem="alice/sample",
            user="alice",
            path="../../" + marker.name,
            content="pwned\n",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertFalse(marker.exists())

    def test_files_upload_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"files-upload-escape-{uuid.uuid4().hex[:8]}.txt")
        marker.unlink(missing_ok=True)
        response = files_upload(
            request=_request("/problems/alice/sample/files/upload"),
            problem="alice/sample",
            user="alice",
            path="../../" + marker.name,
            upload=UploadFile(io.BytesIO(b"owned\n")),
        )
        self.assertEqual(response.status_code, 303)
        self.assertFalse(marker.exists())

    def test_files_save_rejects_textarea_content_over_shared_limit(self) -> None:
        oversized = ("x" * (TEXTAREA_MAX_BYTES + 32)) + "\n"
        resp = files_save(
            request=_request("/problems/alice/sample/files/save"),
            problem="alice/sample",
            user="alice",
            path="notes/oversized.txt",
            content=oversized,
        )
        self.assertEqual(resp.status_code, 303)
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        self.assertFalse((ws / "notes/oversized.txt").exists())

    def test_blocked_upload_keeps_other_requests_responsive_and_publishes_atomically(self) -> None:
        workspace = workspace_service.ensure_workspace("alice/sample", "alice")
        target = workspace / "upload.txt"
        target.write_bytes(b"previous")
        user = workspace_service.ensure_user("alice")
        token = runtime.auth_service.create_session_for_user(user["id"])
        entered = threading.Event()
        release = threading.Event()
        replace = os.replace

        def blocked_replace(source: str, destination: Path) -> None:
            if destination == target:
                entered.set()
                if not release.wait(10):
                    raise AssertionError("upload was not released")
            replace(source, destination)

        async def exercise() -> None:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver",
            ) as client:
                uploading = asyncio.create_task(client.post(
                    "/problems/alice/sample/files/upload",
                    headers={"cookie": f"{AUTH_COOKIE_NAME}={token}", "origin": "https://testserver"},
                    files={"upload": (target.name, b"replacement")},
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                    other = await asyncio.wait_for(client.get("/static/js/core.js"), timeout=3)
                    self.assertEqual(other.status_code, 200)
                    self.assertEqual(target.read_bytes(), b"previous")
                finally:
                    release.set()
                    response = await uploading
                self.assertEqual(response.status_code, 303)

        with patch.object(os, "replace", side_effect=blocked_replace):
            asyncio.run(exercise())
        self.assertEqual(target.read_bytes(), b"replacement")

    def test_oversize_upload_preserves_existing_file_and_cleans_staging(self) -> None:
        workspace = workspace_service.ensure_workspace("alice/sample", "alice")
        folder = workspace / "notes"
        folder.mkdir(exist_ok=True)
        target = folder / "upload.txt"
        target.write_bytes(b"original")
        limit = 1024 * 1024
        override_config_values(
            self,
            runtime.config_values,
            UPLOAD_MAX_BYTES=limit,
        )
        response = files_upload(
            request=_request("/problems/alice/sample/files/upload"),
            problem="alice/sample",
            user="alice",
            path="notes/upload.txt",
            upload=UploadFile(io.BytesIO(b"x" * (limit + 1))),
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(target.read_bytes(), b"original")
        self.assertEqual(list(folder.iterdir()), [target])

    def test_files_new_preserves_uncommitted_contents_on_name_collision(self) -> None:
        workspace = workspace_service.ensure_workspace("alice/sample", "alice")
        target = workspace / "notes" / "draft.txt"
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"unpublished draft\n")

        response = files_new(
            request=_request("/problems/alice/sample/files/new"),
            problem="alice/sample",
            user="alice",
            dir="notes",
            name=target.name,
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(target.read_bytes(), b"unpublished draft\n")

    def test_files_new_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"files-new-escape-{uuid.uuid4().hex[:8]}.txt")
        marker.unlink(missing_ok=True)
        resp = files_new(
            request=_request("/problems/alice/sample/files/new"),
            problem="alice/sample",
            user="alice",
            name="../../" + marker.name,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertFalse(marker.exists())

    def test_files_new_directory_rejects_path_traversal_escape(self) -> None:
        marker_name = f"files-directory-escape-{uuid.uuid4().hex[:8]}"
        resp = files_new_directory(
            request=_request("/problems/alice/sample/files/new-directory"),
            problem="alice/sample",
            user="alice",
            name=f"../{marker_name}",
            dir="notes",
        )
        self.assertEqual(resp.status_code, 303)
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        self.assertFalse((ws / marker_name).exists())

    def test_files_create_template_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"files-template-escape-{uuid.uuid4().hex[:8]}.cpp")
        marker.unlink(missing_ok=True)
        resp = files_create_template(
            request=_request("/problems/alice/sample/files/create-template"),
            problem="alice/sample",
            user="alice",
            path="../../" + marker.name,
            kind="checker",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertFalse(marker.exists())

    def test_files_delete_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"files-delete-escape-{uuid.uuid4().hex[:8]}.txt")
        marker.write_bytes(b"outside file\n")
        resp = files_delete(
            request=_request("/problems/alice/sample/files/delete"),
            problem="alice/sample",
            user="alice",
            path="../../" + marker.name,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(marker.read_bytes(), b"outside file\n")

    def test_files_delete_redirect_preserves_query_delimiter_for_directory_only(self) -> None:
        resp = files_delete(
            request=_request("/problems/alice/sample/files/delete"),
            problem="alice/sample",
            user="alice",
            path="notes/missing-delete-target.txt",
            dir="notes",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(
            resp.headers.get("location", ""),
            "/problems/alice/sample/files?dir=notes",
        )

    def test_files_rename_rejects_destination_path_traversal(self) -> None:
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        old_rel = f"notes/security-rename-{uuid.uuid4().hex[:8]}.txt"
        old_abs = ws / old_rel
        old_abs.parent.mkdir(parents=True, exist_ok=True)
        old_abs.write_text("keep\n", encoding="utf-8")

        marker = ws.parent / f"files-rename-escape-{uuid.uuid4().hex[:8]}.txt"
        marker.unlink(missing_ok=True)
        resp = files_rename(
            request=_request("/problems/alice/sample/files/rename"),
            problem="alice/sample",
            user="alice",
            old_path=old_rel,
            new_name="../../" + marker.name,
            dir="notes",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(old_abs.exists())
        self.assertFalse(marker.exists())

    def test_files_rename_rejects_hidden_destination_path(self) -> None:
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        old_rel = f"notes/security-hidden-rename-{uuid.uuid4().hex[:8]}.txt"
        old_abs = ws / old_rel
        old_abs.parent.mkdir(parents=True, exist_ok=True)
        old_abs.write_text("keep\n", encoding="utf-8")

        resp = files_rename(
            request=_request("/problems/alice/sample/files/rename"),
            problem="alice/sample",
            user="alice",
            old_path=old_rel,
            new_name=".env",
            dir="notes",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(old_abs.exists())
        self.assertFalse((ws / "notes/.env").exists())

    def test_files_rename_cannot_move_a_file_from_another_folder(self) -> None:
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        old_rel = f"notes/security-folder-rename-{uuid.uuid4().hex[:8]}.txt"
        old_abs = ws / old_rel
        old_abs.parent.mkdir(parents=True, exist_ok=True)
        old_abs.write_text("keep\n", encoding="utf-8")

        resp = files_rename(
            request=_request("/problems/alice/sample/files/rename"),
            problem="alice/sample",
            user="alice",
            old_path=old_rel,
            new_name="moved.txt",
            dir="config",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(old_abs.exists())
        self.assertFalse((ws / "config/moved.txt").exists())

    def test_files_download_rejects_path_traversal_escape(self) -> None:
        with self.assertRaises(HTTPException) as denied:
            files_download("alice/sample", "alice", "../../outside.txt")
        self.assertEqual(denied.exception.status_code, 400)
        self.assertIn("invalid path", str(denied.exception.detail).lower())

    def test_component_source_path_traversal_uses_the_workspace_default(self) -> None:
        workspace = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        content = "int main(){return 0;}\n"
        for handler, target in (
            (generator_save_source, "generators/generator.cpp"),
            (validator_save_source, "validators/validator.cpp"),
            (interactor_save_source, "interactors/interactor.cpp"),
        ):
            with self.subTest(target=target):
                marker = self._traversal_target(f"component-save-escape-{uuid.uuid4().hex[:8]}.cpp")
                response = handler(
                    request=_request("/"), problem="alice/sample", user="alice",
                    path="../../" + marker.name, content=content,
                )
                self.assertEqual(response.status_code, 303)
                self.assertFalse(marker.exists())
                self.assertEqual((workspace / target).read_text(encoding="utf-8"), content)

    def test_component_source_rename_rejects_destination_path_traversal(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        marker = ws.parent.parent / f"component-rename-escape-{uuid.uuid4().hex[:8]}.cpp"
        marker.unlink(missing_ok=True)
        cases = [
            (checker_rename_source, "checkers/security_checker.cpp"),
            (validator_rename_source, "validators/security_validator.cpp"),
            (interactor_rename_source, "interactors/security_interactor.cpp"),
            (generator_rename_source, "generators/security_generator.cpp"),
        ]
        for rename_func, old_rel in cases:
            old_abs = ws / old_rel
            old_abs.parent.mkdir(parents=True, exist_ok=True)
            old_abs.write_text("// keep\n", encoding="utf-8")
            resp = rename_func(
                problem=self.problem,
                user=self.user,
                old_path=old_rel,
                new_path="../../" + marker.name,
            )
            self.assertEqual(resp.status_code, 303)
            self.assertFalse(marker.exists())
            self.assertTrue(old_abs.exists())

    def test_component_source_rename_rejects_existing_destination(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        old_rel = "validators/security_rename_old.cpp"
        new_rel = "validators/security_rename_new.cpp"
        (ws / old_rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / old_rel).write_text("// old\n", encoding="utf-8")
        (ws / new_rel).write_text("// existing\n", encoding="utf-8")

        resp = validator_rename_source(
            problem=self.problem,
            user=self.user,
            old_path=old_rel,
            new_path=new_rel,
        )

        self.assertEqual(resp.status_code, 303)
        self.assertTrue((ws / old_rel).exists())
        self.assertEqual((ws / new_rel).read_text(encoding="utf-8"), "// existing\n")

    def test_component_source_rename_rejects_source_path_traversal(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        default_rel = "validators/validator.cpp"
        (ws / default_rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / default_rel).write_text("// default validator\n", encoding="utf-8")

        resp = validator_rename_source(
            problem=self.problem,
            user=self.user,
            old_path="../../escape.cpp",
            new_path="renamed_validator.cpp",
        )

        self.assertEqual(resp.status_code, 303)
        self.assertTrue((ws / default_rel).exists())
        self.assertFalse((ws / "validators/renamed_validator.cpp").exists())

    def test_solutions_save_source_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"solution-save-escape-{uuid.uuid4().hex[:8]}.py")
        marker.unlink(missing_ok=True)
        resp = solutions_save_source(
            request=_post_request("/problems/alice/sample/solutions/editor"),
            problem="alice/sample",
            user="alice",
            source_path="../../" + marker.name,
            content="print(0)\n",
            expected_behavior="accepted",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertFalse(marker.exists())

    def test_solutions_set_tag_rejects_path_traversal_escape(self) -> None:
        marker = self._traversal_target(f"solution-tag-escape-{uuid.uuid4().hex[:8]}.cpp")
        marker.write_bytes(b"int main(){}\n")
        metadata = marker.with_suffix(".cpp.desc")
        metadata.write_bytes(b"expected: wrong_answer\nnote: outside metadata\n")
        self.addCleanup(metadata.unlink, missing_ok=True)
        resp = solutions_set_tag(
            problem="alice/sample",
            user="alice",
            source_path="../../" + marker.name,
            expected_behavior="accepted",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(marker.read_bytes(), b"int main(){}\n")
        self.assertEqual(metadata.read_bytes(), b"expected: wrong_answer\nnote: outside metadata\n")

    def test_solutions_rename_rejects_destination_path_traversal(self) -> None:
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        old_rel = "solutions/rename-old.cpp"
        old_abs = ws / old_rel
        old_abs.parent.mkdir(parents=True, exist_ok=True)
        old_abs.write_text("int main(){return 0;}\n", encoding="utf-8")

        marker = self._traversal_target(f"solution-rename-escape-{uuid.uuid4().hex[:8]}.cpp")
        marker.unlink(missing_ok=True)
        resp = solutions_rename(
            problem="alice/sample",
            user="alice",
            old_path=old_rel,
            new_path="../../" + marker.name,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(old_abs.exists())
        self.assertFalse(marker.exists())

    def test_solutions_delete_rejects_path_traversal_escape(self) -> None:
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        keep_rel = "solutions/keep.cpp"
        keep_abs = ws / keep_rel
        keep_abs.parent.mkdir(parents=True, exist_ok=True)
        keep_abs.write_text("int main(){return 0;}\n", encoding="utf-8")

        marker = self._traversal_target(f"solution-delete-escape-{uuid.uuid4().hex[:8]}.cpp")
        marker.write_bytes(b"int main(){}\n")
        resp = solutions_delete(
            problem="alice/sample",
            user="alice",
            source_path="../../" + marker.name,
        )
        self.assertEqual(resp.status_code, 303)
        self.assertTrue(keep_abs.exists())
        self.assertEqual(marker.read_bytes(), b"int main(){}\n")

    def test_checker_set_standard_rejects_escape_name(self) -> None:
        ws = Path(workspace_service.ensure_workspace("alice/sample", "alice"))
        cfg = ws / "config" / "build.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        from app.service.problem.standard_checker import copy_standard_checker
        copy_standard_checker("wcmp.cpp", ws)
        build = json.loads(cfg.read_text(encoding="utf-8"))
        build["checker_source"] = "checkers/wcmp.cpp"
        cfg.write_text(json.dumps(build, indent=2) + "\n", encoding="utf-8")
        resp = checker_set_standard(problem="alice/sample", user="alice", checker_name="../../evil")
        self.assertEqual(resp.status_code, 303)
        payload = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertEqual(payload.get("checker_source"), "checkers/wcmp.cpp")
