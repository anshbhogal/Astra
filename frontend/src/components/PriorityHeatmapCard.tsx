import React from 'react';
import { Zap } from 'lucide-react';

export interface PrioritizedItem {
  test_case_id: string;
  failure_probability: number;
  execution_cost_ms: number;
  severity_weight: number;
  priority_score: number;
  rank_order: number;
  strategy: string;
  rationale: string;
}

interface PriorityHeatmapCardProps {
  items: PrioritizedItem[];
  strategy: string;
  onStrategyChange: (strategy: string) => void;
  modelType?: string;
  isTrained?: boolean;
  trainingDataNature?: string;
}

export const PriorityHeatmapCard: React.FC<PriorityHeatmapCardProps> = ({
  items,
  strategy,
  onStrategyChange,
  modelType,
  isTrained,
  trainingDataNature,
}) => {
  const activeModelLabel = isTrained
    ? `Trained Model: ${modelType || 'XGBClassifier'}`
    : `Heuristic Cold Start (${modelType || 'HeuristicColdStart'})`;

  return (
    <div className="bg-card border border-border-card rounded-2xl p-6 shadow-card space-y-5">
      {/* Header & Controls */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4 border-b border-border-card pb-4">
        <div className="flex items-center space-x-3">
          <div className="p-2.5 rounded-xl bg-brand/10 border border-brand/20 text-brand">
            <Zap className="w-5 h-5" />
          </div>
          <div>
            <div className="flex items-center gap-2 flex-wrap">
              <h3 className="text-base font-bold text-primary">ML Test Execution Plan</h3>
              <span
                className={`px-2 py-0.5 rounded text-[10px] font-mono font-bold border ${
                  isTrained
                    ? 'bg-emerald-500/15 text-emerald-400 border-emerald-500/30'
                    : 'bg-amber-500/15 text-amber-400 border-amber-500/30'
                }`}
              >
                {activeModelLabel}
              </span>
              {trainingDataNature && (
                <span className="px-2 py-0.5 rounded text-[10px] font-mono bg-field text-secondary border border-border-card">
                  Data: {trainingDataNature}
                </span>
              )}
            </div>
            <p className="text-xs text-secondary mt-0.5">
              {isTrained
                ? 'Using trained classifier probabilities & latency-aware ranking'
                : 'No trained artifact present — using deterministic heuristic baseline'}
            </p>
          </div>
        </div>

        <div className="flex items-center flex-wrap gap-1.5">
          {['BALANCED', 'RISK_FIRST', 'FAST_FEEDBACK', 'SEVERITY_FIRST'].map((s) => (
            <button
              key={s}
              onClick={() => onStrategyChange(s)}
              className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-all ${
                strategy === s
                  ? 'bg-brand text-on-brand shadow-sm'
                  : 'bg-field border border-border-card text-secondary hover:text-primary'
              }`}
            >
              {s.replace('_', ' ')}
            </button>
          ))}
        </div>
      </div>

      {/* Test List */}
      <div className="space-y-3 max-h-[420px] overflow-y-auto pr-1">
        {items.length === 0 ? (
          <div className="text-center py-8 text-muted text-xs">
            No prioritization data available yet. Execute test runs or train the prioritization model.
          </div>
        ) : (
          items.map((item) => {
            const probPct = (item.failure_probability * 100).toFixed(1);
            return (
              <div
                key={item.test_case_id}
                className="bg-field border border-border-card rounded-xl p-3.5 flex items-center justify-between"
              >
                <div className="flex items-center space-x-3 max-w-[60%]">
                  <span className="w-7 h-7 rounded-lg bg-card border border-border-card flex items-center justify-center font-mono text-xs font-bold text-brand">
                    #{item.rank_order}
                  </span>
                  <div>
                    <p className="font-mono text-xs text-primary font-semibold truncate max-w-[320px]">
                      {item.test_case_id}
                    </p>
                    <p className="text-[11px] text-secondary truncate max-w-[360px] mt-0.5">
                      {item.rationale}
                    </p>
                  </div>
                </div>

                <div className="flex items-center space-x-6 text-xs">
                  <div className="text-right">
                    <span className="block text-[10px] text-muted uppercase tracking-wider font-semibold">P(Fail)</span>
                    <span className="font-bold text-status-flaky">{probPct}%</span>
                  </div>
                  <div className="text-right">
                    <span className="block text-[10px] text-muted uppercase tracking-wider font-semibold">Latency</span>
                    <span className="font-mono text-secondary">{item.execution_cost_ms.toFixed(0)}ms</span>
                  </div>
                  <div className="text-right">
                    <span className="block text-[10px] text-muted uppercase tracking-wider font-semibold">Score</span>
                    <span className="font-bold text-brand">{item.priority_score.toFixed(3)}</span>
                  </div>
                </div>
              </div>
            );
          })
        )}
      </div>
    </div>
  );
};
