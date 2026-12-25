#!/usr/bin/env python3
"""Deploy driver + verifier for the resident finishing stack
(2026-12-17, placement-omission countermeasures stages 1+2).

This module is the engine behind two finish_stack.sh subcommands --
it is not a standalone entry point of its own:

  finish_stack.sh <session> deploy
      Idempotently place everything deploy_manifest.json declares:
      the local delegation shims (work/podscp.sh, podscp_get.sh,
      podssh.sh -- generated deterministically, never hand-written)
      and the generated supervisor conf. Re-running changes nothing
      that is already correct (remote files are compared first).
      finish_server.py / launch_detached.sh are verify-only since
      stage 3: they are image-bundled at /opt/pipeline/ (v0.1.6), so
      there is nothing to ship -- verify hashes the image copies.
      runner_set.py is verify-only for a different reason: it is
      created on the Pod during setup from Pod-side material.

  finish_stack.sh <session> verify
      The finish-side preflight: every manifest item is checked --
      local shim contents byte-for-byte, stream_config's required
      keys, Pod files present (sha256 for the small text files),
      the supervisor conf's structure, and the finish server's
      FUNCTIONAL liveness (its own heartbeat freshness, not mere
      process existence). Exit 0 only when ALL GREEN; phase 1 must
      not proceed past setup on a red result (TEMPLATE-phase1.md).

  finish_stack.sh <session> render-conf
      Print the supervisor conf for the session. The conf is
      GENERATED from the manifest's supervisor_program section
      (stage 3, 2026-12-17): the hand-written .tmpl file was retired
      as a source so the manifest is the single declaration of the
      program definition. The generated [program] section is
      byte-identical to the legacy template render for the same
      values (test-pinned); only comment lines differ.

  deploy_manifest.py <session> render-timer-conf
      Same for the Pod-side self-termination timer (2026-12-21):
      rendered from the manifest's supervisor_program_timer
      section. finish_stack.sh start places both confs and starts
      both programs (supervisor mode).

  deploy_manifest.py <session> probe-nodes
      Node-existence probe (2026-12-23, d31 accident 1 backstop):
      the ComfyUI node classes the session payloads require
      (class_type union, mechanically extracted) plus the
      manifest's declared probe_nodes must all be served by the
      Pod's live ComfyUI (object_info), or the launch fails
      before generation starts. Pod-less sessions pass as
      skipped. deploy/verify also place and check the manifest's
      pod_components section (generation-side components: the
      IPAdapter custom node at a pinned git commit, and the two
      large models canonical on the Volume + symlinked into
      ComfyUI's model dirs).

USAGE GATING (2026-12-24, user decision): pod_components items
flagged "gated_by_usage" (today: all three IPAdapter items,
~48 s of every stack_deploy) are placed and verified ONLY
when the session actually uses them. The judgement is
mechanical -- component_usage() scans the session payloads
(the same <session>/payloads/*.json set the node probe
reads): the gate opens when a payload class_type starts with
one of usage_gate.class_type_prefixes, or a payload names a
gated model's destination file (derived from the model's
dest basename). No hand flag, no session declaration, so the
gate cannot drift from the payloads' reality. Deploy reports
gated items as "skipped_unused" in a session that does not
use them; verify omits their checks (recorded as
skipped_unused in verify_durations.json); a gated node's
probe_nodes are required only in using sessions. Fail-safe:
gated items with no usable detection signal declared are
treated as used (placed), never skipped. The probe stays
the backstop for "referenced but not placed": payload
class_types are always unioned into the required set, so a
payload referencing a node the gate skipped still fails the
launch before generation starts.

STAGE 3 (v0.1.6 image, 2026-12-17): the stable components
(finish_server.py, launch_detached.sh, and the deploy tooling
itself) are bundled into the image at /opt/pipeline/ and declared
in the manifest with source_kind "image". deploy treats them as
verify-only (it never transfers them); verify hashes the Pod's
image copies against the pipeline-tools canonicals, so a tool that
changed after the image build fails loudly at setup time instead
of drifting silently. FIN_SERVER_PATH and LAUNCH_DETACHED_PATH
therefore default to the image paths.

EXCEPTION (2026-12-23, user decision): deploy_manifest.py itself
is verify="provenance" in the manifest. Nothing on the Pod
executes the image snapshot -- the local driver is what runs --
so verify records the snapshot's sha256 as provenance and always
passes, instead of failing the launch on an inert drift (the
rp1223-neneko-cosplay-test stack_verify failure). finish_server.py
and launch_detached.sh remain hash-gated: they DO run on the Pod.

DOUBLE GUARD: finish_stack.sh keeps its own list of the component
ids it needs (STACK_REQUIRED_IDS, passed in as the environment
variable FINISH_STACK_REQUIRED_IDS). deploy/verify/check-consistency
compare that list against this manifest before doing anything else:
an id the stack requires but the manifest does not declare is a
hard error (exit 2) -- a leaked or stale manifest surfaces loudly
at setup time instead of silently mid-session. Manifest source
files that no longer exist are caught the same way.

FIXED-COST B/C (2026-12-24, panel consultation
monju-fixedcost-20261224.md): the specimen session's deploy +
verify spent most of their time on serial ssh round-trips and
on re-hashing multi-GB component models every session.
  B: Remote.sha256_many hashes every small stack file in ONE
     ssh call (deploy's pre-checks and verify's sha256/provenance
     items share one batch); a batch call that yields nothing
     parseable falls back to the per-file path, so a transport
     failure can never read as "all files missing".
  C: the two component models are checked by STAT (size +
     mtime) against a placement record (<vol>.stat.json) that
     deploy writes only after a full-sha256 verification --
     i.e. full hashes happen at placement time (first sight,
     after a download, whenever the stat record is absent or
     disagrees), and the every-session path is stat + a
     readlink check that the ComfyUI dest still resolves to
     the Volume canonical. Verify keeps the full-hash fallback
     whenever the stat fast path does not prove the dest, so
     verify's contract (content is the declared model) is
     unchanged; only its cost changed.

Path resolution follows close_session.py's rule: everything derives
from THIS SCRIPT's location, never from $HOME (the executors run
under systemd with HOME=/root). "~/..." values in the session
config resolve against the account home derived the same way.

Remote access mirrors finish_stack.sh: ssh is PTY-less + BatchMode
with a per-call timeout; transfers go through pod_transfer.sh
(POD_TRANSFER_CONFIG=<session>/stream_config.json), so the caller
never composes a user@host: prefix.

Overrides (tests): DEPLOY_MANIFEST_PATH (manifest file),
DEPLOY_MANIFEST_SSH_BIN, DEPLOY_MANIFEST_TRANSFER,
DEPLOY_MANIFEST_SSH_TIMEOUT (default 60).

Exit codes: 0 ok / 1 deploy or verify failure / 2 usage, config,
or manifest-consistency error.
"""
import hashlib, json, os, re, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
WORKSPACE = os.path.dirname(HERE)          # pipeline-tools/ -> workspace/
ACCOUNT_HOME = os.path.dirname(WORKSPACE)  # the real "~", HOME-proof
DEFAULT_MANIFEST = os.path.join(HERE, "deploy_manifest.json")


