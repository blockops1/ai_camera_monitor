# test_r107_frame_retry — failure modes

R-107 tests for the pipeline frame-capture retry (AC1) and suppression
severity hygiene (AC2), plus the GO-path no-regression guard (AC3).

Written per V2-080 (E2E-first): the retry is a pure 2-attempt loop around
a future, and the suppression paths are pure drop-path logic in
`_run_pipeline`, so isolated tests are the appropriate mechanism here.
This file enumerates every way the system under test could fail.

## stage_load_frames retry (AC1 / R107.1)

1. Mock future times out once then returns frames -> pipeline proceeds,
   exactly 2 attempts (the retry lands the late frames).
2. Mock future times out twice -> the ORIGINAL TimeoutError is re-raised
   unchanged (drop path unchanged; the retry does not mask the failure).
3. No frame_future (alert has a frames list) -> uses alert['frames']
   directly, no retry, no future.result call.
4. Future resolves to an empty list -> NoFramesCapturedError (expected
   suppression, not a fault).
5. No frame_future and alert['frames'] is empty -> NoFramesCapturedError.
6. The retry must use a BOUNDED SHORTER second wait (half the first), not
   an unbounded wait (the reader keeps several seconds of ring history, so
   a short second wait is enough; an unbounded wait would hang the pipeline).
7. The retry must call future.result EXACTLY twice (not 3+ times; the
   "retry ONCE" contract is binding).

## _run_pipeline no-crops suppression (AC2 / R107.2)

8. Gate produces no crops (crop_a_path is None or crop_b_path is None) ->
   logs at INFO with token suppress_unverified, increments the
   pipeline.suppress_unverified metric, writes an event.json record with
   dropped="no_crops", records the alert run, and returns a dropped dict
   (status="dropped", reason="no_crops").  NOT an ERROR (was
   "pipeline.run failed" — the ~190/day noise).
9. The no-crops drop must NOT raise (the old code raised RuntimeError,
   which was caught by the top-level except and logged at ERROR).
10. The no-crops drop must increment the metric exactly once (not 0, not 2+).

## _run_pipeline no-frames suppression (AC2 / R107.2)

11. stage_load_frames raises NoFramesCapturedError (reader-not-subscribed /
    no frames) -> logs at INFO with token suppress_unverified, increments
    the metric, writes an event.json record with dropped="no_frames",
    records the alert run, and returns a dropped dict (status="dropped",
    reason="no_frames").  NOT an ERROR.
12. The no-frames drop must NOT propagate the exception to the top-level
    except (which would log at ERROR "pipeline.run failed").

## GO path no-regression (AC3 / R107.3)

13. An alert passing the gate (real crop paths, non-empty frames) still
    ships (status="ok") and still writes event.json (the GO path is
    unchanged by the R-107 modifications).
14. The GO path must NOT log at INFO with token suppress_unverified (the
    suppression token is only for the drop paths).
15. The GO path must NOT increment the pipeline.suppress_unverified metric
    (the metric is only for the drop paths).

## Unexpected exceptions remain ERROR (AC2)

16. A genuine unexpected exception (e.g. a ValueError from a stage) still
    propagates to the top-level except and is logged at ERROR
    "pipeline.run failed" (the R-107 changes must NOT downgrade real
    faults to INFO).
