#!/bin/bash
# Double-click to start QTM live on this Mac. The drawings never leave the computer:
# the app runs at http://127.0.0.1:8765 and opens in your browser.
# Put the PDF drawing sets in ~/QTM/drawings. Your answers are kept in ~/QTM/work.
cd "$(dirname "$0")/.." || exit 1
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if [ ! -x .venv/bin/qtm ]; then
  echo "First start: setting QTM up. This takes a few minutes, once."
  if ! command -v uv >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh || { echo "Could not install the Python tool (uv). Check the internet connection and try again."; read -r; exit 1; }
    export PATH="$HOME/.local/bin:$PATH"
  fi
  uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e '.[learn]' \
    || { echo "Setup failed. Send a screenshot of this window to Claude."; read -r; exit 1; }
fi
mkdir -p "$HOME/QTM/drawings" "$HOME/QTM/work"
if ! ls "$HOME/QTM/drawings"/*.pdf >/dev/null 2>&1; then
  echo "Put the PDF drawing sets in the QTM/drawings folder in your home folder, then start QTM again."
  open "$HOME/QTM/drawings"
  read -r; exit 0
fi
echo "Starting QTM. Keep this window open while you work; close it to stop QTM."
.venv/bin/qtm --db "$HOME/QTM/qtm.sqlite" app --drawings "$HOME/QTM/drawings" --work "$HOME/QTM/work"