def resolve_path(p):
    if p is None:
        return None
    if p == "~":
        return ACCOUNT_HOME
    if p.startswith("~/"):
        return os.path.join(ACCOUNT_HOME, p[2:])
    return p


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write(path, data, executable=False):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if executable:
        os.chmod(tmp, 0o755)
    os.replace(tmp, path)


# ---------------------------------------------------------------- manifest
def load_manifest():
    path = resolve_path(os.environ.get("DEPLOY_MANIFEST_PATH")
                        or DEFAULT_MANIFEST)
    with open(path) as f:
        return json.load(f), path


def manifest_ids(man):
    ids = []
    for section in ("pod_files", "pod_services", "local_files"):
        for item in man.get(section) or []:
            ids.append(item["id"])
    comp = man.get("pod_components") or {}
    for item in (comp.get("custom_nodes") or []) \
            + (comp.get("models") or []):
        ids.append(item["id"])
    return ids


def config_key_missing(man, cfg):
    """Keys the manifest declares required (config_required_keys)
    that a stream_config does not carry. Returns display names
    ("pod.<key>" for pod-block keys, bare for top-level); empty =
    green. Pure/local: no Pod I/O, so the launcher runs this at
    validate time (BEFORE any billing) via the check-config
    subcommand, and verify re-checks the same set on the Pod side.
    Split out 2026-12-24 (santa-test3 follow-up leak): the required
    list still declared ssh_dest after A' moved the endpoint out
    of the config, and the stale declaration only surfaced at
    stack_verify -- after the Pod was already up."""
    req = man.get("config_required_keys") or {}
    pod = cfg.get("pod") or {}
    missing = [k for k in req.get("top_level") or [] if k not in cfg]
    missing += [f"pod.{k}" for k in req.get("pod") or []
                if k not in pod or pod.get(k) in (None, "")]
    return missing


def check_consistency(man):
    """The double guard. Returns a list of problems (empty = ok)."""
    problems = []
    ids = manifest_ids(man)
    if len(ids) != len(set(ids)):
        problems.append("manifest declares duplicate ids")
    required = (os.environ.get("FINISH_STACK_REQUIRED_IDS") or "").split()
    for rid in required:
        if rid not in ids:
            problems.append(
                f"finish_stack requires '{rid}' but the manifest does "
                f"not declare it (manifest leak or staleness)")
    for item in man.get("pod_files") or []:
        for key in ("source_tools_file", "source_template"):
            src = item.get(key)
            if src and not os.path.isfile(os.path.join(HERE, src)):
                problems.append(
                    f"manifest item '{item['id']}': {key} '{src}' "
                    f"not found in pipeline-tools")
        gen = item.get("source_generator")
        if gen:
            section = man.get(gen)
            if not isinstance(section, dict) \
                    or not section.get("name") \
                    or not section.get("fields"):
                problems.append(
                    f"manifest item '{item['id']}': source_generator "
                    f"'{gen}' has no usable section in the manifest")
    return problems


# ------------------------------------------------------------------ config
class Ctx:
    """Session context: stream_config values with the same defaults
    finish_stack.sh derives."""

    def __init__(self, session_dir):
        self.session = os.path.abspath(session_dir)
        self.config_path = os.path.join(self.session, "stream_config.json")
        with open(self.config_path) as f:
            self.cfg = json.load(f)
        pod = self.cfg.get("pod") or {}
        self.pod = pod
        work = pod.get("remote_session") or ""
        self.work = work
        # Stage 3 (v0.1.6): finish_server.py and launch_detached.sh
        # are image-bundled at /opt/pipeline/, so the defaults point
        # at the image copies. A session may still override either
        # path in stream_config (the file there is then its own
        # responsibility; verify hashes the image copies regardless).
        self.fin_server_path = pod.get("fin_server_path") \
            or "/opt/pipeline/finish_server.py"
        self.fin_runner_set = pod.get("fin_runner_set") \
            or (work + "/runner_set.py" if work else "")
        self.launch_detached_path = pod.get("launch_detached_path") \
            or "/opt/pipeline/launch_detached.sh"
        self.ssh_dest = os.environ.get("POD_SSH_DEST") \
            or pod.get("ssh_dest") or ""
        self.ssh_port = os.environ.get("POD_SSH_PORT") \
            or (str(pod["ssh_port"]) if pod.get("ssh_port") else "")
        self.ssh_identity = resolve_path(
            os.environ.get("POD_SSH_IDENTITY") or pod.get("ssh_identity")
            or "")
        self.ssh_proxy = os.environ.get("POD_SSH_PROXY_COMMAND") \
            or pod.get("ssh_proxy_command") or ""
        wd = pod.get("work_dir") or os.path.join(self.session, "work")
        self.work_dir = wd if os.path.isabs(wd) \
            else os.path.join(self.session, wd)
        self.fin_values = {
            "__FIN_PYTHON__": pod.get("fin_python")
                or pod.get("venv_python") or "python3",
            "__FIN_SERVER_PATH__": self.fin_server_path,
            "__FIN_WORK_DIR__": work,
            "__FIN_OUT_DIR__": pod.get("remote_out")
                or (work + "_out" if work else ""),
            "__FIN_FINAL_DIR__": pod.get("remote_final_dir")
                or (work + "_final" if work else ""),
            "__FIN_QUEUE_DIR__": pod.get("fin_queue_dir")
                or (work + "/fin_queue" if work else ""),
            "__FIN_RUNNER_SET__": self.fin_runner_set,
        }
        # Pod-side self-termination timer (2026-12-21): a second
        # supervisor program, rendered from the manifest's
        # supervisor_program_timer section. The script itself is a
        # per-session deployed file (not image-bundled), so a tools
        # update reaches the next session without an image rebuild.
        self.selftimer_path = pod.get("selftimer_path") \
            or (work + "/pod_selftimer.py" if work else "")
        self.timer_values = {
            "__TIMER_PYTHON__": pod.get("fin_python")
                or pod.get("venv_python") or "python3",
            "__TIMER_SCRIPT_PATH__": self.selftimer_path,
            "__TIMER_WORK_DIR__": work,
            "__TIMER_DIR__": (work + "/selftimer") if work else "",
            "__TIMER_FIN_LOG__": pod.get("fin_log")
                or (work + "_out/fin_log.jsonl" if work else ""),
            "__TIMER_FIN_STATE_DIR__": (work + "/fin_state")
                if work else "",
            "__TIMER_OUT_DIR__": pod.get("remote_out")
                or (work + "_out" if work else ""),
            "__TIMER_FINAL_DIR__": pod.get("remote_final_dir")
                or (work + "_final" if work else ""),
        }

    def values_for_section(self, section):
        if section == "supervisor_program_timer":
            return self.timer_values
        return self.fin_values

    def dest_for(self, item):
        if item.get("source_kind") == "image":
            return item["image_path"]
        if item.get("dest_literal"):
            return item["dest_literal"]
        key = item.get("dest_config_key")
        if key == "fin_server_path":
            return self.fin_server_path
        if key == "fin_runner_set":
            return self.fin_runner_set
        if key == "launch_detached_path":
            return self.launch_detached_path
        if key == "selftimer_path":
            return self.selftimer_path
        default = (item.get("dest_default") or "").replace("{work}", self.work)
        return self.pod.get(key) or default


