#!/usr/bin/env bash
set -euo pipefail

# Run the self-contained sd_crc_16 specification with the RTL planner.
# Usage: bash scripts/run_crc16_example.sh [--plan|--generate]
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

case "${1:---generate}" in
  --plan|--generate) stop_flag="${1:---generate}" ;;
  *) echo "Usage: bash scripts/run_crc16_example.sh [--plan|--generate]" >&2; exit 2 ;;
esac
if (( $# > 1 )); then
  echo "Usage: bash scripts/run_crc16_example.sh [--plan|--generate]" >&2
  exit 2
fi

python_bin="$PROJECT_ROOT/.venv-rtl/bin/python"
config="$PROJECT_ROOT/configs/rtl-walkthrough.yaml"
spec="$PROJECT_ROOT/rtl_dataset_module/sdc/sd_crc_16.md"
case_root="$PROJECT_ROOT/rtl_outputs/sd_crc_16"

if [[ ! -x "$python_bin" ]]; then
  echo "Python environment not found: $python_bin" >&2
  exit 1
fi
if [[ ! -f "$config" || ! -f "$spec" ]]; then
  echo "Missing configuration or specification: $config / $spec" >&2
  exit 1
fi
if [[ -z "${DEEPSEEK_API_KEY:-}" ]]; then
  echo "Set DEEPSEEK_API_KEY in this terminal before running the example." >&2
  exit 1
fi
if [[ -x /opt/homebrew/bin/verilator ]]; then
  export PATH="/opt/homebrew/bin:$PATH"
fi
if [[ "$stop_flag" == --generate ]] && ! command -v verilator >/dev/null 2>&1; then
  echo "Verilator is required for module syntax checks; install it and retry." >&2
  exit 1
fi

echo "Spec: $spec"
echo "Output: $case_root"
echo "Target: $stop_flag (model API calls may incur charges)"
exec "$python_bin" main.py \
  --config "$config" \
  --checkpoint "$case_root/plan/state/kg" \
  --repo "$case_root" \
  --phase rtl_planner \
  --rtl-spec "$spec" \
  --resume \
  "$stop_flag"
