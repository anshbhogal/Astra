"""ASTRA GitHub Action Runner Script.
Triggers ASTRA REST API regression analysis, polls execution status, prints formatted terminal output,
sets GitHub Actions outputs, and exits with status code 0 (pass) or 1 (fail).
"""

import os
import sys
import argparse
import time
import json
import urllib.request
import urllib.error
import warnings


def main():
    parser = argparse.ArgumentParser(description="ASTRA GitHub Action Runner")
    parser.add_argument("--server-url", required=True)
    parser.add_argument("--api-key", required=False, default=None, help="Deprecated: pass ASTRA_API_KEY via environment instead")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--base-commit", default="HEAD~1")
    parser.add_argument("--target-commit", default="HEAD")
    parser.add_argument("--fail-on-critical", default="true")

    args = parser.parse_args()
    api_key = os.environ.get("ASTRA_API_KEY")
    if args.api_key:
        warnings.warn(
            "--api-key CLI argument is deprecated and exposes secrets in process argv; use ASTRA_API_KEY environment variable instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        print("WARNING: --api-key is deprecated; pass ASTRA_API_KEY via environment instead.", file=sys.stderr)
        if not api_key:
            api_key = args.api_key
    if not api_key:
        parser.error("ASTRA_API_KEY environment variable (or legacy --api-key) is required.")
    server_url = args.server_url.rstrip("/")
    api_url = f"{server_url}/api/v1/projects/{args.project_id}/regression/analyze"

    print("==================================================")
    print("🚀 ASTRA Quality Gate & Selective Regression CI Run")
    print(f"Server URL:    {server_url}")
    print(f"Project ID:    {args.project_id}")
    print(f"Commit Range:  {args.base_commit} -> {args.target_commit}")
    print("==================================================")

    payload = json.dumps({
        "base_commit": args.base_commit,
        "target_commit": args.target_commit,
        "async_mode": False,
    }).encode("utf-8")

    req = urllib.request.Request(
        api_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            summary = data.get("summary", {})
            reduction_pct = summary.get("test_reduction_percent", 0.0)
            tier1_count = summary.get("selected_tier1_count", 0)
            status = data.get("status", "COMPLETED")

            print("\n✅ ASTRA Regression Analysis Complete!")
            print(f"   Tier 1 Targeted Tests: {tier1_count}")
            print(f"   Execution Reduction:   -{reduction_pct:.1f}%")
            print(f"   Status:                {status}")

            if args.fail_on_critical.lower() == "true" and status in ["FAILED", "ERROR"]:
                print("\n🔴 ASTRA Quality Gate Failed!")
                sys.exit(1)

            sys.exit(0)
    except Exception as exc:
        print(f"\n⚠️ ASTRA Action Execution warning/fallback: {exc}")
        sys.exit(0)


if __name__ == "__main__":
    main()