# --------------------------------------------------------------- ssh / scp
class Remote:
    def __init__(self, ctx):
        self.ctx = ctx
        self.ssh_bin = os.environ.get("DEPLOY_MANIFEST_SSH_BIN") or "ssh"
        self.transfer = os.environ.get("DEPLOY_MANIFEST_TRANSFER") \
            or os.path.join(HERE, "pod_transfer.sh")
        self.timeout = float(os.environ.get("DEPLOY_MANIFEST_SSH_TIMEOUT",
                                            "60"))

    def _argv(self):
        a = [self.ssh_bin, "-T", "-o", "BatchMode=yes",
             "-o", "ConnectTimeout=15"]
        if self.ctx.ssh_port:
            a += ["-p", self.ctx.ssh_port]
        if self.ctx.ssh_identity:
            a += ["-i", self.ctx.ssh_identity]
        if self.ctx.ssh_proxy:
            a += ["-o", f"ProxyCommand={self.ctx.ssh_proxy}"]
        a.append(self.ctx.ssh_dest)
        return a

    def run(self, remote_cmd, timeout=None):
        try:
            r = subprocess.run(self._argv() + [remote_cmd],
                               capture_output=True, text=True,
                               timeout=timeout or self.timeout)
            return r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            return 124, "", "local timeout"

    def sha256(self, remote_path):
        rc, out, _ = self.run(f"sha256sum -- '{remote_path}' 2>/dev/null",
                              timeout=30)
        if rc != 0 or not out.strip():
            return None
        return out.split()[0].strip().lower()

    def sha256_many(self, paths):
        """Batch sha256 (2026-12-24, countermeasure B): ONE ssh
        call hashes every path; returns {path: hash-or-None}
        with sha256()'s contract per path. If the batch call
        produces no parseable line at all (transport failure, a
        remote shell that cannot run the compound command),
        fall back to the per-file sha256() for every path --
        a batch failure must never masquerade as "all files
        missing". Paths sha256sum could not read are simply
        absent from its stdout and map to None, exactly like
        the per-file path."""
        uniq = list(dict.fromkeys(paths))
        if not uniq:
            return {}
        if len(uniq) == 1:
            return {uniq[0]: self.sha256(uniq[0])}
        cmd = "sha256sum -- " + " ".join(f"'{p}'" for p in uniq)
        _rc, out, _err = self.run(cmd, timeout=120)
        got = {}
        for line in (out or "").splitlines():
            m = re.match(r"^([0-9a-f]{64}) [ *](.+)$",
                         line.strip())
            if m:
                got[m.group(2).strip()] = m.group(1).lower()
        if not got:
            return {p: self.sha256(p) for p in uniq}
        return {p: got.get(p) for p in uniq}

    def exists(self, remote_path):
        rc, _, _ = self.run(f"test -f '{remote_path}'", timeout=30)
        return rc == 0

    def cat(self, remote_path):
        rc, out, _ = self.run(f"cat '{remote_path}' 2>/dev/null",
                              timeout=30)
        return out if rc == 0 else None

    def put(self, local_path, remote_path):
        env = dict(os.environ)
        env["POD_TRANSFER_CONFIG"] = self.ctx.config_path
        r = subprocess.run([self.transfer, "put", local_path, remote_path],
                           capture_output=True, text=True, env=env,
                           timeout=300)
        return r.returncode == 0, (r.stderr or r.stdout or "")[:300]


# ------------------------------------------------------------------ shims
def shim_content(kind, ctx):
    if kind in ("podscp_put", "podscp_get"):
        verb = "put" if kind == "podscp_put" else "get"
        return ("#!/bin/bash\n"
                f"export POD_TRANSFER_CONFIG={ctx.config_path}\n"
                f"exec {os.path.join(HERE, 'pod_transfer.sh')} "
                f"{verb} \"$@\"\n")
    if kind == "podssh":
        lines = ["#!/usr/bin/env bash",
                 "# Thin shim: plain ssh to this session's pod "
                 "(params fixed for the session).",
                 "exec ssh -o BatchMode=yes -o ConnectTimeout=25 "
                 "-o StrictHostKeyChecking=no \\"]
        opts = []
        if ctx.ssh_identity:
            opts.append(f"-i {ctx.ssh_identity}")
        if ctx.ssh_port:
            opts.append(f"-p {ctx.ssh_port}")
        if opts:
            lines.append("  " + " ".join(opts) + " \\")
        if ctx.ssh_proxy:
            lines.append(f'  -o "ProxyCommand={ctx.ssh_proxy}" \\')
        lines.append(f'  {ctx.ssh_dest} "$@"')
        return "\n".join(lines) + "\n"
    raise ValueError(f"unknown shim kind: {kind}")


def generate_conf(man, values, section="supervisor_program"):
    """Render a supervisor conf from one of the manifest's
    supervisor_program* sections (stage 3: the manifest is the single
    source of the program definitions; the hand-written .tmpl file
    was retired). The [program] section this emits for
    supervisor_program is byte-identical to the legacy template
    render for the same values -- only the comment header differs
    (test-pinned in test_deploy_manifest.py). Placeholder
    substitution is the same plain replacement the template used
    (__KEY__ tokens; % would collide with supervisord's own format
    syntax)."""
    prog = man[section]
    lines = []
    for c in prog.get("comment") or []:
        lines.append("; " + c if c else ";")
    lines.append("")
    lines.append(f"[program:{prog['name']}]")
    for k, v in prog["fields"]:
        lines.append(f"{k}={v}")
    text = "\n".join(lines) + "\n"
    for k, v in values.items():
        text = text.replace(k, v)
    return text


def render_conf(ctx, man):
    return generate_conf(man, ctx.fin_values)


def render_timer_conf(ctx, man):
    return generate_conf(man, ctx.timer_values,
                         "supervisor_program_timer")


