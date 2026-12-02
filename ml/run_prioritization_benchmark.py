"""
ASTRA Phase P2: AI/ML Test Prioritization Benchmark Runner.
Executes the multi-cycle chronological simulation and empirical comparison across:
1. Random Prioritization (10 fixed seeds)
2. Heuristic Risk-First Baseline
3. ASTRA XGBoost Prioritizer
"""

import json
import os
import sys

# Ensure repo root and submodules are in sys.path
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from ml.prioritization.benchmark_simulator import BenchmarkSimulator
from ml.prioritization.evaluator import PrioritizationEvaluator


def main():
    print("=" * 80)
    print("ASTRA P2: AI/ML TEST PRIORITIZATION BENCHMARK & APFD EVALUATION")
    print("=" * 80)
    print("Initializing Benchmark Simulator (4 Microservices, 50 Injected Bugs, 100 Tests)...")

    sim = BenchmarkSimulator(seed=42)
    output_dir = os.path.join(BASE_DIR, "ml", "benchmark_data", "v2_validated")
    model_dir = os.path.join(BASE_DIR, "ml", "models", "v2_validated")
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(model_dir, exist_ok=True)

    print(f"Generating 50 sequential execution cycles simulating software repository commits...")
    json_path, csv_path, metadata = sim.export_dataset(output_dir=output_dir, total_cycles=50)

    with open(json_path, "r", encoding="utf-8") as f:
        history = json.load(f)

    test_fault_map = metadata["test_to_fault_coverage"]

    print(f"Generated {len(history)} test execution records across 50 cycles.")
    print(f"Dataset split: Cycles 1-30 (Training: {len([r for r in history if r['cycle_id'] <= 30])} rows), "
          f"Cycles 31-40 (Validation: {len([r for r in history if 31 <= r['cycle_id'] <= 40])} rows), "
          f"Cycles 41-50 (Testing: {len([r for r in history if 41 <= r['cycle_id'] <= 50])} rows).")
    print("-" * 80)
    print("Running Chronological Multi-Cycle Prioritization Evaluation...")

    summary = PrioritizationEvaluator.run_multicycle_experiment(
        history_records=history,
        test_fault_map=test_fault_map,
        train_cycles=(1, 30),
        val_cycles=(31, 40),
        test_cycles=(41, 50),
        random_seeds=[42, 101, 202, 303, 404, 505, 606, 707, 808, 909],
        model_dir=model_dir,
        output_dir=output_dir,
    )

    print("\n" + "=" * 80)
    print("EMPIRICAL BENCHMARK EVALUATION RESULTS (TEST PERIOD: CYCLES 41-50)")
    print("=" * 80)
    print(f"Total Evaluated Test Cycles: {summary['evaluated_cycles_count']}")
    print(f"ML Model Algorithm:          {summary['model_algorithm']}")
    print(f"Training Feature Samples:    {summary['training_samples_count']}")
    print("-" * 80)
    print("1. AVERAGE PERCENTAGE OF FAULTS DETECTED (APFD):")
    print(f"   • Random Baseline (10 seeds):    {summary['apfd_random_mean']:.4f} ± {summary['apfd_random_std']:.4f}")
    print(f"   • Deterministic Heuristic:       {summary['apfd_heuristic_mean']:.4f} ± {summary['apfd_heuristic_std']:.4f}")
    print(f"   • ASTRA XGBoost Prioritizer:     {summary['apfd_xgboost_mean']:.4f} ± {summary['apfd_xgboost_std']:.4f}")
    print(f"   ─────────────────────────────────────────────────────────────────")
    print(f"   • XGBoost vs Random Gain:        +{summary['apfd_gain_over_random']*100:.2f}% APFD")
    print(f"   • XGBoost vs Heuristic Gain:     +{summary['apfd_gain_over_heuristic']*100:.2f}% APFD")

    print("\n2. NDCG@10 RANKING QUALITY:")
    print(f"   • Deterministic Heuristic:       {summary['ndcg10_heuristic_mean']:.4f} ± {summary['ndcg10_heuristic_std']:.4f}")
    print(f"   • ASTRA XGBoost Prioritizer:     {summary['ndcg10_xgboost_mean']:.4f} ± {summary['ndcg10_xgboost_std']:.4f}")

    print("\n3. EXECUTION COST TO 100% FAULT DETECTION:")
    print(f"   • Random Baseline:               {summary['cost_ms_to_all_faults_random']:.1f} ms")
    print(f"   • Deterministic Heuristic:       {summary['cost_ms_to_all_faults_heuristic']:.1f} ms")
    print(f"   • ASTRA XGBoost Prioritizer:     {summary['cost_ms_to_all_faults_xgboost']:.1f} ms")
    print(f"   • Time Saved vs Random:          {summary['time_saved_vs_random_pct']:.1f}%")
    print(f"   • Time Saved vs Heuristic:       {summary['time_saved_vs_heuristic_pct']:.1f}%")

    print("\n4. FAULT DETECTION UNDER CONSTRAINED TIME BUDGETS:")
    print(f"   • At 25% Time Budget: XGBoost={summary['faults_detected_at_25pct_budget']['xgboost']}% | "
          f"Heuristic={summary['faults_detected_at_25pct_budget']['heuristic']}% | "
          f"Random={summary['faults_detected_at_25pct_budget']['random']}%")
    print(f"   • At 50% Time Budget: XGBoost={summary['faults_detected_at_50pct_budget']['xgboost']}% | "
          f"Heuristic={summary['faults_detected_at_50pct_budget']['heuristic']}% | "
          f"Random={summary['faults_detected_at_50pct_budget']['random']}%")

    print("\n5. PER-SERVICE APFD BREAKDOWN:")
    for srv, srv_data in summary["per_service_apfd"].items():
        print(f"   • {srv.capitalize():<12}: XGBoost={srv_data['xgboost_mean']:.4f} | "
              f"Heuristic={srv_data['heuristic_mean']:.4f} | Random={srv_data['random_mean']:.4f}")

    print("\n6. XGBOOST FEATURE IMPORTANCES:")
    for feat, imp in summary["model_feature_importances"].items():
        print(f"   • {feat:<30}: {imp:.4f}")

    print("\n7. VALIDATION-TUNED MODEL SELECTION (CYCLES 31-40):")
    best_cfg = summary.get("selected_model_config", {})
    print(f"   • Winning Config ID:             {best_cfg.get('config_id')}")
    print(f"   • Description:                   {best_cfg.get('description')}")
    print(f"   • Mean Validation APFD:          {best_cfg.get('mean_validation_apfd'):.4f} ± {best_cfg.get('std_validation_apfd'):.4f}")
    print(f"   • Active Feature Columns:        {best_cfg.get('feature_columns')}")

    print("\n8. STATISTICAL SIGNIFICANCE TESTS (CYCLES 41-50):")
    sig_tests = summary.get("statistical_significance_tests", {})
    xgb_v_heur = sig_tests.get("xgboost_vs_heuristic", {})
    xgb_v_rnd = sig_tests.get("xgboost_vs_random", {})
    print(f"   • XGBoost vs Heuristic:")
    print(f"     - Paired t-test:   t = {xgb_v_heur.get('paired_t_statistic')}, p = {xgb_v_heur.get('paired_t_p_value')}")
    print(f"     - Wilcoxon Signed: W = {xgb_v_heur.get('wilcoxon_statistic')}, p = {xgb_v_heur.get('wilcoxon_p_value')}")
    print(f"     - Cohen's d:       d = {xgb_v_heur.get('cohens_d_effect_size')}")
    print(f"     - Stat. Sig (α=0.05): {xgb_v_heur.get('statistically_significant_alpha_005')}")
    print(f"   • XGBoost vs Random:")
    print(f"     - Paired t-test:   t = {xgb_v_rnd.get('paired_t_statistic')}, p = {xgb_v_rnd.get('paired_t_p_value')}")
    print(f"     - Wilcoxon Signed: W = {xgb_v_rnd.get('wilcoxon_statistic')}, p = {xgb_v_rnd.get('wilcoxon_p_value')}")
    print(f"     - Cohen's d:       d = {xgb_v_rnd.get('cohens_d_effect_size')}")
    print(f"     - Stat. Sig (α=0.05): {xgb_v_rnd.get('statistically_significant_alpha_005')}")

    print("=" * 80)
    print(f"Artifacts successfully written to: {output_dir}")
    print(f"  - Summary JSON:       evaluation_results.json")
    print(f"  - Cycle-by-Cycle CSV: cycle_comparison.csv")
    print(f"  - Validation CSV:     validation_tuning_results.csv")
    print(f"  - Benchmark History:  multicycle_execution_history.csv")
    print(f"  - Dataset Metadata:   benchmark_metadata.json")
    print(f"  - SVG Visualization:  prioritization_evaluation_results.svg")
    print("=" * 80)


if __name__ == "__main__":
    main()
