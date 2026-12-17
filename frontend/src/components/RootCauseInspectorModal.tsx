import React, { useState, useEffect, useCallback } from 'react';
import { useParams } from 'react-router-dom';
import {
  X,
  ShieldAlert,
  Cpu,
  GitCommit,
  FileText,
  CheckCircle2,
  HelpCircle,
  MessageSquare,
  Send,
  FlaskConical,
  Code2,
  Eye,
  Shield,
  Clock,
  Sparkles,
  GitPullRequest,
  GitBranch,
} from 'lucide-react';
import { JsonDiffViewer } from './JsonDiffViewer';
import { api } from '../services/api';
import { useAuthStore } from '../store/authStore';
import { Button } from './common/Button';

interface RootCauseInspectorModalProps {
  analysis: any;
  projectId?: string;
  onClose: () => void;
}

interface CommentItem {
  id: string;
  defect_id: string;
  user_id: string;
  message: string;
  status_change?: string;
  created_at: string;
  user_name: string;
  user_role: string;
}

interface RepairCandidate {
  id: string;
  repair_job_id: string;
  defect_id: string;
  candidate_rank: number;
  generation_method: string;
  mutator_type: string;
  target_file: string;
  patch_diff: string;
  ranking_score?: number | null;
  status: string;
  defect_test_origin?: 'GENERATED' | 'USER' | string | null;
  defect_test_passed?: boolean | null;
  sanity_result?: boolean | null;
  regressions_count?: number | null;
  verified?: boolean;
  plausible?: boolean | null;
  created_at: string;
}

interface PullRequestResult {
  id: string;
  github_pr_number?: number | null;
  github_pr_url?: string | null;
  branch_name: string;
  commit_sha: string;
  pr_status: string;
}

