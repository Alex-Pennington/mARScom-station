# SPDX-License-Identifier: GPL-3.0-or-later
cmake_minimum_required(VERSION 3.16)
project(mARScom_station CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(Threads REQUIRED)


set(MARSCOM_MODEM "${CMAKE_CURRENT_SOURCE_DIR}/../mARScom-modem" CACHE PATH "Modem checkout")
set(MARSCOM_LINK "${CMAKE_CURRENT_SOURCE_DIR}/../mARScom-link" CACHE PATH "Link checkout")
if(NOT EXISTS "${MARSCOM_LINK}/src/ale_receiver.h" OR NOT EXISTS "${MARSCOM_MODEM}/src/channelizer.h")
  message(FATAL_ERROR "Provide the pinned mARScom-link and mARScom-modem checkouts")
endif()
set(OPENALE "${MARSCOM_LINK}/third_party/openALE")
file(GLOB_RECURSE OPENALE_SRC CONFIGURE_DEPENDS "${OPENALE}/src/*.cpp")
add_library(openale_rx STATIC ${OPENALE_SRC})
target_include_directories(openale_rx PUBLIC "${OPENALE}/include")
target_link_libraries(openale_rx PUBLIC Threads::Threads)
include_directories("${MARSCOM_LINK}/src" "${MARSCOM_MODEM}/src")
option(GALE_REPLAY_ONLY "Build without radio drivers" ON)
# Channel-matrix scanner. Drives the RSP2 directly when the SDRplay API is installed, and an
# RTL-SDR (--source rtlsdr) when librtlsdr is; either can be missing without the other. With
# neither, only --replay (test files) works.
add_executable(ale-scan src/ale_scan.cpp)
target_compile_options(ale-scan PRIVATE -Wall -Wextra)
target_link_libraries(ale-scan PRIVATE openale_rx Threads::Threads)
# -DGALE_REPLAY_ONLY=ON: build for a host that has no SDRplay API even where this one has it. A bundle
# built here for another host would otherwise link libsdrplay_api.so.3 from /usr/local and not start
# there (Har, 2026-11-29). The scripts that build a bundle for another host pass it. It keeps
# librtlsdr out as well.
# -DGALE_SDRPLAY=OFF / -DGALE_RTLSDR=OFF: leave one radio out. -DGALE_REQUIRE_RTLSDR=ON: stop when
# librtlsdr is not found (tools/build_pi_scan.sh, the RTL-SDR scanner for a Pi).
option(GALE_SDRPLAY "ale-scan drives the RSP2 when the SDRplay API is found" ON)
option(GALE_RTLSDR "ale-scan drives an RTL-SDR when librtlsdr is found" ON)
option(GALE_REQUIRE_RTLSDR "configuring fails when librtlsdr is not found" OFF)
if(GALE_REPLAY_ONLY AND GALE_REQUIRE_RTLSDR)
  message(FATAL_ERROR "GALE_REPLAY_ONLY keeps librtlsdr out: it cannot be required as well")
endif()
if(GALE_REPLAY_ONLY OR NOT GALE_SDRPLAY)
  set(SDRPLAY_API_LIB "")
  set(SDRPLAY_API_INC "")
else()
  find_library(SDRPLAY_API_LIB sdrplay_api)
  find_path(SDRPLAY_API_INC sdrplay_api.h)
endif()
if(SDRPLAY_API_LIB AND SDRPLAY_API_INC)
  message(STATUS "SDRplay API: ${SDRPLAY_API_LIB} (ale-scan drives the RSP2)")
  target_sources(ale-scan PRIVATE src/sdrplay_source.cpp)
  target_include_directories(ale-scan PRIVATE ${SDRPLAY_API_INC})
  target_compile_definitions(ale-scan PRIVATE GALE_HAVE_SDRPLAY)
  target_link_libraries(ale-scan PRIVATE ${SDRPLAY_API_LIB})
else()
  if(GALE_REPLAY_ONLY)
    message(STATUS "GALE_REPLAY_ONLY: ale-scan builds with --replay only, with no SDRplay API linked")
  elseif(NOT GALE_SDRPLAY)
    message(STATUS "GALE_SDRPLAY off: ale-scan links no SDRplay API")
  else()
    message(STATUS "SDRplay API not found: ale-scan does not drive the RSP2")
  endif()
endif()
if(GALE_REPLAY_ONLY OR NOT GALE_RTLSDR)
  set(RTLSDR_LIB "")
  set(RTLSDR_INC "")
else()
  find_library(RTLSDR_LIB rtlsdr)
  find_path(RTLSDR_INC rtl-sdr.h)
endif()
if(RTLSDR_LIB AND RTLSDR_INC)
  message(STATUS "librtlsdr: ${RTLSDR_LIB} (ale-scan drives an RTL-SDR, --source rtlsdr)")
  target_sources(ale-scan PRIVATE src/rtlsdr_source.cpp)
  target_include_directories(ale-scan PRIVATE ${RTLSDR_INC})
  target_compile_definitions(ale-scan PRIVATE GALE_HAVE_RTLSDR)
  target_link_libraries(ale-scan PRIVATE ${RTLSDR_LIB})
elseif(GALE_REQUIRE_RTLSDR)
  message(FATAL_ERROR "GALE_REQUIRE_RTLSDR: librtlsdr (rtl-sdr.h and librtlsdr.so) not found")
elseif(NOT GALE_REPLAY_ONLY)
  message(STATUS "librtlsdr not found: ale-scan does not drive an RTL-SDR")
endif()

# ale-scan --source cat-audio's parts alone (issue #172, route (b)): the sideband filter on audio fed as I with
# Q = 0, and CatAudioSource with a fake CAT helper (tests/cat_audio_test.cpp, run by tests/test_cat_audio.py).
add_executable(cat_audio_test tests/cat_audio_test.cpp)
target_include_directories(cat_audio_test PRIVATE src)
target_compile_options(cat_audio_test PRIVATE -Wall -Wextra)
target_link_libraries(cat_audio_test PRIVATE Threads::Threads)

# Raw I/Q recorder for the engineering kiosk's leakage captures (src/rsp2_record.cpp). Without the
# SDRplay API it builds and refuses every capture; its arguments and sidecar are tested off-air
# (tests/rsp2_record_test.cpp).
add_executable(rsp2-record src/rsp2_record.cpp)
target_compile_options(rsp2-record PRIVATE -Wall -Wextra)
target_link_libraries(rsp2-record PRIVATE Threads::Threads)
if(SDRPLAY_API_LIB AND SDRPLAY_API_INC)
  target_sources(rsp2-record PRIVATE src/sdrplay_source.cpp)
  target_include_directories(rsp2-record PRIVATE ${SDRPLAY_API_INC})
  target_compile_definitions(rsp2-record PRIVATE GALE_HAVE_SDRPLAY)
  target_link_libraries(rsp2-record PRIVATE ${SDRPLAY_API_LIB})
endif()
# The RTL-SDR source alone, through a fake librtlsdr (tests/rtlsdr_test.cpp): no librtlsdr needed.
add_executable(rtlsdr_test tests/rtlsdr_test.cpp)
target_include_directories(rtlsdr_test PRIVATE src)
target_compile_options(rtlsdr_test PRIVATE -Wall -Wextra)
target_link_libraries(rtlsdr_test PRIVATE Threads::Threads)
add_executable(rsp2_record_test tests/rsp2_record_test.cpp)
target_include_directories(rsp2_record_test PRIVATE src)
target_compile_options(rsp2_record_test PRIVATE -Wall -Wextra)

# Decode back end for ale-scan: runs the ALE receivers on a bigger machine.
add_executable(ale-engine src/ale_engine.cpp)
target_compile_options(ale-engine PRIVATE -Wall -Wextra)
target_link_libraries(ale-engine PRIVATE openale_rx Threads::Threads)

# Decode routing alone: hysteresis, word ledger, spool, FILE results (tests/decode_route_unit.cpp).
add_executable(decode_route_unit tests/decode_route_unit.cpp)
target_include_directories(decode_route_unit PRIVATE src)
target_compile_options(decode_route_unit PRIVATE -Wall -Wextra)
target_link_libraries(decode_route_unit PRIVATE Threads::Threads)

# ale-scan's control socket alone: parser and server (tests/control_socket_test.cpp).
add_executable(control_socket_test tests/control_socket_test.cpp)
target_include_directories(control_socket_test PRIVATE src)
target_compile_options(control_socket_test PRIVATE -Wall -Wextra)
target_link_libraries(control_socket_test PRIVATE Threads::Threads)

# Assemble beside the built targets. The station controller launches Python
# workers in isolated mode and expects their modules in one tools directory.
set(runtime "${CMAKE_CURRENT_BINARY_DIR}/runtime")
file(GLOB station_tools CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/tools/*.py")
foreach(path IN LISTS station_tools)
  get_filename_component(name "${path}" NAME)
  configure_file("${path}" "${runtime}/tools/${name}" COPYONLY)
endforeach()
foreach(name content_check live_110a live_110d modem_payload m110a_check appa_tx)
  configure_file("${MARSCOM_MODEM}/tools/${name}.py" "${runtime}/tools/${name}.py" COPYONLY)
endforeach()
foreach(name ale_ctl ale_rlsu ale_schedule arq_ctl lqa_db sis)
  configure_file("${MARSCOM_LINK}/tools/${name}.py" "${runtime}/tools/${name}.py" COPYONLY)
endforeach()
include(CTest)
if(BUILD_TESTING)
  find_package(Python3 REQUIRED COMPONENTS Interpreter)
  add_test(NAME rtl_sim COMMAND rtlsdr_test)
  add_test(NAME recorder COMMAND rsp2_record_test)
  add_test(NAME cat_sideband COMMAND cat_audio_test sideband)
  add_test(NAME cat_clock COMMAND cat_audio_test clock)
  add_test(NAME control_socket COMMAND control_socket_test)
  add_test(NAME receiver_coverage COMMAND "${Python3_EXECUTABLE}" -IB
    "${CMAKE_CURRENT_SOURCE_DIR}/verification/test_receiver_coverage.py" "${runtime}")
  add_test(NAME decode_route COMMAND "${Python3_EXECUTABLE}" -IB
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/route_scratch.py" $<TARGET_FILE:decode_route_unit>)
  add_test(NAME retune_recovery COMMAND "${Python3_EXECUTABLE}" -IB
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/scan_retune_test.py" $<TARGET_FILE:ale-scan>)
  configure_file(tests/test_scanner_lag.py "${runtime}/tests/test_scanner_lag.py" COPYONLY)
  configure_file(tests/fixtures/harness/plans/drill/plan
    "${runtime}/tests/fixtures/harness/plans/drill/plan" COPYONLY)
  foreach(case ale_scan_source scanner_lag)
    set(test_root "${CMAKE_CURRENT_SOURCE_DIR}")
    if(case STREQUAL "scanner_lag")
      set(test_root "${runtime}")
    endif()
    add_test(NAME ${case} COMMAND "${Python3_EXECUTABLE}" -IB
      "${test_root}/tests/test_${case}.py")
    set_tests_properties(${case} PROPERTIES ENVIRONMENT
      "GALE_TEST_BUILD=$<TARGET_FILE_DIR:ale-scan>;GALE_ALE_SCAN=$<TARGET_FILE:ale-scan>")
  endforeach()
endif()
if(BUILD_TESTING)
  add_test(NAME m110d_stream COMMAND "${Python3_EXECUTABLE}" -IB
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_m110d_stream.py" "${runtime}")
  add_test(NAME bigbrain COMMAND "${Python3_EXECUTABLE}" -IB
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_bigbrain.py" "${runtime}")
  add_test(NAME schedule COMMAND "${Python3_EXECUTABLE}" -IB
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_slot_boundaries.py" "${runtime}")
endif()
