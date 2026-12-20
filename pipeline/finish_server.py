#!/usr/bin/env python3
"""Pod-side RESIDENT finishing server -- HARDENED canonical version
(2026-12-16). Drop-in successor of the per-session finish_server.py
copies (sae-revenge -> myu-final-test -> ayaka-duo-set lineage).

Compatibility (unchanged interfaces):
  * Queue files are single-job JSON *lists* dropped into fin_queue/ as
    <name>.json -- exactly what backends.PodBackend.enqueue_finish scp's.
  * Results are appended to <out>/fin_log.jsonl with the same record
    fields (file / name / start_epoch / end_epoch / status / stages /
    total / final_cos / ek_override) the orchestrator polls for.
  * A job is executed by runner_set.py's main() with sys.argv pointing
    at the job file; EK overrides come from <work>/ek_overrides.json.

Hardening (runbook 2026-12-16 design):
  * State is expressed by directory moves, all atomic renames:
        fin_queue/ -> fin_processing/ -> fin_done/ | fin_failed/
        invalid files (0-byte / broken JSON / no job name) -> fin_quarantine/
  * One bad job never kills the loop: the per-job body is wrapped in
    try/except; failures move that job to fin_failed/ and the loop
    continues with the next job in order (failure isolation).
  * Per-job state file fin_state/<name>.json (state / stage /
    updated_epoch / attempts / error), written atomically (tmp+rename),
    plus a server heartbeat fin_state/heartbeat.json refreshed by a
    background thread even while a job is running. The watchdog
    (watchdog.py) reads only these files.
  * Idempotency: a job_id (job["name"]) that already reached state=done
    is never executed again; a re-dropped file is filed away as a
    duplicate.
  * Transient failures (OOM / connection blips / timeouts -- classified
    by error text) are retried inside the server up to FIN_MAX_ATTEMPTS
    (default 3). Anything else goes straight to fin_failed/. A failed
    job is NEVER moved back to the queue automatically (no infinite
    retry loop); re-queueing is a human/parent decision.
  * Crash recovery: files left in fin_processing/ at startup (server
    died mid-job) are moved back to fin_queue/ once; idempotency keeps
    already-done jobs from re-running.

Configuration is by environment so one canonical file serves every
session (the old flow patched paths per session):
  FIN_WORK_DIR    session dir on the Pod   (default /workspace/session)
  FIN_OUT_DIR     base/fin_log dir         (default <work>_out)
  FIN_FINAL_DIR   finals dir               (default <work>_final)
  FIN_QUEUE_DIR   queue dir                (default <work>/fin_queue)
  FIN_RUNNER_SET  runner_set.py path       (default <work>/runner_set.py)
  FIN_MAX_ATTEMPTS transient retry cap     (default 3)
  FIN_POLL_SEC    queue poll interval      (default 2)
  FIN_HEARTBEAT_SEC heartbeat interval     (default 10)
  FINISH_FAKE_RUNNER  path to a python file defining run(job, ctx) ->
                  result dict (or raising). For GPU-less local tests
                  ONLY; when set, runner_set/ComfyUI are never touched.
  FIN_WARMUP      "0" disables the startup self-warmup entirely
                  (default: enabled when configured, see below)
  FIN_WARMUP_JOB_FILE  warmup job spec file
                  (default <work>/warmup_job.json; same JSON shape as
                  a queue file: a one-job list or a single job object)
  FIN_WARMUP_PROBE     probe image path (overrides the spec's "probe"
                  key; default /workspace/warmup/warmup_probe.png)
  FIN_WARMUP_PROBE_SHA256   expected sha256 of the probe input; when
                  set, ALWAYS enforced (a mismatch fails the warmup)
  FIN_WARMUP_EXPECTED_SHA256  expected sha256 of the warmup output;
                  when set, enforced; when unset, the warmup runs in
                  baseline-capture mode (structural checks only, the
                  output hash is recorded in ready.json for later
                  pinning -- whether the finishing output is bit-stable
                  across GPUs/runs is not yet measured, so an
                  unconditional exact match could fail-fast spuriously)

STARTUP SELF-WARMUP (2026-12-20, panel warmup-simplification review):
the warmup used to be an operator-written wrapper that ran a probe
through the finishing path and announced completion by grepping the
server log for a magic string and writing a warmup_done.json signal
file -- which the round-1 auto-start then consumed. That chain
misfired in rp1220-sakura-home (the wrapper's pre-launch cleanup
deleted the probe, its grep matched anyway, and round 1 started on a
warmup that had never run). The warmup is now the server's own
startup step: before the job loop starts, the server copies the fixed
probe to OUT/base_<name>.png and executes it through the very same
execute() path as a real job, then declares its own readiness in
fin_state/ready.json (state warming / ready / failed / disabled,
started_epoch, probe and output sha256, hash_verified, duration,
error). The heartbeat carries the same state as "ready_state".
Finish jobs simply wait: the poll loop does not start until the
warmup has finished, so no external signal is involved anywhere.
Failure is fail-fast and loud: ready.json records state=failed and
the process exits nonzero, leaving the restart policy to the
supervisor (autorestart=unexpected with bounded retries); a warmup
is attempted exactly once per process start and never faked. The
warmup runs only when configured -- a warmup job file exists or
FIN_WARMUP_PROBE is set -- so unconfigured sessions behave exactly
as before (ready.json reports state=disabled).

LAUNCH DISCIPLINE (learned 2026-12-15/16, twice): the SSH call that
launches this server can hang for tens of minutes even when the server
itself started fine (setsid + full FD redirect reduces but does not
eliminate it). ALWAYS launch with a LOCAL timeout on the calling side,
verify startup by reading fin_state/heartbeat.json or the
FIN_SERVER_READY line -- never by waiting for the launching call to
return. Prevention (2026-12-16, second-opinion consensus): an SSH
channel stays open while any process in the launched tree holds the
channel pipe FDs, so launch PTY-less (`ssh -T -o BatchMode=yes`)
through launch_detached.sh (closes inherited FDs, exec-replaces the
shell), e.g. `timeout 60 ssh -T -o BatchMode=yes <pod>
'.../launch_detached.sh <out>/finish_server.log python3
finish_server.py'`. As a second line of defence the server performs
FD self-hygiene at startup (see fd_hygiene() below): it closes
inherited FDs >= 3 and rewires stdin/stdout/stderr away from the
caller's channel, so even a sloppy launch cannot keep the pipe alive
through this process.
"""
import hashlib, importlib.util, json, os, shutil, sys, threading, time
from glob import glob  # noqa: F401  (kept for parity with session copies)

