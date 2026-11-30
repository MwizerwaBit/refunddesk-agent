#!/usr/bin/env bash
# Deploy all Refund Desk resources and seed the demo orders. Requires Python 3.10+ and boto3 >= 1.44.
set -euo pipefail
cd "$(dirname "$0")"
python deploy.py "$@"
[ $# -eq 0 ] && python seed.py