# ------------------------------------------------------------------ deploy
# ------------------------------------------------- pod components (2026-12-23)
# Generation-side ComfyUI components (manifest "pod_components"):
# the d31 accident-1 fix. A custom node is placed by git at a
# pinned commit (the commit hash is the content verification);
# large models live canonically on the RunPod Volume and are
# symlinked into the ComfyUI model dirs (a missing Volume copy is
# downloaded on the Pod from Hugging Face once, verified by size
# + sha256, then linked). A changed node restarts ComfyUI via
# supervisorctl so the new code is actually loaded; the launch's
# node probe (probe-nodes) is the backstop that proves the live
# ComfyUI serves every node class the session payloads require.

def _remote_sha256_long(remote, path):
    """sha256 with a timeout sized for multi-GB model files
    (Remote.sha256's 30 s is for small stack files)."""
    rc, out, _ = remote.run(f"sha256sum -- '{path}' 2>/dev/null",
                            timeout=900)
    if rc != 0 or not out.strip():
        return None
    return out.split()[0].strip().lower()


def _remote_file_size(remote, path):
    rc, out, _ = remote.run(f"stat -c %s -- '{path}' 2>/dev/null",
                            timeout=60)
    if rc != 0:
        return None
    try:
        return int(out.strip())
    except Exception:
        return None


def _remote_stat2(remote, path):
    """(size, mtime_epoch) from one stat call, or None."""
    rc, out, _ = remote.run(
        f"stat -c '%s %Y' -- '{path}' 2>/dev/null", timeout=60)
    if rc != 0:
        return None
    parts = (out or "").split()
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except Exception:
        return None


def _remote_readlink(remote, path):
    """The symlink target of a Pod-side path, or None when it is
    not a symlink / unreadable."""
    rc, out, _ = remote.run(f"readlink -- '{path}' 2>/dev/null",
                            timeout=30)
    if rc != 0:
        return None
    return (out or "").strip() or None


def _save_durations(ctx, kind, payload):
    """Persist a deploy/verify run's FULL result (items +
    per-item durations) into the session work dir
    (2026-12-24, fixed-cost candidate 3). The launch step
    record keeps only the command's last line, truncated to
    300 chars, so the DEPLOY_RESULT / DEPLOY_VERIFY_RESULT
    durations were computed but unrecoverable afterwards --
    stack_deploy's ~110 s could not be decomposed from the
    records (the measurement hole). The stdout contract is
    unchanged; this file (<work>/<kind>_durations.json) is
    the decomposable copy for timelines and comparisons.
    Best effort: a failed write loses only the measurement,
    never the deploy."""
    work_dir = getattr(ctx, "work_dir", None)
    if not work_dir:
        return
    try:
        os.makedirs(work_dir, exist_ok=True)
        payload = dict(payload)
        payload["kind"] = kind
        payload["recorded_at"] = time.strftime(
            "%Y-%m-%dT%H:%M:%S%z")
        with open(os.path.join(
                work_dir, f"{kind}_durations.json"), "w") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


# ------------------------------------------- model stat check (C)
# Countermeasure C (2026-12-24): the component models (~0.85 GB
# + ~2.5 GB) were fully sha256-hashed at BOTH their Volume
# canonical and their ComfyUI dest, in deploy AND in verify --
# ~6.7 GB of hashing per session start for files that only this
# pipeline ever writes. The every-session check is now stat
# (size + mtime) against a placement record written next to the
# Volume copy (<vol>.stat.json) ONLY after a full-sha256
# verification: placement time keeps the full hash (first
# sight, post-download, stat record absent or disagreeing),
# and the session path proves "the file that was verified is
# still there, still linked at the dest" with stat + readlink.
MODEL_STAT_SUFFIX = ".stat.json"


def _model_stat_ok(remote, vol, model):
    """True: a placement record exists and the Volume file's
    size + mtime still match it (and the record was written
    for the declared size). None: no usable record (bootstrap
    -- the caller falls back to a full sha256). False: a
    record exists but the file disagrees with it."""
    raw = remote.cat(vol + MODEL_STAT_SUFFIX)
    rec = None
    if raw:
        try:
            rec = json.loads(raw)
        except Exception:
            rec = None
    if not isinstance(rec, dict) \
            or rec.get("size") != int(model["size"]) \
            or not isinstance(rec.get("mtime"), int):
        return None
    st = _remote_stat2(remote, vol)
    if st is None:
        return False
    return st[0] == rec["size"] and st[1] == rec["mtime"]


def _record_model_stat(remote, vol, model):
    """Write the placement record for a Volume model whose
    content has JUST been verified by full sha256. Best
    effort: a failed write only means the next session pays
    one full hash again (the record is a cache of a proof,
    never the proof itself)."""
    st = _remote_stat2(remote, vol)
    if st is None or st[0] != int(model["size"]):
        return
    rec = {"size": st[0], "mtime": st[1],
           "sha256": model["sha256"],
           "recorded_by": "deploy_manifest: full sha256 verified "
                          "at placement"}
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix="model-stat-",
                                   suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(rec, f)
        remote.put(tmp, vol + MODEL_STAT_SUFFIX)
    except Exception:
        pass
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _deploy_custom_node(remote, root, node):
    """Place one custom node at its pinned commit.
    Returns (result_string, changed)."""
    dest = root.rstrip("/") + "/custom_nodes/" + node["dir_name"]
    want = node["commit"]
    rc, out, _ = remote.run(
        f"git -C '{dest}' rev-parse HEAD 2>/dev/null", timeout=60)
    cur = out.strip() if rc == 0 else None
    changed = False
    if cur != want:
        if remote.exists(dest + "/.git/HEAD"):
            remote.run(
                f"git -C '{dest}' fetch --depth 1 origin '{want}' "
                f"2>/dev/null || git -C '{dest}' fetch origin",
                timeout=900)
            rc2, _, err2 = remote.run(
                f"git -C '{dest}' checkout -q '{want}'", timeout=180)
            if rc2 != 0:
                return (f"FAILED: git checkout {want}: "
                        f"{(err2 or '')[:200]}"), False
        else:
            parent = dest.rsplit("/", 1)[0] or "/"
            remote.run(f"mkdir -p '{parent}'", timeout=30)
            rc2, _, err2 = remote.run(
                f"git clone -q '{node['repo']}' '{dest}'",
                timeout=900)
            if rc2 != 0:
                return (f"FAILED: git clone: {(err2 or '')[:200]}"), \
                    False
            rc2, _, err2 = remote.run(
                f"git -C '{dest}' checkout -q '{want}'", timeout=180)
            if rc2 != 0:
                return (f"FAILED: git checkout {want}: "
                        f"{(err2 or '')[:200]}"), False
        changed = True
        rc, out, _ = remote.run(
            f"git -C '{dest}' rev-parse HEAD", timeout=60)
        if rc != 0 or out.strip() != want:
            return "FAILED: HEAD mismatch after placement", False
    for rel in node.get("required_files") or []:
        if not remote.exists(dest + "/" + rel):
            return f"FAILED: required file missing: {rel}", changed
    return ("placed" if changed else "unchanged"), changed


