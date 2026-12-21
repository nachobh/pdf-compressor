#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export LC_ALL=C
exec python3 "$project_dir/compress_pdf.py" "$@"
