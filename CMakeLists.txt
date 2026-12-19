cmake_minimum_required(VERSION 3.24)
project(nirnay_prime LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

find_package(CURL REQUIRED)
find_package(OpenSSL REQUIRED)
find_package(ZLIB REQUIRED)
find_package(Threads REQUIRED)
find_program(PG_CONFIG_EXECUTABLE pg_config)
if(PG_CONFIG_EXECUTABLE)
  execute_process(COMMAND ${PG_CONFIG_EXECUTABLE} --libdir
    OUTPUT_VARIABLE PG_LIBRARY_DIR OUTPUT_STRIP_TRAILING_WHITESPACE)
  execute_process(COMMAND ${PG_CONFIG_EXECUTABLE} --includedir
    OUTPUT_VARIABLE PG_INCLUDE_DIR OUTPUT_STRIP_TRAILING_WHITESPACE)
  find_library(PostgreSQL_LIBRARY NAMES pq HINTS "${PG_LIBRARY_DIR}")
  find_path(PostgreSQL_INCLUDE_DIR libpq-fe.h HINTS "${PG_INCLUDE_DIR}")
endif()
find_package(PostgreSQL REQUIRED)

get_target_property(QUANT_CURL_LOCATION CURL::libcurl IMPORTED_LOCATION_RELEASE)
if(NOT QUANT_CURL_LOCATION)
  get_target_property(QUANT_CURL_LOCATION CURL::libcurl IMPORTED_LOCATION)
endif()
if(QUANT_CURL_LOCATION MATCHES "\\.a$")
  set(QUANT_CURL_SHARED_PATHS
    "/usr/lib/${CMAKE_LIBRARY_ARCHITECTURE}"
    "/usr/lib"
    "/opt/homebrew/opt/curl/lib"
    "/usr/local/opt/curl/lib"
  )
  find_library(QUANT_CURL_SHARED_LIBRARY
    NAMES curl
    PATHS ${QUANT_CURL_SHARED_PATHS}
    NO_DEFAULT_PATH
  )
  if(QUANT_CURL_SHARED_LIBRARY)
    set_property(TARGET CURL::libcurl PROPERTY
      IMPORTED_LOCATION_RELEASE "${QUANT_CURL_SHARED_LIBRARY}")
    set_property(TARGET CURL::libcurl PROPERTY
      IMPORTED_LOCATION "${QUANT_CURL_SHARED_LIBRARY}")
  endif()
endif()

option(QUANT_WITH_KDBX
  "Enable KDB-X/q integration via the official KX C API" ON)
set(QUANT_PYTHON_EXECUTABLE "" CACHE STRING
  "Python interpreter with PyKX installed")
set(KDBX_ENABLED FALSE)
set(KDBX_INCLUDE_DIR "")
set(KDBX_LIBRARY "")

if(QUANT_WITH_KDBX)
  if(QUANT_PYTHON_EXECUTABLE STREQUAL "")
    if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/data/venv/bin/python")
      set(QUANT_PYTHON_EXECUTABLE
        "${CMAKE_CURRENT_SOURCE_DIR}/data/venv/bin/python")
    else()
      set(QUANT_PYTHON_EXECUTABLE "python3")
    endif()
  endif()
  execute_process(
    COMMAND ${QUANT_PYTHON_EXECUTABLE} -c
      [=[
import pykx, os, sys
open(sys.argv[1], "w").write(os.path.dirname(pykx.__file__))
]=]
      "${CMAKE_BINARY_DIR}/pykx_path.txt"
    OUTPUT_QUIET ERROR_QUIET RESULT_VARIABLE PYKX_RESULT)
  set(PYKX_DIR "")
  if(PYKX_RESULT EQUAL 0 AND EXISTS "${CMAKE_BINARY_DIR}/pykx_path.txt")
    file(READ "${CMAKE_BINARY_DIR}/pykx_path.txt" PYKX_DIR)
    string(STRIP "${PYKX_DIR}" PYKX_DIR)
  endif()
  if(EXISTS "${PYKX_DIR}/include/k.h")
    if(APPLE)
      set(KDBX_LIB_CANDIDATES
        "${PYKX_DIR}/lib/m64arm/libe.so"
        "${PYKX_DIR}/lib/m64/libe.so")
    else()
      set(KDBX_LIB_CANDIDATES
        "${PYKX_DIR}/lib/l64arm/libe.so"
        "${PYKX_DIR}/lib/l64/libe.so")
    endif()
    foreach(candidate ${KDBX_LIB_CANDIDATES})
      if(EXISTS "${candidate}")
        set(KDBX_LIBRARY "${candidate}")
        break()
      endif()
    endforeach()
    if(NOT KDBX_LIBRARY STREQUAL "")
      get_filename_component(KDBX_LIB_DIR "${KDBX_LIBRARY}" DIRECTORY)
      set(KDBX_INCLUDE_DIR "${PYKX_DIR}/include")
      set(KDBX_ENABLED TRUE)
      set(CMAKE_BUILD_RPATH "${KDBX_LIB_DIR}")
      set(CMAKE_INSTALL_RPATH "${KDBX_LIB_DIR}")
    endif()
  endif()
endif()

add_library(quant_core
  src/market_data.cpp
  src/instrument_identity.cpp
  src/engine.cpp
  src/http_client.cpp
  src/dataset.cpp
  src/zerodha.cpp
  src/kdbx.cpp
  src/upstox_readonly.cpp
  src/execution.cpp
  src/execution_clock.cpp
  src/execution_migrations.cpp
  src/database_clock.cpp
  src/nirnay_runtime.cpp
  src/runtime_composition.cpp
  src/signed_artifacts.cpp
  src/trust_root.cpp
  src/authenticated_registry.cpp
  src/route_authority.cpp
  src/exposure.cpp
  src/admission.cpp
  src/risk_authority.cpp
  src/accounting.cpp
  src/reconciliation.cpp
  src/financial_lifecycle.cpp
)
target_include_directories(quant_core PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include)
target_link_libraries(quant_core PUBLIC CURL::libcurl ZLIB::ZLIB PostgreSQL::PostgreSQL OpenSSL::Crypto)
target_compile_options(quant_core PRIVATE -Wall -Wextra)

add_library(quant_core_legacy
  src/market_data.cpp
  src/instrument_identity.cpp
  src/engine.cpp
  src/http_client.cpp
  src/dataset.cpp
  src/zerodha.cpp
  src/kdbx.cpp
  src/upstox_readonly.cpp
  src/execution.cpp
  src/execution_clock.cpp
  src/execution_migrations.cpp
  src/database_clock.cpp
  src/nirnay_runtime.cpp
  src/runtime_composition.cpp
  src/signed_artifacts.cpp
  src/trust_root.cpp
  src/authenticated_registry.cpp
  src/route_authority.cpp
  src/exposure.cpp
  src/admission.cpp
  src/risk_authority.cpp
  src/accounting.cpp
  src/reconciliation.cpp
  src/financial_lifecycle.cpp
)
target_include_directories(quant_core_legacy PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/include)
target_link_libraries(quant_core_legacy PUBLIC CURL::libcurl ZLIB::ZLIB PostgreSQL::PostgreSQL OpenSSL::Crypto)
target_compile_definitions(quant_core_legacy PUBLIC QUANT_LEGACY_MIGRATION_TEST=1)
target_compile_options(quant_core_legacy PRIVATE -Wall -Wextra)

if(KDBX_ENABLED)
  target_compile_definitions(quant_core PUBLIC QUANT_HAS_KDBX=1)
  target_compile_definitions(quant_core PUBLIC
    QUANT_PYKX_PYTHON="${QUANT_PYTHON_EXECUTABLE}")
  target_compile_definitions(quant_core PUBLIC QUANT_PYKX_DIR="${PYKX_DIR}")
  target_include_directories(quant_core PRIVATE ${KDBX_INCLUDE_DIR})
  target_link_libraries(quant_core PUBLIC "${KDBX_LIBRARY}")
  target_compile_definitions(quant_core_legacy PUBLIC QUANT_HAS_KDBX=1)
  target_compile_definitions(quant_core_legacy PUBLIC
    QUANT_PYKX_PYTHON="${QUANT_PYTHON_EXECUTABLE}")
  target_compile_definitions(quant_core_legacy PUBLIC QUANT_PYKX_DIR="${PYKX_DIR}")
  target_include_directories(quant_core_legacy PRIVATE ${KDBX_INCLUDE_DIR})
  target_link_libraries(quant_core_legacy PUBLIC "${KDBX_LIBRARY}")
endif()

add_executable(quant src/main.cpp)
target_link_libraries(quant PRIVATE quant_core)
target_compile_options(quant PRIVATE -Wall -Wextra)

add_executable(quant_tests tests/tests.cpp)
target_link_libraries(quant_tests PRIVATE quant_core_legacy)
target_compile_options(quant_tests PRIVATE -Wall -Wextra -O0)

add_executable(quant_contract src/contract_tool.cpp)
target_link_libraries(quant_contract PRIVATE quant_core)
target_compile_options(quant_contract PRIVATE -Wall -Wextra)

add_executable(quant_kdbx_safety_tests tests/kdbx_safety_tests.cpp)
target_link_libraries(quant_kdbx_safety_tests PRIVATE quant_core)
target_compile_options(quant_kdbx_safety_tests PRIVATE -Wall -Wextra)

add_executable(quant_execution_tests tests/execution_tests.cpp)
target_link_libraries(quant_execution_tests PRIVATE quant_core)
target_compile_options(quant_execution_tests PRIVATE -Wall -Wextra)

add_executable(quant_execution_clock_tests tests/execution_clock_tests.cpp)
target_link_libraries(quant_execution_clock_tests PRIVATE quant_core)
target_compile_options(quant_execution_clock_tests PRIVATE -Wall -Wextra)

add_executable(quant_database_clock_tests tests/database_clock_tests.cpp)
target_link_libraries(quant_database_clock_tests PRIVATE quant_core)
target_compile_options(quant_database_clock_tests PRIVATE -Wall -Wextra)

add_executable(quant_nirnay_runtime_tests tests/nirnay_runtime_tests.cpp)
target_link_libraries(quant_nirnay_runtime_tests PRIVATE quant_core)
target_compile_options(quant_nirnay_runtime_tests PRIVATE -Wall -Wextra)

add_executable(quant_signed_artifact_tests tests/signed_artifacts_tests.cpp)
target_link_libraries(quant_signed_artifact_tests PRIVATE quant_core)
target_compile_options(quant_signed_artifact_tests PRIVATE -Wall -Wextra)

add_executable(quant_trust_root_tests tests/trust_root_tests.cpp)
target_link_libraries(quant_trust_root_tests PRIVATE quant_core)
target_compile_options(quant_trust_root_tests PRIVATE -Wall -Wextra)

add_executable(quant_authenticated_registry_tests tests/authenticated_registry_tests.cpp)
target_link_libraries(quant_authenticated_registry_tests PRIVATE quant_core)
target_compile_options(quant_authenticated_registry_tests PRIVATE -Wall -Wextra)

add_executable(quant_route_authority_tests tests/route_authority_tests.cpp)
target_link_libraries(quant_route_authority_tests PRIVATE quant_core)
target_compile_options(quant_route_authority_tests PRIVATE -Wall -Wextra)

add_executable(quant_exposure_tests tests/exposure_tests.cpp)
target_link_libraries(quant_exposure_tests PRIVATE quant_core)
target_compile_options(quant_exposure_tests PRIVATE -Wall -Wextra)

add_executable(quant_admission_tests tests/admission_tests.cpp)
target_link_libraries(quant_admission_tests PRIVATE quant_core)
target_compile_options(quant_admission_tests PRIVATE -Wall -Wextra)

add_executable(quant_accounting_tests tests/accounting_tests.cpp)
target_link_libraries(quant_accounting_tests PRIVATE quant_core)
target_compile_options(quant_accounting_tests PRIVATE -Wall -Wextra)

add_executable(quant_reconciliation_tests tests/reconciliation_tests.cpp)
target_link_libraries(quant_reconciliation_tests PRIVATE quant_core)
target_compile_options(quant_reconciliation_tests PRIVATE -Wall -Wextra)

add_executable(quant_financial_lifecycle_tests tests/financial_lifecycle_tests.cpp)
target_link_libraries(quant_financial_lifecycle_tests PRIVATE quant_core)
target_compile_options(quant_financial_lifecycle_tests PRIVATE -Wall -Wextra)

add_executable(quant_runtime_composition_tests tests/runtime_composition_tests.cpp)
target_link_libraries(quant_runtime_composition_tests PRIVATE quant_core)
target_compile_options(quant_runtime_composition_tests PRIVATE -Wall -Wextra)

add_executable(quant_concurrency_tests tests/concurrency_tests.cpp)
target_include_directories(quant_concurrency_tests PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/include)
target_link_libraries(quant_concurrency_tests PRIVATE Threads::Threads)
target_compile_options(quant_concurrency_tests PRIVATE -Wall -Wextra)

if(APPLE AND KDBX_ENABLED)
  set(QUANT_KDBX_EXECUTABLES
    quant
    quant_tests
    quant_contract
    quant_kdbx_safety_tests
    quant_execution_tests
    quant_execution_clock_tests
    quant_database_clock_tests
    quant_nirnay_runtime_tests
    quant_signed_artifact_tests
    quant_trust_root_tests
    quant_authenticated_registry_tests
    quant_route_authority_tests
    quant_exposure_tests
    quant_admission_tests
    quant_accounting_tests
    quant_reconciliation_tests
    quant_financial_lifecycle_tests
  )
  foreach(target ${QUANT_KDBX_EXECUTABLES})
    add_custom_command(TARGET ${target} POST_BUILD
      COMMAND install_name_tool -change libe.so @rpath/libe.so
        $<TARGET_FILE:${target}>)
  endforeach()
endif()

enable_testing()
add_test(NAME quant_unit_tests COMMAND quant_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_signed_artifacts COMMAND quant_signed_artifact_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_trust_root COMMAND quant_trust_root_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_authenticated_registry COMMAND quant_authenticated_registry_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_route_authority COMMAND quant_route_authority_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_cumulative_exposure COMMAND quant_exposure_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_signed_admission COMMAND quant_admission_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_accounting COMMAND quant_accounting_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_reconciliation COMMAND quant_reconciliation_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_financial_lifecycle COMMAND quant_financial_lifecycle_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_runtime_composition COMMAND quant_runtime_composition_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_concurrency_tests COMMAND quant_concurrency_tests)
add_test(NAME quant_execution_clock COMMAND quant_execution_clock_tests)
add_test(NAME quant_database_clock COMMAND quant_database_clock_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_nirnay_runtime COMMAND quant_nirnay_runtime_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
set_tests_properties(quant_database_clock quant_nirnay_runtime
  PROPERTIES SKIP_RETURN_CODE 77)
add_test(NAME quant_execution_authority COMMAND quant_execution_tests
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
set_tests_properties(quant_execution_authority PROPERTIES SKIP_RETURN_CODE 77)
add_test(NAME quant_doctor COMMAND quant doctor
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_validate COMMAND quant validate
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
set_tests_properties(quant_unit_tests quant_doctor quant_validate PROPERTIES
  RESOURCE_LOCK nirnay_repository_journal)
add_test(NAME quant_research_intent_contract
  COMMAND quant_contract validate-intent
    ${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/research-intent-valid.json)
set_tests_properties(quant_research_intent_contract PROPERTIES
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})
add_test(NAME quant_identity_cli_rejects_missing_fields
  COMMAND quant_contract identity derive CASH_EQUITY NSE NSE_EQ)
set_tests_properties(quant_identity_cli_rejects_missing_fields PROPERTIES
  WILL_FAIL TRUE
  WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR})

option(QUANT_SANITIZERS "Build with ASan/UBSan" OFF)
option(QUANT_THREAD_SANITIZER "Build with TSan (thread race detection)" OFF)
if(QUANT_SANITIZERS AND QUANT_THREAD_SANITIZER)
  message(FATAL_ERROR
    "QUANT_SANITIZERS (ASan/UBSan) and QUANT_THREAD_SANITIZER are mutually exclusive")
endif()
if(QUANT_SANITIZERS)
  foreach(target quant_core quant_core_legacy quant quant_tests quant_contract
                 quant_kdbx_safety_tests quant_concurrency_tests quant_execution_tests
                 quant_execution_clock_tests
                 quant_database_clock_tests quant_nirnay_runtime_tests quant_signed_artifact_tests quant_trust_root_tests
                 quant_authenticated_registry_tests quant_route_authority_tests
                 quant_exposure_tests quant_admission_tests quant_accounting_tests
                 quant_reconciliation_tests quant_financial_lifecycle_tests
                 quant_runtime_composition_tests)
    target_compile_options(${target} PRIVATE
      -fsanitize=address,undefined -fno-omit-frame-pointer)
    target_link_options(${target} PRIVATE -fsanitize=address,undefined)
  endforeach()
endif()
if(QUANT_THREAD_SANITIZER)
  foreach(target quant_core quant_core_legacy quant quant_tests quant_contract
                 quant_kdbx_safety_tests quant_concurrency_tests quant_execution_tests
                 quant_execution_clock_tests
                 quant_database_clock_tests quant_nirnay_runtime_tests quant_signed_artifact_tests quant_trust_root_tests
                 quant_authenticated_registry_tests quant_route_authority_tests
                 quant_exposure_tests quant_admission_tests quant_accounting_tests
                 quant_reconciliation_tests quant_financial_lifecycle_tests
                 quant_runtime_composition_tests)
    target_compile_options(${target} PRIVATE
      -fsanitize=thread -fno-omit-frame-pointer)
    target_link_options(${target} PRIVATE -fsanitize=thread)
  endforeach()
endif()

message(STATUS "QUANT KDB-X integration: ${KDBX_ENABLED}")
if(QUANT_WITH_KDBX AND NOT KDBX_ENABLED)
  message(STATUS "KDB-X unavailable: install PyKX or pass "
    "-DQUANT_PYTHON_EXECUTABLE=/path/to/python")
endif()