WORK = os.environ.get("FIN_WORK_DIR", "/workspace/session")
OUT = os.environ.get("FIN_OUT_DIR", WORK + "_out")
FINAL = os.environ.get("FIN_FINAL_DIR", WORK + "_final")
QUEUE = os.environ.get("FIN_QUEUE_DIR", os.path.join(WORK, "fin_queue"))
PROCESSING = os.path.join(WORK, "fin_processing")
DONE = os.path.join(WORK, "fin_done")
FAILED = os.path.join(WORK, "fin_failed")
QUARANTINE = os.path.join(WORK, "fin_quarantine")
STATE = os.path.join(WORK, "fin_state")
LOG = os.path.join(OUT, "fin_log.jsonl")
EK_OVERRIDES = os.path.join(WORK, "ek_overrides.json")
RUNNER_SET = os.environ.get("FIN_RUNNER_SET", os.path.join(WORK, "runner_set.py"))
FAKE_RUNNER = os.environ.get("FINISH_FAKE_RUNNER")
SERVER_LOG = os.environ.get("FIN_SERVER_LOG",
                            os.path.join(OUT, "finish_server.log"))
FD_HYGIENE = os.environ.get("FIN_FD_HYGIENE", "1") != "0"
MAX_ATTEMPTS = int(os.environ.get("FIN_MAX_ATTEMPTS", "3"))
POLL_SEC = float(os.environ.get("FIN_POLL_SEC", "2"))
HEARTBEAT_SEC = float(os.environ.get("FIN_HEARTBEAT_SEC", "10"))
# Startup self-warmup (2026-12-20; see the module docstring).
WARMUP_DISABLED = os.environ.get("FIN_WARMUP", "1") == "0"
WARMUP_JOB_FILE = os.environ.get(
    "FIN_WARMUP_JOB_FILE", os.path.join(WORK, "warmup_job.json"))