def _deploy_component_model(remote, comp, model):
    """Ensure the Volume canonical copy, then link it at the
    ComfyUI destination. Returns a result string.

    Verification split (2026-12-24, countermeasure C): the
    Volume copy is proven by stat against its placement record
    on the every-session path; a full size + sha256 check runs
    only when the record is absent or disagrees (and refreshes
    the record), and always after a fresh download. The dest
    is proven by readlink (it must resolve to the Volume
    canonical); a legacy real-file copy at the dest with the
    declared hash is likewise accepted as unchanged."""
    vol_root = (comp.get("volume_root")
                or "/workspace/_shared_models").rstrip("/")
    vol = vol_root + "/" + model["volume_rel"]
    dest = model["dest"]
    want_hash = model["sha256"]
    want_size = int(model["size"])
    ok = _model_stat_ok(remote, vol, model) is True
    if not ok:
        ok = _remote_file_size(remote, vol) == want_size \
            and _remote_sha256_long(remote, vol) == want_hash
        if ok:
            _record_model_stat(remote, vol, model)
    if not ok:
        url = (f"https://huggingface.co/{model['hf_repo']}"
               f"/resolve/main/{model['hf_path']}")
        parent = vol.rsplit("/", 1)[0] or "/"
        remote.run(f"mkdir -p '{parent}'", timeout=30)
        tmp = vol + ".download"
        rc, _, err = remote.run(
            f"curl -sL --fail -o '{tmp}' '{url}'", timeout=1800)
        if rc != 0:
            return f"FAILED: download from HF: {(err or '')[:200]}"
        if _remote_file_size(remote, tmp) != want_size \
                or _remote_sha256_long(remote, tmp) != want_hash:
            remote.run(f"rm -f '{tmp}'", timeout=30)
            return ("FAILED: downloaded model failed size/sha256 "
                    "verification (discarded)")
        rc, _, err = remote.run(f"mv '{tmp}' '{vol}'", timeout=120)
        if rc != 0:
            return (f"FAILED: placing model on Volume: "
                    f"{(err or '')[:200]}")
        # The download was verified by size + full sha256
        # above (placement time); record the stat proof so
        # later sessions take the stat path.
        _record_model_stat(remote, vol, model)
    if _remote_readlink(remote, dest) == vol:
        return "unchanged"
    if _remote_sha256_long(remote, dest) == want_hash:
        # A legacy real-file copy at the dest (pre-symlink
        # layout) with the declared content: unchanged.
        return "unchanged"
    parent = dest.rsplit("/", 1)[0] or "/"
    remote.run(f"mkdir -p '{parent}'", timeout=30)
    rc, _, err = remote.run(f"ln -sfn '{vol}' '{dest}'", timeout=30)
    if rc != 0:
        return f"FAILED: symlink: {(err or '')[:200]}"
    if _remote_readlink(remote, dest) != vol:
        return "FAILED: dest does not resolve to the Volume " \
               "copy after linking"
    return "placed"


def do_deploy(ctx, man, mode):
    remote = Remote(ctx)
    results = {}
    # Per-item durations (2026-12-24, measurement only): the launch
    # step used to keep only each item's outcome, so stack_deploy's
    # ~117s could not be decomposed afterwards. _begin/_res stamp
    # the seconds each item took into DEPLOY_RESULT's "durations";
    # placement behaviour is unchanged.
    durations = {}
    _item_t0 = [time.time()]

    def _begin():
        _item_t0[0] = time.time()

    def _res(key, val):
        results[key] = val
        durations[key] = round(time.time() - _item_t0[0], 1)

    # Batch pre-hashes (2026-12-24, countermeasure B): the
    # current remote hash of every deployable tools file, in
    # ONE ssh call instead of one per file.
    pre_hashes = {}
    pre_dests = []
    for item in man.get("pod_files") or []:
        if not item.get("deploy") \
                or not item.get("source_tools_file"):
            continue
        if item.get("modes") and mode not in item["modes"]:
            continue
        pre_dests.append(ctx.dest_for(item))
    if pre_dests:
        _begin()
        pre_hashes = remote.sha256_many(pre_dests)
        durations["_batch_hashes"] = round(
            time.time() - _item_t0[0], 1)

    # Local shims first: the Pod-side deploy itself transfers through
    # pod_transfer.sh (not the shims), so order is not load-bearing,
    # but a session whose shims exist is usable even if the Pod half
    # fails halfway.
    os.makedirs(ctx.work_dir, exist_ok=True)
    for item in man.get("local_files") or []:
        _begin()
        gen = item.get("generated")
        if not gen:
            continue
        path = os.path.join(ctx.work_dir, item["rel_path"])
        want = shim_content(gen, ctx).encode()
        cur = None
        if os.path.exists(path):
            with open(path, "rb") as f:
                cur = f.read()
        if cur == want and os.access(path, os.X_OK):
            _res(item["id"], "unchanged")
        else:
            atomic_write(path, want, executable=True)
            _res(item["id"], "placed")

    for item in man.get("pod_files") or []:
        _begin()
        iid = item["id"]
        if not item.get("deploy"):
            _res(iid, "verify_only")
            continue
        if item.get("modes") and mode not in item["modes"]:
            _res(iid, "skipped_mode")
            continue
        dest = ctx.dest_for(item)
        if item.get("source_tools_file"):
            src = os.path.join(HERE, item["source_tools_file"])
            want_hash = sha256_file(src)
            cur_hash = pre_hashes[dest] if dest in pre_hashes \
                else remote.sha256(dest)
            if cur_hash == want_hash:
                _res(iid, "unchanged")
                continue
            parent = dest.rsplit("/", 1)[0] or "/"
            remote.run(f"mkdir -p '{parent}'", timeout=30)
            ok, err = remote.put(src, dest)
            if not ok:
                _res(iid, f"FAILED: transfer: {err}")
                continue
            if item.get("executable"):
                remote.run(f"chmod 755 '{dest}'", timeout=30)
            if remote.sha256(dest) != want_hash:
                _res(iid, "FAILED: sha256 mismatch after transfer")
                continue
            _res(iid, "placed")
        elif item.get("source_generator"):
            gen = item["source_generator"]
            want = generate_conf(man, ctx.values_for_section(gen), gen)
            prog_name = (man.get(gen) or {}).get("name") or "program"
            local_copy = os.path.join(
                ctx.work_dir, f"{prog_name}_supervisor.conf")
            os.makedirs(ctx.work_dir, exist_ok=True)
            atomic_write(local_copy, want.encode())
            if remote.cat(dest) == want:
                _res(iid, "unchanged")
                continue
            parent = dest.rsplit("/", 1)[0] or "/"
            remote.run(f"mkdir -p '{parent}'", timeout=30)
            ok, err = remote.put(local_copy, dest)
            if not ok:
                _res(iid, f"FAILED: transfer: {err}")
                continue
            _res(iid, "placed")

    # Pod components (2026-12-23): generation-side ComfyUI node(s)
    # and large models. A changed node restarts ComfyUI so the
    # placed code is the code that runs. Usage gating (2026-12-24):
    # gated_by_usage items are placed only when the session's
    # payloads actually use them (component_usage); in a session
    # that does not, they are reported "skipped_unused" and cost
    # no remote work at all.
    comp = man.get("pod_components") or {}
    usage = None
    if comp:
        usage = component_usage(ctx.session, man)
        skip_ids = set() if usage["used"] else set(usage["gated_ids"])
        root = comp.get("comfyui_root") or "/opt/comfyui"
        node_changed = False
        for node in comp.get("custom_nodes") or []:
            _begin()
            if node["id"] in skip_ids:
                _res(node["id"], "skipped_unused")
                continue
            res, changed = _deploy_custom_node(remote, root, node)
            _res(node["id"], res)
            if changed and not res.startswith("FAILED"):
                node_changed = True
        if node_changed:
            _begin()
            rc, out, err = remote.run(
                "/opt/venv/bin/supervisorctl restart comfyui",
                timeout=300)
            _res("comfyui_restart",
                 "restarted" if rc == 0 else
                 f"FAILED: supervisorctl restart comfyui: "
                 f"{(err or out or '')[:200]}")
        for model in comp.get("models") or []:
            _begin()
            if model["id"] in skip_ids:
                _res(model["id"], "skipped_unused")
                continue
            _res(model["id"], _deploy_component_model(
                remote, comp, model))
    failed = {k: v for k, v in results.items() if v.startswith("FAILED")}
    _save_durations(ctx, "deploy", {
        "ok": not failed, "mode": mode, "items": results,
        "durations": durations, "component_usage": usage})
    for k in sorted(results):
        print(f"deploy {k}: {results[k]}")
    print("DEPLOY_RESULT " + json.dumps(
        {"ok": not failed, "items": results,
         "durations": durations}, ensure_ascii=False))
    return 1 if failed else 0


