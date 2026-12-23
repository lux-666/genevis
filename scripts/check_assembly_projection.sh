#!/usr/bin/env bash
# Scoped simplification gate; run in the activated development environment.
set -euo pipefail
cd "$(dirname "$0")/.."
npx --yes jscpd@5.0.16 app/knowledge app/entrypoints/plan_methods.py \
  app/execution/{method_preflight,run_readiness,env_dispatch}.py \
  app/domains/assembly/{selection,inputs}.py \
  app/stages/{base,assembly/nodes,assembly_review/method_application/support}.py \
  app/stages/{read_resolution,sequences,finishing/observations}.py \
  app/stages/assembly_review/{notebook,statistics}.py \
  app/storage/{artifacts,audit,paths}.py \
  app/stages/genome_survey/{expert,nodes}.py \
  --min-tokens 70 --format python --threshold 0 --reporters consoleFull --silent
if [[ "${1:-}" == "--clones-only" ]]; then exit 0; fi
python -m pytest -q tests/test_assembly_case_consumption.py tests/test_assembly_method_recovery.py tests/test_assembly_parameter_prompts.py tests/test_documentation_contracts.py
