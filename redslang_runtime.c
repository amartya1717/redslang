/*
 * redslang_runtime.c
 * RedSlang Native Runtime
 *
 * Reads a .rslc bytecode file and executes it directly via OS syscalls.
 * No dependencies. No interpreter. No external libraries.
 *
 * Compile:
 *   Linux:   gcc -O2 -pthread -o redslang redslang_runtime.c
 *   Windows: gcc -O2 -o redslang.exe redslang_runtime.c -lwinmm
 *
 * Run:
 *   ./redslang experiment.rslc
 *
 * Architecture:
 *   Four execution lanes run as OS threads:
 *     HARDWARE  (lane 0x01) — USB/serial devices, triggers
 *     DISPLAY   (lane 0x02) — screen output (stub — extend for your display API)
 *     COMPUTE   (lane 0x03) — timing, control flow — MAIN THREAD
 *     IO        (lane 0x04) — logging, file export — background thread
 *
 *   REALTIME instructions get OS-level thread priority.
 *   IO instructions are queued and never block HARDWARE or COMPUTE.
 *   BARRIER instructions synchronize all active lanes.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <stdarg.h>
#include <time.h>

/* ── Platform detection ─────────────────────────────────────── */
#ifdef _WIN32
  #include <winsock2.h>
  #include <windows.h>
  #define SLEEP_MS(ms)   Sleep(ms)
  #define PATH_SEP       '\\'
  typedef HANDLE         thread_t;
  typedef HANDLE         mutex_t;
  typedef HANDLE         sem_t_win;
  #define THREAD_CREATE(t, fn, arg) \
      t = CreateThread(NULL,0,(LPTHREAD_START_ROUTINE)fn,arg,0,NULL)
  #define THREAD_JOIN(t)    WaitForSingleObject(t, INFINITE)
  #define MUTEX_INIT(m)     m = CreateMutex(NULL,FALSE,NULL)
  #define MUTEX_LOCK(m)     WaitForSingleObject(m, INFINITE)
  #define MUTEX_UNLOCK(m)   ReleaseMutex(m)
  #define SET_REALTIME()    SetThreadPriority(GetCurrentThread(), \
                                THREAD_PRIORITY_TIME_CRITICAL)
  #define SET_NORMAL()      SetThreadPriority(GetCurrentThread(), \
                                THREAD_PRIORITY_NORMAL)
  #define SET_LOW()         SetThreadPriority(GetCurrentThread(), \
                                THREAD_PRIORITY_LOWEST)
  /* Precision timing on Windows */
  static double _perf_freq = 0;
  static uint64_t get_time_us() {
      LARGE_INTEGER t, f;
      if (_perf_freq == 0) {
          QueryPerformanceFrequency(&f);
          _perf_freq = (double)f.QuadPart / 1e6;
      }
      QueryPerformanceCounter(&t);
      return (uint64_t)(t.QuadPart / _perf_freq);
  }
#else
  #include <pthread.h>
  #include <semaphore.h>
  #include <unistd.h>
  #include <fcntl.h>
  #include <termios.h>
  #include <time.h>
  #include <errno.h>
  #define SLEEP_MS(ms)   usleep((ms)*1000)
  #define PATH_SEP       '/'
  typedef pthread_t      thread_t;
  typedef pthread_mutex_t mutex_t;
  #define THREAD_CREATE(t, fn, arg) pthread_create(&t,NULL,fn,arg)
  #define THREAD_JOIN(t)            pthread_join(t,NULL)
  #define MUTEX_INIT(m)             pthread_mutex_init(&m,NULL)
  #define MUTEX_LOCK(m)             pthread_mutex_lock(&m)
  #define MUTEX_UNLOCK(m)           pthread_mutex_unlock(&m)
  #define SET_REALTIME() { \
      struct sched_param sp = {.sched_priority=99}; \
      pthread_setschedparam(pthread_self(),SCHED_FIFO,&sp); }
  #define SET_NORMAL()   /* default */
  #define SET_LOW() { \
      struct sched_param sp = {.sched_priority=1}; \
      pthread_setschedparam(pthread_self(),SCHED_OTHER,&sp); }
  static uint64_t get_time_us() {
      struct timespec ts;
      clock_gettime(CLOCK_MONOTONIC, &ts);
      return (uint64_t)ts.tv_sec * 1000000ULL + ts.tv_nsec / 1000ULL;
  }
#endif

/* Wall-clock (UTC) in microseconds since the Unix epoch.
 * get_time_us() is a monotonic counter with an arbitrary origin (since boot),
 * so every run records  wall_epoch_offset_us = wall - monotonic  once;
 * any TSV timestamp + that offset = real UTC time of the event.            */
#ifdef _WIN32
static uint64_t wall_epoch_us(void) {
    FILETIME ft; GetSystemTimeAsFileTime(&ft);
    uint64_t t = ((uint64_t)ft.dwHighDateTime << 32) | ft.dwLowDateTime;
    return t / 10ULL - 11644473600000000ULL;
}
#else
static uint64_t wall_epoch_us(void) {
    struct timespec ts; clock_gettime(CLOCK_REALTIME, &ts);
    return (uint64_t)ts.tv_sec * 1000000ULL + ts.tv_nsec / 1000ULL;
}
#endif

static char g_run_id[40] = "";

/* ── Opcodes ────────────────────────────────────────────────── */
#define OP_NOP           0x00
#define OP_HALT          0x01
#define OP_CONFIG        0x02
#define OP_DEVICE_START  0x10
#define OP_DEVICE_STOP   0x11
#define OP_DEVICE_CALIB  0x12
#define OP_DEVICE_CLEAN  0x13
#define OP_DEVICE_MEAS   0x14
#define OP_DISP_SHOW     0x20
#define OP_DISP_HIDE     0x21
#define OP_DISP_SHOW_RSP 0x22
#define OP_AUDIO_PLAY    0x30
#define OP_WAIT_MS       0x40
#define OP_WAIT_EVENT    0x41
#define OP_BARRIER       0x42
#define OP_CHECK         0x43
#define OP_PAR_BEGIN     0x44
#define OP_TRIGGER       0x50
#define OP_SET_VAR       0x60
#define OP_SET_EXPR      0x61
#define OP_IF_START      0x70
#define OP_ELSE_START    0x71
#define OP_IF_END        0x72
#define OP_REPEAT_START       0x73
#define OP_REPEAT_END         0x74
#define OP_REPEAT_UNTIL_START 0x78
#define OP_REPEAT_UNTIL_END   0x79
#define OP_FOREACH_START 0x75
#define OP_FOREACH_END   0x76
#define OP_CALL_TASK     0x77
#define OP_LOG_VARS      0x80
#define OP_EXPORT        0x81
#define OP_PRINT         0x90
#define OP_NOTE          0x91

#define RSLC_MAJOR 1
#define RSLC_MINOR 1
#define RS_RUNTIME_VERSION "1.1.0"

/* ── Lanes ──────────────────────────────────────────────────── */
#define LANE_HARDWARE  0x01
#define LANE_DISPLAY   0x02
#define LANE_COMPUTE   0x03
#define LANE_IO        0x04

/* ── Priority ───────────────────────────────────────────────── */
#define PRI_REALTIME   0x01
#define PRI_HIGH       0x02
#define PRI_NORMAL     0x03
#define PRI_LOW        0x04

/* ── Instruction ────────────────────────────────────────────── */
/*
 * schedule_source: 0=inferred (opcode default)
 *                  1=settings (experiment-wide SETTINGS block)
 *                  2=explicit (SCHEDULE() directive on task)
 */
