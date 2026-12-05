BUILD_DIR ?= build
CMAKE_ARGS ?= -DQUANT_WITH_KDBX=OFF
PYTHON ?= python3

.PHONY: configure build test python-test clean sanitize

configure:
	cmake -S . -B $(BUILD_DIR) $(CMAKE_ARGS)

build: configure
	cmake --build $(BUILD_DIR) --parallel

test: build
	ctest --test-dir $(BUILD_DIR) --output-on-failure
	PYTHON="$(PYTHON)" bash scripts/run_test_suites.sh

python-test: build
	PYTHON="$(PYTHON)" bash scripts/run_test_suites.sh

sanitize:
	cmake -S . -B build-san -DQUANT_WITH_KDBX=OFF -DQUANT_SANITIZERS=ON -DCMAKE_BUILD_TYPE=Debug
	cmake --build build-san --parallel
	ASAN_OPTIONS=detect_leaks=0 ./build-san/quant_tests

clean:
	rm -rf build build-san build-release .pytest_cache .ruff_cache
