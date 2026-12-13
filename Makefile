BUILD_DIR ?= build
CMAKE_ARGS ?= -DQUANT_WITH_KDBX=OFF
PYTHON ?= python3

.PHONY: configure build test python-test clean sanitize docker-build docker-test docker-dev docker-clean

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
	rm -rf build build-san build-release build-container .pytest_cache .ruff_cache

docker-build:
	docker build --target runtime -t nirnay-prime:local .

docker-test:
	docker compose -f compose.yml run --rm development

docker-dev:
	docker compose -f compose.yml run --rm development bash

docker-clean:
	docker compose -f compose.yml down --volumes --remove-orphans