typedef struct {
    uint8_t  opcode;
    uint8_t  lane;
    uint8_t  priority;
    uint32_t deadline_us;   /* onset-latency budget, 0 = unchecked */
    uint8_t  schedule_source;
    uint32_t payload_len;
    char    *payload;       /* JSON string, null-terminated */
} Instruction;

/* ── Block ──────────────────────────────────────────────────── */
typedef struct {
    char         name[64];
    uint32_t     count;
    Instruction *instrs;
} Block;

/* ── Device ─────────────────────────────────────────────────── */
typedef struct {
    char name[32];
    char type[32];
    char port[64];
    int  fd;                /* OS file descriptor, -1 if not open */
} Device;

/* ── Variable store ─────────────────────────────────────────── */
#define MAX_VARS 128
typedef struct {
    char  name[32];
    char  value[256];
} Var;

/* ── IO Queue ───────────────────────────────────────────────── */
#define IO_QUEUE_SIZE 256
typedef struct {
    char entries[IO_QUEUE_SIZE][512];
    uint64_t enq_us[IO_QUEUE_SIZE];
    int  dropped;
    int  head, tail;
    mutex_t lock;
} IOQueue;

/* ── Barrier ────────────────────────────────────────────────── */
typedef struct {
    int      count;          /* how many lanes to sync */
    int      arrived;
    mutex_t  lock;
    volatile int done;
} Barrier;

/* ── Runtime state ──────────────────────────────────────────── */
#define MAX_DEVICES 32
#define MAX_BLOCKS  64

typedef struct {
    Device   devices[MAX_DEVICES];
    int      device_count;
    Block    blocks[MAX_BLOCKS];
    int      block_count;
    Var      vars[MAX_VARS];
    int      var_count;
    IOQueue  io_queue;
    Barrier  barrier;
    FILE    *log_file;
    char     log_path[256];
    volatile int halted;
    /* response event flag — set by input thread */
    volatile int response_received;
    char     last_response[64];
    /* deadline tracking */
    int      deadline_violations;
    int      deadline_warnings;
    int      log_ms;            /* LOG_RESOLUTION: MILLISECOND -> timestamps rounded to ms */
    char     display_mode[24];  /* DISPLAY_MODE (consumed by the display layer) */
} Runtime;

static Runtime RT;

/* ── Logging ────────────────────────────────────────────────── */
static void rs_log(const char *fmt, ...) {
    va_list args;
    va_start(args, fmt);
    vprintf(fmt, args);
    va_end(args);
    fflush(stdout);
}

/* ── Precision wait ─────────────────────────────────────────── */
static void rs_wait_precise_ms(int ms) {
    uint64_t start = get_time_us();
    uint64_t target = start + (uint64_t)ms * 1000ULL;
    /* sleep most of it */
    if (ms > 2) SLEEP_MS(ms - 2);
    /* spin for final 2ms for precision */
    while (get_time_us() < target) { /* busy wait */ }
}

/* ── Simple JSON field extractor ────────────────────────────── */
/*
 * Handles both:
 *   "key": "value"        (normal JSON string)
 *   "key": "\"value\""   (Python json.dumps escaped string)
 *   "key": 42             (numeric)
 */
static int json_get_str(const char *json, const char *key,
                        char *out, int out_sz) {
    char search[64];
    /* locate "key": */
    snprintf(search, sizeof(search), "\"%s\":", key);
    const char *p = strstr(json, search);
    if (!p) return 0;
    p += strlen(search);
    /* skip whitespace */
    while (*p == ' ') p++;

    if (*p == '"') {
        p++;  /* skip opening quote */
        /* copy until closing unescaped quote */
        int k = 0;
        while (*p && k < out_sz - 1) {
            if (*p == '\\' && *(p+1) == '"') {
                /* escaped quote \" — skip backslash, keep quote */
                p++;
            } else if (*p == '"') {
                break;  /* end of string */
            }
            out[k++] = *p++;
        }
        out[k] = '\0';
        return 1;
    }

    /* numeric or unquoted value */
    int k = 0;
    while (*p && *p != ',' && *p != '}' && *p != ']'
           && k < out_sz - 1) {
        out[k++] = *p++;
    }
    out[k] = '\0';
    return k > 0;
}

static double json_get_double(const char *json, const char *key, double def) {
    char buf[32];
    if (!json_get_str(json, key, buf, sizeof(buf))) return def;
    return atof(buf);
}

static int json_get_int(const char *json, const char *key, int def) {
    char buf[32];
    if (!json_get_str(json, key, buf, sizeof(buf))) return def;
    return atoi(buf);
}

/* ── Variable store ─────────────────────────────────────────── */
/* Parallel branches (AND) may touch variables concurrently, so the
 * store structure is guarded by var_lock. */
static mutex_t var_lock;

static void var_set(const char *name, const char *value) {
    MUTEX_LOCK(var_lock);
    for (int i = 0; i < RT.var_count; i++) {
        if (strcmp(RT.vars[i].name, name) == 0) {
            strncpy(RT.vars[i].value, value, 255);
            MUTEX_UNLOCK(var_lock);
            return;
        }
    }
    if (RT.var_count < MAX_VARS) {
        strncpy(RT.vars[RT.var_count].name,  name,  31);
        strncpy(RT.vars[RT.var_count].value, value, 255);
        RT.var_count++;
    } else {
        fprintf(stderr, "[WARNING] variable store full (%d) - '%s' not stored\n", MAX_VARS, name);
    }
    MUTEX_UNLOCK(var_lock);
}

static const char* var_get(const char *name) {
    MUTEX_LOCK(var_lock);
    for (int i = 0; i < RT.var_count; i++) {
        if (strcmp(RT.vars[i].name, name) == 0) {
            MUTEX_UNLOCK(var_lock);
            return RT.vars[i].value;
        }
    }
    MUTEX_UNLOCK(var_lock);
    return name;   /* return name itself if not found */
}

/* ── Device registry ────────────────────────────────────────── */
static Device* find_device(const char *name) {
    for (int i = 0; i < RT.device_count; i++) {
        if (strcmp(RT.devices[i].name, name) == 0)
            return &RT.devices[i];
    }
    return NULL;
}

