import os
import shutil
import uuid
import asyncio
from datetime import datetime, timezone
from typing import Dict, Any

import logging
from app.core.celery_app import celery_app
from app.core.config import settings
from app.models.domain import ProjectAnalysis, DiscoveredEndpoint, AnalysisStatus, AnalysisStage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

logger = logging.getLogger("astra.analyzer_tasks")

from engine.analyzer.repo_cloner import GitRepoCloner
from engine.analyzer.file_scanner import FileScanner
from engine.analyzer.language_detector import LanguageDetector
from engine.analyzer.framework_detector import FrameworkDetector
from engine.analyzer.parsers import ParserRegistry
from engine.analyzer.endpoint_extractor import EndpointExtractor
from engine.analyzer.knowledge_graph import ProjectKnowledgeGraph


def utc_now():
    return datetime.now(timezone.utc)


async def execute_analysis_pipeline(analysis_id_str: str) -> None:
    analysis_id = uuid.UUID(analysis_id_str)
    workspace_dir = f"/app/workspaces/{analysis_id}"
    repo_dir = os.path.join(workspace_dir, "repository")

    task_engine = create_async_engine(settings.DATABASE_URL, echo=False)
    TaskSessionLocal = async_sessionmaker(bind=task_engine, class_=AsyncSession, expire_on_commit=False)

    try:
        async with TaskSessionLocal() as db:
            claim_stmt = (
                update(ProjectAnalysis)
                .where(ProjectAnalysis.id == analysis_id, ProjectAnalysis.status == AnalysisStatus.QUEUED)
                .values(
                    status=AnalysisStatus.RUNNING,
                    current_stage=AnalysisStage.CLONING,
                    progress_percent=10,
                    started_at=utc_now(),
                )
            )
            claim_res = await db.execute(claim_stmt)
            if (claim_res.rowcount or 0) == 0:
                existing = (
                    await db.execute(select(ProjectAnalysis).where(ProjectAnalysis.id == analysis_id))
                ).scalar_one_or_none()
                if existing and existing.status == AnalysisStatus.RUNNING:
                    lost_res = await db.execute(
                        update(ProjectAnalysis)
                        .where(ProjectAnalysis.id == analysis_id, ProjectAnalysis.status == AnalysisStatus.RUNNING)
                        .values(
                            status=AnalysisStatus.FAILED,
                            error_message="worker lost: redelivered task aborted while job was already RUNNING",
                            completed_at=utc_now(),
                        )
                    )
                    if (lost_res.rowcount or 0) > 0:
                        await db.commit()
                    logger.warning("ProjectAnalysis %s marked FAILED (worker lost) on redelivery.", analysis_id)
                else:
                    status_val = getattr(getattr(existing, "status", None), "value", "NOT_FOUND")
                    await db.rollback()
                    logger.info(
                        "Skipping ProjectAnalysis %s (status=%s; claim rowcount=0).",
                        analysis_id,
                        status_val,
                    )
                return

            await db.commit()
            analysis = (
                await db.execute(select(ProjectAnalysis).where(ProjectAnalysis.id == analysis_id))
            ).scalar_one_or_none()
            if not analysis:
                return

            try:

                from app.core.webhook_crypto import decrypt_repo_access_token
                from app.models.domain import Project

                proj_row = (
                    await db.execute(select(Project).where(Project.id == analysis.project_id))
                ).scalar_one_or_none()
                repo_token = decrypt_repo_access_token(
                    proj_row.repo_access_token_encrypted if proj_row else None
                )
                cloner = GitRepoCloner()
                clone_kwargs: Dict[str, Any] = {
                    "repository_url": analysis.repository_url,
                    "destination_dir": repo_dir,
                    "branch": analysis.branch,
                }
                if repo_token:
                    clone_kwargs["access_token"] = repo_token
                clone_res = cloner.clone(**clone_kwargs)
                analysis.commit_sha = clone_res.commit_sha
                analysis.branch = clone_res.branch

                # Stage 2: SCANNING
                analysis.current_stage = AnalysisStage.SCANNING
                analysis.progress_percent = 30
                await db.commit()

                scanner = FileScanner()
                source_files = scanner.scan(repo_dir)
                analysis.scanned_files_count = len(source_files)

                lang_detector = LanguageDetector()
                detected_lang, _ = lang_detector.detect_primary_language(source_files)
                analysis.detected_language = detected_lang

                framework_detector = FrameworkDetector()
                f_result = framework_detector.detect(repo_dir, source_files, detected_lang)
                analysis.detected_framework = f_result.framework
                analysis.framework_confidence = f_result.confidence

                # Stage 3: AST_PARSING
                analysis.current_stage = AnalysisStage.AST_PARSING
                analysis.progress_percent = 50
                await db.commit()

                parser_registry = ParserRegistry()
                parsed_count = 0
                all_functions = []

                for sf in source_files:
                    parser = parser_registry.get_parser(sf.language)
                    if parser:
                        parsed_file = parser.parse(sf)
                        if parsed_file:
                            parsed_count += 1
                            all_functions.extend(parsed_file)

                analysis.parsed_files_count = parsed_count

                # Extract API Endpoints
                extractor = EndpointExtractor()
                api_endpoints = extractor.extract(all_functions, framework=f_result.framework, source_files=source_files)
                analysis.endpoint_count = len(api_endpoints)

                # Stage 4: GRAPH_BUILDING
                analysis.current_stage = AnalysisStage.GRAPH_BUILDING
                analysis.progress_percent = 75
                await db.commit()

                pkg = ProjectKnowledgeGraph(repo_name=analysis.repository_url.split("/")[-1])
                pkg.build(source_files, all_functions, api_endpoints)
                graph_json = pkg.to_dict()
                graph_json.setdefault("stats", {})["scan_stats"] = scanner.last_stats.to_dict()

                analysis.graph_node_count = len(graph_json.get("nodes", []))
                analysis.graph_edge_count = len(graph_json.get("edges", []))
                analysis.knowledge_graph = graph_json

                # Stage 5: PERSISTING & DB Record creation
                analysis.current_stage = AnalysisStage.PERSISTING
                analysis.progress_percent = 90
                await db.commit()

                # Insert DiscoveredEndpoints with repo-relative file_path
                from engine.analyzer.path_utils import normalize_path_key
                path_to_rel = {
                    normalize_path_key(k): (sf.relative_path or "").replace("\\", "/").lstrip("./")
                    for sf in source_files
                    for k in (getattr(sf, "path", ""), getattr(sf, "relative_path", ""))
                    if k
                }
                for ep in api_endpoints:
                    rel_ep_path = path_to_rel.get(normalize_path_key(ep.file_path or ""), ep.file_path)
                    db_ep = DiscoveredEndpoint(
                        analysis_id=analysis.id,
                        method=ep.method,
                        path=ep.path,
                        function_name=ep.function_name,
                        parameters=[p.__dict__ if hasattr(p, "__dict__") else p for p in ep.parameters],
                        request_model=ep.request_model,
                        response_model=ep.response_model,
                        framework=ep.framework,
                        confidence=ep.confidence,
                        file_path=rel_ep_path,
                        line_number=ep.line_number
                    )
                    db.add(db_ep)

                analysis.status = AnalysisStatus.COMPLETED
                analysis.current_stage = AnalysisStage.FINISHED
                analysis.progress_percent = 100
                analysis.completed_at = utc_now()
                await db.commit()

            except Exception as e:
                from engine.analyzer.repo_cloner import redact_url
                analysis.status = AnalysisStatus.FAILED
                analysis.error_message = redact_url(str(e))
                analysis.completed_at = utc_now()
                await db.commit()
    finally:
        if os.path.exists(workspace_dir):
            shutil.rmtree(workspace_dir, ignore_errors=True)
        await task_engine.dispose()


@celery_app.task(name="tasks.run_project_analysis_task")
def run_project_analysis_task(analysis_id_str: str) -> Dict[str, Any]:
    asyncio.run(execute_analysis_pipeline(analysis_id_str))
    return {"analysis_id": analysis_id_str, "status": "FINISHED"}
