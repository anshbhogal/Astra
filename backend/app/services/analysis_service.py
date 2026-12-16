"""
ASTRA Backend - Phase 6 Analysis Service

Service managing database persistence of failure analysis reports and defect clusters,
correctly retrieving TestCase specifications and TestResult outcome fields.
"""

from typing import List, Optional, Dict, Any
import uuid
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.domain import FailureAnalysisModel, DefectClusterModel, TestResult, TestCase, TestOutcome, TestSuite
from engine.analysis.root_cause_analyzer import RootCauseAnalyzer
from engine.analysis.fingerprint import FingerprintEngine
from engine.analysis.models import FailureAnalysis, DefectCluster


class FailureAnalysisService:
    """Orchestrates Phase 6 failure diagnosis and DB persistence."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.analyzer = RootCauseAnalyzer()
        self.fingerprint_engine = FingerprintEngine()

    async def analyze_run_failures(
        self,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
        target_commit_sha: Optional[str] = None,
    ) -> List[FailureAnalysisModel]:
        """Analyzes all failed TestResults for a run and persists FailureAnalysisModel records."""
        
        # 1. Fetch failed TestResults joined with TestCase (+ TestSuite) specification
        stmt = (
            select(TestResult, TestCase, TestSuite)
            .join(TestCase, TestResult.test_case_id == TestCase.id)
            .outerjoin(TestSuite, TestCase.suite_id == TestSuite.id)
            .where(
                TestResult.test_run_id == run_id,
                TestResult.outcome.in_([TestOutcome.FAIL, TestOutcome.ERROR, TestOutcome.TIMEOUT])
            )
        )
        res = await self.db.execute(stmt)
        pairs = res.all()

        analyses_to_db: List[FailureAnalysisModel] = []
        domain_analyses: List[FailureAnalysis] = []

        for tr, tc, ts in pairs:
            spec = tc.specification or {}
            exp_status = spec.get("expected_status", 200)
            exp_body = spec.get("expected_body")
            exp_headers = spec.get("expected_headers")
            max_lat = spec.get("max_latency_ms")
            ep_id = str(tc.endpoint_id) if tc.endpoint_id else f"{tr.method} {tr.endpoint}"

            outcome_str = tr.outcome.value if hasattr(tr.outcome, "value") else str(tr.outcome)

            domain_analysis = self.analyzer.analyze(
                test_result_id=str(tr.id),
                test_case_id=str(tc.id),
                expected_status=exp_status,
                actual_status=tr.status_code or 500,
                expected_body=exp_body,
                actual_body=tr.response_data,
                expected_headers=exp_headers,
                actual_headers=None,
                raw_stack_trace=tr.error_message or "",
                raw_logs=str(tr.response_data) if tr.response_data else "",
                endpoint_id=ep_id,
                latency_ms=tr.execution_time_ms,
                max_latency_ms=max_lat,
                execution_result=outcome_str,
                execution_commit_sha=target_commit_sha,
            )
            domain_analyses.append(domain_analysis)

            if tr.method == "UNIT" and domain_analysis.fault_locations:
                # Normalize /workspace/ prefixes and prefer the last non-test frame (exception origin)
                non_test_fl = None
                for fl in reversed(domain_analysis.fault_locations):
                    norm_fp = (fl.file_path or "").replace("\\", "/")
                    if norm_fp.startswith("/workspace/"):
                        norm_fp = norm_fp[len("/workspace/"):]
                        fl.file_path = norm_fp
                    if non_test_fl is None and norm_fp and not norm_fp.startswith("tests/") and "/tests/" not in norm_fp:
                        non_test_fl = fl
                if non_test_fl is not None:
                    domain_analysis.failing_file = non_test_fl.file_path
                    domain_analysis.failing_line = non_test_fl.line_number
                    domain_analysis.failing_function = non_test_fl.function_name

            explicit_origin = (tc.specification or {}).get("test_origin")
            if explicit_origin in ("GENERATED", "USER"):
                defect_test_origin = explicit_origin
            else:
                nodeid_str = str(
                    (tc.specification or {}).get("nodeid")
                    or (tr.request_data or {}).get("nodeid")
                    or ""
                ).replace("\\", "/")
                if tr.method == "UNIT":
                    is_generated = (
                        "tests/generated/" in nodeid_str
                        or nodeid_str.startswith("tests/generated/")
                        or "test_unit_astra.py" in nodeid_str
                    )
                    defect_test_origin = "GENERATED" if is_generated else "USER"
                else:
                    defect_test_origin = (
                        "GENERATED"
                        if (ts is not None and (ts.analysis_id is not None or bool(ts.is_immutable)))
                        else "USER"
                    )

            db_model = FailureAnalysisModel(
                project_id=project_id,
                run_id=run_id,
                test_result_id=domain_analysis.test_result_id,
                test_case_id=domain_analysis.test_case_id,
                endpoint_id=domain_analysis.endpoint_id,
                category=domain_analysis.category.value,
                summary=domain_analysis.summary,
                error_message=domain_analysis.error_message,
                exception_type=domain_analysis.exception_type,
                failing_file=domain_analysis.failing_file,
                failing_line=domain_analysis.failing_line,
                failing_function=domain_analysis.failing_function,
                commit_sha=domain_analysis.commit_sha,
                source_mismatch=domain_analysis.source_mismatch,
                evidence=[e.to_dict() for e in domain_analysis.evidence],
                fault_locations=[f.to_dict() for f in domain_analysis.fault_locations],
                root_cause_candidates=[c.to_dict() for c in domain_analysis.root_cause_candidates],
                diff_items=[d.to_dict() for d in domain_analysis.diff_items],
                parsed_exception=domain_analysis.parsed_exception.to_dict() if domain_analysis.parsed_exception else None,
                fingerprint=domain_analysis.fingerprint,
                classification_confidence=domain_analysis.classification_confidence,
                attribution_confidence=domain_analysis.attribution_confidence,
                root_cause_confidence=domain_analysis.root_cause_confidence,
                defect_test_origin=defect_test_origin,
            )
            self.db.add(db_model)
            await self.db.flush()
            analyses_to_db.append(db_model)

            # Mirror each failure analysis into G2Defect for APR pipeline accessibility
            from app.models.canonical import G2Defect
            defect_key = f"DEF-{str(db_model.id)[:8].upper()}"
            exc_prefix = f"{db_model.exception_type}: " if db_model.exception_type else ""
            desc = f"{exc_prefix}{db_model.error_message}\nLocation: {db_model.failing_file or ''}:{db_model.failing_line or ''} in {db_model.failing_function or ''}"
            g2_def = G2Defect(
                id=db_model.id,
                project_id=project_id,
                defect_key=defect_key,
                title=db_model.summary[:255] if db_model.summary else "Automated Failure Analysis Defect",
                description=desc,
                severity="CRITICAL" if db_model.category == "SECURITY" else "MAJOR",
                priority="P1" if db_model.category == "SECURITY" else "P2",
                status="NEW",
                fingerprint=db_model.fingerprint,
                source="AUTOMATED_ANALYSIS",
                defect_test_origin=defect_test_origin,
                actor_type="SYSTEM",
            )
            self.db.add(g2_def)

        # 2. Defect Clustering Persistence
        if domain_analyses:
            clusters = self.fingerprint_engine.cluster_failures(domain_analyses, run_id=str(run_id))
            for cluster in clusters:
                cl_stmt = select(DefectClusterModel).where(
                    DefectClusterModel.project_id == project_id,
                    DefectClusterModel.fingerprint == cluster.fingerprint
                )
                cl_res = await self.db.execute(cl_stmt)
                existing_cl = cl_res.scalar_one_or_none()

                if existing_cl:
                    existing_cl.occurrence_count += cluster.member_count
                    existing_cl.member_count += cluster.member_count
                    existing_cl.last_seen_run_id = str(run_id)
                else:
                    new_cl = DefectClusterModel(
                        project_id=project_id,
                        fingerprint=cluster.fingerprint,
                        category=cluster.category.value,
                        summary=cluster.summary,
                        representative_failure_id=cluster.representative_failure_id,
                        member_failure_ids=cluster.member_failure_ids,
                        member_count=cluster.member_count,
                        similarity_score=cluster.similarity_score,
                        confidence=cluster.confidence,
                        match_precision=cluster.match_precision.value,
                        occurrence_count=cluster.occurrence_count,
                        first_seen_run_id=str(run_id),
                        last_seen_run_id=str(run_id),
                    )
                    self.db.add(new_cl)

        await self.db.commit()
        return analyses_to_db

    async def get_run_failure_analyses(
        self,
        project_id: uuid.UUID,
        run_id: uuid.UUID,
    ) -> List[FailureAnalysisModel]:
        stmt = select(FailureAnalysisModel).where(
            FailureAnalysisModel.project_id == project_id,
            FailureAnalysisModel.run_id == run_id
        )
        res = await self.db.execute(stmt)
        return list(res.scalars().all())

    async def get_project_defects(
        self,
        project_id: uuid.UUID,
    ) -> List[DefectClusterModel]:
        stmt = select(DefectClusterModel).where(
            DefectClusterModel.project_id == project_id
        ).order_by(DefectClusterModel.occurrence_count.desc())
        res = await self.db.execute(stmt)
        return list(res.scalars().all())