export const RootCauseInspectorModal: React.FC<RootCauseInspectorModalProps> = ({
  analysis,
  projectId: propProjectId,
  onClose,
}) => {
  const { projectId: urlProjectId } = useParams<{ projectId: string }>();
  const projectId = propProjectId || urlProjectId || analysis?.project_id;
  const defectId = analysis?.representative_failure_id || analysis?.id || analysis?.analysis_id;

  const { user } = useAuthStore();
  const isViewer = user?.role === 'VIEWER';

  const [diagnosticData, setDiagnosticData] = useState<any>(analysis);
  const [comments, setComments] = useState<CommentItem[]>([]);
  const [loadingComments, setLoadingComments] = useState(false);
  const [commentText, setCommentText] = useState('');
  const [statusChange, setStatusChange] = useState<string>('');
  const [currentStatus, setCurrentStatus] = useState<string>(analysis?.status || 'OPEN');
  const [submitting, setSubmitting] = useState(false);

  // Automated Program Repair (APR) State
  const [candidates, setCandidates] = useState<RepairCandidate[]>([]);
  const [loadingCandidates, setLoadingCandidates] = useState(false);
  const [triggeringRepair, setTriggeringRepair] = useState(false);
  const [authorizingCandidateId, setAuthorizingCandidateId] = useState<string | null>(null);
  const [prResult, setPrResult] = useState<PullRequestResult | null>(null);
  const [repairError, setRepairError] = useState<string | null>(null);

  // Fetch full diagnostic data if this modal was opened from a defect cluster
  useEffect(() => {
    setDiagnosticData(analysis);
    if (projectId && defectId && (!analysis?.root_cause_candidates || analysis?.root_cause_candidates?.length === 0)) {
      api.get(`/projects/${projectId}/defects/${defectId}`)
        .then((res) => {
          if (res.data) setDiagnosticData(res.data);
        })
        .catch(() => {});
    }
  }, [projectId, defectId, analysis]);

  const fetchComments = useCallback(async () => {
    if (!projectId || !defectId) return;
    setLoadingComments(true);
    try {
      const res = await api.get(`/projects/${projectId}/defects/${defectId}/comments`);
      setComments(res.data || []);
    } catch {
      // ignore
    } finally {
      setLoadingComments(false);
    }
  }, [projectId, defectId]);

  const fetchCandidates = useCallback(async () => {
    if (!defectId) return;
    setLoadingCandidates(true);
    try {
      const res = await api.get(`/repair/defects/${defectId}/candidates`);
      setCandidates(res.data || []);
    } catch {
      // Candidates not yet generated
    } finally {
      setLoadingCandidates(false);
    }
  }, [defectId]);

  useEffect(() => {
    fetchComments();
    fetchCandidates();
  }, [fetchComments, fetchCandidates]);

  const handlePostComment = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!commentText.trim()) return;
    setSubmitting(true);
    try {
      const res = await api.post(`/projects/${projectId}/defects/${defectId}/comments`, {
        message: commentText.trim(),
        status_change: statusChange || undefined,
      });
      setComments([...comments, res.data]);
      if (statusChange) {
        setCurrentStatus(statusChange);
        setStatusChange('');
      }
      setCommentText('');
    } catch (err) {
      console.error('Failed to post comment', err);
    } finally {
      setSubmitting(false);
    }
  };

  const handleTriggerRepair = async () => {
    setTriggeringRepair(true);
    setRepairError(null);
    try {
      const res = await api.post(`/repair/defects/${defectId}/trigger`);
      if (res.data?.status === 'FAILED') {
        setCurrentStatus('REPAIR_FAILED');
        setRepairError(res.data.failure_reason || 'Failed to trigger automated program repair.');
      } else if (res.data) {
        setCurrentStatus('AUTO_REPAIR_PROPOSED');
        await fetchCandidates();
      }
    } catch (err: any) {
      setRepairError(err.response?.data?.detail || 'Failed to trigger automated program repair.');
    } finally {
      setTriggeringRepair(false);
    }
  };

  const handleAuthorizePR = async (candidateId: string) => {
    setAuthorizingCandidateId(candidateId);
    setRepairError(null);
    try {
      const res = await api.post(`/repair/candidates/${candidateId}/authorize-pr`, {
        reviewer_comment: 'Authorized by human engineer in Root Cause Triage.',
      });
      setPrResult(res.data);
      setCurrentStatus(res.data.pr_status === 'OPEN' ? 'PR_OPEN' : 'RESOLVED_LOCAL');
      await fetchCandidates();
    } catch (err: any) {
      setRepairError(err.response?.data?.detail || 'Failed to authorize pull request.');
    } finally {
      setAuthorizingCandidateId(null);
    }
  };

  if (!diagnosticData) return null;

  const getCategoryColor = (cat: string) => {
    switch (cat) {
      case 'SERVER_CRASH':
      case 'DATABASE_ERROR':
        return 'bg-rose-500/10 text-rose-400 border-rose-500/30';
      case 'AUTHENTICATION_FAILURE':
      case 'AUTHORIZATION_FAILURE':
        return 'bg-amber-500/10 text-amber-400 border-amber-500/30';
      case 'CONTRACT_VIOLATION':
      case 'REQUEST_VALIDATION_DEFECT':
        return 'bg-purple-500/10 text-purple-400 border-purple-500/30';
      default:
        return 'bg-indigo-500/10 text-indigo-400 border-indigo-500/30';
    }
  };

  const getStatusBadge = (st: string) => {
    switch (st) {
      case 'FIXED':
      case 'VERIFIED':
      case 'RESOLVED_LOCAL':
        return 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30';
      case 'PR_OPEN':
      case 'AUTO_REPAIR_PROPOSED':
        return 'bg-sky-500/15 text-sky-400 border-sky-500/30';
      case 'UNDER_INVESTIGATION':
      case 'FIX_IN_PROGRESS':
        return 'bg-amber-500/15 text-amber-400 border-amber-500/30';
      default:
        return 'bg-rose-500/15 text-rose-400 border-rose-500/30';
    }
  };

  const getRoleIcon = (role: string) => {
    switch (role) {
      case 'TESTER':
        return <FlaskConical className="w-3 h-3 text-emerald-400" />;
      case 'DEVELOPER':
        return <Code2 className="w-3 h-3 text-sky-400" />;
      case 'ADMIN':
        return <Shield className="w-3 h-3 text-purple-400" />;
      default:
        return <Eye className="w-3 h-3 text-amber-400" />;
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-slate-950/80 backdrop-blur-md animate-fadeIn">
      <div className="w-full max-w-4xl max-h-[90vh] bg-slate-900 border border-slate-800 rounded-2xl shadow-2xl flex flex-col overflow-hidden">
        {/* Modal Header */}
        <div className="p-5 border-b border-slate-800 flex items-center justify-between bg-slate-900/90">
          <div className="flex items-center gap-3">
            <div className="p-2.5 rounded-xl bg-indigo-600/20 border border-indigo-500/30 text-indigo-400">
              <ShieldAlert className="w-6 h-6" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h2 className="text-lg font-bold text-white">Root-Cause Diagnostic Inspector</h2>
                <span className={`text-xs font-semibold px-2.5 py-0.5 rounded-full border ${getCategoryColor(diagnosticData.category)}`}>
                  {diagnosticData.category}
                </span>
                <span className={`text-xs font-bold px-2.5 py-0.5 rounded-full border uppercase ${getStatusBadge(currentStatus)}`}>
                  {currentStatus.replace(/_/g, ' ')}
                </span>
              </div>
              <p className="text-xs text-slate-400 font-mono">Analysis ID: {defectId}</p>
            </div>
          </div>
          <button
            onClick={onClose}
            className="p-2 rounded-xl text-slate-400 hover:text-white hover:bg-slate-800 transition-colors"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Modal Body */}
        <div className="flex-1 overflow-y-auto p-6 space-y-6">
          {/* Multi-Metric Confidence Dashboard */}
          <div className="grid grid-cols-3 gap-4">
            <div className="p-3.5 rounded-xl bg-slate-950/50 border border-slate-800 space-y-1">
              <span className="text-[10px] uppercase tracking-wider font-bold text-slate-500">Classification Confidence</span>
              <div className="text-lg font-bold text-indigo-400 font-mono">
                {Math.round((diagnosticData.classification_confidence || 1.0) * 100)}%
              </div>
            </div>
            <div className="p-3.5 rounded-xl bg-slate-950/50 border border-slate-800 space-y-1">
              <span className="text-[10px] uppercase tracking-wider font-bold text-slate-500">Attribution Confidence</span>
              <div className="text-lg font-bold text-cyan-400 font-mono">
                {Math.round((diagnosticData.attribution_confidence || 1.0) * 100)}%
              </div>
            </div>
            <div className="p-3.5 rounded-xl bg-slate-950/50 border border-slate-800 space-y-1">
              <span className="text-[10px] uppercase tracking-wider font-bold text-slate-500">Root-Cause Confidence</span>
              <div className="text-lg font-bold text-emerald-400 font-mono">
                {Math.round((diagnosticData.root_cause_confidence || 0.0) * 100)}%
              </div>
            </div>
          </div>

          {/* Root-Cause Candidate Hypotheses */}
          <div className="space-y-3">
            <h3 className="text-xs font-bold text-slate-300 uppercase tracking-wider flex items-center gap-2">
              <Cpu className="w-4 h-4 text-emerald-400" />
              Root-Cause Hypotheses & Remediation
            </h3>
            {diagnosticData.root_cause_candidates && diagnosticData.root_cause_candidates.length > 0 ? (
              diagnosticData.root_cause_candidates.map((cand: any, idx: number) => (
                <div key={idx} className="p-4 rounded-xl bg-slate-950/80 border border-slate-800 space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="text-xs font-bold text-emerald-300 flex items-center gap-1.5">
                      <CheckCircle2 className="w-4 h-4 text-emerald-400" />
                      Candidate #{idx + 1}: {cand.reasoning_type}
                    </span>
                    <span className="text-xs font-mono font-bold text-emerald-400">
                      {Math.round((cand.confidence || 1.0) * 100)}% Confidence
                    </span>
                  </div>
                  <p className="text-xs text-slate-200">{cand.description}</p>
                  {cand.suggested_remediation && (
                    <div className="p-2.5 rounded-lg bg-indigo-950/30 border border-indigo-500/20 text-xs text-indigo-300">
                      <span className="font-semibold text-indigo-400">Suggested Remediation:</span> {cand.suggested_remediation}
                    </div>
                  )}
                </div>
              ))
            ) : (
              <div className="p-3 text-xs text-slate-400 bg-slate-950/40 rounded-xl border border-slate-800">
                Diagnostic root cause synthesis in progress or baseline application anomaly.
              </div>
            )}
          </div>

          {/* Fault Location Ranking */}
          <div className="space-y-3">
            <h3 className="text-xs font-bold text-slate-300 uppercase tracking-wider flex items-center gap-2">
              <FileText className="w-4 h-4 text-cyan-400" />
              Ranked Candidate Fault Locations (AST & PKG)
            </h3>
            {diagnosticData.fault_locations && diagnosticData.fault_locations.length > 0 ? (
              <div className="space-y-2">
                {diagnosticData.fault_locations.map((loc: any, idx: number) => (
                  <div key={idx} className="p-3 rounded-xl bg-slate-950/60 border border-slate-800 flex items-center justify-between text-xs font-mono">
                    <div className="space-y-0.5">
                      <div className="font-bold text-slate-200">
                        {loc.file_path}:{loc.line_number}
                        {loc.function_name && <span className="text-cyan-400 font-normal ml-2">in {loc.function_name}()</span>}
                      </div>
                      <div className="text-[11px] text-slate-400 flex items-center gap-2 font-sans">
                        <span>Reason: {loc.reason}</span>
                        {loc.pkg_node_id && <span className="text-indigo-400 bg-indigo-500/10 px-1.5 py-0.5 rounded text-[10px] font-mono border border-indigo-500/20">PKG Graph Node</span>}
                      </div>
                    </div>
                    <span className="text-xs font-bold text-cyan-400 font-mono">{Math.round((loc.confidence || 1.0) * 100)}%</span>
                  </div>
                ))}
              </div>
            ) : (
              <div className="p-3 text-xs text-slate-400 bg-slate-950/40 rounded-xl border border-slate-800">
                No external project source stack frames identified.
              </div>
            )}
          </div>

          {/* Structural Diff Viewer */}
          <JsonDiffViewer diffItems={diagnosticData.diff_items || []} />

          {/* ----------------------------------------------------------------- */}
          {/* AUTOMATED PROGRAM REPAIR (APR) PANEL                              */}
          {/* ----------------------------------------------------------------- */}
          <div className="p-5 rounded-2xl bg-slate-950/80 border border-slate-800 space-y-4">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <div className="p-1.5 rounded-lg bg-emerald-500/10 text-emerald-400 border border-emerald-500/20">
                  <Sparkles className="w-4 h-4" />
                </div>
                <div>
                  <h3 className="text-xs font-bold text-emerald-300 uppercase tracking-wider flex items-center gap-2">
                    Automated Program Repair (Gen 2 APR Engine)
                  </h3>
                  <p className="text-[11px] text-slate-400">
                    AST pinpointing, preconditioned deterministic mutators, and zero-regression gate.
                  </p>
                </div>
              </div>
              {candidates.length > 0 && (
                <span className="text-[11px] font-mono px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-400 border border-emerald-500/30">
                  {candidates.length} Candidate(s) Synthesized
                </span>
              )}
            </div>

            {repairError && (
              <div className="p-3 rounded-xl bg-rose-500/10 border border-rose-500/20 text-xs text-rose-400">
                {repairError}
              </div>
            )}

            {prResult && (
              <div className="p-4 rounded-xl bg-emerald-950/40 border border-emerald-500/30 space-y-2 font-mono text-xs">
                <div className="flex items-center justify-between text-emerald-400 font-bold">
                  <span className="flex items-center gap-1.5">
                    <CheckCircle2 className="w-4 h-4" />
                    Autonomous Patch Dispatched!
                  </span>
                  <span className="px-2 py-0.5 rounded bg-emerald-500/20 text-[10px] uppercase">
                    {prResult.pr_status}
                  </span>
                </div>
                <div className="text-slate-300 space-y-1 text-[11px]">
                  <div><span className="text-slate-500">Branch:</span> {prResult.branch_name}</div>
                  <div><span className="text-slate-500">Commit SHA:</span> {prResult.commit_sha}</div>
                  {prResult.github_pr_url && (
                    <div>
                      <span className="text-slate-500">GitHub PR:</span>{' '}
                      <a href={prResult.github_pr_url} target="_blank" rel="noreferrer" className="text-sky-400 underline">
                        #{prResult.github_pr_number}
                      </a>
                    </div>
                  )}
                </div>
              </div>
            )}

            {candidates.length === 0 ? (
              <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800/80 flex flex-col sm:flex-row items-center justify-between gap-4">
                <div className="text-xs text-slate-400 space-y-0.5">
                  <p className="font-semibold text-slate-200">No repair candidates generated yet.</p>
                  <p className="text-[11px]">Synthesize verified candidate patches to eliminate this defect autonomously.</p>
                </div>
                {!isViewer && (
                  <Button
                    variant="primary"
                    size="sm"
                    onClick={handleTriggerRepair}
                    isLoading={triggeringRepair}
                    leftIcon={<Sparkles className="w-3.5 h-3.5" />}
                  >
                    Synthesize Repair Candidate
                  </Button>
                )}
              </div>
            ) : (
              <div className="space-y-3">
                {candidates.map((cand, idx) => (
                  <div key={cand.id} className="p-4 rounded-xl bg-slate-900 border border-slate-800 space-y-3">
                    <div className="flex items-center justify-between">
                      <div className="flex items-center gap-2">
                        <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-indigo-500/20 text-indigo-300 font-mono border border-indigo-500/30">
                          Rank #{cand.candidate_rank || idx + 1}
                        </span>
                        <span className="text-xs font-bold text-slate-200 font-mono">
                          {cand.mutator_type}
                        </span>
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="text-xs font-mono font-bold text-emerald-400">
                          {typeof cand.ranking_score === 'number'
                            ? `${Math.round(cand.ranking_score * 100)}% Score`
                            : 'Not scored'}
                        </span>
                        <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-slate-800 text-slate-300 font-mono border border-slate-700">
                          {cand.verified === false ? 'Not verified' : cand.status}
                        </span>
                      </div>
                    </div>

                    <div className="text-xs text-slate-400 font-mono flex items-center gap-2">
                      <span>Target:</span>
                      <span className="text-sky-300 bg-slate-950 px-2 py-0.5 rounded border border-slate-800">
                        {cand.target_file}
                      </span>
                    </div>

                    {/* Backend-provided Verification Evidence (no fabricated passes) */}
                    {(() => {
                      const origin = (cand.defect_test_origin || diagnosticData?.defect_test_origin || '').toUpperCase();
                      const testKindLabel =
                        origin === 'GENERATED'
                          ? 'Passes the generated test'
                          : origin === 'USER'
                          ? 'Passes the user test'
                          : 'Passes the linked test';
                      const defectTestText =
                        cand.defect_test_passed === true
                          ? testKindLabel
                          : cand.defect_test_passed === false
                          ? 'Fails linked test'
                          : 'Not verified';
                      const sanityText =
                        cand.sanity_result === true
                          ? 'Sanity & Policy: VALID'
                          : cand.sanity_result === false
                          ? 'Sanity & Policy: REJECTED'
                          : 'Sanity & Policy: Not verified';
                      const regressionText =
                        typeof cand.regressions_count === 'number'
                          ? `${cand.regressions_count} Regression(s)`
                          : cand.plausible === false
                          ? 'Regressions: Failed'
                          : 'Not verified';

                      const badgeClass = (state: boolean | null | undefined, positiveIsGood = true) => {
                        if (state === null || state === undefined) {
                          return 'text-slate-400 border-slate-800/80';
                        }
                        const ok = positiveIsGood ? state : !state;
                        return ok
                          ? 'text-emerald-400 border-emerald-500/30'
                          : 'text-rose-400 border-rose-500/30';
                      };

                      return (
                        <div className="grid grid-cols-3 gap-2 text-[10px] font-mono">
                          <div className={`p-2 rounded-lg bg-slate-950/60 border flex items-center gap-1.5 ${badgeClass(cand.defect_test_passed)}`}>
                            {cand.defect_test_passed === true ? (
                              <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                            ) : (
                              <HelpCircle className="w-3.5 h-3.5 shrink-0" />
                            )}
                            <span>{defectTestText}</span>
                          </div>
                          <div className={`p-2 rounded-lg bg-slate-950/60 border flex items-center gap-1.5 ${badgeClass(cand.sanity_result)}`}>
                            {cand.sanity_result === true ? (
                              <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                            ) : (
                              <HelpCircle className="w-3.5 h-3.5 shrink-0" />
                            )}
                            <span>{sanityText}</span>
                          </div>
                          <div
                            className={`p-2 rounded-lg bg-slate-950/60 border flex items-center gap-1.5 ${
                              typeof cand.regressions_count === 'number'
                                ? cand.regressions_count === 0
                                  ? 'text-emerald-400 border-emerald-500/30'
                                  : 'text-rose-400 border-rose-500/30'
                                : 'text-slate-400 border-slate-800/80'
                            }`}
                          >
                            {typeof cand.regressions_count === 'number' && cand.regressions_count === 0 ? (
                              <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                            ) : (
                              <HelpCircle className="w-3.5 h-3.5 shrink-0" />
                            )}
                            <span>{regressionText}</span>
                          </div>
                        </div>
                      );
                    })()}

                    {/* Patch Diff Box */}
                    {cand.patch_diff && (
                      <div className="p-3 rounded-lg bg-slate-950 border border-slate-800 overflow-x-auto">
                        <pre className="text-[11px] font-mono leading-relaxed text-slate-300">
                          {cand.patch_diff.split('\n').map((line: string, lIdx: number) => {
                            let colorClass = 'text-slate-400';
                            if (line.startsWith('+') && !line.startsWith('+++')) colorClass = 'text-emerald-400 bg-emerald-500/10';
                            else if (line.startsWith('-') && !line.startsWith('---')) colorClass = 'text-rose-400 bg-rose-500/10';
                            else if (line.startsWith('@')) colorClass = 'text-cyan-400';
                            return <div key={lIdx} className={colorClass}>{line}</div>;
                          })}
                        </pre>
                      </div>
                    )}

                    {/* Action button */}
                    {!isViewer && cand.status !== 'PR_CREATED' && (
                      <div className="flex justify-end pt-1">
                        <Button
                          variant="primary"
                          size="sm"
                          onClick={() => handleAuthorizePR(cand.id)}
                          isLoading={authorizingCandidateId === cand.id}
                          leftIcon={<GitPullRequest className="w-3.5 h-3.5" />}
                        >
                          Authorize & Dispatch Pull Request
                        </Button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* ----------------------------------------------------------------- */}
          {/* TESTER & DEVELOPER COLLABORATION PANEL                            */}
          {/* ----------------------------------------------------------------- */}
          <div className="p-5 rounded-2xl bg-slate-950/80 border border-slate-800 space-y-4">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-bold text-indigo-300 uppercase tracking-wider flex items-center gap-2">
                <MessageSquare className="w-4 h-4 text-brand" />
                Tester & Developer Triage Collaboration ({comments.length})
              </h3>
              <span className="text-[11px] text-slate-400">
                Current Status:{' '}
                <strong className="text-white uppercase">{currentStatus.replace(/_/g, ' ')}</strong>
              </span>
            </div>

            {/* Conversation Log */}
            <div className="space-y-3 max-h-60 overflow-y-auto pr-1">
              {comments.length === 0 ? (
                <div className="p-4 rounded-xl bg-slate-900/60 border border-slate-800/80 text-center text-xs text-slate-500">
                  No collaboration messages yet. Tester and Developer can exchange reproduction steps, fix notes, and verification updates here.
                </div>
              ) : (
                comments.map((c) => (
                  <div key={c.id} className="p-3 rounded-xl bg-slate-900 border border-slate-800 space-y-1.5">
                    <div className="flex items-center justify-between text-xs">
                      <div className="flex items-center gap-2">
                        <span className="font-semibold text-slate-200">{c.user_name}</span>
                        <span className="px-2 py-0.5 rounded text-[10px] font-bold bg-slate-800 flex items-center gap-1 border border-slate-700">
                          {getRoleIcon(c.user_role)}
                          {c.user_role}
                        </span>
                      </div>
                      <span className="text-[10px] text-slate-500 font-mono">
                        {new Date(c.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                      </span>
                    </div>

                    {c.status_change && (
                      <div className="text-[11px] text-brand font-semibold flex items-center gap-1">
                        &bull; Changed status to {c.status_change.replace(/_/g, ' ')}
                      </div>
                    )}

                    <p className="text-xs text-slate-300 whitespace-pre-wrap">{c.message}</p>
                  </div>
                ))
              )}
            </div>

            {/* Post Note & Status Update Input */}
            {!isViewer ? (
              <form onSubmit={handlePostComment} className="space-y-3 pt-3 border-t border-slate-800">
                <textarea
                  value={commentText}
                  onChange={(e) => setCommentText(e.target.value)}
                  placeholder={
                    user?.role === 'TESTER'
                      ? 'Tester note: describe reproduction steps, edge-cases, or verification check...'
                      : user?.role === 'DEVELOPER'
                      ? 'Developer note: explain patch, link commit/PR, or request clarification...'
                      : 'Admin note: high-level coordination feedback...'
                  }
                  rows={2}
                  className="w-full bg-slate-900 border border-slate-700 rounded-xl p-3 text-xs text-slate-200 placeholder-slate-500 focus:outline-none focus:border-indigo-500 resize-none"
                  required
                />

                <div className="flex flex-col sm:flex-row items-center justify-between gap-3">
                  <div className="flex items-center gap-2 w-full sm:w-auto">
                    <span className="text-xs text-slate-400 shrink-0">Update Status:</span>
                    <select
                      value={statusChange}
                      onChange={(e) => setStatusChange(e.target.value)}
                      className="bg-slate-900 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-slate-200 focus:outline-none focus:border-indigo-500"
                    >
                      <option value="">(Keep current status)</option>
                      <option value="UNDER_INVESTIGATION">Under Investigation</option>
                      <option value="FIX_IN_PROGRESS">Fix In Progress</option>
                      <option value="FIXED">Fixed (Ready for Retest)</option>
                      <option value="VERIFIED">Verified (Resolved)</option>
                    </select>
                  </div>

                  <Button
                    variant="primary"
                    size="sm"
                    type="submit"
                    isLoading={submitting}
                    disabled={!commentText.trim()}
                    leftIcon={<Send className="w-3.5 h-3.5" />}
                  >
                    Post Triage Note
                  </Button>
                </div>
              </form>
            ) : (
              <div className="p-3 rounded-xl bg-slate-900/60 border border-slate-800 text-xs text-slate-500 italic text-center">
                Viewer accounts have read-only visibility into bug triage collaboration.
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