WARMUP_PROBE_ENV = os.environ.get("FIN_WARMUP_PROBE")
WARMUP_PROBE_SHA256 = os.environ.get("FIN_WARMUP_PROBE_SHA256")
WARMUP_EXPECTED_SHA256 = os.environ.get("FIN_WARMUP_EXPECTED_SHA256")
DEFAULT_WARMUP_PROBE = "/workspace/warmup/warmup_probe.png"
READY_PATH = os.path.join(STATE, "ready.json")

for d in (QUEUE, PROCESSING, DONE, FAILED, QUARANTINE, STATE, OUT, FINAL):
    os.makedirs(d, exist_ok=True)

TRANSIENT_PATTERNS = (
    "out of memory", "cuda out of memory", "cublas", "connection",
    "timed out", "timeout", "temporarily", "broken pipe", "eof occurred",
    "reset by peer", "resource temporarily unavailable", "device busy",
)


class TransientError(Exception):
    """Raised for failures classified as temporary (retry in-server)."""


def now():
    return round(time.time(), 1)


def is_transient(exc):
    if isinstance(exc, TransientError):
        return True
    msg = (type(exc).__name__ + " " + str(exc)).lower()
    return any(p in msg for p in TRANSIENT_PATTERNS)


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# Per-job state + heartbeat (the watchdog's only view of this server)
# ---------------------------------------------------------------------------
_seq_lock = threading.Lock()
_seq_path = os.path.join(STATE, "_seq.json")


def next_seq():
    with _seq_lock:
        try:
            seq = int(json.load(open(_seq_path)).get("seq", 0)) + 1
        except Exception:
            seq = 1
        atomic_write_json(_seq_path, {"seq": seq})
        return seq


def write_state(job_id, **fields):
    path = os.path.join(STATE, job_id + ".json")
    cur = {}
    if os.path.exists(path):
        try:
            cur = json.load(open(path))
        except Exception:
            cur = {}
    cur.update(fields)
    cur["job_id"] = job_id
    cur["updated_epoch"] = now()
    atomic_write_json(path, cur)
    return cur


def read_state(job_id):
    try:
        return json.load(open(os.path.join(STATE, job_id + ".json")))
    except Exception:
        return None


# The server's own readiness declaration (2026-12-20): "starting"
# until the startup warmup resolves it to warming / ready / failed /
# disabled. Mirrored into every heartbeat and into fin_state/
# ready.json, which is the ONLY channel the orchestrator consults --
# nobody greps this server's log to guess its state anymore.
_ready_state = "starting"


def heartbeat_loop():
    while True:
        try:
            atomic_write_json(os.path.join(STATE, "heartbeat.json"),
                              {"epoch": now(), "pid": os.getpid(),
                               "server": "finish_server",
                               "ready_state": _ready_state})
        except Exception:
            pass
        time.sleep(HEARTBEAT_SEC)


threading.Thread(target=heartbeat_loop, daemon=True).start()


