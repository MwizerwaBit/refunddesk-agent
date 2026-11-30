#!/usr/bin/env bash
# Deletes the harness, guardrail, Lambda, both tables and the three roles. Nothing else.
set -euo pipefail
cd "$(dirname "$0")"
python cleanup.py