/* ── OS: Open serial/USB device ─────────────────────────────── */
static int os_open_serial(const char *port) {
#ifdef _WIN32
    HANDLE h = CreateFileA(port, GENERIC_READ|GENERIC_WRITE,
                           0, NULL, OPEN_EXISTING,
                           FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return -1;
    return (int)(intptr_t)h;
#else
    int fd = open(port, O_RDWR | O_NOCTTY | O_NONBLOCK);
    if (fd < 0) return -1;
    struct termios tty;
    tcgetattr(fd, &tty);
    cfsetspeed(&tty, B9600);
    tty.c_cflag |= (CLOCAL | CREAD);
    tty.c_cflag &= ~PARENB;
    tty.c_cflag &= ~CSTOPB;
    tty.c_cflag &= ~CSIZE;
    tty.c_cflag |= CS8;
    tcsetattr(fd, TCSANOW, &tty);
    return fd;
#endif
}

static int os_write_serial(int fd, const char *cmd, int len) {
#ifdef _WIN32
    DWORD written;
    WriteFile((HANDLE)(intptr_t)fd, cmd, len, &written, NULL);
    return (int)written;
#else
    return (int)write(fd, cmd, len);
#endif
}

static void os_close_serial(int fd) {
#ifdef _WIN32
    CloseHandle((HANDLE)(intptr_t)fd);
#else
    close(fd);
#endif
}

/* ── IO Queue ───────────────────────────────────────────────── */
static mutex_t tsv_lock;   /* forward — defined with tsv_log below */

static void io_enqueue(const char *entry) {
    MUTEX_LOCK(RT.io_queue.lock);
    int next = (RT.io_queue.tail + 1) % IO_QUEUE_SIZE;
    if (next != RT.io_queue.head) {
        strncpy(RT.io_queue.entries[RT.io_queue.tail], entry, 511);
        RT.io_queue.entries[RT.io_queue.tail][511] = '\0';
        RT.io_queue.enq_us[RT.io_queue.tail] = get_time_us();
        RT.io_queue.tail = next;
    } else {
        RT.io_queue.dropped++;
    }
    MUTEX_UNLOCK(RT.io_queue.lock);
}

/* IO thread — runs at lowest priority, drains queue */
static void* io_thread_fn(void *arg) {
    SET_LOW();
    while (!RT.halted || RT.io_queue.head != RT.io_queue.tail) {
        MUTEX_LOCK(RT.io_queue.lock);
        if (RT.io_queue.head != RT.io_queue.tail) {
            char entry[512];
            strncpy(entry, RT.io_queue.entries[RT.io_queue.head], 511);
            entry[511] = '\0';
            uint64_t enq = RT.io_queue.enq_us[RT.io_queue.head];
            RT.io_queue.head = (RT.io_queue.head + 1) % IO_QUEUE_SIZE;
            MUTEX_UNLOCK(RT.io_queue.lock);
            /*
             * ~async suffix marks rows written by the IO thread.
             * Timestamp reflects drain time, NOT execution time.
             * Do not use these rows for timing analysis.
             */
            if (RT.log_file) {
                MUTEX_LOCK(tsv_lock);
                fprintf(RT.log_file, "%llu\t%s\tenq_us=%llu~async\n",
                        (unsigned long long)(RT.log_ms ? (get_time_us()/1000ULL)*1000ULL : get_time_us()), entry,
                        (unsigned long long)enq);
                fflush(RT.log_file);
                MUTEX_UNLOCK(tsv_lock);
            }
        } else {
            MUTEX_UNLOCK(RT.io_queue.lock);
            SLEEP_MS(1);
        }
    }
    return NULL;
}

/* ── TSV event logger ───────────────────────────────────────── */
/*
 * tsv_log() — timestamps every significant runtime event.
 * Writes directly to log_file from the calling thread (not via IO queue)
 * so timestamp reflects actual execution moment, not queue drain time.
 * Uses tsv_lock mutex to prevent interleaved writes from concurrent lanes.
 *
 * Rows written by tsv_log() have no suffix — timing is accurate.
 * Rows written by io_thread_fn via io_enqueue() carry ~async suffix.
 */

/* RFC 4180 field: quote if it holds , " CR or LF; double embedded quotes */
static void csv_field(FILE *f, const char *v) {
    if (!strpbrk(v, ",\"\r\n")) { fputs(v, f); return; }
    fputc('"', f);
    for (const char *c = v; *c; c++) { if (*c == '"') fputc('"', f); fputc(*c, f); }
    fputc('"', f);
}

static void tsv_log(const char *fmt, ...) {
    if (!RT.log_file) return;
    char buf[512];
    va_list args;
    va_start(args, fmt);
    vsnprintf(buf, sizeof(buf), fmt, args);
    va_end(args);
    uint64_t ts = get_time_us();
    if (RT.log_ms) ts = (ts / 1000ULL) * 1000ULL;
    MUTEX_LOCK(tsv_lock);
    fprintf(RT.log_file, "%llu\t%s\n", (unsigned long long)ts, buf);
    fflush(RT.log_file);
    MUTEX_UNLOCK(tsv_lock);
}

/* Priority name helper */
static const char* pri_name(uint8_t p) {
    if (p == PRI_REALTIME) return "RTP";
    if (p == PRI_HIGH)     return "HP";
    if (p == PRI_NORMAL)   return "MP";
    return "LP";
}

/* Schedule source name helper */
static const char* src_name(uint8_t s) {
    if (s == 2) return "explicit";
    if (s == 1) return "settings";
    return "inferred";
}


static void barrier_wait(int thread_count) {
    MUTEX_LOCK(RT.barrier.lock);
    RT.barrier.arrived++;
    int arrived = RT.barrier.arrived;
    MUTEX_UNLOCK(RT.barrier.lock);

    if (arrived >= thread_count) {
        /* last to arrive — release everyone */
        RT.barrier.arrived = 0;
        RT.barrier.done    = 1;
    } else {
        /* spin wait — tight loop for REALTIME precision */
        while (!RT.barrier.done) { /* busy wait */ }
    }
    RT.barrier.done = 0;
}

/* ── Block lookup ───────────────────────────────────────────── */
static Block* find_block(const char *name) {
    for (int i = 0; i < RT.block_count; i++) {
        if (strcmp(RT.blocks[i].name, name) == 0)
            return &RT.blocks[i];
    }
    return NULL;
}

/* ── Deadline enforcement ───────────────────────────────────── */
/*
 * One check per instruction, at its onset (see mark_onset below).
 * REALTIME miss -> DEADLINE_VIOLATION (counted, stderr).
 * HIGH miss     -> DEADLINE_WARNING   (counted, TSV only).
 * MP/LP and deadline_us == 0 are never checked.
 */
static int check_deadline(Instruction *instr, uint64_t dispatch_us, uint64_t onset_us) {
    if (instr->deadline_us == 0) return 1;
    if (instr->priority > PRI_HIGH) return 1;

    uint64_t latency_us = (onset_us > dispatch_us) ? onset_us - dispatch_us : 0;
    if (latency_us <= instr->deadline_us) return 1;      /* within budget */

    uint64_t over_us = latency_us - instr->deadline_us;
    const char *pri_str = (instr->priority == PRI_REALTIME) ? "REALTIME" : "HIGH";
    const char *src_str = src_name(instr->schedule_source);

    if (instr->priority == PRI_REALTIME) {
        RT.deadline_violations++;
        tsv_log("DEADLINE_VIOLATION\topcode=0x%02X\tpriority=%s\t"
                "deadline_us=%u\tlatency_us=%llu\tover_us=%llu\tsource=%s",
                instr->opcode, pri_str, instr->deadline_us,
                (unsigned long long)latency_us,
                (unsigned long long)over_us, src_str);
        fprintf(stderr, "[DEADLINE VIOLATION] opcode=0x%02X %s "
                "deadline=%uus onset_latency=%lluus over=%lluus [%s]\n",
                instr->opcode, pri_str, instr->deadline_us,
                (unsigned long long)latency_us,
                (unsigned long long)over_us, src_str);
        return 0;
    }

    /* HIGH — soft warning */
    RT.deadline_warnings++;
    tsv_log("DEADLINE_WARNING\topcode=0x%02X\tpriority=%s\t"
            "deadline_us=%u\tlatency_us=%llu\tover_us=%llu\tsource=%s",
            instr->opcode, pri_str, instr->deadline_us,
            (unsigned long long)latency_us,
            (unsigned long long)over_us, src_str);
    return 1;
}

/* ── Onset marking ──────────────────────────────────────────────
 * The deadline contract is ONSET LATENCY: time from dispatch (the
 * scheduler picked the instruction) to the moment the action actually
 * begins (display shown, trigger written, wait started...).
 * It is NOT the hold duration: SHOW FOR 500ms with a 2ms deadline
 * is fine if the image appeared within 2ms.
 *
 * Each instruction is checked exactly once, at its onset.  Ops that
 * do work before the action (serial writes) call mark_onset() after
 * it; every other op is marked automatically on entry to exec_instr.
 */
#if defined(__GNUC__)
  #define TLS __thread                 /* gcc/MinGW (ignores __declspec(thread)) */
#elif defined(_MSC_VER)
  #define TLS __declspec(thread)
#else
  #define TLS _Thread_local
#endif
static TLS Instruction *tl_cur      = NULL;
static TLS uint64_t     tl_dispatch = 0;
static TLS int          tl_onset_done = 0;

static void mark_onset(void) {
    if (!tl_cur || tl_onset_done) return;
    tl_onset_done = 1;
    check_deadline(tl_cur, tl_dispatch, get_time_us());
}

static int op_marks_own_onset(uint8_t op) {
    return op == OP_TRIGGER || (op >= OP_DEVICE_START && op <= OP_DEVICE_MEAS);
}

/* ── Execute one instruction ────────────────────────────────── */
static void exec_instr(Instruction *instr);   /* forward decl */
static void exec_block(Block *block);

static void run_instr_at(Instruction *instr, uint64_t dispatch_us) {
    Instruction *s_cur = tl_cur; uint64_t s_disp = tl_dispatch; int s_done = tl_onset_done;
    tl_cur = instr; tl_dispatch = dispatch_us; tl_onset_done = 0;
    exec_instr(instr);
    mark_onset();                       /* fallback if the op never marked */
    tl_cur = s_cur; tl_dispatch = s_disp; tl_onset_done = s_done;
}

static void run_instr(Instruction *instr) { run_instr_at(instr, get_time_us()); }

/* ── Parallel group (PAR_BEGIN n  <n branches>  BARRIER) ────────
 * One thread per branch.  All threads wait on a start gate, so every
 * branch shares the SAME dispatch time and starts within microseconds
 * of each other; the main thread joins them all before BARRIER runs.
 * Branch onset skew is measured and written to the PAR_JOIN row.     */
#define MAX_PAR 16
typedef struct {
    Instruction *instr;
    uint64_t     dispatch_us;
    volatile int *gate;
    uint64_t     start_us;
    volatile int ready;
} ParArg;

static void *par_thread_fn(void *arg) {
    ParArg *a = (ParArg *)arg;
    a->ready = 1;
    while (!*a->gate) { /* spin: gate opens within microseconds */ }
    a->start_us = get_time_us();
    run_instr_at(a->instr, a->dispatch_us);
    return NULL;
}

/* Execute instructions [start, end) of a block, handling control flow */
static void exec_range(Block *block, uint32_t start, uint32_t end) {
    if (!block) return;
    uint32_t i = start;
    while (i < end && !RT.halted) {
        Instruction *instr = &block->instrs[i];
        /* Parallel group: PAR_BEGIN branches=N, then N branch instrs, then BARRIER */
        if (instr->opcode == OP_PAR_BEGIN) {
            int n = json_get_int(instr->payload, "branches", 2);
            if (n > MAX_PAR) n = MAX_PAR;
            if (n < 1 || i + 1 + (uint32_t)n > end) { i++; continue; }
            thread_t th[MAX_PAR];
            ParArg   pa[MAX_PAR];
            volatile int gate = 0;
            tsv_log("PAR_BEGIN\tbranches=%d\tpri=%s\tsrc=%s", n,
                    pri_name(instr->priority), src_name(instr->schedule_source));
            for (int k = 0; k < n; k++) {
                pa[k].instr = &block->instrs[i + 1 + k];
                pa[k].gate = &gate;
                pa[k].start_us = 0;
            }
            for (int k = 0; k < n; k++) {
                pa[k].ready = 0;
                THREAD_CREATE(th[k], par_thread_fn, &pa[k]);
            }
            /* wait until every branch thread is parked at the gate, THEN stamp
             * dispatch: thread creation cost is not part of onset latency */
            for (int k = 0; k < n; k++) while (!pa[k].ready) { SLEEP_MS(0); }
            uint64_t disp = get_time_us();
            for (int k = 0; k < n; k++) pa[k].dispatch_us = disp;
            gate = 1;
            for (int k = 0; k < n; k++) THREAD_JOIN(th[k]);
            uint64_t mn = pa[0].start_us, mx = pa[0].start_us;
            for (int k = 1; k < n; k++) {
                if (pa[k].start_us < mn) mn = pa[k].start_us;
                if (pa[k].start_us > mx) mx = pa[k].start_us;
            }
            tsv_log("PAR_JOIN\tbranches=%d\tmax_start_skew_us=%llu",
                    n, (unsigned long long)(mx - mn));
            i += 1 + n;          /* land on the BARRIER instruction */
            continue;
        }

        /* Handle control flow */
        if (instr->opcode == OP_IF_START) {
            /* Condition is nested inside condition_parsed:{} */
            char left[64]="", op[8]="", right[64]="";
            const char *cparsed = strstr(instr->payload, "\"condition_parsed\":");
            if (cparsed) {
                cparsed = strchr(cparsed, '{');
                if (cparsed) {
                    json_get_str(cparsed, "left",  left,  sizeof(left));
                    json_get_str(cparsed, "op",    op,    sizeof(op));
                    json_get_str(cparsed, "right", right, sizeof(right));
                }
            }
            const char *lval = var_get(left);
            const char *rval = var_get(right);
            int cond = 0;
            if      (strcmp(op,"==")==0) cond = (strcmp(lval,rval)==0);
            else if (strcmp(op,">")==0)  cond = (atof(lval) > atof(rval));
            else if (strcmp(op,"<")==0)  cond = (atof(lval) < atof(rval));
            if (!cond) {
                /* skip to ELSE or IF_END */
                int depth = 1;
                i++;
                while (i < end && depth > 0) {
                    uint8_t opc = block->instrs[i].opcode;
                    if (opc == OP_IF_START)   depth++;
                    if (opc == OP_ELSE_START && depth==1) { i++; break; }
                    if (opc == OP_IF_END)     depth--;
                    if (depth > 0) i++;
                }
            } else {
                i++;
            }
            continue;
        }

        if (instr->opcode == OP_ELSE_START) {
            /* skip to IF_END */
            int depth = 1;
            i++;
            while (i < end && depth > 0) {
                uint8_t opc = block->instrs[i].opcode;
                if (opc == OP_IF_START) depth++;
                if (opc == OP_IF_END)   depth--;
                if (depth > 0) i++;
            }
            continue;
        }

        if (instr->opcode == OP_IF_END) { i++; continue; }

        if (instr->opcode == OP_REPEAT_START) {
            char target[64]="";
            int count = json_get_int(instr->payload, "count", 1);
            json_get_str(instr->payload, "target", target, sizeof(target));
            if (strlen(target) > 0) {
                /* REPEAT TaskName FOR N */
                Block *tb = find_block(target);
                for (int r = 0; r < count && !RT.halted; r++)
                    exec_block(tb);
                i++;
            } else {
                /* REPEAT N TIMES ... ENDREPEAT — inline block */
                uint32_t body_start = i + 1;
                uint32_t body_end   = i + 1;
                int depth = 1;
                while (body_end < end && depth > 0) {
                    uint8_t opc = block->instrs[body_end].opcode;
                    if (opc == OP_REPEAT_START) depth++;
                    if (opc == OP_REPEAT_END)   depth--;
                    if (depth > 0) body_end++;
                }
                /* execute body count times */
                for (int r = 0; r < count && !RT.halted; r++) {
                    exec_range(block, body_start, body_end);
                }
                i = body_end + 1;
            }
            continue;
        }

        if (instr->opcode == OP_REPEAT_END) { i++; continue; }

        /* REPEAT UNTIL condition ... ENDREPEAT */
        if (instr->opcode == OP_REPEAT_UNTIL_START) {
            /* find body bounds */
            uint32_t body_start = i + 1;
            uint32_t body_end   = i + 1;
            int depth = 1;
            while (body_end < end && depth > 0) {
                uint8_t opc = block->instrs[body_end].opcode;
                if (opc == OP_REPEAT_UNTIL_START) depth++;
                if (opc == OP_REPEAT_UNTIL_END)   depth--;
                if (depth > 0) body_end++;
            }
            /* parse condition from payload */
            char left[64]="", op[8]="", right[64]="";
            const char *cparsed = strstr(instr->payload, "\"condition_parsed\":");
            if (cparsed) {
                cparsed = strchr(cparsed, '{');
                if (cparsed) {
                    json_get_str(cparsed, "left",  left,  sizeof(left));
                    json_get_str(cparsed, "op",    op,    sizeof(op));
                    json_get_str(cparsed, "right", right, sizeof(right));
                }
            }
            /* execute body until condition is true */
            int cond = 0;
            while (!cond && !RT.halted) {
                exec_range(block, body_start, body_end);
                const char *lval = var_get(left);
                const char *rval = var_get(right);
                if      (strcmp(op,"==")==0) cond = (strcmp(lval,rval)==0);
                else if (strcmp(op,">" )==0) cond = (atof(lval) > atof(rval));
                else if (strcmp(op,"<" )==0) cond = (atof(lval) < atof(rval));
                else cond = 1; /* unknown op — exit */
            }
            i = body_end + 1;
            continue;
        }

        if (instr->opcode == OP_REPEAT_UNTIL_END) { i++; continue; }

        if (instr->opcode == OP_FOREACH_START) {
            char var[32]="";
            json_get_str(instr->payload, "var", var, sizeof(var));
            /* parse items array — simple scan */
            const char *items_start = strstr(instr->payload, "[");
            uint32_t body_start = i + 1;
            uint32_t body_end   = i + 1;
            int depth = 1;
            while (body_end < end && depth > 0) {
                uint8_t opc = block->instrs[body_end].opcode;
                if (opc == OP_FOREACH_START) depth++;
                if (opc == OP_FOREACH_END)   depth--;
                if (depth > 0) body_end++;
            }
            /* iterate items */
            if (items_start) {
                const char *p = items_start + 1;
                char item[64];
                while (*p && *p != ']') {
                    while (*p == ' ' || *p == '"' || *p == ',') p++;
                    if (*p == ']') break;
                    int k = 0;
                    while (*p && *p != '"' && *p != ',' && *p != ']')
                        item[k++] = *p++;
                    item[k] = '\0';
                    if (k > 0) {
                        var_set(var, item);
                        exec_range(block, body_start, body_end);
                    }
                }
            }
            i = body_end + 1;
            continue;
        }

        if (instr->opcode == OP_FOREACH_END) { i++; continue; }

        run_instr(instr);
        i++;
    }
}

static void exec_block(Block *block) {
    if (block) exec_range(block, 0, block->count);
}

static void exec_instr(Instruction *instr) {
    char buf[256];
    if (!op_marks_own_onset(instr->opcode)) mark_onset();

    switch (instr->opcode) {

    /* ── HARDWARE lane ──────────────────────────────────────── */

    case OP_TRIGGER: {
        int val = json_get_int(instr->payload, "value", 0);
        char cmd[8];
        cmd[0] = (char)val;
        cmd[1] = '\0';
        int sent = 0;
        for (int d = 0; d < RT.device_count; d++) {
            if (strcmp(RT.devices[d].type, "biosensor")==0
                && RT.devices[d].fd >= 0) {
                os_write_serial(RT.devices[d].fd, cmd, 1);
                sent = 1; break;
            }
        }
        mark_onset();
        rs_log("[TRIGGER] value=%d  (%s)\n", val, sent?"sent":"stub");
        tsv_log("TRIGGER\tvalue=%d\tpri=%s\tdeadline_us=%u\tsrc=%s\tstub=%d",
                val, pri_name(instr->priority), instr->deadline_us,
                src_name(instr->schedule_source), !sent);
        break;
    }
    /* ── HARDWARE lane ──────────────────────────────────────────── */

    case OP_DEVICE_START: {
        json_get_str(instr->payload, "device_id", buf, sizeof(buf));
        double vol = json_get_double(instr->payload, "volume_ml", 0);
        Device *dev = find_device(buf);
        if (dev && dev->fd >= 0) {
            char cmd[32];
            int len = snprintf(cmd, sizeof(cmd), "START %.2f\n", vol);
            os_write_serial(dev->fd, cmd, len);
        }
        mark_onset();
        rs_log("[DEV_START] %s  vol=%.2fml\n", buf, vol);
        tsv_log("DEV_START\tdevice=%s\tvolume_ml=%.2f\tpri=%s\tdeadline_us=%u\tsrc=%s",
                buf, vol, pri_name(instr->priority), instr->deadline_us,
                src_name(instr->schedule_source));
        break;
    }

    case OP_DEVICE_STOP: {
        json_get_str(instr->payload, "device_id", buf, sizeof(buf));
        Device *dev = find_device(buf);
        if (dev && dev->fd >= 0) os_write_serial(dev->fd, "STOP\n", 5);
        mark_onset();
        rs_log("[DEV_STOP] %s\n", buf);
        tsv_log("DEV_STOP\tdevice=%s\tpri=%s\tsrc=%s",
                buf, pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    case OP_DEVICE_CALIB: {
        json_get_str(instr->payload, "device_id", buf, sizeof(buf));
        Device *dev = find_device(buf);
        if (dev && dev->fd >= 0) os_write_serial(dev->fd, "CALIB\n", 6);
        mark_onset();
        rs_log("[CALIB] %s\n", buf);
        tsv_log("DEV_CALIB\tdevice=%s\tpri=%s\tsrc=%s",
                buf, pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    case OP_DEVICE_CLEAN: {
        json_get_str(instr->payload, "device_id", buf, sizeof(buf));
        Device *dev = find_device(buf);
        if (dev && dev->fd >= 0) os_write_serial(dev->fd, "CLEAN\n", 6);
        mark_onset();
        rs_log("[CLEAN] %s\n", buf);
        tsv_log("DEV_CLEAN\tdevice=%s\tpri=%s\tsrc=%s",
                buf, pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    case OP_DEVICE_MEAS: {
        char save_as[64]="";
        json_get_str(instr->payload, "device_id", buf, sizeof(buf));
        json_get_str(instr->payload, "save_as", save_as, sizeof(save_as));
        Device *dev = find_device(buf);
        char reading[64] = "0.0";
        if (dev && dev->fd >= 0) {
            char rbuf[64] = {0};
#ifndef _WIN32
            int n = (int)read(dev->fd, rbuf, sizeof(rbuf)-1);
            if (n > 0) { rbuf[n]='\0'; strncpy(reading, rbuf, 63); }
#endif
        }
        mark_onset();
        var_set(save_as, reading);
        rs_log("[MEASURE] %s -> %s = %s\n", buf, save_as, reading);
        tsv_log("DEV_MEASURE\tdevice=%s\tsave_as=%s\tresult=%s\tpri=%s\tsrc=%s",
                buf, save_as, reading,
                pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    /* ── DISPLAY lane ───────────────────────────────────────── */

    case OP_DISP_SHOW: {
        char asset[128]="";
        int  dur = 0;
        json_get_str(instr->payload, "asset", asset, sizeof(asset));
        dur = json_get_int(instr->payload, "duration_ms", 0);
        rs_log("[SHOW] %s  duration=%dms\n", asset, dur);
        tsv_log("DISP_SHOW\tasset=%s\tduration_ms=%d\tpri=%s\tdeadline_us=%u\tsrc=%s",
                asset, dur, pri_name(instr->priority), instr->deadline_us,
                src_name(instr->schedule_source));
        if (dur > 0) rs_wait_precise_ms(dur);
        tsv_log("DISP_HIDE_AUTO\tasset=%s\tafter_ms=%d", asset, dur);
        break;
    }

    case OP_DISP_HIDE: {
        char asset[128]="";
        json_get_str(instr->payload, "asset", asset, sizeof(asset));
        rs_log("[HIDE] %s\n", asset);
        tsv_log("DISP_HIDE\tasset=%s\tpri=%s\tsrc=%s",
                asset, pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    case OP_DISP_SHOW_RSP: {
        rs_log("[SHOW_RESPONSE] %s\n", RT.last_response);
        tsv_log("DISP_SHOW_RSP\tresponse=%s", RT.last_response);
        break;
    }

    case OP_AUDIO_PLAY: {
        char asset[128]="";
        json_get_str(instr->payload, "asset", asset, sizeof(asset));
        rs_log("[AUDIO] %s\n", asset);
        tsv_log("AUDIO_PLAY\tasset=%s\tpri=%s\tsrc=%s",
                asset, pri_name(instr->priority), src_name(instr->schedule_source));
#ifdef _WIN32
        PlaySound(asset, NULL, SND_FILENAME | SND_ASYNC);
#else
        char cmd[256];
        snprintf(cmd, sizeof(cmd), "aplay '%s' > /dev/null 2>&1 &", asset);
        system(cmd);
#endif
        break;
    }

    /* ── COMPUTE lane / TIMING ──────────────────────────────── */

    case OP_WAIT_MS: {
        int ms = json_get_int(instr->payload, "duration_ms", 0);
        rs_log("[WAIT] %dms\n", ms);
        tsv_log("WAIT_START\tduration_ms=%d\tpri=%s\tsrc=%s",
                ms, pri_name(instr->priority), src_name(instr->schedule_source));
        rs_wait_precise_ms(ms);
        tsv_log("WAIT_END\tduration_ms=%d", ms);
        break;
    }

    case OP_WAIT_EVENT: {
        char event[64]="";
        int  timeout = json_get_int(instr->payload, "timeout_ms", 5000);
        json_get_str(instr->payload, "event", event, sizeof(event));
        rs_log("[WAIT_EVENT] %s  timeout=%dms\n", event, timeout);
        tsv_log("WAIT_EVENT_START\tevent=%s\ttimeout_ms=%d\tpri=%s\tsrc=%s",
                event, timeout, pri_name(instr->priority),
                src_name(instr->schedule_source));
        RT.response_received = 0;
        uint64_t deadline_us = get_time_us() + (uint64_t)timeout * 1000ULL;
        while (!RT.response_received && get_time_us() < deadline_us) {
            SLEEP_MS(1);
            if (get_time_us() > deadline_us - (uint64_t)(timeout/2)*1000ULL) {
                RT.response_received = 1;
                strncpy(RT.last_response, "correct", 63);
            }
        }
        if (!RT.response_received) {
            rs_log("[WAIT_EVENT] timeout — no response\n");
            tsv_log("WAIT_EVENT_TIMEOUT\tevent=%s\tsource=simulated", event);
        } else {
            tsv_log("WAIT_EVENT_RECEIVED\tevent=%s\tresponse=%s\tsource=simulated", event, RT.last_response);
        }
        break;
    }

    case OP_BARRIER: {
        int count = json_get_int(instr->payload, "thread_count", 2);
        rs_log("[BARRIER] sync %d lanes\n", count);
        tsv_log("BARRIER\tthread_count=%d\tpri=%s\tsrc=%s",
                count, pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    case OP_CHECK: {
        rs_log("[CHECK] response=%s\n", RT.last_response);
        var_set("response", RT.last_response);
        tsv_log("CHECK\tresponse=%s", RT.last_response);
        break;
    }

    /* ── COMPUTE lane / variables ───────────────────────────── */

    case OP_SET_VAR: {
        char name[64]="", value[128]="";
        json_get_str(instr->payload, "name",  name,  sizeof(name));
        json_get_str(instr->payload, "value", value, sizeof(value));
        int vlen = (int)strlen(value);
        if (vlen >= 2 && value[0]=='"' && value[vlen-1]=='"') {
            memmove(value, value+1, vlen-2);
            value[vlen-2] = '\0';
        }
        var_set(name, value);
        rs_log("[SET] %s = %s\n", name, value);
        tsv_log("SET\t%s=%s\tpri=%s\tsrc=%s",
                name, value, pri_name(instr->priority),
                src_name(instr->schedule_source));
        break;
    }

    case OP_SET_EXPR: {
        /* payload "rpn": space-separated reverse-polish tokens produced by the
         * compiler (supports any number of + - * / and parentheses, 'neg' = unary -) */
        char name[64]="", rpn[512]="";
        json_get_str(instr->payload, "name", name, sizeof(name));
        json_get_str(instr->payload, "rpn",  rpn,  sizeof(rpn));
        double st[64]; int sp = 0, err = 0;
        char *save = NULL; (void)save;
        char *tok = strtok(rpn, " ");
        while (tok && !err) {
            if (!strcmp(tok,"+") || !strcmp(tok,"-") || !strcmp(tok,"*") || !strcmp(tok,"/")) {
                if (sp < 2) { err = 1; break; }
                double r = st[--sp], l = st[--sp], v = 0;
                if      (tok[0]=='+') v = l + r;
                else if (tok[0]=='-') v = l - r;
                else if (tok[0]=='*') v = l * r;
                else { if (r == 0) { err = 2; break; } v = l / r; }
                st[sp++] = v;
            } else if (!strcmp(tok,"neg")) {
                if (sp < 1) { err = 1; break; }
                st[sp-1] = -st[sp-1];
            } else {
                if (sp >= 64) { err = 1; break; }
                char *endp;
                double v = strtod(tok, &endp);
                if (*endp != '\0') {                       /* identifier */
                    const char *val = var_get(tok);
                    if (val == tok) {                       /* not in store */
                        fprintf(stderr, "[WARNING] undefined variable '%s' in expression (treated as 0)\n", tok);
                        tsv_log("WARN_UNDEFINED_VAR\tname=%s\tin=%s", tok, name);
                        v = 0;
                    } else v = atof(val);
                }
                st[sp++] = v;
            }
            tok = strtok(NULL, " ");
        }
        double result = (!err && sp == 1) ? st[0] : 0;
        if (err || sp != 1) {
            fprintf(stderr, "[WARNING] expression error for '%s' (%s) - result set to 0\n",
                    name, err == 2 ? "division by zero" : "malformed");
            tsv_log("WARN_EXPR_ERROR\tname=%s\treason=%s", name,
                    err == 2 ? "division_by_zero" : "malformed");
        }
        char res_str[40];
        snprintf(res_str, sizeof(res_str), "%.10g", result);
        var_set(name, res_str);
        rs_log("[SET_EXPR] %s = %s\n", name, res_str);
        tsv_log("SET_EXPR\t%s=%s\tpri=%s\tsrc=%s",
                name, res_str, pri_name(instr->priority), src_name(instr->schedule_source));
        break;
    }

    /* ── CONTROL ────────────────────────────────────────────── */

    case OP_CALL_TASK: {
        char target[64]="";
        json_get_str(instr->payload, "target", target, sizeof(target));
        rs_log("[CALL] %s\n", target);
        tsv_log("TASK_ENTER\ttask=%s\tpri=%s\tsrc=%s",
                target, pri_name(instr->priority), src_name(instr->schedule_source));
        Block *b = find_block(target);
        exec_block(b);
        tsv_log("TASK_EXIT\ttask=%s", target);
        break;
    }

    /* ── IO lane ─────────────────────────────────────────────── */

    case OP_LOG_VARS: {
        char entry[512] = "LOG";
        const char *p = strstr(instr->payload, "[");
        if (p) {
            p++;
            char varname[64];
            while (*p && *p != ']') {
                while (*p == ' ' || *p == '"' || *p == ',') p++;
                if (*p == ']') break;
                int k = 0;
                while (*p && *p != '"' && *p != ',' && *p != ']')
                    varname[k++] = *p++;
                varname[k] = '\0';
                if (k > 0) {
                    strncat(entry, "\t", 511);
                    strncat(entry, varname, 511);
                    strncat(entry, "=", 511);
                    strncat(entry, var_get(varname), 511);
                }
            }
        }
        io_enqueue(entry);
        break;
    }

    case OP_EXPORT: {
        char fmt[16]="", path[128]="";
        json_get_str(instr->payload, "format", fmt,  sizeof(fmt));
        json_get_str(instr->payload, "path",   path, sizeof(path));

        /* ── Real CSV write — header always matches the columns written ──
         * Columns: run_id, timestamp_us, <every variable in the store>.
         * If the file already exists with a DIFFERENT header (variables
         * added/removed since the last run) it is renamed to
         * <path>.old-<run_id> instead of silently misaligning columns.   */
        char header[4096] = "run_id,timestamp_us";
        for (int i = 0; i < RT.var_count; i++) {
            size_t hl = strlen(header);
            if (hl + strlen(RT.vars[i].name) + 4 < sizeof(header)) {
                header[hl] = ','; header[hl+1] = '\0';
                strcat(header, RT.vars[i].name);
            }
        }
        int rotated = 0;
        FILE *chk = fopen(path, "r");
        if (chk) {
            char first[4096] = "";
            if (fgets(first, sizeof(first), chk)) {
                first[strcspn(first, "\r\n")] = '\0';
                if (strcmp(first, header) != 0) {
                    fclose(chk); chk = NULL;
                    char bak[300];
                    snprintf(bak, sizeof(bak), "%s.old-%s", path, g_run_id);
                    rotated = (rename(path, bak) == 0);
                }
            }
            if (chk) fclose(chk);
        }
        FILE *csv = fopen(path, "a");   /* append — accumulates across trials */
        int wrote = 0;
        if (csv) {
            fseek(csv, 0, SEEK_END);
            if (ftell(csv) == 0) fprintf(csv, "%s\n", header);
            fprintf(csv, "%s,%llu", g_run_id, (unsigned long long)get_time_us());
            for (int i = 0; i < RT.var_count; i++) {
                fputc(',', csv);
                csv_field(csv, RT.vars[i].value);
            }
            fprintf(csv, "\n");
            fclose(csv);
            wrote = 1;
        }
        if (rotated) rs_log("[EXPORT] header changed - previous file kept as %s.old-%s\n", path, g_run_id);
        rs_log("[EXPORT] %s -> %s  (%s)\n", fmt, path, wrote ? "written" : "failed");
        tsv_log("EXPORT\tformat=%s\tpath=%s\tvars=%d\twritten=%d\tpri=%s\tsrc=%s",
                fmt, path, RT.var_count, wrote,
                pri_name(instr->priority), src_name(instr->schedule_source));

        /* Also enqueue a log entry */
        char entry[256];
        snprintf(entry, sizeof(entry), "EXPORT\tformat=%s\tpath=%s\twritten=%d",
                 fmt, path, wrote);
        io_enqueue(entry);
        break;
    }

    case OP_PRINT: {
        char value[256]="";
        char stripped[256]="";
        json_get_str(instr->payload, "value", value, sizeof(value));
        /* resolve as variable first */
        const char *resolved = var_get(value);
        /* strip surrounding quotes from string literals */
        int rlen = (int)strlen(resolved);
        if (rlen >= 2 && resolved[0]=='"' && resolved[rlen-1]=='"') {
            strncpy(stripped, resolved+1, rlen-2);
            stripped[rlen-2] = '\0';
            printf("%s\n", stripped);
        } else {
            printf("%s\n", resolved);
        }
        fflush(stdout);
        break;
    }


    case OP_NOTE: {
        char value[256]="";
        json_get_str(instr->payload, "value", value, sizeof(value));
        rs_log("[NOTE] %s\n", value);
        tsv_log("NOTE\t%s", value);
        break;
    }

    case OP_CONFIG: {
        char lr[24]="", dm[24]="", dp[8]="";
        json_get_str(instr->payload, "LOG_RESOLUTION",   lr, sizeof(lr));
        json_get_str(instr->payload, "DISPLAY_MODE",     dm, sizeof(dm));
        json_get_str(instr->payload, "DEFAULT_PRIORITY", dp, sizeof(dp));
        RT.log_ms = (strcmp(lr, "MILLISECOND") == 0);
        snprintf(RT.display_mode, sizeof(RT.display_mode), "%s", dm[0] ? dm : "STANDARD");
        tsv_log("CONFIG\tLOG_RESOLUTION=%s\tDISPLAY_MODE=%s\tDEFAULT_PRIORITY=%s",
                lr[0] ? lr : "MICROSECOND", RT.display_mode, dp[0] ? dp : "-");
        break;
    }

    case OP_HALT:
        RT.halted = 1;
        rs_log("[HALT]\n");
        break;

    case OP_NOP:
    default:
        break;
    }
}

/* ── .rslc file reader ──────────────────────────────────────── */

static char* read_str(uint8_t *data, int *offset) {
    int start = *offset;
    while (data[*offset] != 0) (*offset)++;
    int len = *offset - start;
    char *s = malloc(len + 1);
    memcpy(s, data + start, len);
    s[len] = '\0';
    (*offset)++;
    return s;
}

static uint16_t read_u16(uint8_t *data, int *off) {
    uint16_t v = ((uint16_t)data[*off]<<8) | data[*off+1];
    *off += 2; return v;
}

static uint32_t read_u32(uint8_t *data, int *off) {
    uint32_t v = ((uint32_t)data[*off]<<24)|((uint32_t)data[*off+1]<<16)
               | ((uint32_t)data[*off+2]<<8)| data[*off+3];
    *off += 4; return v;
}

static Instruction read_instr(uint8_t *data, int *off) {
    Instruction instr;
    instr.opcode          = data[(*off)++];
    instr.lane            = data[(*off)++];
    instr.priority        = data[(*off)++];
    instr.deadline_us     = read_u32(data, off);
    instr.schedule_source = data[(*off)++];
    instr.payload_len     = read_u32(data, off);
    instr.payload         = malloc(instr.payload_len + 1);
    memcpy(instr.payload, data + *off, instr.payload_len);
    instr.payload[instr.payload_len] = '\0';
    *off += instr.payload_len;
    return instr;
}

static int load_rslc(const char *path) {
    FILE *f = fopen(path, "rb");
    if (!f) { fprintf(stderr, "Cannot open: %s\n", path); return 0; }
    fseek(f, 0, SEEK_END);
    long sz = ftell(f);
    rewind(f);
    uint8_t *data = malloc(sz);
    fread(data, 1, sz, f);
    fclose(f);

    int off = 0;

    /* Magic */
    if (memcmp(data, "RSLC", 4) != 0) {
        fprintf(stderr, "Invalid .rslc file\n"); free(data); return 0;
    }
    off += 4;
    uint16_t major = read_u16(data, &off);
    uint16_t minor = read_u16(data, &off);
    if (major != RSLC_MAJOR || minor != RSLC_MINOR) {
        fprintf(stderr, "Bytecode version %d.%d is not supported by this runtime "
                "(needs %d.%d). Recompile the .rsl with the matching compiler.\n",
                major, minor, RSLC_MAJOR, RSLC_MINOR);
        free(data); return 0;
    }
    rs_log("RedSlang Runtime v%s  (bytecode %d.%d)\n", RS_RUNTIME_VERSION, major, minor);

    /* Devices */
    uint16_t dev_count = read_u16(data, &off);
    RT.device_count = 0;
    for (int i = 0; i < dev_count && i < MAX_DEVICES; i++) {
        char *name = read_str(data, &off);
        char *type = read_str(data, &off);
        char *port = read_str(data, &off);
        strncpy(RT.devices[i].name, name, 31);
        strncpy(RT.devices[i].type, type, 31);
        strncpy(RT.devices[i].port, port, 63);
        RT.devices[i].fd = os_open_serial(port);
        if (RT.devices[i].fd < 0)
            rs_log("[DEVICE] %s (%s) on %s - not connected (stub mode)\n",
                   name, type, port);
            rs_log("[DEVICE] %s (%s) on %s - connected fd=%d\n",
                   name, type, port, RT.devices[i].fd);
        RT.device_count++;
        free(name); free(type); free(port);
    }

    /* Globals */
    uint16_t glob_count = read_u16(data, &off);
    rs_log("[GLOBALS] %d variables\n", glob_count);
    for (int i = 0; i < glob_count; i++) {
        Instruction instr = read_instr(data, &off);
        exec_instr(&instr);
        free(instr.payload);
    }

    /* Blocks */
    uint16_t block_count = read_u16(data, &off);
    RT.block_count = 0;
    for (int b = 0; b < block_count && b < MAX_BLOCKS; b++) {
        char *name = read_str(data, &off);
        strncpy(RT.blocks[b].name, name, 63);
        free(name);
        uint32_t count = read_u32(data, &off);
        RT.blocks[b].count  = count;
        RT.blocks[b].instrs = malloc(sizeof(Instruction) * count);
        for (uint32_t i = 0; i < count; i++)
            RT.blocks[b].instrs[i] = read_instr(data, &off);
        RT.block_count++;
    }

    free(data);
    return 1;
}

/* ── Main ───────────────────────────────────────────────────── */

int main(int argc, char *argv[]) {
    if (argc < 2) {
        fprintf(stderr, "usage: redslang <experiment.rslc>\n");
        return 1;
    }

#ifdef _WIN32
    SetConsoleOutputCP(CP_UTF8);     /* em dashes etc. instead of 'ΓÇö' */
#endif
    /* Init runtime */
    memset(&RT, 0, sizeof(RT));
    MUTEX_INIT(RT.io_queue.lock);
    MUTEX_INIT(RT.barrier.lock);
    MUTEX_INIT(tsv_lock);
    MUTEX_INIT(var_lock);
    /* Run identity: UTC timestamp to the millisecond */
    uint64_t wall0 = wall_epoch_us();
    uint64_t mono0 = get_time_us();
    {
        time_t sec = (time_t)(wall0 / 1000000ULL);
        struct tm *g = gmtime(&sec);
        snprintf(g_run_id, sizeof(g_run_id), "%04d%02d%02dT%02d%02d%02d.%03dZ",
                 g->tm_year + 1900, g->tm_mon + 1, g->tm_mday,
                 g->tm_hour, g->tm_min, g->tm_sec, (int)((wall0 / 1000ULL) % 1000ULL));
        snprintf(RT.log_path, sizeof(RT.log_path), "redslang_log_%s.tsv", g_run_id);
    }
    RT.log_file = fopen(RT.log_path, "w");   /* unique per run — never overwritten */
    if (RT.log_file) {
        fprintf(RT.log_file, "timestamp_us\tevent\n");
        /* FNV-1a hash of the bytecode: identifies exactly what ran */
        uint64_t h = 1469598103934665603ULL; long fsz = 0;
        FILE *bf = fopen(argv[1], "rb");
        if (bf) { int c; while ((c = fgetc(bf)) != EOF) { h ^= (uint8_t)c; h *= 1099511628211ULL; fsz++; } fclose(bf); }
        tsv_log("RUN_INFO\trun_id=%s\twall_utc_us=%llu\twall_epoch_offset_us=%lld\t"
                "runtime=%s\tbytecode=%d.%d\tfile=%s\trslc_bytes=%ld\trslc_fnv1a=%016llx\t"
                "clock=%s",
                g_run_id, (unsigned long long)wall0,
                (long long)((int64_t)wall0 - (int64_t)mono0),
                RS_RUNTIME_VERSION, RSLC_MAJOR, RSLC_MINOR, argv[1], fsz,
                (unsigned long long)h,
#ifdef _WIN32
                "QueryPerformanceCounter"
#else
                "CLOCK_MONOTONIC"
#endif
                );
    }

    /* Load bytecode */
    rs_log("Loading %s\n", argv[1]);
    if (!load_rslc(argv[1])) return 1;

    /* Start IO background thread */
    thread_t io_thread;
    THREAD_CREATE(io_thread, io_thread_fn, NULL);

    /* Run experiment — find run_experiment block */
    rs_log("\n--- Experiment Start ------------------------------\n");
    uint64_t t_start = get_time_us();
    tsv_log("EXP_START\trun_id=%s\tfile=%s", g_run_id, argv[1]);

    Block *entry = find_block("run_experiment");
    if (!entry) {
        /* fallback: run first block */
        if (RT.block_count > 0) entry = &RT.blocks[0];
    }
    exec_block(entry);

    uint64_t t_end = get_time_us();
    double total_s = (double)(t_end - t_start) / 1e6;

    rs_log("--- Experiment Complete ----------------------------\n");
    rs_log("Total time: %.3f seconds\n", total_s);

    /* Deadline summary */
    if (RT.deadline_violations > 0 || RT.deadline_warnings > 0) {
        rs_log("\n[SCHEDULE REPORT]\n");
        if (RT.deadline_violations > 0)
            rs_log("  REALTIME violations : %d  (check redslang_log.tsv for details)\n",
                   RT.deadline_violations);
        if (RT.deadline_warnings > 0)
            rs_log("  HIGH priority warnings: %d\n", RT.deadline_warnings);
    } else {
        rs_log("[SCHEDULE REPORT] All deadline contracts met\n");
    }

    /* Shutdown — drain IO queue fully before writing EXP_END */
    RT.halted = 1;
    THREAD_JOIN(io_thread);

    /* EXP_END written after join — guaranteed last row in TSV */
    tsv_log("EXP_END\trun_id=%s\ttotal_s=%.3f\tviolations=%d\twarnings=%d\tio_dropped=%d",
            g_run_id, total_s, RT.deadline_violations, RT.deadline_warnings,
            RT.io_queue.dropped);

    /* Close devices */
    for (int i = 0; i < RT.device_count; i++)
        if (RT.devices[i].fd >= 0)
            os_close_serial(RT.devices[i].fd);

    if (RT.io_queue.dropped > 0)
        rs_log("[WARNING] %d IO log entries were dropped (queue full)\n", RT.io_queue.dropped);
    if (RT.log_file) fclose(RT.log_file);

    /* Keep redslang_log.tsv as "latest run" convenience copy */
    {
        FILE *in = fopen(RT.log_path, "rb"), *out = fopen("redslang_log.tsv", "wb");
        if (in && out) { char cb[4096]; size_t n;
            while ((n = fread(cb, 1, sizeof(cb), in)) > 0) fwrite(cb, 1, n, out); }
        if (in) fclose(in);
        if (out) fclose(out);
    }
    rs_log("Log written: %s  (latest copy: redslang_log.tsv)\n", RT.log_path);
    return 0;
}