def log(rec):
    with open(LOG, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def move(src, dst_dir):
    dst = os.path.join(dst_dir, os.path.basename(src))
    if os.path.exists(dst):
        dst = dst + f".{int(time.time())}"
    os.rename(src, dst)
    return dst


# ---------------------------------------------------------------------------
# Job execution: real runner_set path, or the fake runner for local tests
# ---------------------------------------------------------------------------
_rs = None


def _load_real_runner():
    global _rs
    if _rs is not None:
        return _rs
    spec = importlib.util.spec_from_file_location("rs", RUNNER_SET)
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    assert rs.CKPT == "cyberRealisticPonyV15.safetensors", rs.CKPT
    from insightface.app import FaceAnalysis
    app = FaceAnalysis(name="buffalo_l", root="/workspace/insightface-root",
                       providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(640, 640))
    app.prepare = lambda *a, **k: None
    orig_ref = rs.ref_embedding
    emb_cache = {}

    def _cached_ref(a, fname):
        if fname not in emb_cache:
            emb_cache[fname] = orig_ref(a, fname)
        return emb_cache[fname]

    rs.FaceAnalysis = lambda *a, **k: app
    rs.ref_embedding = _cached_ref
    _rs = rs
    return rs


def run_real(job, job_path, stage_cb=None):
    """Execute one job through runner_set.main(); returns the result
    fields for the fin_log record. Raises on failure. stage_cb(stage)
    is called at each sub-stage so the job's state file keeps moving
    (the watchdog's stall detection reads those transitions)."""
    def stage(s):
        if stage_cb:
            stage_cb(s)
    name = job["name"]
    stage("copy_base")
    try:
        ov = json.load(open(EK_OVERRIDES)) if os.path.exists(EK_OVERRIDES) else {}
    except Exception:
        ov = {}
    ek_applied = None
    if name in ov:
        for f in job.get("faces", []):
            f["ek"] = bool(ov[name])
        ek_applied = bool(ov[name])
        # runner_set re-reads the job file, so persist the override
        with open(job_path, "w") as fh:
            json.dump([job], fh, indent=1)
    src = os.path.join(OUT, f"base_{name}.png")
    dst = os.path.join(FINAL, f"base_{name}.png")
    if os.path.exists(src) and not os.path.exists(dst):
        shutil.copyfile(src, dst)
    rs = _load_real_runner()
    stage("runner")
    sys.argv = ["runner_set.py", job_path]
    rs.main()
    stage("reading_results")
    res = json.load(open(os.path.join(FINAL, "results_pony.json")))
    r = res.get(name, {})
    fs = r.get("final_face_scores") or []
    return {"status": r.get("status"), "stages": r.get("stages"),
            "total": r.get("total"),
            "final_cos": ({k: v for k, v in fs[0].items()
                           if k.startswith("cos_")} if fs else None),
            "ek_override": ek_applied}


_fake_mod = None


def run_fake(job, job_path, stage_cb=None):
    global _fake_mod
    if _fake_mod is None:
        spec = importlib.util.spec_from_file_location("fake_runner", FAKE_RUNNER)
        _fake_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_fake_mod)
    ctx = {"work": WORK, "out": OUT, "final": FINAL, "state": STATE,
           "job_path": job_path, "stage_cb": stage_cb}
    return _fake_mod.run(job, ctx)


def execute(job, job_path, stage_cb=None):
    if FAKE_RUNNER:
        return run_fake(job, job_path, stage_cb)
    return run_real(job, job_path, stage_cb)


# ---------------------------------------------------------------------------
# Startup self-warmup (2026-12-20): the server warms ITSELF. See the
# module docstring for the design and the failure contract.
# ---------------------------------------------------------------------------
def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def png_dimensions(path):
    """(width, height) from the PNG IHDR, or None when the file is not
    a PNG. Header-only parse: no imaging library needed."""
    try:
        with open(path, "rb") as f:
            head = f.read(33)
    except OSError:
        return None
    if len(head) < 29 or head[:8] != b"\x89PNG\r\n\x1a\n" \
            or head[12:16] != b"IHDR":
        return None
    return (int.from_bytes(head[16:20], "big"),
            int.from_bytes(head[20:24], "big"))


def write_ready(**fields):
    global _ready_state
    rec = {"server": "finish_server", "updated_epoch": now()}
    rec.update(fields)
    if "state" in fields:
        _ready_state = fields["state"]
    atomic_write_json(READY_PATH, rec)
    return rec


def warmup_configured():
    """The warmup runs only when the session opted in: a warmup job
    spec file exists, or a probe path was given by environment. With
    neither, the server behaves exactly as it did before the warmup
    existed (and says so in ready.json)."""
    if WARMUP_DISABLED:
        return False
    return os.path.exists(WARMUP_JOB_FILE) or bool(WARMUP_PROBE_ENV)