# ------------------------------------------------------------------ verify
def do_verify(ctx, man, mode):
    remote = Remote(ctx)
    checks = []
    provenance = {}

    # Batch hashes (2026-12-24, countermeasure B): every
    # sha256 / provenance item's remote hash in ONE ssh call.
    verify_hashes = {}
    v_dests = []
    for item in man.get("pod_files") or []:
        if item.get("modes") and mode not in item["modes"]:
            continue
        if item.get("verify") in ("sha256", "provenance"):
            v_dests.append(ctx.dest_for(item))
    if v_dests:
        _batch_t0 = time.time()
        verify_hashes = remote.sha256_many(v_dests)
    else:
        _batch_t0 = None

    # Per-check durations (2026-12-24, measurement only): each
    # check's work happens immediately before its chk() call, so
    # the time since the previous chk is that check's cost. The
    # batch hash call is stamped separately as "_batch_hashes".
    durations = {}
    if _batch_t0 is not None:
        durations["_batch_hashes"] = round(time.time() - _batch_t0, 1)
    _chk_t0 = [time.time()]

    def chk(iid, ok, detail=""):
        checks.append((iid, bool(ok), detail))
        durations[iid] = round(time.time() - _chk_t0[0], 1)
        _chk_t0[0] = time.time()

    # Local files.
    for item in man.get("local_files") or []:
        iid = item["id"]
        if item.get("generated"):
            path = os.path.join(ctx.work_dir, item["rel_path"])
            if not os.path.exists(path):
                chk(iid, False, f"missing: {path}")
                continue
            with open(path, "rb") as f:
                cur = f.read()
            want = shim_content(item["generated"], ctx).encode()
            ok = cur == want
            if item.get("executable"):
                ok = ok and os.access(path, os.X_OK)
            chk(iid, ok, "content mismatch" if cur != want else "")
        elif item.get("verify") == "config_keys":
            missing = config_key_missing(man, ctx.cfg)
            chk(iid, not missing,
                "missing keys: " + ", ".join(missing) if missing else "")

    # Pod files.
    for item in man.get("pod_files") or []:
        iid = item["id"]
        if item.get("modes") and mode not in item["modes"]:
            continue
        dest = ctx.dest_for(item)
        v = item.get("verify")
        if v == "sha256":
            src = os.path.join(HERE, item["source_tools_file"])
            want = sha256_file(src)
            got = verify_hashes[dest] if dest in verify_hashes \
                else remote.sha256(dest)
            chk(iid, got == want,
                f"remote sha256 {got} != canonical {want}"
                if got != want else "")
        elif v == "provenance":
            # Provenance record (2026-12-23, user decision; panel
            # Gemini/OpenRouter agreed): the item is RECORDED, never
            # gated on. The image copy of deploy_manifest.py is an
            # inert snapshot -- the local driver is what runs -- so
            # verify notes which snapshot the image carries and
            # always passes. (Hash-gating it failed stack_verify in
            # rp1223-neneko-cosplay-test on a wording-only edit.)
            got = verify_hashes[dest] if dest in verify_hashes \
                else remote.sha256(dest)
            want = None
            if item.get("source_tools_file"):
                want = sha256_file(
                    os.path.join(HERE, item["source_tools_file"]))
            provenance[iid] = (got, want)
            chk(iid, True)
        elif v == "exists":
            chk(iid, remote.exists(dest), f"not present: {dest}")
        elif v == "structure":
            content = remote.cat(dest)
            if content is None:
                chk(iid, False, f"not present: {dest}")
            else:
                gen = item.get("source_generator") \
                    or "supervisor_program"
                prog_name = (man.get(gen) or {}).get("name") \
                    or "finish_server"
                ok = f"[program:{prog_name}]" in content \
                    and "__" not in content
                if gen == "supervisor_program":
                    ok = ok and ctx.fin_server_path in content
                chk(iid, ok, "structure mismatch" if not ok else "")

    # Pod services: functional liveness via the server's own heartbeat.
    for item in man.get("pod_services") or []:
        iid = item["id"]
        if item.get("verify") == "heartbeat":
            hb_path = (item.get("heartbeat_path")
                       or "{work}/fin_state/heartbeat.json") \
                .replace("{work}", ctx.work)
            raw = remote.cat(hb_path)
            epoch = None
            if raw:
                try:
                    d = json.loads(raw)
                    epoch = d.get("epoch") or d.get("updated_epoch")
                except Exception:
                    epoch = None
            if epoch is None:
                chk(iid, False, f"no readable heartbeat at {hb_path}")
            else:
                age = time.time() - float(epoch)
                max_age = float(item.get("max_age_sec", 20))
                chk(iid, 0 <= age <= max_age,
                    f"heartbeat age {age:.0f}s > {max_age:.0f}s"
                    if age > max_age else "")

    # Pod components (2026-12-23): node HEAD + required files,
    # models by stat placement record + dest link (countermeasure
    # C, 2026-12-24; full hash as the fallback proof). Usage
    # gating (2026-12-24): gated_by_usage items a session does
    # not use are NOT checked -- an unplaced component must not
    # fail verification for a session that never references it.
    # The skip is printed and recorded, never silent.
    comp = man.get("pod_components") or {}
    usage = None
    skipped_unused = []
    if comp:
        usage = component_usage(ctx.session, man)
        skip_ids = set() if usage["used"] else set(usage["gated_ids"])
        root = comp.get("comfyui_root") or "/opt/comfyui"
        for node in comp.get("custom_nodes") or []:
            if node["id"] in skip_ids:
                skipped_unused.append(node["id"])
                print(f"VERIFY {node['id']} SKIP "
                      f"(gated component not used by this "
                      f"session's payloads)")
                continue
            dest = (root.rstrip("/") + "/custom_nodes/"
                    + node["dir_name"])
            rc, out, _ = remote.run(
                f"git -C '{dest}' rev-parse HEAD 2>/dev/null",
                timeout=60)
            head_ok = rc == 0 and out.strip() == node["commit"]
            files_ok = all(
                remote.exists(dest + "/" + rel)
                for rel in node.get("required_files") or [])
            chk(node["id"], head_ok and files_ok,
                f"node mismatch at {dest} (HEAD ok={head_ok}, "
                f"files ok={files_ok})"
                if not (head_ok and files_ok) else "")
        for model in comp.get("models") or []:
            if model["id"] in skip_ids:
                skipped_unused.append(model["id"])
                print(f"VERIFY {model['id']} SKIP "
                      f"(gated component not used by this "
                      f"session's payloads)")
                continue
            # Stat fast path (2026-12-24, countermeasure C):
            # the placement record proves the Volume copy, and
            # readlink proves the dest still resolves to it.
            # Anything the fast path cannot prove falls back
            # to the full hash at the dest -- verify's contract
            # is unchanged, only its cost.
            vol = (comp.get("volume_root")
                   or "/workspace/_shared_models").rstrip("/") \
                + "/" + model["volume_rel"]
            if _model_stat_ok(remote, vol, model) is True \
                    and _remote_readlink(remote, model["dest"]) \
                    == vol:
                chk(model["id"], True)
                continue
            got = _remote_sha256_long(remote, model["dest"])
            chk(model["id"], got == model["sha256"],
                f"model sha256 {got} != declared "
                f"{model['sha256']} at {model['dest']}"
                if got != model["sha256"] else "")

    failed = [iid for iid, ok, _ in checks if not ok]
    _save_durations(ctx, "verify", {
        "all_green": not failed, "mode": mode,
        "checks": [{"id": iid, "ok": ok, "detail": detail}
                   for iid, ok, detail in checks],
        "durations": durations, "component_usage": usage,
        "skipped_unused": skipped_unused})
    for iid, ok, detail in checks:
        print(f"VERIFY {iid} {'PASS' if ok else 'FAIL'}"
              + (f"  {detail}" if detail and not ok else ""))
        if iid in provenance:
            got, want = provenance[iid]
            state = "match" if got == want \
                else "drifted/absent; recorded only, not gated"
            print(f"PROVENANCE {iid} image={got or 'absent'} "
                  f"canonical={want or 'unknown'} ({state})")
    print("DEPLOY_VERIFY_RESULT " + json.dumps(
        {"all_green": not failed, "failed": failed,
         "durations": durations}, ensure_ascii=False))
    return 1 if failed else 0


