#!/usr/bin/env bash
# For each issue's commit: its tests with the parent's builder (must fail), then with its own (must pass).
set -uo pipefail
head=$(git rev-parse HEAD)
bad=0
one() {   # ISSUE TEST_FILE TEST_NAME
  local c
  c=$(git log --format=%H --grep="($1)\$" origin/main..HEAD)
  git checkout -q "$c" || exit 2
  git checkout -q "$c~1" -- tools/t6_video.py
  echo "=================== $1 $3: WITHOUT the change (builder of the parent commit)"
  if python -I "$2" -v "$3"; then echo "UNEXPECTED PASS $1 $3"; bad=1; fi
  git checkout -q "$c" -- tools/t6_video.py
  echo "=================== $1 $3: WITH the change"
  python -I "$2" -v "$3" || { echo "UNEXPECTED FAIL $1 $3"; bad=1; }
  git checkout -q "$head"
}
one '#36' tests/test_t6_video.py Notices
one '#36' tests/test_frames_record.py Builder.test_gaps_are_the_records_not_the_frames
one '#38' tests/test_t6_video.py PrefixedStages
one '#39' tests/test_t6_video.py EchoedHeaders
one '#40' tests/test_t6_video.py HeldPicture
echo "before/after failures of expectation: $bad"
exit $bad
