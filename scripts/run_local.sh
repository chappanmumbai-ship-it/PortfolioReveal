#!/bin/zsh
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="/opt/homebrew/opt/postgresql@16/bin:$PATH"
export STATEMENT_DIR="${STATEMENT_DIR:-$PWD/data/statements}"
export HOLDINGS_DATABASE_URL="${HOLDINGS_DATABASE_URL:-postgresql://localhost/aavishkar_holdings}"
export ANALYTICS_DATABASE_URL="${ANALYTICS_DATABASE_URL:-postgresql://localhost/aavishkar_analytics}"
export PYTHONPATH="$PWD"
mkdir -p .local data/statements
if [[ ! -x .local/ocr_image && -x /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc ]]; then
  SDKROOT=/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk \
    /Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc \
    -sdk /Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk \
    -O -o .local/ocr_image scripts/ocr_image.swift
fi
if [[ ! -f .local/session_secret ]]; then
  python3 -c "import secrets; print(secrets.token_hex(32))" > .local/session_secret
fi
export SESSION_SECRET="${SESSION_SECRET:-$(cat .local/session_secret)}"
.venv/bin/python -m uvicorn services.holdings.main:app --host 127.0.0.1 --port 8001 &
.venv/bin/python -m services.holdings.worker &
.venv/bin/python -m uvicorn services.analytics.main:app --host 127.0.0.1 --port 8002 &
.venv/bin/python apps/web/server.py &
echo "Aavishkar is at http://127.0.0.1:3000"
wait
