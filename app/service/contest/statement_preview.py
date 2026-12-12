"""Contest orchestration for disposable statement previews."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import TypedDict

from app.service.access.query import AccessQuery
from app.service.contest.property import SHADE_SAMPLES_PROPERTY
from app.service.contest.service import ContestProblem, ContestService
from app.service.contest.snapshot import ContestSourceSnapshotService
from app.service.contest.statement import ContestStatementService
from app.service.statement.preview_state import (
    ContestStatementPreviewItem,
    StatementPreviewRepository,
    StatementPreviewRow,
    StatementPreviewSource,
)
from app.service.platform.fs.layout import StorageLayout
from app.service.platform.hashing import sha256_hex_json
from app.service.problem_package.service import ProblemPackageService
from app.service.repository.workspace import WorkspaceService
from app.service.statement.context import statement_languages
from app.service.statement.transient_preview import (
    PreparedStatementRender,
    StatementPreviewService,
)


class ContestStatementReadDenied(PermissionError):
    """The actor cannot read every problem in the current contest roster."""


class ContestStatementPreviewLinkGroup(TypedDict):
    source: StatementPreviewSource
    label: str
    languages: list[str]


class ContestStatementPreviewService:
    """Build and project one ordered Contest review from per-Problem previews."""

    def __init__(
        self,
        *,
        contest_service: ContestService,
        access_query: AccessQuery,
        workspace_service: WorkspaceService,
        package_service: ProblemPackageService,
        problem_preview_service: StatementPreviewService,
        storage_layout: StorageLayout,
        preview_store: StatementPreviewRepository,
        statement_service: ContestStatementService,
        snapshot_service: ContestSourceSnapshotService,
    ) -> None:
        self._contests = contest_service
        self._access = access_query
        self._workspaces = workspace_service
        self._packages = package_service
        self._problem_previews = problem_preview_service
        self._storage = storage_layout
        self._store = preview_store
        self._statements = statement_service
        self._snapshots = snapshot_service

    def readable_roster(self, contest_id: int, user_id: int) -> list[ContestProblem]:
        """Authorize all roster members before using their statement sources."""
        rows = self._contests.contest_problems(contest_id)
        access = self._access.problem_contexts(
            [row["problem_id"] for row in rows], user_id,
        )
        blocked = [
            row["problem_slug"] for row in rows if not access[row["problem_id"]]["can_read"]
        ]
        if blocked:
            raise ContestStatementReadDenied(
                "problem read access required: " + ", ".join(blocked)
            )
        return rows

    def link_groups(
        self,
        contest_id: int,
        *,
        user_id: int,
        username: str,
    ) -> list[ContestStatementPreviewLinkGroup]:
        try:
            rows = self.readable_roster(contest_id, user_id)
        except ContestStatementReadDenied:
            return []
        if not rows:
            return []
        groups: list[ContestStatementPreviewLinkGroup] = []
        sources: tuple[StatementPreviewSource, ...] = ("workspace", "native_package")
        for source in sources:
            languages = self._source_languages(
                rows, user_id=user_id, username=username, source_kind=source,
            )
            if languages:
                groups.append({
                    "source": source,
                    "label": "Workspace" if source == "workspace" else "Packages",
                    "languages": sorted(languages),
                })
        return groups

    def build_html(
        self,
        contest_id: int,
        *,
        user_id: int,
        username: str,
        source_kind: StatementPreviewSource,
        language: str,
    ) -> StatementPreviewRow:
        rows = self.readable_roster(contest_id, user_id)
        if language not in self._source_languages(
            rows, user_id=user_id, username=username, source_kind=source_kind,
        ):
            raise ValueError(
                f"{language} is not available for every accessible Contest problem"
            )

        shade_samples = self._contests.properties_map(contest_id).get(
            SHADE_SAMPLES_PROPERTY, "true",
        ) == "true"

        def build(row: ContestProblem) -> ContestStatementPreviewItem:
            try:
                preview = self._problem_previews.build_problem(
                    row["problem_slug"],
                    username,
                    source_kind=source_kind,
                    output_kind="html",
                    html_sample_shading=shade_samples,
                    language=language,
                )
            except Exception as exc:  # one Problem must not hide the remaining review
                return self._item(row, error=str(exc) or "statement preview failed")
            return self._item(
                row,
                preview_id=preview["id"],
                status=preview["status"],
                error=str(preview["summary"].get("error") or ""),
            )

        worker_count = min(4, max(1, len(rows)))
        with ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="contest-statement-preview",
        ) as pool:
            items = list(pool.map(build, rows))
        identity = sha256_hex_json(
            {
                "subject": "contest",
                "contest_id": contest_id,
                "source": source_kind,
                "output": "html",
                "language": language,
                "items": [
                    {
                        "idx": item["idx"],
                        "problem_id": item["problem_id"],
                        "preview_id": item["preview_id"],
                        "status": item["status"],
                    }
                    for item in items
                ],
            },
            ensure_ascii=True,
        )
        cached = self._store.cached_contest(
            contest_id,
            actor_user_id=user_id,
            source_kind=source_kind,
            output_kind="html",
            language=language,
            input_identity=identity,
        )
        if cached is not None:
            return cached
        preview_id = f"sp-{uuid.uuid4().hex[:16]}"
        self._store.insert(
            preview_id=preview_id,
            actor_user_id=user_id,
            subject_kind="contest",
            problem_id=None,
            contest_id=contest_id,
            source_kind=source_kind,
            output_kind="html",
            language=language,
            input_identity=identity,
        )
        successful = sum(item["status"] == "ok" for item in items)
        status = "ok" if successful else "failed"
        self._store.finish(
            preview_id,
            status=status,
            summary={
                "items": list(items),
                "successful": successful,
                "failed": len(items) - successful,
            },
        )
        result = self._store.row(preview_id)
        if result is None:
            raise RuntimeError("Contest statement preview result disappeared")
        return result

    def build_pdf(
        self,
        contest_id: int,
        *,
        contest_slug: str,
        user_id: int,
        username: str,
        source_kind: StatementPreviewSource,
        language: str,
        native_package_ids: Mapping[int, str] | None = None,
    ) -> StatementPreviewRow:
        rows = self.readable_roster(contest_id, user_id)
        pinned_packages = dict(native_package_ids or {})
        if pinned_packages:
            if source_kind != "native_package":
                raise ValueError("pinned Native Packages require the package source")
            expected_problem_ids = {row["problem_id"] for row in rows}
            if set(pinned_packages) != expected_problem_ids:
                raise ValueError("pinned Native Package set is incomplete")
            if any(
                language
                not in self._packages.statement_languages(
                    pinned_packages[row["problem_id"]]
                )
                for row in rows
            ):
                raise ValueError(
                    f"{language} is not available for every Contest problem"
                )
        elif language not in self._source_languages(
            rows, user_id=user_id, username=username, source_kind=source_kind,
        ):
            raise ValueError(
                f"{language} is not available for every accessible Contest problem"
            )

        contest = self._contests.contest_context(contest_slug)
        if contest is None or contest["id"] != contest_id:
            raise ValueError("contest not found")
        preview_inputs = [
            self._problem_previews.problem_input(
                row["problem_slug"],
                username,
                source_kind=source_kind,
                output_kind="pdf",
                language=language,
                native_package_id=pinned_packages.get(row["problem_id"], ""),
            )
            for row in rows
        ]
        identity = self._pdf_identity(
            contest_id,
            source_generation=int(contest["source_generation"]),
            source_kind=source_kind,
            language=language,
            rows=rows,
            source_identities=[item.source_identity for item in preview_inputs],
        )
        cached = self._store.cached_contest(
            contest_id,
            actor_user_id=user_id,
            source_kind=source_kind,
            output_kind="pdf",
            language=language,
            input_identity=identity,
        )
        if (
            cached is not None
            and self._problem_previews.pdf(
                cached["id"], actor_user_id=user_id
            )
            is not None
        ):
            return cached
        with ExitStack() as stack:
            prepared: list[PreparedStatementRender] = [
                stack.enter_context(
                    self._problem_previews.prepare_render_tree(
                        row["problem_slug"],
                        username,
                        source_kind=source_kind,
                        language=language,
                        native_package_id=pinned_packages.get(
                            row["problem_id"],
                            "",
                        ),
                    )
                )
                for row in rows
            ]
            identity = self._pdf_identity(
                contest_id,
                source_generation=int(contest["source_generation"]),
                source_kind=source_kind,
                language=language,
                rows=rows,
                source_identities=[item.source_identity for item in prepared],
            )
            cached = self._store.cached_contest(
                contest_id,
                actor_user_id=user_id,
                source_kind=source_kind,
                output_kind="pdf",
                language=language,
                input_identity=identity,
            )
            if (
                cached is not None
                and self._problem_previews.pdf(
                    cached["id"], actor_user_id=user_id
                )
                is not None
            ):
                return cached
            preview_id = f"sp-{uuid.uuid4().hex[:16]}"
            self._store.insert(
                preview_id=preview_id,
                actor_user_id=user_id,
                subject_kind="contest",
                problem_id=None,
                contest_id=contest_id,
                source_kind=source_kind,
                output_kind="pdf",
                language=language,
                input_identity=identity,
            )
            preview_root = self._storage.resolve_preview_root(preview_id)
            try:
                default_template = self._statements.default_statements_template()
                source_snapshot = self._snapshots.copy_to(
                    contest_slug=contest["slug"],
                    target=preview_root / "contest-sources",
                    language=language,
                    default_statements_template=default_template,
                )
                summary = self._statements.build_preview_pdf(
                    contest_slug=contest["slug"],
                    language=language,
                    source_snapshot=source_snapshot,
                    problem_entries=rows,
                    render_roots={item.problem_id: item.root for item in prepared},
                    output_root=preview_root,
                )
                status = "failed" if summary.get("error") else "ok"
                self._store.finish(preview_id, status=status, summary=summary)
            except Exception as exc:
                self._store.finish(
                    preview_id,
                    status="failed",
                    summary={"error": str(exc)},
                )
            finally:
                # The compiled document and log are the cache result.  The copied
                # Contest source and TeX working tree are intentionally ephemeral.
                shutil.rmtree(preview_root / "contest-sources", ignore_errors=True)
                shutil.rmtree(preview_root / "contest-pdf-src", ignore_errors=True)
            result = self._store.row(preview_id)
            if result is None:
                raise RuntimeError("Contest statement PDF result disappeared")
            return result

    @staticmethod
    def _pdf_identity(
        contest_id: int,
        *,
        source_generation: int,
        source_kind: StatementPreviewSource,
        language: str,
        rows: list[ContestProblem],
        source_identities: list[str],
    ) -> str:
        return sha256_hex_json(
            {
                "subject": "contest",
                "contest_id": contest_id,
                "source_generation": source_generation,
                "source": source_kind,
                "output": "pdf",
                "language": language,
                "problems": [
                    {
                        "idx": row["idx"],
                        "problem_id": row["problem_id"],
                        "source_identity": source_identity,
                    }
                    for row, source_identity in zip(
                        rows,
                        source_identities,
                        strict=True,
                    )
                ],
            },
            ensure_ascii=True,
        )

    @staticmethod
    def items(row: StatementPreviewRow | None) -> list[ContestStatementPreviewItem]:
        if row is None:
            return []
        return row["summary"].get("items", [])

    def _source_languages(
        self,
        rows: list[ContestProblem],
        *,
        source_kind: StatementPreviewSource,
        user_id: int,
        username: str,
    ) -> set[str]:
        if not rows:
            return set()
        problem_ids = [row["problem_id"] for row in rows]
        if source_kind == "native_package":
            readiness = self._packages.published_readiness_many(problem_ids)
            if any(readiness[pid]["status"] != "ready" for pid in problem_ids):
                return set()
            return set.intersection(*(
                set(self._packages.statement_languages(readiness[pid]["native_package_id"]))
                for pid in problem_ids
            ))
        states = self._workspaces.workspace_rows(problem_ids, user_id)
        result: list[set[str]] = []
        for row in rows:
            state = states.get(row["problem_id"])
            if state is None:
                return set()
            try:
                workspace = Path(state["path"]).resolve()
                expected = self._storage.workspace(username, row["problem_slug"])
            except (OSError, ValueError):
                return set()
            if workspace != expected or not workspace.is_dir() or not (workspace / ".git").is_dir():
                return set()
            result.append(set(statement_languages(workspace)))
        return set.intersection(*result)

    @staticmethod
    def _item(
        row: ContestProblem,
        *,
        preview_id: str = "",
        status: str = "failed",
        error: str = "",
    ) -> ContestStatementPreviewItem:
        return {
            "idx": row["idx"],
            "problem_id": row["problem_id"],
            "problem_slug": row["problem_slug"],
            "preview_id": preview_id,
            "status": status,
            "error": error,
        }
