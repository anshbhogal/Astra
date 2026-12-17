import React, { useState, useEffect } from 'react';
import {
  FlaskConical,
  Play,
  RotateCcw,
  CheckCircle2,
  AlertTriangle,
  Award,
  Layers,
  Cpu,
  Shield,
  Loader2,
  Terminal,
} from 'lucide-react';
import { api } from '../services/api';
import { BenchmarkMatrixTable, AblationRow } from '../components/BenchmarkMatrixTable';
import { BenchmarkBugGrid, GroundTruthBugItem } from '../components/BenchmarkBugGrid';

export const BenchmarkEvaluationPage: React.FC = () => {
  const [bugs, setBugs] = useState<GroundTruthBugItem[]>([]);
  const [matrixRows, setMatrixRows] = useState<AblationRow[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [evaluating, setEvaluating] = useState<boolean>(false);
  const [evaluationStatus, setEvaluationStatus] = useState<string | null>(null);

  // Evaluation Form Options
  const [selectedModes, setSelectedModes] = useState<string[]>(['MODE_0', 'MODE_A', 'MODE_B', 'MODE_C', 'MODE_D']);
  const [profile, setProfile] = useState<string>('IN_PROCESS_DETERMINISTIC');
  const [trials, setTrials] = useState<number>(3);

  useEffect(() => {
    fetchBenchmarkCatalog();
    fetchAblationMatrix();
  }, []);

  const fetchBenchmarkCatalog = async () => {
    setLoading(true);
    try {
      const res = await api.get('/benchmarks/bugs');
      const catalogBugs = res.data.bugs || [];
      const controls = res.data.negative_controls || [];

      // Format controls as items for grid display
      const formattedControls: GroundTruthBugItem[] = controls.map((c: any) => ({
        bug_id: c.control_id,
        service: c.service,
        endpoint: c.endpoint,
        http_method: c.http_method,
        category: 'CLEAN_NEGATIVE_CONTROL',
        description: c.expected_invariant,
        expected_status: c.expected_status,
        buggy_status: c.expected_status,
        trigger_condition: 'Clean negative control invocation verifying zero false positives.',
        is_control: true,
      }));

      setBugs([...catalogBugs, ...formattedControls]);
    } catch (err) {
      console.error('Failed to load benchmark bug catalog', err);
    } finally {
      setLoading(false);
    }
  };

  const fetchAblationMatrix = async () => {
    try {
      const res = await api.get('/benchmarks/runs/matrix');
      const matrix = res.data.matrix || [];
      setMatrixRows(matrix);
    } catch (err) {
      console.error('Failed to fetch ablation comparison matrix', err);
      setMatrixRows([]);
    }
  };

  const handleLaunchEvaluation = async () => {
    setEvaluating(true);
    setEvaluationStatus('Initializing isolated benchmark microservice sandboxes...');
    try {
      for (const mode of selectedModes) {
        setEvaluationStatus(`Executing ablation trial for ${mode} (${trials} trials)...`);
        await api.post('/benchmarks/runs', {
          mode,
          execution_profile: profile,
          trials_count: trials,
        });
      }
      setEvaluationStatus('Ablation study complete! Refreshing comparison matrix...');
      await fetchAblationMatrix();
      setEvaluationStatus('All ablation modes completed and persisted to PostgreSQL.');
    } catch (err: any) {
      setEvaluationStatus(`Evaluation failed: ${err.response?.data?.detail || err.message}`);
    } finally {
      setEvaluating(false);
    }
  };

  const toggleMode = (mode: string) => {
    if (selectedModes.includes(mode)) {
      if (selectedModes.length > 1) {
        setSelectedModes(selectedModes.filter((m) => m !== mode));
      }
    } else {
      setSelectedModes([...selectedModes, mode]);
    }
  };

  return (
    <div className="space-y-6 pb-12">
      {/* Hero Header */}
      <div className="bg-card rounded-2xl p-6 border border-border-card shadow-card flex flex-col md:flex-row items-start md:items-center justify-between gap-4">
        <div>
          <div className="flex items-center gap-2 text-xs text-brand font-semibold uppercase tracking-wider mb-1">
            <FlaskConical className="w-4 h-4" /> Empirical Validation Suite & Research Benchmark
          </div>
          <h1 className="text-2xl font-bold text-primary tracking-tight">
            Scientific Benchmark & Ablation Evaluation
          </h1>
          <p className="text-xs text-secondary mt-0.5 max-w-2xl leading-relaxed">
            Multi-modal empirical validation against 50 real architectural defects across 4 microservices
            and 100 clean negative controls under zero-LLM deterministic test harnesses.
          </p>
        </div>

        <div className="flex items-center gap-3 flex-wrap">
          <span className="px-3 py-1 rounded-xl bg-amber-500/15 border border-amber-500/30 text-amber-400 font-mono text-xs font-bold uppercase tracking-wider">
            Simulated Harness Data
          </span>
          <span className="px-3.5 py-1.5 rounded-xl bg-field border border-border-card text-secondary font-mono text-xs">
            Ground Truth: <span className="text-status-passed font-bold">50 Bugs</span> + <span className="text-secondaryAccent font-bold">100 Controls</span>
          </span>
        </div>
      </div>

      {/* Ablation Study Trial Launcher Card */}
      <div className="bg-card rounded-2xl border border-border-card p-6 space-y-5 shadow-card">
        <div className="flex items-center justify-between border-b border-border-card pb-4">
          <div className="flex items-center gap-3">
            <div className="w-9 h-9 rounded-xl bg-brand/10 text-brand border border-brand/20 flex items-center justify-center">
              <Play className="w-4 h-4 fill-current ml-0.5" />
            </div>
            <div>
              <h3 className="text-base font-bold text-primary">Execute Automated Ablation Trial</h3>
              <p className="text-xs text-secondary">
                Trigger repeated test trials and calculate statistical metrics without predefined outcomes
              </p>
            </div>
          </div>

          <button
            onClick={handleLaunchEvaluation}
            disabled={evaluating}
            className="px-5 py-2.5 rounded-xl bg-brand hover:bg-brand-hover text-on-brand text-xs font-semibold transition-all shadow-sm flex items-center gap-2 shrink-0 disabled:opacity-50"
          >
            {evaluating ? <Loader2 className="w-4 h-4 animate-spin" /> : <Play className="w-4 h-4 fill-current" />}
            {evaluating ? 'Executing Trials...' : 'Run Ablation Study'}
          </button>
        </div>

        {/* Options Grid */}
        <div className="grid grid-cols-1 md:grid-cols-3 gap-5">
          {/* Option 1: Operational Modes */}
          <div className="space-y-2">
            <label className="text-xs font-semibold text-secondary uppercase tracking-wider block">
              Operational Modes Included
            </label>
            <div className="flex flex-wrap gap-1.5">
              {['MODE_0', 'MODE_A', 'MODE_B', 'MODE_C', 'MODE_D'].map((m) => (
                <button
                  key={m}
                  onClick={() => toggleMode(m)}
                  className={`px-2.5 py-1 rounded-lg text-xs font-mono font-bold transition-all ${
                    selectedModes.includes(m)
                      ? 'bg-brand text-on-brand shadow-sm'
                      : 'bg-field border border-border-card text-secondary hover:text-primary'
                  }`}
                >
                  {m}
                </button>
              ))}
            </div>
          </div>

          {/* Option 2: Execution Profile */}
          <div className="space-y-2">
            <label className="text-xs font-semibold text-secondary uppercase tracking-wider block">
              Execution Profile
            </label>
            <select
              value={profile}
              onChange={(e) => setProfile(e.target.value)}
              className="w-full bg-field border border-border-field rounded-xl px-3 py-2 text-xs text-primary focus:outline-none focus:ring-2 focus:ring-brand font-mono"
            >
              <option value="IN_PROCESS_DETERMINISTIC" className="bg-card text-primary">IN_PROCESS_DETERMINISTIC (SQLite Memory)</option>
              <option value="CONCURRENT_TRANSACTIONAL" className="bg-card text-primary">CONCURRENT_TRANSACTIONAL (PostgreSQL + Async)</option>
            </select>
          </div>

          {/* Option 3: Trials Count */}
          <div className="space-y-2">
            <label className="text-xs font-semibold text-secondary uppercase tracking-wider block">
              Trial Repetitions (Bootstrap Sample)
            </label>
            <div className="flex items-center gap-3">
              <input
                type="range"
                min="1"
                max="10"
                value={trials}
                onChange={(e) => setTrials(parseInt(e.target.value))}
                className="w-full accent-[var(--brand)] cursor-pointer"
              />
              <span className="font-mono text-sm font-bold text-primary bg-field border border-border-card px-3 py-1 rounded-lg shrink-0">
                {trials}x
              </span>
            </div>
          </div>
        </div>

        {/* Live Execution Feedback Status Banner */}
        {evaluationStatus && (
          <div className="p-3 bg-field border border-brand/30 rounded-xl flex items-center gap-3 text-xs font-mono text-brand">
            <Terminal className="w-4 h-4 shrink-0 text-brand" />
            <span>{evaluationStatus}</span>
          </div>
        )}
      </div>

      {/* Comparison Matrix Table */}
      <BenchmarkMatrixTable rows={matrixRows} />

      {/* Bug Traceability Grid */}
      <BenchmarkBugGrid
        bugs={bugs}
        detectedBugIds={[]}
      />
    </div>
  );
};
