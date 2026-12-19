# SPDX-License-Identifier: GPL-3.0-or-later
cmake_minimum_required(VERSION 3.16)
project(greybeard-ale CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

find_package(Threads REQUIRED)

# openALE receive path, vendored unchanged (MIT). See third_party/openALE/README.md.
file(GLOB_RECURSE OPENALE_SRC CONFIGURE_DEPENDS third_party/openALE/src/*.cpp)
add_library(openale_rx STATIC ${OPENALE_SRC})
target_include_directories(openale_rx PUBLIC third_party/openALE/include)
target_link_libraries(openale_rx PUBLIC Threads::Threads)

add_executable(ale-rx src/ale_rx.cpp)
target_compile_options(ale-rx PRIVATE -Wall -Wextra)
target_link_libraries(ale-rx PRIVATE openale_rx)

# Many channels from one wideband I/Q stream (std::barrier needs C++20).
add_executable(ale-multi src/ale_multi.cpp)
set_target_properties(ale-multi PROPERTIES CXX_STANDARD 20)
target_compile_options(ale-multi PRIVATE -Wall -Wextra)
target_link_libraries(ale-multi PRIVATE openale_rx Threads::Threads)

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
option(GALE_REPLAY_ONLY "ale-scan builds with --replay only, whether or not the SDRplay API is installed" OFF)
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

# STANAG 5066 node: SIS server and ARQ data transfer sublayer (docs/s5066-node.md).
add_executable(s5066-node src/s5066_node.cpp)
target_compile_options(s5066-node PRIVATE -Wall -Wextra)

# Two-way simulated HF channel between two s5066-node instances (docs/s5066-node.md).
add_executable(s5066-channel src/s5066_channel.cpp)
target_compile_options(s5066-channel PRIVATE -Wall -Wextra)

# The D_PDU codec and the ARQ engine alone (tests/s5066_dts_test.cpp).
add_executable(s5066_dts_test tests/s5066_dts_test.cpp)
target_include_directories(s5066_dts_test PRIVATE src)
target_compile_options(s5066_dts_test PRIVATE -Wall -Wextra)

# Its MIL-STD-188-110D Appendix A DTE alone, against hand-written byte vectors and a scripted
# modem (tests/s5066_appa_test.cpp).
add_executable(s5066_appa_test tests/s5066_appa_test.cpp)
target_include_directories(s5066_appa_test PRIVATE src)
target_compile_options(s5066_appa_test PRIVATE -Wall -Wextra)

# Its SIS codec alone, against hand-written byte vectors (tests/s5066_sis_test.cpp).
add_executable(s5066_sis_test tests/s5066_sis_test.cpp)
target_include_directories(s5066_sis_test PRIVATE src)
target_compile_options(s5066_sis_test PRIVATE -Wall -Wextra)

# 3G ALE burst recognition, offline (docs/ale3g.md); not wired into ale-scan yet.
add_executable(ale3g-detect src/ale3g_detect.cpp)
target_compile_options(ale3g-detect PRIVATE -Wall -Wextra)
# 3G ALE burst decoding, offline (docs/ale3g.md, step 2): the detector, then each burst decoded and checked.
add_executable(ale3g-decode src/ale3g_decode.cpp)
target_compile_options(ale3g-decode PRIVATE -Wall -Wextra)
# 3G ALE burst generator, offline (docs/ale3g.md, step 3): fields to an 8 kHz WAV; keys no radio.
add_executable(ale3g-gen src/ale3g_gen.cpp)
target_compile_options(ale3g-gen PRIVATE -Wall -Wextra)

# 2G ALE link controller: call, response, acknowledgment, linked state, termination, LQA,
# on audio in and out, with a local control socket (docs/ale-link.md).
add_executable(ale-link src/ale_link.cpp)
target_compile_options(ale-link PRIVATE -Wall -Wextra)
target_link_libraries(ale-link PRIVATE openale_rx)

# The link controller alone, in virtual time (tests/ale_link_test.cpp).
add_executable(ale_link_test tests/ale_link_test.cpp)
target_include_directories(ale_link_test PRIVATE src)
target_compile_options(ale_link_test PRIVATE -Wall -Wextra)
target_link_libraries(ale_link_test PRIVATE openale_rx)

# MIL-STD-188-110B Appendix C / STANAG 4539 modem (3200-12800 bit/s), with a whole-buffer
# receiver. Vendored as a git subtree from feat/m110b-appc, with notes under third_party/m110b-appc.
# gale-rx runs appc_rx on recordings and live-110a streams the same audio into it.
set(APPC_DIR ${CMAKE_CURRENT_SOURCE_DIR}/third_party/m110b-appc)
add_library(appc STATIC
  ${APPC_DIR}/src/appc_rx.cpp ${APPC_DIR}/src/appc_tx.cpp ${APPC_DIR}/src/dsp.cpp
  ${APPC_DIR}/src/fec.cpp ${APPC_DIR}/src/tables.cpp ${APPC_DIR}/src/wav.cpp)
target_include_directories(appc PUBLIC ${APPC_DIR}/src)
target_compile_options(appc PRIVATE -Wall -Wextra)
add_executable(appc_rx ${APPC_DIR}/tools/appc_rx.cpp)
target_link_libraries(appc_rx PRIVATE appc)
# Its table checks, known answers measured on real air, and loopback of every mode
# (tests/run_all.py row "appc unit and loopback"). The channel simulator is test-only.
add_executable(appc_test ${APPC_DIR}/tests/test_appc.cpp ${APPC_DIR}/src/channel.cpp)
target_link_libraries(appc_test PRIVATE appc Threads::Threads)
# WAV writer used by gale-tx. It writes a file and keys no radio.
add_executable(appc_tx ${APPC_DIR}/tools/appc_tx.cpp ${APPC_DIR}/src/channel.cpp)
target_link_libraries(appc_tx PRIVATE appc)

include(CTest)
if(BUILD_TESTING)
  find_package(Python3 QUIET COMPONENTS Interpreter)
  if(Python3_Interpreter_FOUND)
    add_test(NAME layer_dependencies COMMAND "${Python3_EXECUTABLE}" -B
             "${CMAKE_CURRENT_SOURCE_DIR}/tests/check_layers.py")
  endif()
  add_executable(ale_stage1_test tests/ale_stage1_test.cpp)
  target_link_libraries(ale_stage1_test PRIVATE openale_rx)
  add_test(NAME ale_stage1 COMMAND ale_stage1_test)
  add_executable(ale_aqc_test tests/ale_aqc_test.cpp)
  target_include_directories(ale_aqc_test PRIVATE src)
  target_compile_options(ale_aqc_test PRIVATE -Wall -Wextra)
  add_test(NAME ale_aqc_address COMMAND ale_aqc_test)
  add_executable(ale_aqc_audio_test tests/ale_aqc_audio_test.cpp)
  target_include_directories(ale_aqc_audio_test PRIVATE src)
  target_link_libraries(ale_aqc_audio_test PRIVATE openale_rx)
  add_test(NAME ale_aqc_audio COMMAND ale_aqc_audio_test)
  add_test(NAME ale_aqc_handshake COMMAND ale_link_test --aqc)
  add_test(NAME ale_lqa_poll COMMAND ale_link_test --lqa-poll)
  add_test(NAME ale_collective COMMAND ale_link_test --collective)
  add_executable(ale_signal_sinad_test tests/ale_signal_sinad_test.cpp)
  target_include_directories(ale_signal_sinad_test PRIVATE src)
  target_link_libraries(ale_signal_sinad_test PRIVATE openale_rx)
  foreach(case whole-signal lower-clamp upper-clamp invalid scanning-sound)
    add_test(NAME ale_signal_sinad_${case} COMMAND ale_signal_sinad_test ${case})
  endforeach()
  add_test(NAME rsp2_record COMMAND rsp2_record_test)
  add_test(NAME rtlsdr COMMAND rtlsdr_test)
endif()
