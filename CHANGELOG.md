# Changelog

## 1.1.1 (bytecode 1.1)
- Compiler: one-line errors for a missing, non-`.rsl` or unreadable source file; `--dis` checks its argument.
- Compiler: added `--help` and `--version`.
- Compiler: the output path no longer comes from a string replace, so a non-`.rsl` input can't be overwritten by bytecode.
- No bytecode or runtime changes.

## 1.1.0 (bytecode 1.1)
- Deadlines now measure onset latency (dispatch to action start), not hold duration; one check per instruction.
- Deadlines stored in microseconds (u32); `SCHEDULE(RTP, 500us)` is exact.
- Real parallel `and`: PAR_BEGIN, one thread per branch, barrier join, start-skew logging; barrier inherits task schedule.
- Per-run logs `redslang_log_<run_id>.tsv`; `RUN_INFO` row with wall-clock offset, versions and bytecode hash.
- CSV: header matches columns, RFC 4180 quoting, header-change rotation, `run_id` column.
- Multi-operator expressions (RPN), parentheses, unary minus; warnings for undefined variables and division by zero.
- SETTINGS validation; `LOG_RESOLUTION` applied; `CONFIG` instruction in bytecode.
- Compile-time warnings for priority inversion and demoted hardware ops.
- Version stamps in both tools; runtime rejects mismatched bytecode.
- IO queue drop counter; UTF-8 console output on Windows.
- Regression suite (`run_tests.py`).

## 1.0
- Initial compiler, runtime, static scheduler and TSV logging.
