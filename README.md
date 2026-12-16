<p align="center"><img src="docs/redslang-logo.png" width="420" alt="RedSlang"></p>

# RedSlang

$logo = @'
<p align="center"><img src="docs/redslang-logo.png" width="420" alt="RedSlang"></p>

'@
$readme = [IO.File]::ReadAllText("$PWD\README.md")
[IO.File]::WriteAllText("$PWD\README.md", $logo + $readme, (New-Object Text.UTF8Encoding $false))

Paper: [AWIP v4 preprint](https://doi.org/10.5281/zenodo.25242557) · Software: [![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.25242226.svg)](https://doi.org/10.5281/zenodo.25242226)

**A research-orchestration language for reproducible lab experiments.**
Write an experiment as a readable protocol, compile it to bytecode, and run it with a
scheduler that checks timing contracts and records every event with microsecond timestamps.

> **Status: v1.1.0, early alpha.** The language, compiler, scheduler, runtime and logging are
> implemented and tested (Linux and Windows). The graphical display layer is *planned, not built*,
> and nothing has been validated against real hardware yet. See [Status](#status) and
> [Limitations](#limitations-read-this-first) before relying on it for timing-critical work.

---

## Contents

1. [What it is](#what-it-is)
2. [Status](#status)
3. [Quick start](#quick-start)
4. [Language tour](#language-tour)
5. [Scheduling model](#scheduling-model)
6. [Parallel actions](#parallel-actions)
7. [Output: the log and the CSV](#output-the-log-and-the-csv)
8. [Architecture](#architecture)
9. [Bytecode format](#bytecode-format)
10. [Testing](#testing)
11. [Limitations](#limitations-read-this-first)
12. [Roadmap](#roadmap)
13. [Repository layout](#repository-layout)
14. [Contributing and license](#contributing)

---

## What it is

Experiments in neuroscience and general lab work (EEG, gustometry, microfluidics, stimulus
delivery) are usually scripted ad hoc. Timing assumptions are implicit, logs are partial, and
two runs of "the same" protocol are hard to compare afterwards.

RedSlang makes the protocol itself the source of truth:

- **Readable protocols.** Steps read like a lab procedure, not like a program.
- **Declared timing contracts.** Each task can declare a priority and a deadline.
- **A static scheduler pass** warns about risky priority arrangements at compile time.
- **A complete event record.** Every event is written to a timestamped TSV with the run ID,
  wall-clock time, tool versions and a hash of the exact bytecode that ran.
- **Reproducible runs.** The same `.rslc` produces the same sequence of events; each run is
  stored under its own run ID and is never overwritten.

```
 .rsl source ──► compiler (Python) ──► .rslc bytecode ──► runtime (C) ──► TSV log + CSV data
                 Layer 1 detector                          scheduler, threads,
                 BAIR extractor/scheduler                  deadline checks
                 bytecode emitter
```

## Status

| Area | State |
|---|---|
| Language: tasks, variables, control flow, expressions | Working |
| Compiler: detection, intermediate representation (BAIR), static scheduling, bytecode | Working |
| Scheduling: `SCHEDULE(...)`, `SETTINGS`, 3-level priority resolution | Working |
| Deadline checking (onset latency, microsecond resolution) | Working |
| Parallel `and` (real threads, barrier join, start-skew logging) | Working |
| Logging: per-run TSV, run ID, wall-clock offset, versions, bytecode hash | Working |
| CSV export (aligned header, RFC 4180 quoting, header-change rotation) | Working |
| Tests (41 checks) | Passing on Linux and Windows |
| Display layer (SDL2, preloaded textures, vsync-aware onset) | **Planned**, see `docs/` |
| Real participant input (`Wait for response`) | **Simulated** (labelled `source=simulated`) |
| Real hardware (serial devices, triggers) | Code paths exist; **untested on hardware** |
| OS-level real-time enforcement (thread priority, core pinning) | **Not implemented** |

## Quick start

### Requirements
- Python 3.9+ (compiler)
- A C compiler: `gcc` (Linux/macOS, or MinGW-w64 / MSYS2 on Windows)

### Build the runtime
```bash
# Linux / macOS
gcc -O2 -pthread -o redslang redslang_runtime.c -lm

# Windows (MinGW)
gcc -O2 -o redslang.exe redslang_runtime.c -lwinmm
```

### Compile and run an experiment
```bash
python redslang_compiler.py examples/fixes_test.rsl   # writes fixes_test.rslc and prints a disassembly
./redslang fixes_test.rslc                            # Windows: .\redslang.exe fixes_test.rslc
```

Disassemble any bytecode file:
```bash
python redslang_compiler.py --dis fixes_test.rslc
```

### Optional: standalone Windows executables
```
pip install pyinstaller
pyinstaller --onefile --name redslang_compiler redslang_compiler.py
```
The result is `dist\redslang_compiler.exe`. **Rebuild it after every edit to the `.py`.**
A stale executable is the most common source of confusing results. Both tools print their
version on start: compiler `v1.1.0 (bytecode 1.1)`, runtime `v1.1.0 (bytecode 1.1)`.
The runtime refuses bytecode from a different version.

## Language tour

A program has an entry block (`RUN_EXP`) and any number of tasks. Keywords are
case-insensitive; `#` starts a comment.

```text
# stimulus_demo.rsl

RUN_EXP:

  SETTINGS
    DEFAULT_PRIORITY: HP
    LOG_RESOLUTION: MICROSECOND
    DISPLAY_MODE: STANDARD
  ENDSETTINGS

  Set subject_id to S01
  Set trial_num to 0

  RUN Calibration
  REPEAT 10 TIMES
    RUN Trial
  ENDREPEAT
  RUN SaveData

ENDRUN_EXP


TASK Calibration:
  Note "Calibrating"
  Calibrate 'eeg1'
  Send trigger 1
ENDTASK


TASK Trial:
  SCHEDULE(RTP, 2ms)
  Set trial_num to trial_num + 1
  Send trigger 10
  Show image 'stim_a.png' for 500ms and Start device 'pump1' WITH volume: 1ml
  Wait 200ms
  Stop device 'pump1'
  Log trial_num
ENDTASK


TASK SaveData:
  Export as CSV to 'results.csv'
ENDTASK
```

### Statements

| Statement | Meaning |
|---|---|
| `Set x to 5` / `Set x to a * b + (c - 1)` | Assign a literal or an expression (`+ - * /`, parentheses, unary minus) |
| `Show image 'file.png' for 500ms` | Show a stimulus for a duration |
| `Hide 'file.png'` | Remove a stimulus |
| `Play 'tone.wav'` | Play an audio stimulus |
| `Show response` / `Wait for response TIMEOUT 3000ms` / `Check` | Response collection (currently simulated) |
| `Wait 200ms` | Timed wait |
| `Wait for <event>` | Wait for a named event |
| `Send trigger 10` | Send an EEG/sync trigger value |
| `Start device 'pump1' WITH volume: 1ml` | Start a device (also `Start device 'p' for 2ml`) |
| `Stop device 'pump1'` / `Calibrate 'dev'` / `Clean 'dev'` | Device control |
| `Measure from 'sensor' save as reading` | Read a device value into a variable |
| `Device 'pump1' type biosensor port COM3` | Declare a device and its port |
| `Log a, b, c` | Write variables to the event log |
| `Export as CSV to 'file.csv'` | Append all variables to a CSV |
| `Print "text"` / `Note "text"` | Console output / annotated log entry |
| `RUN TaskName` | Call a task |
| `REPEAT TaskName FOR 5` | Call a task N times |
| `IF a IS above b THEN` ... `ELSE` ... `ENDIF` | Conditionals (`IS above`, `IS below`, `IS`) |
| `REPEAT 5 TIMES` ... `ENDREPEAT` | Counted loop |
| `REPEAT UNTIL x IS above 3` ... `ENDREPEAT` | Condition loop |
| `FOR EACH item IN [a, b, c]` ... `ENDFOR` | Iterate a list |
| `X and Y` | Run two actions in parallel (see below) |

Variables declared outside any block are globals; variables set inside `RUN_EXP` or a task
are created when that line runs.

### SETTINGS

| Key | Values | Effect |
|---|---|---|
| `DEFAULT_PRIORITY` | `RTP` `HP` `MP` `LP` | Default priority for every step that has no explicit `SCHEDULE` |
| `LOG_RESOLUTION` | `MILLISECOND` `MICROSECOND` (default) | Resolution of TSV timestamps |
| `DISPLAY_MODE` | `STANDARD` `FREE_RUNNING` `VSYNC_TRIGGER` | Recorded in the log now; consumed by the display layer once built |

Unknown keys or invalid values produce a compile-time warning and are ignored.

## Scheduling model

Priority is resolved per step, in this order:

1. **Explicit**: `SCHEDULE(RTP, 2ms)` on the enclosing task.
2. **Settings**: `DEFAULT_PRIORITY` in `SETTINGS`.
3. **Inferred**: the default for that kind of operation (triggers and device start/stop are
   REALTIME, display/audio/measure are HIGH, assignments and control flow are NORMAL,
   logging and printing are LOW).

The source of each decision (`explicit` / `settings` / `inferred`) is stored in the bytecode
and written to the log, so you can always see *why* a step had its priority.

| Class | Meaning | Default deadline | On a miss |
|---|---|---|---|
| `RTP` | real-time | 2 ms | `DEADLINE_VIOLATION` (counted, printed to stderr) |
| `HP` | high | 16 ms | `DEADLINE_WARNING` (counted, logged) |
| `MP` | medium | 100 ms | not checked |
| `LP` | low | none | not checked |

Deadlines accept `us`, `ms` and `s` (`SCHEDULE(RTP, 500us)`), stored exactly in microseconds
up to about 71 minutes.

### What a deadline measures

**Onset latency**: the time from the moment a step is dispatched to the moment its action
begins (trigger written, display command issued, wait started). It is **not** the hold time:
`Show image for 500ms` under a 2 ms deadline passes if the image command was issued within
2 ms. Each step is checked once.

### Compile-time checks

The scheduler pass warns about:
- accumulated load ahead of a REALTIME step (for example slow IO before a trigger);
- a trigger or device start/stop demoted to MP/LP by an explicit `SCHEDULE`;
- a REALTIME/HIGH task that calls a lower-priority task (priority inversion);
- unknown or invalid `SETTINGS`.

## Parallel actions

```text
Show image 'a.png' for 500ms and Start device 'pump1' WITH volume: 1ml
```

The compiler emits `PAR_BEGIN`, the branches, then a `BARRIER`. At runtime each branch gets its
own thread; all threads are parked at a start gate and released together, then joined at the
barrier. The log records `PAR_BEGIN`, each branch's events, and `PAR_JOIN` with
`max_start_skew_us` (how far apart the branches actually started). The group inherits the
task's priority and deadline.

## Output: the log and the CSV

### TSV event log

Every run writes `redslang_log_<run_id>.tsv` (run ID = UTC timestamp to the millisecond).
`redslang_log.tsv` is a convenience copy of the latest run. Nothing is overwritten.

The first row is `RUN_INFO`:

```
RUN_INFO  run_id=20261215T054044.824Z  wall_utc_us=...  wall_epoch_offset_us=...
          runtime=1.1.0  bytecode=1.1  file=experiment.rslc  rslc_bytes=...  rslc_fnv1a=...
          clock=QueryPerformanceCounter
```

- `timestamp_us` in each row is a monotonic clock (arbitrary origin).
  **Real UTC time of any row = `timestamp_us + wall_epoch_offset_us`.**
- `rslc_fnv1a` is a hash of the exact bytecode, so you can prove which build ran.

Event rows include: `CONFIG`, `EXP_START`, `EXP_END`, `SET`, `SET_EXPR`, `DISP_SHOW`,
`DISP_HIDE_AUTO`, `DEV_START` `DEV_STOP` `DEV_CALIB` `DEV_CLEAN` `DEV_MEASURE`, `TRIGGER`,
`WAIT_START` `WAIT_END`, `WAIT_EVENT_*`, `PAR_BEGIN` `PAR_JOIN` `BARRIER`, `TASK_ENTER`
`TASK_EXIT`, `LOG`, `EXPORT`, `NOTE`, `DEADLINE_VIOLATION`, `DEADLINE_WARNING`,
`WARN_UNDEFINED_VAR`, `WARN_EXPR_ERROR`. `EXP_END` is always the last row and carries the
violation count.

**`~async` rows.** `LOG` and `EXPORT` entries are written by a background IO thread so they do
not slow the experiment. Their row timestamp is when the entry was *drained*, not when it
happened; the true time is in the `enq_us=` field. Rows with `~async` should not be used for
timing analysis.

### CSV export

`Export as CSV to 'file.csv'` appends one row containing `run_id`, `timestamp_us`, then every
variable. Rules:

- Same path, same variables: a row is appended (trials accumulate).
- Same path, **different variables**: the old file is renamed `file.csv.old-<run_id>` and a new
  file with the new header starts. Columns are never silently misaligned.
- Values containing commas, quotes or newlines are quoted per RFC 4180.
- Different path: a new file.

## Architecture

```
Layer 1  Detector          regex line scanner, emits typed "units"
BAIR     Extractor         units -> nodes (channel, operation, priority, lane, deadline, payload)
BAIR     Scheduler         static analysis: load, priority checks, warnings
Emitter                    nodes -> .rslc bytecode (JSON payload per instruction)
Runtime  (C)               load, execute, deadline checks, threads, logging
```

**Lanes.** Each instruction belongs to a lane: `HARDWARE` (USB/serial/triggers), `DISPLAY`
(visual/audio), `COMPUTE` (variables, control flow), `IO` (logging, export). The IO lane runs
on a background thread.

**Runtime model.** The main thread executes instructions sequentially. `and` groups spawn
branch threads. Variable access is mutex-protected. Logging is mutex-protected and timestamps
are taken at the moment of the event.

## Bytecode format

```
[magic "RSLC"][version major.minor (u16,u16)]
[device count u16][devices: name, type, port (null-terminated)]
[global count u16][instructions]
[block count u16] per block: [name][instr count u32][instructions]

Instruction header (8 bytes, big-endian):
  opcode u8 | lane u8 | priority u8 | deadline_us u32 | schedule_source u8
then: payload length u32, JSON payload
```

Version 1.1 (this release) widened the deadline field from 16-bit milliseconds to 32-bit
microseconds. Bytecode 1.0 is not accepted by the 1.1 runtime; recompile.

## Testing

```bash
python run_tests.py ./redslang        # Windows: python run_tests.py .\redslang.exe
```

The suite compiles and runs every example in a scratch directory and checks: compilation and
warnings, multi-operator expression results, parallel branches overlapping in time, microsecond
deadlines, per-run logs, `RUN_INFO` contents, `EXP_END` ordering, CSV alignment and rotation, and
bytecode-version rejection. Expected: `41 passed, 0 failed`.

If the compiler exe crashes with a `UnicodeEncodeError`, it is an old build; rebuild it from the
current `.py`, or keep `redslang_compiler.py` next to `run_tests.py` (the `.py` is preferred).

## Limitations (read this first)

These matter for any scientific use:

1. **Priorities are labels plus a check, not OS-level enforcement.** `RTP` sets a deadline and
   records a violation if the step starts late. It does not raise thread priority, pin cores, or
   preempt other work. The log tells you *afterwards* that a step was late; it cannot prevent it.
   Windows and Linux desktops are not hard real-time systems.
2. **"Onset" means the runtime issued the command.** It is not the moment pixels changed or a
   hardware line toggled. True onset needs the display layer plus external verification
   (photodiode, loopback or logic analyser).
3. **No graphical display yet.** `Show image` logs the event and waits; no window is drawn.
4. **Participant input is simulated.** `Wait for response` returns a simulated reply, labelled
   `source=simulated` in the log.
5. **Not validated on real hardware.** Serial/trigger code paths exist and run as stubs when no
   device is attached.
6. **No overlap detection** between simultaneously active RTP tasks.
7. **Undefined variables in conditions** are treated as literals (so `x IS 5` works); only
   arithmetic expressions warn on undefined names.
8. Sub-millisecond timing on a desktop OS should be confirmed with an external measurement.
   For hard sub-ms guarantees, offload the trigger to a microcontroller or the amplifier's
   own trigger port.

## Roadmap

- **Display layer**: SDL2 window, assets preloaded to GPU memory, dedicated display thread,
  `DISP_FLIP` event with the real flip time, `FREE_RUNNING` and `VSYNC_TRIGGER` modes
  (design in `docs/REDSLANG_DISPLAY_ARCHITECTURE.txt`).
- **OS-level enforcement**: thread priority, core affinity, timer resolution, MMCSS (Windows),
  a `--realtime` switch, and the applied settings recorded in `RUN_INFO`.
- **Real input**: keyboard/button-box/serial response capture.
- **Hardware validation**: loopback and photodiode timing measurements, published with results.
- Run-ID placeholders in filenames (for example `data_{run_id}.csv`).
- Overlap checking for RTP tasks.

## Repository layout

```
redslang/
├── README.md
├── LICENSE
├── .gitignore
├── CHANGELOG.md
├── redslang_compiler.py
├── redslang_runtime.c
├── run_tests.py
├── examples/
│   ├── fixes_test.rsl
│   ├── edge_case_test.rsl
│   └── schedule_dual_test.rsl
└── docs/
    └── REDSLANG_DISPLAY_ARCHITECTURE.txt
```

If you keep the tests in `examples/`, make `run_tests.py` point at that folder (it currently
expects the `.rsl` files next to it).

## Contributing

Issues and pull requests are welcome. Please run `python run_tests.py` before submitting, and
state which platform you tested on. Timing-related changes should include the TSV evidence.

## License

MIT. See [LICENSE](LICENSE).
## Acknowledgements

Built at the intersection of neuroscience, software and hardware for research use.
