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

STAGE 3 (v0.1.6 image, 2026-12-17): the stable components
(finish_server.py, launch_detached.sh, and the deploy tooling
itself) are bundled into the image at /opt/pipeline/ and declared
in the manifest with source_kind "image". deploy treats them as
verify-only (it never transfers them); verify hashes the Pod's
image copies against the pipeline-tools canonicals, so a tool that
changed after the image build fails loudly at setup time instead
of drifting silently. FIN_SERVER_PATH and LAUNCH_DETACHED_PATH
therefore default to the image paths.

DOUBLE GUARD: finish_stack.sh keeps its own list of the component
ids it needs (STACK_REQUIRED_IDS, passed in as the environment
variable FINISH_STACK_REQUIRED_IDS). deploy/verify/check-consistency
compare that list against this manifest before doing anything else:
an id the stack requires but the manifest does not declare is a
hard error (exit 2) -- a leaked or stale manifest surfaces loudly
at setup time instead of silently mid-session. Manifest source
files that no longer exist are caught the same way.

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
import hashlib, json, os, subprocess, sys, time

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
    return ids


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
def do_deploy(ctx, man, mode):
    remote = Remote(ctx)
    results = {}

    # Local shims first: the Pod-side deploy itself transfers through
    # pod_transfer.sh (not the shims), so order is not load-bearing,
    # but a session whose shims exist is usable even if the Pod half
    # fails halfway.
    os.makedirs(ctx.work_dir, exist_ok=True)
    for item in man.get("local_files") or []:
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
            results[item["id"]] = "unchanged"
        else:
            atomic_write(path, want, executable=True)
            results[item["id"]] = "placed"

    for item in man.get("pod_files") or []:
        iid = item["id"]
        if not item.get("deploy"):
            results[iid] = "verify_only"
            continue
        if item.get("modes") and mode not in item["modes"]:
            results[iid] = "skipped_mode"
            continue
        dest = ctx.dest_for(item)
        if item.get("source_tools_file"):
            src = os.path.join(HERE, item["source_tools_file"])
            want_hash = sha256_file(src)
            if remote.sha256(dest) == want_hash:
                results[iid] = "unchanged"
                continue
            parent = dest.rsplit("/", 1)[0] or "/"
            remote.run(f"mkdir -p '{parent}'", timeout=30)
            ok, err = remote.put(src, dest)
            if not ok:
                results[iid] = f"FAILED: transfer: {err}"
                continue
            if item.get("executable"):
                remote.run(f"chmod 755 '{dest}'", timeout=30)
            if remote.sha256(dest) != want_hash:
                results[iid] = "FAILED: sha256 mismatch after transfer"
                continue
            results[iid] = "placed"
        elif item.get("source_generator"):
            gen = item["source_generator"]
            want = generate_conf(man, ctx.values_for_section(gen), gen)
            prog_name = (man.get(gen) or {}).get("name") or "program"
            local_copy = os.path.join(
                ctx.work_dir, f"{prog_name}_supervisor.conf")
            os.makedirs(ctx.work_dir, exist_ok=True)
            atomic_write(local_copy, want.encode())
            if remote.cat(dest) == want:
                results[iid] = "unchanged"
                continue
            parent = dest.rsplit("/", 1)[0] or "/"
            remote.run(f"mkdir -p '{parent}'", timeout=30)
            ok, err = remote.put(local_copy, dest)
            if not ok:
                results[iid] = f"FAILED: transfer: {err}"
                continue
            results[iid] = "placed"
    failed = {k: v for k, v in results.items() if v.startswith("FAILED")}
    for k in sorted(results):
        print(f"deploy {k}: {results[k]}")
    print("DEPLOY_RESULT " + json.dumps(
        {"ok": not failed, "items": results}, ensure_ascii=False))
    return 1 if failed else 0


# ------------------------------------------------------------------ verify
def do_verify(ctx, man, mode):
    remote = Remote(ctx)
    checks = []

    def chk(iid, ok, detail=""):
        checks.append((iid, bool(ok), detail))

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
            req = man.get("config_required_keys") or {}
            missing = [k for k in req.get("top_level") or []
                       if k not in ctx.cfg]
            missing += [f"pod.{k}" for k in req.get("pod") or []
                        if k not in ctx.pod
                        or ctx.pod.get(k) in (None, "")]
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
            got = remote.sha256(dest)
            chk(iid, got == want,
                f"remote sha256 {got} != canonical {want}"
                if got != want else "")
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

    failed = [iid for iid, ok, _ in checks if not ok]
    for iid, ok, detail in checks:
        print(f"VERIFY {iid} {'PASS' if ok else 'FAIL'}"
              + (f"  {detail}" if detail and not ok else ""))
    print("DEPLOY_VERIFY_RESULT " + json.dumps(
        {"all_green": not failed, "failed": failed}, ensure_ascii=False))
    return 1 if failed else 0


# --------------------------------------------------------------------- main
def main(argv):
    if len(argv) < 3 or argv[2] not in ("deploy", "verify",
                                        "check-consistency",
                                        "render-conf",
                                        "render-timer-conf"):
        print("usage: deploy_manifest.py <session_dir> "
              "deploy|verify|check-consistency|render-conf|"
              "render-timer-conf "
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
    if cmd == "render-conf":
        # Pure rendering from the manifest + config values; no Pod
        # I/O, so neither ssh_dest nor remote_session is required.
        sys.stdout.write(render_conf(ctx, man))
        return 0
    if cmd == "render-timer-conf":
        sys.stdout.write(render_timer_conf(ctx, man))
        return 0
    if not ctx.work or not ctx.ssh_dest:
        print("deploy_manifest: stream_config pod.remote_session and "
              "pod.ssh_dest are required", file=sys.stderr)
        return 2
    if cmd == "deploy":
        return do_deploy(ctx, man, mode)
    return do_verify(ctx, man, mode)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
