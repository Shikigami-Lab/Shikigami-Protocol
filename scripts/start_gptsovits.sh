#!/usr/bin/env bash
# GPT-SoVITS API Quick Launcher (Linux / macOS)
# Shikigami Protocol

set -euo pipefail

echo "============================================================"
echo " GPT-SoVITS API Quick Launcher"
echo " Shikigami Protocol"
echo "============================================================"
echo

# 1) Resolve GPT-SoVITS directory (set via UI as GPTSOVITS_DIR)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -n "${GPTSOVITS_DIR:-}" ]]; then
  TOOLS_DIR="$GPTSOVITS_DIR"
else
  TOOLS_DIR="$SCRIPT_DIR/../tools/GPT-SoVITS"
fi

if [[ ! -f "$TOOLS_DIR/api_v2.py" ]]; then
  echo "[ERROR] Could not find api_v2.py in: $TOOLS_DIR"
  echo "        Please configure the GPT-SoVITS directory in Shikigami settings."
  echo
  exit 1
fi

echo "[INFO] Using GPT-SoVITS directory: $TOOLS_DIR"
echo

# 2) Choose Python interpreter
PYTHON_CMD="python3"
if [[ -x "$TOOLS_DIR/runtime/python" ]]; then
  PYTHON_CMD="$TOOLS_DIR/runtime/python"
fi

echo "[INFO] Using Python: $PYTHON_CMD"
echo

# 3) Ensure required Python packages
if ! "$PYTHON_CMD" -c "import soundfile" >/dev/null 2>&1; then
  echo "[INFO] Python package 'soundfile' is missing."
  echo "[INFO] Installing: soundfile"
  "$PYTHON_CMD" -m pip install soundfile
fi

echo
echo "[INFO] Launching GPT-SoVITS API v2 ..."
echo "       Dir : $TOOLS_DIR"
echo "       Note: keep this terminal open while using gpt_sovits TTS."
echo

cd "$TOOLS_DIR"
exec "$PYTHON_CMD" api_v2.py -a 127.0.0.1 -p "${GPTSOVITS_PORT:-9880}"