def run_warmup():
    """Run the startup warmup once, synchronously, before the job
    loop. Returns True when the server may serve jobs (ready or
    disabled); on failure it records state=failed in ready.json and
    returns False -- the caller exits nonzero (fail-fast; the
    supervisor's bounded restart policy owns any retry)."""
    if WARMUP_DISABLED:
        write_ready(state="disabled", reason="FIN_WARMUP=0")
        print("FIN_WARMUP_DISABLED", "env", flush=True)
        return True
    if not warmup_configured():
        write_ready(state="disabled",
                    reason="no warmup configured (no warmup job file, "
                           "FIN_WARMUP_PROBE unset)")
        print("FIN_WARMUP_DISABLED", "unconfigured", flush=True)
        return True
    started = now()
    base_rec = {"started_epoch": started}

    def fail(msg, **extra):
        rec = {**base_rec, "state": "failed", "error": msg,
               "finished_epoch": now(),
               "duration_sec": round(now() - started, 1)}
        rec.update(extra)
        write_ready(**rec)
        print("FIN_WARMUP_FAILED", msg, flush=True)
        return False

    job = None
    if os.path.exists(WARMUP_JOB_FILE):
        job, err = validate_and_load(WARMUP_JOB_FILE)
        if job is None:
            return fail(f"warmup job file unusable: {err}")
    if job is None:
        job = {"name": "warmup_probe", "faces": []}
    name = job.get("name") or "warmup_probe"
    job["name"] = name
    probe = WARMUP_PROBE_ENV or job.get("probe") or DEFAULT_WARMUP_PROBE
    base_rec.update({"job": name, "probe": probe})
    write_ready(state="warming", **base_rec)
    print("FIN_WARMUP_START", name, probe, flush=True)
    if not os.path.exists(probe):
        return fail(f"probe not found: {probe}")
    try:
        probe_sha = sha256_file(probe)
    except OSError as e:
        return fail(f"probe unreadable: {e}")
    base_rec["probe_sha256"] = probe_sha
    probe_verified = None
    if WARMUP_PROBE_SHA256:
        probe_verified = (probe_sha == WARMUP_PROBE_SHA256.lower())
        base_rec["probe_hash_verified"] = probe_verified
        if not probe_verified:
            return fail("probe sha256 mismatch: expected "
                        f"{WARMUP_PROBE_SHA256.lower()}, got {probe_sha}",
                        **{"probe_sha256": probe_sha})
    probe_dims = png_dimensions(probe)
    if probe_dims is None:
        return fail("probe is not a PNG (dimensions unknown)")
    # The finishing path reads its input from OUT/base_<name>.png --
    # stage the probe exactly where a real job's base would sit.
    try:
        shutil.copyfile(probe, os.path.join(OUT, f"base_{name}.png"))
    except OSError as e:
        return fail(f"probe staging failed: {e}")
    runtime_job = os.path.join(STATE, "warmup_job_runtime.json")
    with open(runtime_job, "w") as f:
        json.dump([job], f, indent=1)
    try:
        result = execute(job, runtime_job)
    except Exception as e:
        return fail(f"warmup execution raised: {e}")
    if isinstance(result, dict) and result.get("status") not in (
            None, "success"):
        return fail(f"warmup job status={result.get('status')!r}")
    out_path = os.path.join(FINAL, f"final_{name}.png")
    if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        return fail(f"warmup output missing or empty: {out_path}")
    out_dims = png_dimensions(out_path)
    if out_dims is None:
        return fail("warmup output is not a PNG")
    exp_dims = (round(probe_dims[0] * 1.5), round(probe_dims[1] * 1.5))
    if abs(out_dims[0] - exp_dims[0]) > 1 or \
            abs(out_dims[1] - exp_dims[1]) > 1:
        return fail(f"warmup output dimensions {out_dims} != probe "
                    f"x1.5 {exp_dims}")
    out_sha = sha256_file(out_path)
    output_verified = None
    if WARMUP_EXPECTED_SHA256:
        output_verified = (out_sha == WARMUP_EXPECTED_SHA256.lower())
        if not output_verified:
            return fail("warmup output sha256 mismatch: expected "
                        f"{WARMUP_EXPECTED_SHA256.lower()}, got {out_sha}",
                        output=out_path, output_sha256=out_sha)
    base_rec["output_hash_verified"] = output_verified
    write_ready(state="ready", **base_rec,
                finished_epoch=now(),
                duration_sec=round(now() - started, 1),
                output=out_path, output_sha256=out_sha,
                output_dimensions=list(out_dims),
                hash_verified=bool(output_verified))
    print("FIN_WARMUP_READY", name, f"{now() - started:.1f}s",
          flush=True)
    return True


