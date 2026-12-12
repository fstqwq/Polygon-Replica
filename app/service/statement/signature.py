from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

from app.service.platform.hashing import quick_fp_digest, sha256_file, sha256_hex_json
from app.service.problem.runtime_config import ProblemConfigLimits, load_problem_config
from app.service.problem.test_spec import TESTS_SPEC_REL, TestSpecEntry, load_tests_spec, payload_rel_path_for_test
from app.service.statement.constant import (
    STATEMENT_ASSETS_DIR,
    STATEMENT_DIR,
    STATEMENT_EXAMPLES_REL,
    STATEMENT_MAIN_REL,
    STATEMENT_RENDERED_DIR_REL,
    STATEMENT_RENDERER_SIGNATURE_VERSION,
    STATEMENT_SECTIONS_DIR,
    is_canonical_statement_section_entry,
)
from app.service.statement.examples import statement_examples_require_verification
from app.service.statement.render import statement_title_for_language


@dataclass(frozen=True, slots=True)
class WorkspaceStatementSource:
    problem_id: int
    language: str
    title: str
    signature: str
    requires_verification: bool

    def identity(self, verification_signature: str) -> str:
        return sha256_hex_json(
            {
                "subject": "problem",
                "problem_id": self.problem_id,
                "source": "workspace",
                "language": self.language,
                "statement": self.signature,
                "verification_sources": verification_signature,
            },
            ensure_ascii=True,
        )


class InvalidStatementSource(ValueError):
    def __init__(self, problem_id: int, error: ValueError) -> None:
        super().__init__(str(error))
        self.problem_id = problem_id


def read_workspace_statement_source(
    workspace: Path,
    *,
    problem_id: int,
    language: str,
    fallback_title: str,
    problem_limits: ProblemConfigLimits,
    tests_spec_max_bytes: int,
    statement_sample_max_bytes: int,
) -> WorkspaceStatementSource:
    """Read the same locked source for cache lookup and snapshot preparation."""
    try:
        config = load_problem_config(workspace, limits=problem_limits)
        tests = load_tests_spec(
            workspace / TESTS_SPEC_REL,
            document_max_bytes=tests_spec_max_bytes,
            sample_max_bytes=statement_sample_max_bytes,
        )
        title = statement_title_for_language(workspace, language, fallback_title)
    except ValueError as exc:
        raise InvalidStatementSource(problem_id, exc) from exc
    return WorkspaceStatementSource(
        problem_id=problem_id,
        language=language,
        title=title,
        signature=sha256_hex_json({
            "config": config,
            "title": title,
            "tests": tests,
            "files": _statement_files_signature(workspace, tests),
        }),
        requires_verification=statement_examples_require_verification(
            workspace, mode=config["mode"], tests=tests,
        ),
    )


class _StatementSourceEntry(TypedDict):
    kind: str
    value: NotRequired[str]
    path: NotRequired[str]
    state: NotRequired[str]
    size: NotRequired[int]
    mtime_ns: NotRequired[int]
    digest: NotRequired[str]


def _safe_workspace_regular_file(workspace: Path, rel: Path) -> Path | None:
    try:
        workspace_resolved = workspace.resolve()
        candidate = (workspace / rel).resolve()
    except OSError:
        return None
    if workspace_resolved not in candidate.parents:
        return None
    try:
        if candidate.is_symlink() or not candidate.exists() or not candidate.is_file():
            return None
    except OSError:
        return None
    return candidate


