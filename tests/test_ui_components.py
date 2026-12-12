from html.parser import HTMLParser
from itertools import product
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from tests.common import E2ETestBase, override_config_values, runtime

from app.impl.workspace.context_component_status import generator_status_context
from app.service.problem.build_config import BuildConfig
from app.service.problem.test_spec import TestSpecEntry
from tests.ui_support import (
    Path,
    UIHelpersMixin,
    _request,
    checker_page,
    checker_rename_source,
    checker_save_source,
    checker_set_standard,
    files_save,
    generator_rename_source,
    generator_save_source,
    generators_page,
    interactor_page,
    interactor_rename_source,
    interactor_save_source,
    json,
    quote_plus,
    solutions_delete,
    solutions_editor_page,
    solutions_rename,
    solutions_save_source,
    solutions_set_tag,
    uuid,
    validator_page,
    validator_rename_source,
    validator_save_source,
    workspace_service,
)


class _SourceEditor(HTMLParser):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.read_only = False
        self.save_actions: list[str] = []
        self.download = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "textarea" and attributes.get("data-code-path") == self.path:
            self.read_only = "readonly" in attributes
        elif tag == "form":
            action = attributes.get("action") or ""
            if urlsplit(action).path.endswith("/save-source"):
                self.save_actions.append(action)
        elif tag == "a":
            href = attributes.get("href") or ""
            url = urlsplit(href)
            if url.path.endswith("/files/download") and parse_qs(url.query).get("path") == [self.path]:
                self.download = href