# ---------------------------------------------------------------------------
# Main loop: one bad file/job must never kill the server
# ---------------------------------------------------------------------------
def validate_and_load(path):
    """Returns (job_dict, None) or (None, error_string)."""
    try:
        if os.path.getsize(path) == 0:
            return None, "empty file (0 bytes)"
        data = json.load(open(path))
    except Exception as e:
        return None, f"unparseable JSON: {e}"
    if isinstance(data, list):
        if not data:
            return None, "empty job list"
        job = data[0]
    elif isinstance(data, dict):
        job = data
    else:
        return None, "job file is neither a list nor an object"
    if not isinstance(job, dict) or not job.get("name"):
        return None, "job has no 'name'"
    return job, None


def process_file(fn):
    qpath = os.path.join(QUEUE, fn)
    rec = {"file": fn, "seen_epoch": now()}
    job, err = validate_and_load(qpath)
    if job is None:
        # Validation failure: quarantine, log, move on. Never crash.
        move(qpath, QUARANTINE)
        log({**rec, "status": "quarantined", "error": err})
        print("FIN_QUARANTINE", fn, err, flush=True)
        return
    name = job["name"]
    rec["name"] = name
    st = read_state(name)
    if st and st.get("state") == "done":
        # Idempotency: already executed successfully once.
        move(qpath, DONE)
        log({**rec, "status": "duplicate_skipped"})
        print("FIN_DUPLICATE_SKIPPED", name, flush=True)
        return
    if st and st.get("state") == "processing" and \
            os.path.exists(os.path.join(PROCESSING, fn)):
        return  # already in flight (paranoia; single-threaded loop)
    seq = st.get("seq") if st and st.get("seq") else next_seq()
    ppath = move(qpath, PROCESSING)
    write_state(name, state="processing", stage="starting", seq=seq,
                attempts=0, error=None, file=fn)
    # Phase timestamps for the fin_log record (2026-12-16: finish-speed
    # investigation -- the server-side window must be decomposable into
    # claim / copy_base / runner / reading_results / end so the
    # non-compute share of a finish job can be located, not guessed).
    phases = {"claimed": rec["seen_epoch"]}

    def _stage(s):
        phases[s] = now()
        write_state(name, stage=s)

    attempt = 0
    while True:
        attempt += 1
        write_state(name, stage="running", attempts=attempt)
        rec["start_epoch"] = now()
        phases["attempt_start"] = rec["start_epoch"]
        try:
            result = execute(job, ppath, stage_cb=_stage)
            if isinstance(result, dict) and result.get("status") == "transient_error":
                raise TransientError(str(result.get("error", "")))
            rec["end_epoch"] = now()
            phases["end"] = rec["end_epoch"]
            rec["phases"] = dict(phases)
            rec.update({k: result.get(k) for k in
                        ("status", "stages", "total", "final_cos")})
            if result.get("ek_override") is not None:
                rec["ek_override"] = result["ek_override"]
            move(ppath, DONE)
            write_state(name, state="done", stage="done",
                        attempts=attempt, error=None)
            log(rec)
            print("FIN_DONE", name, rec.get("status"), flush=True)
            return
        except Exception as e:
            rec["end_epoch"] = now()
            phases["end"] = rec["end_epoch"]
            rec["phases"] = dict(phases)
            if is_transient(e) and attempt < MAX_ATTEMPTS:
                write_state(name, stage="retry_wait", attempts=attempt,
                            error=str(e)[:300])
                print("FIN_RETRY", name, attempt, str(e)[:120], flush=True)
                time.sleep(min(2 * attempt, 10))
                continue
            rec["status"] = "server_error"
            rec["error"] = str(e)[:300]
            rec["attempts"] = attempt
            move(ppath, FAILED)
            write_state(name, state="failed", stage="failed",
                        attempts=attempt, error=str(e)[:300])
            log(rec)
            print("FIN_FAILED", name, str(e)[:120], flush=True)
            return