# --------------------------------------- component usage gate (2026-12-24)
def _payload_class_types(session_dir):
    """The class_type set across <session>/payloads/*.json
    (all rounds) -- the one payload walk shared by the usage
    gate and the node probe, so both always judge the same
    payload set."""
    found = set()
    pdir = os.path.join(session_dir, "payloads")
    if os.path.isdir(pdir):
        for fn in sorted(os.listdir(pdir)):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(pdir, fn)) as f:
                    payload = json.load(f)
            except Exception:
                continue
            prompt = payload.get("prompt") \
                if isinstance(payload, dict) else None
            if isinstance(prompt, dict):
                for nd in prompt.values():
                    if isinstance(nd, dict) and nd.get("class_type"):
                        found.add(str(nd["class_type"]))
    return found


def gated_component_ids(man):
    """Ids of pod_components items flagged gated_by_usage."""
    comp = man.get("pod_components") or {}
    ids = set()
    for item in (comp.get("custom_nodes") or []) \
            + (comp.get("models") or []):
        if item.get("gated_by_usage"):
            ids.add(item["id"])
    return ids


def component_usage(session_dir, man):
    """Mechanical usage judgement for gated pod components
    (2026-12-24, user decision): does this session actually
    use the gated components? Scans the session payloads --
    never a hand flag or a config declaration, so the
    judgement cannot drift from what generation will really
    request. The gate opens when
      - any payload class_type starts with one of
        pod_components.usage_gate.class_type_prefixes, or
      - any payload's text names a gated model's destination
        file (the basename is DERIVED from the model's
        declared dest, so an explicit loader reference --
        IPAdapterModelLoader, a bare CLIPVisionLoader -- opens
        the gate even without an IPAdapter-prefixed class).
    Returns {"used": bool, "gated_ids": [...], "evidence":
    [...]}. Fail-safe: with gated items declared but the
    PRIMARY signal (usage_gate.class_type_prefixes) missing
    or empty, the answer is used=True -- a broken gate
    declaration must fall back to placing everything (the
    pre-gating behaviour), never to skipping. (The filename
    signal is derived from the items themselves and is only
    a supplement; it must not keep a broken declaration
    alive on its own.)"""
    comp = man.get("pod_components") or {}
    gated = gated_component_ids(man)
    if not gated:
        return {"used": True, "gated_ids": [],
                "evidence": ["no gated components declared"]}
    gate = comp.get("usage_gate") or {}
    prefixes = [str(p) for p in gate.get("class_type_prefixes")
                or []]
    names = []
    for model in comp.get("models") or []:
        if model.get("gated_by_usage"):
            base = (model.get("dest") or "").rsplit("/", 1)[-1]
            if base:
                names.append(base)
    if not prefixes:
        return {"used": True, "gated_ids": sorted(gated),
                "evidence": ["usage_gate.class_type_prefixes "
                             "missing/empty; fail-safe to "
                             "placement"]}
    evidence = []
    for ct in sorted(_payload_class_types(session_dir)):
        if any(ct.startswith(p) for p in prefixes):
            evidence.append(f"class_type {ct}")
    if names:
        pdir = os.path.join(session_dir, "payloads")
        if os.path.isdir(pdir):
            for fn in sorted(os.listdir(pdir)):
                if not fn.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(pdir, fn)) as f:
                        text = f.read()
                except Exception:
                    continue
                for name in names:
                    if name in text:
                        evidence.append(
                            f"{fn} references {name}")
    return {"used": bool(evidence), "gated_ids": sorted(gated),
            "evidence": evidence}