def _statement_files_signature(workspace: Path, tests: list[TestSpecEntry]) -> str:
    """Stable signature of statement sources (excluding derived statement/main.tex)."""
    statement_root = workspace / STATEMENT_DIR
    entries: list[_StatementSourceEntry] = [
        {"kind": "renderer-version", "value": STATEMENT_RENDERER_SIGNATURE_VERSION},
    ]
    if not statement_root.exists() or not statement_root.is_dir() or statement_root.is_symlink():
        entries.append({"kind": "statement-root", "state": "missing"})
        return quick_fp_digest(entries, schema="statement-signature")

    files: list[tuple[str, Path]] = []
    examples_template = workspace / STATEMENT_EXAMPLES_REL
    try:
        if examples_template.is_symlink():
            examples_state = "symlink"
        elif not examples_template.exists():
            examples_state = "missing"
        elif examples_template.is_file():
            examples_state = "file"
        else:
            examples_state = "not-file"
    except OSError:
        examples_state = "unreadable"
    entries.append(
        {
            "kind": "examples-template",
            "path": STATEMENT_EXAMPLES_REL.as_posix(),
            "state": examples_state,
        }
    )
    for base in (workspace / STATEMENT_DIR, workspace / STATEMENT_ASSETS_DIR):
        if not base.exists() or not base.is_dir() or base.is_symlink():
            continue
        for path in base.rglob("*"):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(workspace).as_posix()
            except (OSError, ValueError):
                continue
            if rel == STATEMENT_MAIN_REL.as_posix():
                continue
            if rel.startswith(f"{STATEMENT_RENDERED_DIR_REL.as_posix()}/"):
                continue
            files.append((rel, path))
    sections_root = workspace / STATEMENT_SECTIONS_DIR
    if sections_root.exists() and sections_root.is_dir() and (not sections_root.is_symlink()):
        for language_root in sorted(
            [item for item in sections_root.iterdir() if item.is_dir() and (not item.is_symlink())],
            key=lambda item: item.name,
        ):
            for file_name in sorted(language_root.iterdir(), key=lambda item: item.name):
                try:
                    if file_name.is_symlink() or (not file_name.is_file()):
                        continue
                    rel_in_section = file_name.relative_to(language_root)
                    if not is_canonical_statement_section_entry(rel_in_section):
                        continue
                    rel = file_name.relative_to(workspace).as_posix()
                except (OSError, ValueError):
                    continue
                files.append((rel, file_name))
    files.sort(key=lambda item: item[0])

    for rel, path in files:
        try:
            stat_obj = path.stat()
            mtime_ns = int(getattr(stat_obj, "st_mtime_ns", int(float(stat_obj.st_mtime) * 1_000_000_000)))
            entries.append({"kind": "statement-file", "path": rel, "state": "ok", "size": int(stat_obj.st_size), "mtime_ns": mtime_ns})
        except OSError:
            entries.append({"kind": "statement-file", "path": rel, "state": "unreadable"})

    sample_related_files: list[Path] = []
    for row in tests:
        if not row["sample"]:
            continue
        test_id = row["id"]
        kind = row["kind"]
        # Custom sample text already changes tests/spec.json hash.
        if row["sample_json"] is not None:
            continue
        if not row["sample_input"]:
            sample_in = _safe_workspace_regular_file(
                workspace,
                Path(payload_rel_path_for_test(test_id, kind)),
            )
            if sample_in is not None:
                sample_related_files.append(sample_in)
    uniq_sample_files = sorted(
        {path.relative_to(workspace).as_posix(): path for path in sample_related_files}.items(),
        key=lambda item: item[0],
    )
    for rel, path in uniq_sample_files:
        try:
            stat_obj = path.stat()
            mtime_ns = int(getattr(stat_obj, "st_mtime_ns", int(float(stat_obj.st_mtime) * 1_000_000_000)))
            digest = ""
            try:
                digest = sha256_file(path)
            except OSError:
                digest = ""
            entries.append(
                {
                    "kind": "sample-file",
                    "path": rel,
                    "state": "ok",
                    "size": int(stat_obj.st_size),
                    "mtime_ns": mtime_ns,
                    "digest": digest,
                }
            )
        except OSError:
            entries.append({"kind": "sample-file", "path": rel, "state": "unreadable"})

    return quick_fp_digest(entries, schema="statement-signature")