class TestUIComponents(UIHelpersMixin, E2ETestBase):
    seed_primary_workspace = True
    seed_default_workspace = False

    def test_generator_usage_counts_valid_commands_after_invalid_entries(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        source = "generators/selected.cpp"
        unselected = "generators/unselected.cpp"
        for relative in (source, unselected):
            (ws / relative).write_text("int main() {}\n", encoding="utf-8")
        entries: list[TestSpecEntry] = []
        for index, command in enumerate(("'bad", "unselected", "selected 1", "./selected.cpp 2"), start=1):
            test_id = f"{index:03d}"
            entries.append({
                "id": test_id, "kind": "gen", "sample": False,
                "sample_input": "", "sample_output": "",
                "sample_output_validate": True, "sample_json": None,
            })
            payload = ws / f"tests/generator/{test_id}.in"
            payload.parent.mkdir(parents=True, exist_ok=True)
            payload.write_text(command, encoding="utf-8")
        status = generator_status_context(ws, entries, BuildConfig(generator_sources=[source]))
        rows = {row["path"]: row for row in status["source_rows"]}
        self.assertEqual(rows[source]["reference_count"], 2)
        self.assertTrue(rows[source]["configured"])
        self.assertEqual(rows[unselected]["reference_count"], 0)
        self.assertFalse(rows[unselected]["configured"])

    @staticmethod
    def _update_build_config(ws: Path, **updates: str | list[str]) -> None:
        path = ws / "config/build.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.update(updates)
        path.write_text(
            json.dumps(payload, indent=2) + "\n", encoding="utf-8"
        )

    def test_checker_page_sets_standard_checker_metadata(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        rel = "checkers/checker.cpp"
        (ws / rel).write_text("// checker placeholder\n", encoding="utf-8")

        install = checker_set_standard(
            problem=self.problem,
            user=self.user,
            checker_name="std::fcmp.cpp",
        )
        self.assertEqual(install.status_code, 303)
        loc = install.headers.get("location", "")
        self.assertIn(f"/problems/{self.problem}/checker", loc)

        build_cfg = json.loads(
            (ws / "config" / "build.json").read_text(encoding="utf-8")
        )
        self.assertEqual(build_cfg.get("checker_source"), "checkers/fcmp.cpp")
        self.assertTrue((ws / "checkers/fcmp.cpp").exists())

    def test_component_source_save_preserves_drafts_and_selects_source(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        checker_set_standard(problem=self.problem, user=self.user, checker_name="std::fcmp.cpp")
        retained_generator = "generators/retained.cpp"
        (ws / retained_generator).write_text("int main() {}\n", encoding="utf-8")
        self._update_build_config(ws, generator_sources=[retained_generator])
        user_id = workspace_service.known_user_id(self.user)
        self.assertIsNotNone(user_id)
        token = runtime.auth_service.create_session_for_user(int(user_id))
        cookie = f"{runtime.config_values.AUTH_COOKIE_NAME}={token}"
        # tests.common must install its runtime before the application import.
        from app.main import app

        with TestClient(app, base_url="https://testserver") as client:
            for section, folder, config_key in (
                ("checker", "checkers", "checker_source"),
                ("validator", "validators", "validator_source"),
                ("interactor", "interactors", "interactor_source"),
                ("generators", "generators", "generator_sources"),
            ):
                source_path = f"{folder}/draft+source.cpp"
                for response_mode, content in product(("", "json"), ("int main( {\r\n", "")):
                    with self.subTest(section=section, response_mode=response_mode, content=content):
                        response = client.post(
                            f"/problems/{self.problem}/{section}/save-source",
                            data={"path": source_path, "content": content, "response_mode": response_mode},
                            headers={"cookie": cookie, "origin": "https://testserver"},
                            follow_redirects=False,
                        )
                        self.assertEqual(response.status_code, 200 if response_mode else 303, response.text)
                        if response_mode:
                            self.assertTrue(response.json()["ok"])
                            target = response.json()["redirect"]
                        else:
                            target = response.headers["location"]
                        self.assertEqual(urlsplit(target).path, f"/problems/{self.problem}/{section}")
                        if section == "generators":
                            self.assertEqual(parse_qs(urlsplit(target).query)["path"], [source_path])
                        self.assertEqual((ws / source_path).read_bytes(), content.replace("\r\n", "\n").encode())
                        build = json.loads((ws / "config/build.json").read_text(encoding="utf-8"))
                        expected = [retained_generator, source_path] if section == "generators" else source_path
                        self.assertEqual(build[config_key], expected)
        self.assertEqual(
            runtime.judgehost_task_service.status()["queue"],
            {"queued": 0, "leased": 0, "completed": 0, "failed": 0},
        )

    def test_truncated_source_is_downloadable_and_protected_from_form_submission(self) -> None:
        from app.main import app

        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        user_id = workspace_service.known_user_id(self.user)
        self.assertIsNotNone(user_id)
        token = runtime.auth_service.create_session_for_user(int(user_id))
        source = b"// source\n" * 150 + b"int main() {}\n"
        with TestClient(app, base_url="https://testserver") as client:
            client.cookies.set(runtime.config_values.AUTH_COOKIE_NAME, token)
            override_config_values(self, runtime.config_values, WORKSPACE_FILE_VIEW_CHAR_LIMIT=1024)
            for page, path in (
                ("generators", "generators/large.cpp"),
                ("solutions/editor", "solutions/large.cpp"),
            ):
                with self.subTest(page=page):
                    (ws / path).write_bytes(source)
                    response = client.get(f"/problems/{self.problem}/{page}", params={"path": path})
                    self.assertEqual(response.status_code, 200)
                    editor = _SourceEditor(path)
                    editor.feed(response.text)
                    self.assertTrue(editor.read_only)
                    self.assertEqual(editor.save_actions, [])
                    self.assertTrue(editor.download)
                    download = client.get(editor.download)
                    self.assertEqual(download.status_code, 200)
                    self.assertEqual(download.content, source)

    def test_generators_page_supports_drafts_and_source_save(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        rel_name = "gen.cpp"
        rel_second_name = "other.py"
        rel = f"generators/{rel_name}"
        rel_second = f"generators/{rel_second_name}"
        (ws / rel).unlink(missing_ok=True)
        (ws / rel_second).unlink(missing_ok=True)

        page = generators_page(
            _request(f"/problems/{self.problem}/generators"), self.problem, self.user
        )
        self.assertEqual(page.status_code, 200)
        self.assertFalse((ws / rel).exists())

        draft = generators_page(
            _request(
                f"/problems/{self.problem}/generators",
                f"new={quote_plus(rel_name)}",
            ),
            self.problem,
            self.user,
        )
        self.assertEqual(draft.status_code, 200)
        self.assertFalse((ws / rel).exists())

        created = generator_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=rel,
            content=(
                '#include "testlib.h"\n'
                "int main(int argc,char** argv){"
                "registerGen(argc, argv, 1); println(1); return 0;}\n"
            ),
        )
        self.assertEqual(created.status_code, 303)
        self.assertTrue((ws / rel).exists())
        created_build = json.loads(
            (ws / "config/build.json").read_text(encoding="utf-8")
        )
        self.assertIn(rel, created_build["generator_sources"])
        saved = generator_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=rel,
            content=(
                '#include "testlib.h"\n'
                "int main(int argc,char** argv){"
                "registerGen(argc, argv, 1); println(42); return 0;}\n"
            ),
        )
        self.assertEqual(saved.status_code, 303)
        self.assertIn("println(42)", (ws / rel).read_text(encoding="utf-8"))

        saved_second = generator_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=rel_second,
            content="print(123)\n",
        )
        self.assertEqual(saved_second.status_code, 303)
        self.assertEqual((ws / rel_second).read_text(encoding="utf-8"), "print(123)\n")

        list_page = generators_page(
            _request(f"/problems/{self.problem}/generators"), self.problem, self.user
        )
        self.assertEqual(list_page.status_code, 200)

    def test_component_source_rename_updates_files_and_build_config(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        old_paths = {
            "checker": "checkers/old_checker.cpp",
            "validator": "validators/old_validator.cpp",
            "interactor": "interactors/old_interactor.cpp",
            "generator": "generators/old_generator.cpp",
        }
        for rel in old_paths.values():
            (ws / rel).parent.mkdir(parents=True, exist_ok=True)
            (ws / rel).write_text(f"// {rel}\n", encoding="utf-8")
        cfg_path = ws / "config" / "build.json"
        self._update_build_config(
            ws,
            checker_source=old_paths["checker"],
            validator_source=old_paths["validator"],
            interactor_source=old_paths["interactor"],
            generator_sources=[old_paths["generator"]],
        )

        responses = [
            checker_rename_source(
                problem=self.problem,
                user=self.user,
                old_path=old_paths["checker"],
                new_path="new_checker.cpp",
            ),
            validator_rename_source(
                problem=self.problem,
                user=self.user,
                old_path=old_paths["validator"],
                new_path="new_validator.cpp",
            ),
            interactor_rename_source(
                problem=self.problem,
                user=self.user,
                old_path=old_paths["interactor"],
                new_path="new_interactor.cpp",
            ),
            generator_rename_source(
                problem=self.problem,
                user=self.user,
                old_path=old_paths["generator"],
                new_path="new_generator.cpp",
            ),
        ]
        for response in responses:
            self.assertEqual(response.status_code, 303)

        new_paths = {
            "checker": "checkers/new_checker.cpp",
            "validator": "validators/new_validator.cpp",
            "interactor": "interactors/new_interactor.cpp",
            "generator": "generators/new_generator.cpp",
        }
        for rel in old_paths.values():
            self.assertFalse((ws / rel).exists())
        for rel in new_paths.values():
            self.assertTrue((ws / rel).exists())

        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg.get("checker_source"), new_paths["checker"])
        self.assertEqual(cfg.get("validator_source"), new_paths["validator"])
        self.assertEqual(cfg.get("interactor_source"), new_paths["interactor"])
        self.assertEqual(cfg.get("generator_sources"), [new_paths["generator"]])

    def test_solutions_set_tag_main_correct_updates_main_config(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        token = uuid.uuid4().hex[:8]
        main_rel = f"solutions/foo_{token}.cpp"
        other_rel = f"solutions/bar_{token}.cpp"
        (ws / main_rel).write_text("int main(){return 0;}\n", encoding="utf-8")
        (ws / other_rel).write_text("int main(){return 1;}\n", encoding="utf-8")
        cfg_path = ws / "config" / "build.json"

        resp = solutions_set_tag(
            problem=self.problem,
            user=self.user,
            source_path=main_rel,
            expected_behavior="main_correct",
        )
        self.assertEqual(resp.status_code, 303)
        self.assertIn(f"path={quote_plus(main_rel)}", resp.headers.get("location", ""))

        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(str(cfg_after.get("accepted_solution_source") or ""), main_rel)

    def test_solutions_set_tag_accepted_does_not_select_main_correct_source(
        self,
    ) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        token = uuid.uuid4().hex[:8]
        source_rel = f"solutions/foo_{token}.cpp"
        (ws / source_rel).write_text("int main(){return 0;}\n", encoding="utf-8")
        cfg_path = ws / "config" / "build.json"

        resp = solutions_set_tag(
            problem=self.problem,
            user=self.user,
            source_path=source_rel,
            expected_behavior="accepted",
        )
        self.assertEqual(resp.status_code, 303)

        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("accepted_solution_source", cfg_after)

    def test_solutions_rename_moves_desc_and_updates_config(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        token = uuid.uuid4().hex[:8]
        old_rel = f"solutions/rename_old_{token}.cpp"
        new_rel = f"solutions/rename_new_{token}.cpp"
        old_abs = ws / old_rel
        new_abs = ws / new_rel
        old_abs.parent.mkdir(parents=True, exist_ok=True)
        old_abs.write_text("int main(){return 1;}\n", encoding="utf-8")
        old_desc_abs = ws / f"{old_rel}.desc"
        old_desc_abs.write_text(
            "expected: wrong_answer\nnote: keep me\n", encoding="utf-8"
        )
        new_abs.unlink(missing_ok=True)
        (ws / f"{new_rel}.desc").unlink(missing_ok=True)

        cfg_path = ws / "config" / "build.json"
        self._update_build_config(ws, accepted_solution_source=old_rel)

        resp = solutions_rename(
            problem=self.problem,
            user=self.user,
            old_path=old_rel,
            new_path=Path(new_rel).name,
        )
        self.assertEqual(resp.status_code, 303)
        location = resp.headers.get("location", "")
        self.assertIn(f"/problems/{self.problem}/solutions", location)
        self.assertIn(f"path={quote_plus(new_rel)}", location)

        self.assertFalse(old_abs.exists())
        self.assertTrue(new_abs.exists())
        self.assertFalse(old_desc_abs.exists())
        new_desc_abs = ws / f"{new_rel}.desc"
        self.assertTrue(new_desc_abs.exists())
        self.assertIn(
            "expected: wrong_answer", new_desc_abs.read_text(encoding="utf-8")
        )
        self.assertIn("note: keep me", new_desc_abs.read_text(encoding="utf-8"))

        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(str(cfg_after.get("accepted_solution_source") or ""), new_rel)

    def test_solutions_delete_removes_source_desc_and_clears_config(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        token = uuid.uuid4().hex[:8]
        source_rel = f"solutions/delete_{token}.cpp"
        source_abs = ws / source_rel
        source_abs.parent.mkdir(parents=True, exist_ok=True)
        source_abs.write_text("int main(){return 2;}\n", encoding="utf-8")
        desc_abs = ws / f"{source_rel}.desc"
        desc_abs.write_text("expected: accepted\n", encoding="utf-8")

        cfg_path = ws / "config" / "build.json"
        self._update_build_config(ws, accepted_solution_source=source_rel)

        resp = solutions_delete(
            problem=self.problem, user=self.user, source_path=source_rel
        )
        self.assertEqual(resp.status_code, 303)
        self.assertIn(
            f"/problems/{self.problem}/solutions", resp.headers.get("location", "")
        )
        self.assertFalse(source_abs.exists())
        self.assertFalse(desc_abs.exists())

        cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("accepted_solution_source", cfg_after)

    def test_solutions_editor_page_saves_source_without_files_page(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        target_rel = "solutions/editor_case.cpp"
        (ws / target_rel).unlink(missing_ok=True)
        (ws / f"{target_rel}.desc").unlink(missing_ok=True)

        editor = solutions_editor_page(
            _request(
                f"/problems/{self.problem}/solutions/editor", f"path={target_rel}"
            ),
            self.problem,
            self.user,
        )
        self.assertEqual(editor.status_code, 200)
        self.assertFalse((ws / target_rel).exists())
        updated_content = "int main(){return 42;}\n"
        saved = solutions_save_source(
            _request(
                f"/problems/{self.problem}/solutions/save-source", method="POST"
            ),
            problem=self.problem,
            user=self.user,
            source_path=target_rel,
            content=updated_content,
            expected_behavior="wrong_answer",
        )
        self.assertEqual(saved.status_code, 303)
        saved_location = saved.headers.get("location", "")
        self.assertIn("/solutions/editor", saved_location)
        self.assertIn("path=solutions%2Feditor_case.cpp", saved_location)
        self.assertEqual((ws / target_rel).read_text(encoding="utf-8"), updated_content)
        self.assertIn(
            "expected: wrong_answer",
            (ws / f"{target_rel}.desc").read_text(encoding="utf-8"),
        )

    def test_solutions_save_source_ajax_success_returns_redirect(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        target_rel = "solutions/editor_ajax_ok_case.cpp"
        source_abs = ws / target_rel
        source_abs.parent.mkdir(parents=True, exist_ok=True)
        source_abs.write_text("int main(){return 0;}\n", encoding="utf-8")

        req = _request(
            f"/problems/{self.problem}/solutions/save-source",
            method="POST",
            headers=[(b"x-requested-with", b"fetch"), (b"accept", b"application/json")],
        )
        updated_content = "int main(){return 7;}\n"
        resp = solutions_save_source(
            req,
            problem=self.problem,
            user=self.user,
            source_path=target_rel,
            content=updated_content,
            expected_behavior="accepted",
        )
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.body.decode("utf-8"))
        self.assertTrue(bool(payload.get("ok")))
        self.assertEqual(
            str(payload.get("redirect") or ""),
            f"/problems/{self.problem}/solutions/editor?path=solutions%2Feditor_ajax_ok_case.cpp",
        )
        self.assertEqual(source_abs.read_text(encoding="utf-8"), updated_content)
        self.assertIn(
            "expected: accepted",
            (ws / f"{target_rel}.desc").read_text(encoding="utf-8"),
        )

    def test_validator_and_interactor_starters_remain_unsaved(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        validator_rel = "validators/validator.cpp"
        interactor_rel = "interactors/interactor.cpp"
        (ws / validator_rel).unlink(missing_ok=True)
        (ws / interactor_rel).unlink(missing_ok=True)

        validator_resp = validator_page(
            _request(f"/problems/{self.problem}/validator"), self.problem, self.user
        )
        self.assertEqual(validator_resp.status_code, 200)
        self.assertFalse((ws / validator_rel).exists())

        validator_create_resp = validator_page(
            _request(
                f"/problems/{self.problem}/validator",
                "new=validator.cpp",
            ),
            self.problem,
            self.user,
        )
        self.assertEqual(validator_create_resp.status_code, 200)
        self.assertFalse((ws / validator_rel).exists())

        interactor_resp = interactor_page(
            _request(f"/problems/{self.problem}/interactor"), self.problem, self.user
        )
        self.assertEqual(interactor_resp.status_code, 200)
        self.assertFalse((ws / interactor_rel).exists())

        interactor_create_resp = interactor_page(
            _request(
                f"/problems/{self.problem}/interactor",
                "new=interactor.cpp",
            ),
            self.problem,
            self.user,
        )
        self.assertEqual(interactor_create_resp.status_code, 200)
        self.assertFalse((ws / interactor_rel).exists())

        checker_seed = checker_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path="checkers/checker.cpp",
            content="int main(int argc, char** argv){return argc > 0 ? 0 : 1;}\n",
        )
        self.assertEqual(checker_seed.status_code, 303)
        checker_after_create = checker_page(
            _request(f"/problems/{self.problem}/checker"), self.problem, self.user
        )
        self.assertEqual(checker_after_create.status_code, 200)

        validator_save = validator_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=validator_rel,
            content="int main(int argc, char** argv){return argc > 0 ? 0 : 1;}\n",
        )
        self.assertEqual(validator_save.status_code, 303)
        self.assertIn("return argc", (ws / validator_rel).read_text(encoding="utf-8"))

        interactor_save = interactor_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=interactor_rel,
            content="int main(int argc, char** argv){return argv != nullptr ? 0 : 1;}\n",
        )
        self.assertEqual(interactor_save.status_code, 303)
        self.assertIn("argv !=", (ws / interactor_rel).read_text(encoding="utf-8"))

    def test_validator_save_matches_files_save_replacement_semantics(self) -> None:
        ws = Path(workspace_service.ensure_workspace(self.problem, self.user))
        validator_rel = "validators/validator.cpp"
        validator_abs = ws / validator_rel
        validator_abs.parent.mkdir(parents=True, exist_ok=True)
        validator_abs.write_text("int main(){return 0;}\n", encoding="utf-8")

        validator_saved = validator_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=validator_rel,
            content="int main(){\r\n    return 7;\r\n}\r\n",
        )
        self.assertEqual(validator_saved.status_code, 303)
        self.assertEqual(validator_abs.read_bytes(), b"int main(){\n    return 7;\n}\n")

        files_saved = files_save(
            request=_request(f"/problems/{self.problem}/files/save"),
            problem=self.problem,
            user=self.user,
            path=validator_rel,
            content="int main(){\r\n    return 9;\r\n}\r\n",
        )
        self.assertEqual(files_saved.status_code, 303)
        self.assertEqual(validator_abs.read_bytes(), b"int main(){\n    return 9;\n}\n")

        emptied = validator_save_source(
            request=_request("/"),
            problem=self.problem,
            user=self.user,
            path=validator_rel,
            content="",
        )
        self.assertEqual(emptied.status_code, 303)
        self.assertEqual(validator_abs.read_bytes(), b"")

        page = validator_page(
            _request(f"/problems/{self.problem}/validator"), self.problem, self.user
        )
        self.assertEqual(page.status_code, 200)