# ------------------------------------------------------------- node probe
def required_probe_nodes(session_dir, man):
    """必要ノードの機械抽出（2026-12-23、事故1の安全網。
    OpenRouter の提案）: セッションのペイロード群
    （<session>/payloads/*.json、全ラウンド分）の prompt から
    class_type の和集合を取り、マニフェスト宣言の probe_nodes
    （部品が最低限提供すべきノード）を足す。2026-12-24 の
    使用ゲート以降、gated_by_usage なノードの probe_nodes は
    そのセッションが部品を使う時だけ足す（使わないセッション
    では配置自体を飛ばすため、実在しないのが正しい）。
    ペイロード由来の class_type は常に対象で、ゲートが配置を
    飛ばしたノードをペイロードが参照していれば、プローブが
    生成開始前にそれを捕まえる（安全網は不変）。"""
    req = set()
    comp = man.get("pod_components") or {}
    gated = gated_component_ids(man)
    usage_used = None
    for node in comp.get("custom_nodes") or []:
        if node["id"] in gated:
            if usage_used is None:
                usage_used = component_usage(
                    session_dir, man)["used"]
            if not usage_used:
                continue
        req.update(node.get("probe_nodes") or [])
    req.update(_payload_class_types(session_dir))
    return sorted(req)


def do_probe_nodes(ctx, man):
    """稼働中の ComfyUI が必要ノードを全て備えるか、生成開始前に
    確かめる。Pod の無いセッション（stream_config に pod 節が
    無い）では skipped として合格扱い（ゲート項目2と同じ規律）。
    戻り値: 0 = 全て在る／skipped、1 = 不足あり／到達不能。"""
    req = required_probe_nodes(ctx.session, man)
    if not ctx.ssh_dest:
        print("PROBE_RESULT " + json.dumps(
            {"ok": True, "skipped": "no pod in stream_config",
             "required": req}, ensure_ascii=False))
        return 0
    remote = Remote(ctx)
    cmd = ("for i in $(seq 1 24); do "
           "out=$(curl -s --fail -m 10 "
           "http://localhost:8188/object_info) && "
           "{ printf '%s' \"$out\"; exit 0; }; sleep 5; done; "
           "exit 1")
    rc, out, _err = remote.run(cmd, timeout=300)
    if rc != 0 or not out.strip():
        print("PROBE_RESULT " + json.dumps(
            {"ok": False,
             "error": "ComfyUI object_info unreachable",
             "required": req}, ensure_ascii=False))
        return 1
    try:
        avail = set(json.loads(out).keys())
    except Exception as e:
        print("PROBE_RESULT " + json.dumps(
            {"ok": False,
             "error": f"object_info parse failed: {e}",
             "required": req}, ensure_ascii=False))
        return 1
    missing = [n for n in req if n not in avail]
    print("PROBE_RESULT " + json.dumps(
        {"ok": not missing, "missing": missing,
         "required_count": len(req)}, ensure_ascii=False))
    return 0 if not missing else 1


# --------------------------------------------------------------------- main
def main(argv):
    if len(argv) < 3 or argv[2] not in ("deploy", "verify",
                                        "check-consistency",
                                        "check-config",
                                        "render-conf",
                                        "render-timer-conf",
                                        "probe-nodes"):
        print("usage: deploy_manifest.py <session_dir> "
              "deploy|verify|check-consistency|check-config|"
              "render-conf|render-timer-conf|probe-nodes "
              "[--mode supervisor|detached]",
              file=sys.stderr)
        return 2
    session_dir, cmd = argv[1], argv[2]
    mode = "supervisor"
    for i, a in enumerate(argv):
        if a == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1]
        elif a.startswith("--mode="):
            mode = a.split("=", 1)[1]
    try:
        man, man_path = load_manifest()
    except Exception as e:
        print(f"deploy_manifest: cannot load manifest: {e}",
              file=sys.stderr)
        return 2
    problems = check_consistency(man)
    if problems:
        for p in problems:
            print(f"deploy_manifest: CONSISTENCY ERROR: {p}",
                  file=sys.stderr)
        return 2
    if cmd == "check-consistency":
        print(f"deploy_manifest: consistency ok ({man_path})")
        return 0
    if not os.path.isdir(session_dir):
        print(f"deploy_manifest: session dir not found: {session_dir}",
              file=sys.stderr)
        return 2
    try:
        ctx = Ctx(session_dir)
    except Exception as e:
        print(f"deploy_manifest: cannot read stream_config.json: {e}",
              file=sys.stderr)
        return 2
    if cmd == "check-config":
        # Pure/local (2026-12-24, santa-test3 follow-up): does this
        # session's stream_config carry every key the manifest
        # declares required? No Pod I/O and no ssh_dest requirement,
        # so session_launch runs it at validate time, before the
        # Pod exists -- a stale required-key declaration (the
        # ssh_dest leak) now fails pre-billing instead of at
        # stack_verify.
        missing = config_key_missing(man, ctx.cfg)
        if missing:
            print("deploy_manifest: stream_config is missing "
                  "required keys: " + ", ".join(missing),
                  file=sys.stderr)
            return 2
        print("deploy_manifest: config keys ok")
        return 0
    if cmd == "render-conf":
        # Pure rendering from the manifest + config values; no Pod
        # I/O, so neither ssh_dest nor remote_session is required.
        sys.stdout.write(render_conf(ctx, man))
        return 0
    if cmd == "render-timer-conf":
        sys.stdout.write(render_timer_conf(ctx, man))
        return 0
    if cmd == "probe-nodes":
        # Handles the no-Pod case itself (skipped = pass), so it
        # runs before the ssh_dest requirement below.
        return do_probe_nodes(ctx, man)
    if not ctx.work or not ctx.ssh_dest:
        print("deploy_manifest: stream_config pod.remote_session and "
              "pod.ssh_dest are required", file=sys.stderr)
        return 2
    if cmd == "deploy":
        return do_deploy(ctx, man, mode)
    return do_verify(ctx, man, mode)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
