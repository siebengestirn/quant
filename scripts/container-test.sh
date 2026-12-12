#!/usr/bin/env bash
set -euo pipefail
cd /src
cmake -S . -B build-container -G Ninja -DQUANT_WITH_KDBX=OFF -DCMAKE_BUILD_TYPE=Release
cmake --build build-container --parallel
ctest --test-dir build-container --output-on-failure
./build-container/quant_execution_tests
PYTHONPATH=python/src:python /opt/nirnay-venv/bin/python -m pytest -q tests --tb=short
/opt/nirnay-venv/bin/ruff check python tests
find include src tests \( -name '*.cpp' -o -name '*.hpp' \) -print0 | xargs -0 clang-format --dry-run --Werror
git diff --check
