# Dummy-load safety correction for the bench agent

This replaces the legacy CAT unkey and watchdog passages in the parent M8 guide.
Only the bench agent performs physical checks. Keep PTT physically disconnected
for the receive-only acceptance work in [the bench handoff](../verification/HIL.md).

* The PTT service holds its hardware port. `gale-key --unkey` asks the running
  service to clear RTS and DTR. Check the result and verify both lines read low.
  There is no CAT PTT command, CAT write or CAT port open.
* If the service does not answer, the fallback reports failure. It leaves the
  PTT port closed because opening it could assert the lines. HUPCL should drop
  the lines on close. Never infer physical clearance from a timeout.
* The watchdog independently clears both hardware lines repeatedly and checks
  their state on loss of the service or expiration of its deadline. It sends
  no CAT bytes. If either line remains asserted or the state is uncertain,
  keep the transmitter isolated and stop the check.

See [gale_key.py](../tools/gale_key.py) functions `unkey`, `unkey_fallback`,
`watchdog_clear_lines` and `watchdog_main`. The fake-port tests in
[the keyer suite](../tests/test_gale_key.py) cover idle, in-progress and
service-loss behavior. Physical acceptance remains with the bench agent.