def fd_hygiene():
    """Detach this process from the launching channel (2026-12-16).

    An SSH channel stays open while any process in the launched tree
    holds the channel's pipe FDs. Whatever launched us (an SSH exec
    call, possibly through a proxy) may have passed us its stdout /
    stderr pipes as FDs 1/2 plus arbitrary inherited FDs >= 3. Close
    the inherited ones and rewire the standard trio: stdin from
    /dev/null, stdout+stderr appended to the server's own log file
    (FIN_SERVER_LOG, default <out>/finish_server.log). After this,
    nothing in this process keeps the caller's channel alive, so the
    launching call can return immediately.

    Best-effort by design: hygiene must never prevent the server from
    starting. Disable with FIN_FD_HYGIENE=0 (foreground debugging).
    """
    if not FD_HYGIENE:
        return
    closed = 0
    try:
        fds = []
        try:
            fds = [int(x) for x in os.listdir("/proc/self/fd")]
        except Exception:
            try:
                import resource
                fds = list(range(3, resource.getrlimit(resource.RLIMIT_NOFILE)[0]))
            except Exception:
                fds = []
        for fd in fds:
            if fd >= 3:
                try:
                    os.close(fd)
                    closed += 1
                except OSError:
                    pass
        devnull = os.open("/dev/null", os.O_RDONLY)
        os.dup2(devnull, 0)
        if devnull > 2:
            os.close(devnull)
        logfd = os.open(SERVER_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                        0o644)
        os.dup2(logfd, 1)
        os.dup2(logfd, 2)
        if logfd > 2:
            os.close(logfd)
        # Line-buffered stdout so log lines (incl. FIN_SERVER_READY)
        # appear promptly even though stdout is now a plain file.
        try:
            sys.stdout.reconfigure(line_buffering=True)
        except Exception:
            pass
        print(f"FIN_FD_HYGIENE ok closed={closed} log={SERVER_LOG}",
              flush=True)
    except Exception as e:
        # Hygiene failed somewhere: the server must still start.
        try:
            print("FIN_FD_HYGIENE_ERROR", str(e)[:200], flush=True)
        except Exception:
            pass


def recover_processing():
    """Files stranded in fin_processing/ by a previous server life go
    back to the queue once; idempotency prevents re-executing jobs
    whose state already says done."""
    try:
        for fn in sorted(os.listdir(PROCESSING)):
            if fn.endswith(".json"):
                os.rename(os.path.join(PROCESSING, fn),
                          os.path.join(QUEUE, fn))
                print("FIN_RECOVERED", fn, flush=True)
    except Exception as e:
        print("FIN_RECOVER_ERROR", e, flush=True)


_lock_fd = None


def acquire_singleton():
    """Refuse to start when another finishing server already holds the
    lock for this WORK dir (sakura-cosplay-set: an ambiguous launcher
    error once led to a duplicate server). Returns True when acquired."""
    global _lock_fd
    import fcntl
    path = os.path.join(WORK, "fin_server.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    _lock_fd = fd
    return True


def queue_files():
    """Job files ready to claim: complete '<name>.json' files only.
    Anything else in the queue dir (dotfiles, .part transfers, the
    .incoming staging dir) is not a job -- this is the queue contract
    shared with the enqueue side."""
    try:
        return sorted(f for f in os.listdir(QUEUE)
                      if f.endswith(".json") and not f.startswith("."))
    except Exception:
        return []


def main():
    fd_hygiene()
    if not acquire_singleton():
        print("FIN_SERVER_ALREADY_RUNNING", now(), flush=True)
        sys.exit(3)
    recover_processing()
    # Startup self-warmup (2026-12-20): synchronous, before the job
    # loop, so queued jobs simply wait inside the server until the
    # finishing path is proven -- no external signal file anywhere.
    # A failed warmup is a failed start: ready.json already records
    # state=failed and the process exits nonzero for the supervisor's
    # bounded restart policy.
    if not run_warmup():
        sys.exit(1)
    print("FIN_SERVER_READY", now(), flush=True)
    while True:
        files = queue_files()
        for fn in files:
            try:
                process_file(fn)
            except Exception as e:
                # Last-resort guard: the loop itself must not die.
                print("FIN_LOOP_ERROR", fn, str(e)[:200], flush=True)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
