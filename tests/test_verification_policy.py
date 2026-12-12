import json

from app.service.execution.model import ExecutionResult
from app.service.verification.diagnostic import (
    TaskDiagnosticSnapshot,
    merge_task_diagnostic_snapshot,
    new_task_diagnostic_item,
    task_diagnostic_snapshot_from_json,
    task_diagnostic_snapshot_json,
)
from app.service.verification.lifecycle import TASK_MAIN_CORRECT, TASK_SOLUTION_RUN, verification_task_id
from app.service.verification.runtime_threshold import evaluate_summary_runtime_threshold
from app.service.verification.types import VerificationTaskRow, VerificationTaskStatus
from app.service.verification.workflow_policy import runtime_threshold_columns_from_tasks

from tests.identity_helpers import canonical_test_verification_id
from tests.verification_policy_fixture import VerificationPolicyTestBase


class TestVerificationPolicy(VerificationPolicyTestBase):
    def test_malformed_historical_diagnostics_are_unavailable(self) -> None:
        for payload in ("not-json", "[]", '{"items": 12}', '{"items": "text"}', '{"items": [null, {"kind": "unknown"}]}'):
            with self.subTest(payload=payload):
                self.assertEqual(task_diagnostic_snapshot_from_json(payload).items, ())

    def test_memory_limit_is_canonical_before_verification_payloads(self) -> None:
        from app.service.verification.execution_plan import (
            _generate_payload_base,
            _problem_limits,
            _run_payload_base,
        )
        from app.service.problem.runtime_config import (
            ProblemConfig,
            ProblemConfigLimits,
            parse_problem_config,
        )

        config_limits = ProblemConfigLimits(100, 30000, 1, 2048, 1, 64)
        runtime = ProblemConfig(
            time_limit_ms=2000,
            memory_limit_mb=1,
            mode="pass-fail",
            pass_limit=1,
        )
        self.assertEqual(
            parse_problem_config(
                json.dumps(runtime),
                limits=config_limits,
            )["memory_limit_mb"],
            1,
        )
        invalid_configs = (
            {**runtime, "memory_limit_mb": 0},
            {**runtime, "memory_limit_mb": "invalid"},
            {key: value for key, value in runtime.items() if key != "memory_limit_mb"},
            {**runtime, "memory_limit_mb": 4096},
        )
        for invalid in invalid_configs:
            with self.subTest(problem_config=invalid), self.assertRaises(ValueError):
                parse_problem_config(json.dumps(invalid), limits=config_limits)

        limits = _problem_limits(runtime)
        run_payload = _run_payload_base(
            problem_mode="pass-fail",
            problem_limits=limits,
            source_files={},
        )
        generate_payload = _generate_payload_base(
            problem_mode="pass-fail",
            problem_limits=limits,
            source_files={},
        )
        self.assertEqual(limits["memory_limit_mb"], 1)
        self.assertEqual(
            json.loads(str(run_payload["run_config_json"]))["memory_limit_mb"],
            1,
        )
        self.assertEqual(
            json.loads(str(generate_payload["run_config_json"]))["memory_limit_mb"],
            1,
        )

    def test_planned_sanity_checks_include_stability_probes(self) -> None:
        from app.service.verification.sanity import (
            BOUNDARY_COVERAGE_CHECK,
            CUSTOM_SAMPLE_OUTPUT_CHECK,
            EMPTY_OUTPUT_STABILITY_CHECK,
            SUMMARY_RUNTIME_THRESHOLD_CHECK,
            UNICODE_OUTPUT_STABILITY_CHECK,
            planned_sanity_checks,
        )

        self.assertEqual(
            planned_sanity_checks([self._sanity_test_plan()]),
            [
                EMPTY_OUTPUT_STABILITY_CHECK,
                UNICODE_OUTPUT_STABILITY_CHECK,
                SUMMARY_RUNTIME_THRESHOLD_CHECK,
                BOUNDARY_COVERAGE_CHECK,
            ],
        )
        self.assertEqual(
            planned_sanity_checks([self._sanity_test_plan(sample=True, sample_output_text="ok\n")]),
            [
                EMPTY_OUTPUT_STABILITY_CHECK,
                UNICODE_OUTPUT_STABILITY_CHECK,
                SUMMARY_RUNTIME_THRESHOLD_CHECK,
                BOUNDARY_COVERAGE_CHECK,
                CUSTOM_SAMPLE_OUTPUT_CHECK,
            ],
        )

    def test_runtime_threshold_columns_preserve_program_order_and_individual_timings(self) -> None:
        def row(
            *,
            task_id: str,
            task_kind: str,
            source_path: str,
            program_id: str,
            seconds: float,
        ) -> VerificationTaskRow:
            return {
                "id": task_id,
                "verification_id": "ver-runtime-columns",
                "predecessor_task_id": "",
                "task_kind": task_kind,
                "source_path": source_path,
                "program_id": program_id,
                "test_name": "001.in",
                "expected_behavior": "accepted",
                "queue_index": 1,
                "status": VerificationTaskStatus.DONE,
                "verdict": "OK",
                "run_id": "",
                "judgehost_task_id": "",
                "runtime_sec": seconds,
                "cpu_sec": seconds,
                "wall_sec": seconds,
                "memory_kb": 1024,
                "answer_correct": True,
                "compile_log": "",
                "result": ExecutionResult(),
                "result_json": "{}",
                "error_text": "",
                "feedback_text": "",
                "output_ref": "",
                "started_at": "",
                "finished_at": "",
                "created_at": "",
                "updated_at": "",
            }

        columns = runtime_threshold_columns_from_tasks(
            artifact_verification_id="ver-runtime-columns",
            mode="pass-fail",
            pass_limit=1,
            programs=[
                self._verification_program(
                    program_id="accepted",
                    source_path="solutions/std.cpp",
                    expected_behavior="accepted",
                    kind=TASK_MAIN_CORRECT,
                ),
                self._verification_program(
                    program_id="solution-0",
                    source_path="solutions/other.cpp",
                    expected_behavior="accepted",
                    kind=TASK_SOLUTION_RUN,
                ),
            ],
            rows=[
                row(
                    task_id="vt-solution",
                    task_kind=TASK_SOLUTION_RUN,
                    source_path="solutions/other.cpp",
                    program_id="solution-0",
                    seconds=0.2,
                ),
                row(
                    task_id="vt-main",
                    task_kind=TASK_MAIN_CORRECT,
                    source_path="solutions/std.cpp",
                    program_id="accepted",
                    seconds=0.6,
                ),
            ],
            test_names=["001.in"],
        )

        self.assertEqual(
            [(column["source"], column["summary"]["usage"]["time_user_ms_total"]) for column in columns],
            [("solutions/std.cpp", 600), ("solutions/other.cpp", 200)],
        )
        report = evaluate_summary_runtime_threshold(
            summary=columns[0]["summary"],
            source="solutions/std.cpp",
            time_limit_ms=1000,
        )
        self.assertIsNotNone(report.warning_hit)

    def test_effective_verification_kind_uses_full_available_test_set(self) -> None:
        from app.service.verification.workflow_policy import effective_verification_kind
        from app.service.verification.types import Kind

        self.assertEqual(
            effective_verification_kind(
                sample_only=True,
                requested_test_names=["001.in"],
                available_test_names=["001.in", "002.in"],
            ),
            Kind.SAMPLE.value,
        )
        self.assertEqual(
            effective_verification_kind(
                sample_only=False,
                requested_test_names=["001.in", "002.in"],
                available_test_names=["001.in", "002.in", "003.in"],
            ),
            Kind.CUSTOM.value,
        )
        self.assertEqual(
            effective_verification_kind(
                sample_only=False,
                requested_test_names=["001.in", "002.in", "003.in"],
                available_test_names=["001.in", "002.in", "003.in"],
            ),
            Kind.ALL.value,
        )

    def test_verification_kind_selects_applicable_sanity_checks(self) -> None:
        from app.service.verification.workflow_policy import sanity_plan_for_verification_kind
        from app.service.verification.types import Kind

        test_plans = [self._sanity_test_plan(sample=True, sample_output_text="ok\n")]

        checks, status = sanity_plan_for_verification_kind(Kind.SAMPLE.value, test_plans)
        self.assertEqual(checks, ["custom_sample_output"])
        self.assertEqual(status, "pending")

        checks, status = sanity_plan_for_verification_kind(Kind.CUSTOM.value, test_plans)
        self.assertEqual(checks, [])
        self.assertEqual(status, "skipped")

        checks, status = sanity_plan_for_verification_kind(Kind.ALL.value, test_plans)
        self.assertEqual(status, "pending")
        self.assertIn("empty_output_stability", checks)
        self.assertIn("custom_sample_output", checks)

    def test_build_graph_creates_per_source_per_test_nodes(self) -> None:
        from app.service.verification.workflow_policy import build_graph
        from app.service.verification.plan import VerificationTestPlan

        verification_id = canonical_test_verification_id("graph-natural-keys")
        source_file_by_path = {
            "solutions/accepted.cpp": self.runtime_blob_store.put_bytes(
                b"int main(){return 0;}\n"
            ),
            "solutions/wa.cpp": self.runtime_blob_store.put_bytes(
                b"int main(){return 1;}\n"
            ),
        }
        graph = build_graph(
            verification_id=verification_id,
            accepted_source_path="solutions/accepted.cpp",
            source_file_by_path=source_file_by_path,
            test_plan_by_name={
                "001.in": VerificationTestPlan(
                    test_name="001.in",
                    source_kind="gen",
                    display_source_path="generators/gen.cpp",
                    execution_source_name="gen.cpp",
                    execution_source_file=self.runtime_blob_store.put_bytes(b"int main(){return 0;}\n"),
                    execution_input_file=self.runtime_blob_store.put_bytes(b"\"$SUBMISSION_BIN\"\n"),
                    extra_source_files={},
                    tests_meta={},
                    sample=False,
                    sample_input_custom=False,
                    sample_input_text="",
                    uses_custom_sample_input=False,
                    sample_output_text="",
                    sample_output_validate=True,
                ),
                "002.in": VerificationTestPlan(
                    test_name="002.in",
                    source_kind="gen",
                    display_source_path="generators/gen.cpp",
                    execution_source_name="gen.cpp",
                    execution_source_file=self.runtime_blob_store.put_bytes(b"int main(){return 0;}\n"),
                    execution_input_file=self.runtime_blob_store.put_bytes(b"\"$SUBMISSION_BIN\"\n"),
                    extra_source_files={},
                    tests_meta={},
                    sample=False,
                    sample_input_custom=False,
                    sample_input_text="",
                    uses_custom_sample_input=False,
                    sample_output_text="",
                    sample_output_validate=True,
                ),
            },
            targets=[
                {
                    "path": "solutions/accepted.cpp",
                    "expected_behavior": "accepted",
                    "program_id": "accepted",
                },
                {
                    "path": "solutions/wa.cpp",
                    "expected_behavior": "wrong_answer",
                    "program_id": "solution-0",
                },
            ],
            test_names=["001.in", "002.in"],
        )
        generate = [row for row in graph.tasks if row.task_kind == "generate-input"]
        main = [row for row in graph.tasks if row.task_kind == "main-correct"]
        solution = [row for row in graph.tasks if row.task_kind == "solution-run"]
        self.assertEqual(
            {(row.program_id, row.test_name) for row in graph.tasks},
            {(program, test) for program in ("generator-0", "accepted", "solution-0") for test in ("001.in", "002.in")},
        )
        self.assertEqual(
            [program.program_id for program in graph.programs],
            ["accepted", "solution-0", "generator-0"],
        )
        self.assertEqual({row.source_path for row in generate}, {"generators/gen.cpp"})
        self.assertEqual({row.program_id for row in generate}, {"generator-0"})
        self.assertEqual({row.program_id for row in main}, {"accepted"})
        self.assertEqual({row.program_id for row in solution}, {"solution-0"})
        self.assertEqual(generate[0].result.verdict, "")
        self.assertEqual(generate[1].result.verdict, "SK")
        self.assertEqual(
            generate[1].result.feedback_text,
            "duplicate generator invocation; skipped, same as 001.in",
        )
        self.assertIn((generate[0].task_id, generate[1].task_id), graph.edges)
        tasks_by_id = {task.task_id: task for task in graph.tasks}
        self.assertEqual(
            {(tasks_by_id[parent].program_id, tasks_by_id[parent].test_name,
              tasks_by_id[child].program_id, tasks_by_id[child].test_name)
             for parent, child in graph.edges},
            {("generator-0", "001.in", "generator-0", "002.in"),
             *(('generator-0', test, 'accepted', test) for test in ("001.in", "002.in")),
             *(('accepted', test, 'solution-0', test) for test in ("001.in", "002.in"))},
        )

    def test_natural_task_id_accepts_longest_legal_test_name(self) -> None:
        from app.main_constant import RUN_TEST_NAME_RE

        test_name = "a" + ("b" * 127) + ".in"
        self.assertEqual(len(test_name), 131)
        self.assertIsNotNone(RUN_TEST_NAME_RE.fullmatch(test_name))

        task_id = verification_task_id(
            canonical_test_verification_id("longest-test-name"),
            "accepted",
            test_name,
        )

        self.assertTrue(task_id.endswith(f"~accepted~{test_name}"))

    def test_late_diagnostic_limit_counts_serialized_json_escaping(self) -> None:
        item = new_task_diagnostic_item(
            kind="debug-info",
            hostname="judgehost-1",
            text=('line "quoted"\\path\n' * 64),
            received_at="2026-08-10T00:00:00+00:00",
            limit_bytes=4096,
        )

        merged, outcome = merge_task_diagnostic_snapshot(
            TaskDiagnosticSnapshot(),
            item,
            limit_bytes=256,
        )

        self.assertEqual(outcome, "persisted")
        self.assertLessEqual(
            len(task_diagnostic_snapshot_json(merged).encode("utf-8")),
            256,
        )
        self.assertTrue(merged.items[0].text.endswith("..."))
        unchanged, tiny_outcome = merge_task_diagnostic_snapshot(
            merged,
            new_task_diagnostic_item(
                kind="internal-error",
                hostname="judgehost-2",
                text="new context",
                received_at="2026-08-10T00:00:01+00:00",
                limit_bytes=32,
            ),
            limit_bytes=1,
        )
        self.assertEqual(tiny_outcome, "not-applicable")
        self.assertEqual(unchanged, merged)
