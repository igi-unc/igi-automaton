"""The RAFT runner (build spec, Runner interface and RAFT runner): one run spec in; status, logs and
outputs out, in <results_uri>_run/. It never calls the LIMS or Slack.

    igi-raft-runner --spec gs://<results>/<participant>/<workflow>/<run_id>/_run/run_spec.json

Settings arrive as environment variables set by the worker on the Batch job:
  IGI_GCP_PROJECT, IGI_GCP_REGION       where task jobs run
  IGI_REFS_URI                          RAFT references bucket prefix (gs://<refs>/raft)
  IGI_BATCH_NETWORK, IGI_BATCH_SUBNETWORK, IGI_BATCH_PRIVATE ("1"), IGI_BATCH_SPOT ("1"),
  IGI_BATCH_SERVICE_ACCOUNT             optional; Nextflow's task jobs
  IGI_MAX_CPUS, IGI_MAX_MEM_GB          optional; RAFT --max-cpus / --max-mem
  IGI_RUNNER_IMAGE                      this image, by digest (recorded in versions.json)
  IGI_RUN_HOURS                         wall-clock limit for the engine (default 48)

Layout, RAFT's own: workflows_uri is the run's RAFT project, <root>/projects/<project id>/, where <root> is
the RAFT bucket (--project-bucket). The project id is the run id of the first attempt, so a retry resumes in the
same work directory. Reads are not copied anywhere: RAFT reads them where the worker promoted them
(--fastqs-bucket ... --fastqs-in-place, --bams-bucket), each library found by its File_Prefix under the folder
that holds the run's files. Outputs are copied to results_uri. Exit code 0 only on success. Running the same
spec again resumes.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import contracts, raft_manifest
from .gcs import Gcs, join

log = logging.getLogger("igi.runner")

def _raft_version() -> str:
    try:
        from importlib.metadata import version
        return version("reproducible-analyses-framework-and-tools")
    except Exception:
        return "unknown"


RAFT_VERSION = _raft_version()
HEARTBEAT_SECONDS = 60
SETUP_SILENCE_MINUTES = 20      # RAFT can hang on a dead gitlab.com connection before Nextflow starts
SETUP_ATTEMPTS = 3
# Nextflow's plain log (NXF_ANSI_LOG=false): one line per submitted task, one per storeDir task skipped. It has
# no line when a task ends, so finished tasks are counted from the run's trace file (RAFT passes -with-trace).
PROCESS_LINE = re.compile(r"^\[[0-9a-f]{2}/[0-9a-f]{6}\] Submitted process > ")
STORED_LINE = re.compile(r"^\[skipping\] Stored process > ")
# RAFT (1.5.3, and the 1.5.4-dev commit the image pins) copies outputs back from the project bucket only when
# Nextflow exited 0 (workflow.py run_workflow), and says so; a resumed session (NXF_IGNORE_RESUME_HISTORY)
# leaves no history line, so this is the verdict then.
RAFT_SYNC_LINE = re.compile(r"^\w+ local sync scan complete: ")
ERROR_LINE = re.compile(r"error|exception|failed|not found", re.I)
END_LINE = re.compile(r"^\[(SUCCESS|FAILED)\] completed=(\d+) failed=(\d+) cached=(\d+)")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


PROJECT_URI = re.compile(r"^(gs://.+?)/projects/([A-Za-z0-9][A-Za-z0-9._-]*)/?$")
FASTQ_NAME = re.compile(r"\.(fastq|fq)(\.gz)?$", re.I)
BAM_NAME = re.compile(r"\.(bam|cram)$", re.I)


def project_id(spec: dict) -> str:
    """The RAFT project: the last part of workflows_uri (<root>/projects/<id>/)."""
    m = PROJECT_URI.match(spec["workflows_uri"])
    if not m:
        raise ValueError("workflows_uri must be <RAFT bucket>/projects/<project id>/")
    return m.group(2)


def raft_root(spec: dict) -> str:
    """The RAFT bucket the project lives in (--project-bucket)."""
    m = PROJECT_URI.match(spec["workflows_uri"])
    if not m:
        raise ValueError("workflows_uri must be <RAFT bucket>/projects/<project id>/")
    return m.group(1)


def _folder(uris: list[str]) -> str:
    """The deepest folder that holds every one of uris."""
    parts = [u.split("/") for u in uris]
    common = []
    for level in zip(*[p[:-1] for p in parts]):
        if len(set(level)) != 1:
            break
        common.append(level[0])
    return "/".join(common)


def input_roots(spec: dict) -> dict[str, str]:
    """{"fastqs": folder, "bams": folder}: where RAFT looks for the run's reads (only kinds the run has)."""
    uris = [f["uri"] for lib in spec["libraries"] for f in lib["files"]]
    out = {}
    fq = [u for u in uris if FASTQ_NAME.search(u)]
    bam = [u for u in uris if BAM_NAME.search(u)]
    if fq:
        out["fastqs"] = _folder(fq)
    if bam:
        out["bams"] = _folder(bam)
    return out


def ambiguous_inputs(gcs, spec: dict, roots: dict[str, str]) -> list[str]:
    """Libraries whose File_Prefix would also pick up a reads file that is not theirs under the folders RAFT
    searches (another library's, an ignored file, a later delivery). RAFT matches by name prefix, so the run
    must not start. Returns "L<id>: <n> other file(s)" lines; names stay out of the message."""
    listed = set()
    for root in set(roots.values()):
        listed.update(o.uri for o in gcs.list(root.rstrip("/") + "/"))
    reads = [u for u in listed if FASTQ_NAME.search(u) or BAM_NAME.search(u)]
    out = []
    for lib in spec["libraries"]:
        own = {f["uri"] for f in lib["files"]}
        prefix = raft_manifest.file_prefix([raft_manifest.staged_name(lib, u) for u in own])
        others = [u for u in reads if u.rsplit("/", 1)[-1].startswith(prefix) and u not in own]
        if others:
            out.append(f"{raft_manifest.lib_name(lib)}: {len(others)} other file(s)")
    return out


def nextflow_profile(env: dict) -> str:
    lines = ["process.executor = 'google-batch'",
             f"google.project = '{env['IGI_GCP_PROJECT']}'",
             f"google.location = '{env['IGI_GCP_REGION']}'",
             f"google.region = '{env['IGI_GCP_REGION']}'",
             f"google.batch.spot = {'true' if env.get('IGI_BATCH_SPOT', '1') == '1' else 'false'}",
             "google.batch.maxSpotAttempts = 5",
             "google.batch.bootDiskSize = '50 GB'",
             f"google.batch.usePrivateAddress = {'true' if env.get('IGI_BATCH_PRIVATE', '1') == '1' else 'false'}",
             "process.container = 'ubuntu:22.04'",
             "docker.enabled = true",
             "executor.queueSize = 25"]
    for key, var in (("network", "IGI_BATCH_NETWORK"), ("subnetwork", "IGI_BATCH_SUBNETWORK"),
                     ("serviceAccountEmail", "IGI_BATCH_SERVICE_ACCOUNT")):
        if env.get(var):
            lines.append(f"google.batch.{key} = '{env[var]}'")
    return "profiles {\n  igi_batch {\n" + "".join(f"    {l}\n" for l in lines) + "  }\n}\n"


class Status:
    """_run/status.json, rewritten on every change and at least every HEARTBEAT_SECONDS."""

    def __init__(self, gcs, uri: str, run_id: str):
        self.gcs, self.uri, self.run_id = gcs, uri, run_id
        self.state, self.detail = "starting", {"phase": "engine", "tasks_completed": 0, "tasks_cached": 0}
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def set(self, state: str | None = None, **detail) -> None:
        with self._lock:
            if state:
                self.state = state
            self.detail.update({k: v for k, v in detail.items() if v is not None})
            self._write()

    def _write(self) -> None:
        body = {"schema_version": 1, "run_id": self.run_id, "state": self.state, "updated": now(),
                "detail": dict(self.detail)}
        try:
            self.gcs.write_json(self.uri, body)
        except Exception as e:                  # a missed heartbeat is not fatal; the next one retries
            log.warning("status write failed: %s", type(e).__name__)

    def start_heartbeat(self) -> None:
        def beat():
            while not self._stop.wait(HEARTBEAT_SECONDS):
                with self._lock:
                    self._write()
        threading.Thread(target=beat, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()


def setup_command(spec: dict, wf: dict, env: dict, manifest: Path, roots: dict[str, str]) -> list[str]:
    """Step 1: make the local RAFT project (modules, manifest, workflow profile) without starting Nextflow."""
    cmd = ["raft", "run", "-p", project_id(spec), "-w", wf["raft_workflow"], "-v", spec["version"],
           "-m", str(manifest), "--workflow-profile", wf.get("raft_workflow_profile", "standard")]
    if wf.get("raft_input"):
        cmd += ["-i", wf["raft_input"]]
    return cmd + _bucket_flags(spec, env, roots) + ["--setup-only"]


def run_command(spec: dict, env: dict, roots: dict[str, str], resume: list[str], wf: dict | None = None) -> list[str]:
    """Step 2: run the existing project. Only here does RAFT honour --nf-params and --no-resume (a one-step
    setup-and-run resets both), which resuming a session from another VM needs. Workflow parameters from the
    spec (prior_identity) join the resume flags in RAFT's one --nf-params, which RAFT splits on spaces."""
    params = []
    if spec.get("prior_identity") and (wf or {}).get("prior_identity_param"):
        if " " in spec["prior_identity"]:
            raise ValueError("prior_identity must not contain spaces")
        params += [f"--{wf['prior_identity_param']}", spec["prior_identity"]]
    flags = [a for a in resume if not a.startswith("--nf-params=")]
    params = [a[len("--nf-params="):] for a in resume if a.startswith("--nf-params=")] + params
    if params:
        flags.append("--nf-params=" + " ".join(params))
    return ["raft", "run", "-p", project_id(spec)] + _bucket_flags(spec, env, roots) + flags


def _bucket_flags(spec: dict, env: dict, roots: dict[str, str]) -> list[str]:
    cmd = ["--profile", "igi_batch",
           "--project-bucket", raft_root(spec),
           "--references-bucket", env["IGI_REFS_URI"].rstrip("/")]
    if roots.get("fastqs"):
        cmd += ["--fastqs-bucket", roots["fastqs"], "--fastqs-in-place"]
    if roots.get("bams"):
        cmd += ["--bams-bucket", roots["bams"]]
    cmd += ["--resource-label", f"igi-run={spec['run_id']}",
            "--resource-label", f"igi-participant={spec['participant'].lower()}"]
    if env.get("IGI_MAX_CPUS"):
        cmd += ["--max-cpus", env["IGI_MAX_CPUS"]]
    if env.get("IGI_MAX_MEM_GB"):
        cmd += ["--max-mem", f"{env['IGI_MAX_MEM_GB']}.GB"]
    return cmd


def trace_counts(trace_dir: Path | None) -> dict | None:
    """Finished tasks from the newest Nextflow trace under trace_dir: {completed, cached, failed}, or None."""
    if trace_dir is None:
        return None
    traces = sorted(trace_dir.glob("trace*.txt"), key=lambda p: p.stat().st_mtime) if trace_dir.is_dir() else []
    if not traces:
        return None
    n = {"completed": 0, "cached": 0, "failed": 0}
    with open(traces[-1], encoding="utf8", errors="replace") as fh:
        header = fh.readline().rstrip("\n").split("\t")
        if "status" not in header:
            return None
        col = header.index("status")
        for row in fh:
            f = row.rstrip("\n").split("\t")
            st = f[col] if len(f) > col else ""
            key = {"COMPLETED": "completed", "CACHED": "cached", "FAILED": "failed", "ABORTED": "failed"}.get(st)
            if key:
                n[key] += 1
    return n


def failure_message(tail: list[str]) -> str:
    """The most telling of the last lines RAFT printed: an error line if there is one."""
    for line in reversed(tail):
        if ERROR_LINE.search(line) and not line.startswith("Task task/"):
            return line.strip()[:300]
    return (tail[-1].strip()[:300] if tail else "") or "RAFT exited without a result"


def watch(proc, status: Status, deadline: float, silence_minutes: float, clock=time.monotonic,
          trace_dir: Path | None = None, console: list[str] | None = None) -> dict:
    """Read RAFT's output; count tasks for the status file. Returns {result, completed, failed, cached,
    started_engine, last, tail}: result is SUCCESS, FAILED, silent (no output before Nextflow started) or timeout."""
    out = {"result": None, "completed": 0, "failed": 0, "cached": 0, "submitted": 0, "stored": 0,
           "started_engine": False, "last": "", "tail": []}
    next_trace = [0.0]

    def from_trace(force=False):
        if not force and clock() < next_trace[0]:
            return
        next_trace[0] = clock() + 15
        n = trace_counts(trace_dir)
        if n:
            out.update(completed=n["completed"], failed=n["failed"], cached=n["cached"] + out["stored"])
            status.set(tasks_completed=out["completed"] + out["cached"], tasks_cached=out["cached"])
    last_line = [clock()]
    lines: list[str] = []

    def reader():
        for raw in proc.stdout:
            lines.append(raw.rstrip("\n"))
            last_line[0] = clock()
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    seen = 0
    while True:
        while seen < len(lines):
            line = lines[seen]
            seen += 1
            sys.stdout.write(line + "\n")
            if console is not None and len(console) < CONSOLE_MAX_LINES:
                console.append(line)
            if line.strip():
                out["last"] = line[-300:]
                out["tail"] = (out["tail"] + [line])[-40:]
            if PROCESS_LINE.match(line):
                out["started_engine"] = True
                out["submitted"] += 1
                status.set("running", message=line.split("> ", 1)[-1][:200])
            elif RAFT_SYNC_LINE.match(line):
                out["nextflow_ok"] = True
            elif STORED_LINE.match(line):
                out["started_engine"] = True
                out["stored"] += 1
                out["cached"] += 1
            m = END_LINE.match(line)
            if m:
                out.update(result=m.group(1), completed=int(m.group(2)), failed=int(m.group(3)), cached=int(m.group(4)))
                status.set(tasks_completed=out["completed"] + out["cached"], tasks_cached=out["cached"])
        if out["started_engine"]:
            from_trace()
        if proc.poll() is not None and not t.is_alive() and seen >= len(lines):
            from_trace(force=True)
            return out
        if clock() > deadline:
            out["result"] = "timeout"
            proc.kill()
            return out
        if not out["started_engine"] and clock() - last_line[0] > silence_minutes * 60:
            out["result"] = "silent"
            proc.kill()
            return out
        time.sleep(1)


def output_kind(rel: str) -> str:
    """A kind for outputs.json from the file's place under outputs/: qc/qc_report/qc_checks.tsv -> qc.qc_report."""
    parts = [p for p in rel.split("/") if p]
    head = [p for p in parts[:-1] if not p.isupper() and p != raft_manifest.DATASET][:2] or ["file"]
    kind = ".".join(re.sub(r"[^a-z0-9_-]+", "_", p.lower()) for p in head).strip("._-")
    return kind if re.match(r"^[a-z][a-z0-9_.-]{1,63}$", kind) else "file"


def publish(gcs, spec: dict, names: dict[int, str], outputs_uri: str) -> list[dict]:
    """Copy the project's outputs to results_uri; one outputs.json entry per file."""
    files = []
    for obj in gcs.list(outputs_uri.rstrip("/") + "/"):
        rel = obj.uri[len(outputs_uri.rstrip("/")) + 1:]
        dst = join(spec["results_uri"], rel)
        copied = gcs.copy(obj.uri, dst)
        entry = {"uri": dst, "md5": copied.md5 or gcs.md5(dst), "size": copied.size, "kind": output_kind(rel)}
        for lid, run_name in names.items():
            if f"/{run_name}/" in f"/{rel}" or f"__{run_name}." in rel or f"-{run_name}." in rel:
                entry["library_id"] = lid
                break
        files.append(entry)
    return files


def versions(spec: dict, wf: dict, env: dict, nextflow_version: str) -> dict:
    body = {"schema_version": 1, "run_id": spec["run_id"],
            "workflow": {"name": spec["workflow"], "version": spec["version"]},
            "engine": {"name": "nextflow", "version": nextflow_version or "unknown",
                       "wrapper": {"name": "raft", "version": RAFT_VERSION}},
            "runner_image": env.get("IGI_RUNNER_IMAGE") or "unknown@sha256:" + "0" * 64,
            "images": [], "references": [{"name": "raft-references", "version": "staged",
                                         "uri": env["IGI_REFS_URI"].rstrip("/") + "/"}]}
    return body


def _histories(home: Path) -> list[Path]:
    """Nextflow's session history in each launch folder RAFT may use; -resume needs it to name the last session."""
    found = []
    for pattern in (".nextflow/history", "projects/*/.nextflow/history", "projects/*/*/.nextflow/history"):
        found += [p for p in home.glob(pattern) if p.is_file()]
    return found


def last_session_status(home: Path) -> str | None:
    """Status of the newest Nextflow session (OK, ERR or -) from .nextflow/history. RAFT (1.5.3 and the pinned
    1.5.4-dev commit) exits 0 even when Nextflow fails, and says 'Workflow completed!' only at INFO, which it
    does not print: this is the engine's own verdict."""
    newest = None
    for p in _histories(home):
        for row in p.read_text(encoding="utf8", errors="replace").splitlines():
            f = row.split("\t")
            if len(f) >= 4 and (newest is None or f[0] >= newest[0]):
                newest = (f[0], f[3].strip())
    return newest[1] if newest else None


SESSION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def last_session_id(home: Path) -> str | None:
    newest = None
    for p in _histories(home):
        for row in p.read_text(encoding="utf8", errors="replace").splitlines():
            f = row.split("\t")
            if len(f) >= 6 and SESSION_ID.match(f[5].strip()) and (newest is None or f[0] >= newest[0]):
                newest = (f[0], f[5].strip())
    return newest[1] if newest else None


def save_session(gcs, session_uri: str, home: Path) -> None:
    """Keep the last Nextflow session id next to the cloud cache, so the next run (on a fresh VM) resumes it."""
    sid = last_session_id(home)
    if sid:
        try:
            gcs.write_text(session_uri, sid + "\n")
        except Exception:
            log.warning("could not save the Nextflow session id", exc_info=True)


CONSOLE_MAX_LINES = 500_000
LOG_SAVE_MINUTES = 10                 # while running, so a long run's logs can be read before it ends
LOG_MAX_BYTES = 64 << 20


LIVE_SECONDS = 20                     # how often _run/live.json, the LIMS run page's live view, is rewritten
LIVE_CONSOLE_LINES = 400
LIVE_TASKS = 300


def live_tasks(trace_dir: Path | None) -> tuple[list[dict], dict]:
    """The newest tasks from the newest Nextflow trace under trace_dir, and the trace's tasks counted by status."""
    traces = sorted(trace_dir.glob("trace*.txt"), key=lambda p: p.stat().st_mtime) if trace_dir and trace_dir.is_dir() else []
    if not traces:
        return [], {}
    rows, counts = [], {}
    with open(traces[-1], encoding="utf8", errors="replace") as fh:
        header = fh.readline().rstrip("\n").split("\t")
        if "name" not in header or "status" not in header:
            return [], {}
        for line in fh:
            f = dict(zip(header, line.rstrip("\n").split("\t")))
            t = {"name": f.get("name", "")[:500], "status": f.get("status", "")[:32]}
            for k in ("exit", "duration", "submit"):
                if f.get(k) and f[k] != "-":
                    t[k] = f[k][:32 if k != "exit" else 16]
            rows.append(t)
            counts[t["status"]] = counts.get(t["status"], 0) + 1
    return rows[-LIVE_TASKS:], counts


def live_view(run_id: str, console: list[str], trace_dir: Path | None) -> dict:
    """_run/live.json (contracts/schemas/run_live.schema.json): the console's tail and the tasks so far."""
    tasks, counts = live_tasks(trace_dir)
    return {"schema_version": 1, "run_id": run_id, "updated": now(),
            "console": [line[:2000] for line in list(console)[-LIVE_CONSOLE_LINES:]],
            "console_lines": len(console), "tasks": tasks, "task_counts": counts}


def write_live(gcs, uri: str, run_id: str, console: list[str], trace_dir: Path | None) -> None:
    try:
        gcs.write_json(uri, live_view(run_id, console, trace_dir))
    except Exception as e:                  # a view only: the next write retries
        log.warning("live view write failed: %s", type(e).__name__)


def save_logs(gcs, logs_uri: str, proj: Path, console: list[str]) -> None:
    """Keep the run's logs with its results: RAFT's console output and everything Nextflow wrote under the
    project's logs/ (.nextflow.log, trace, report, timeline, DAG). The VM and its disk go when the job ends."""
    try:
        gcs.write_text(join(logs_uri, "raft-console.log"), "\n".join(list(console)) + "\n")
    except Exception:
        log.warning("could not save the console log", exc_info=True)
    root = proj / "logs"
    if not root.is_dir():
        return
    for f in sorted(root.rglob("*")):
        if not f.is_file() or f.stat().st_size > LOG_MAX_BYTES:
            continue
        rel = f.relative_to(root).as_posix()
        ctype = "text/html" if f.suffix == ".html" else "text/plain"
        try:
            gcs.write_text(join(logs_uri, rel), f.read_text(errors="replace"), content_type=ctype)
        except Exception:
            log.warning("could not save log %s", rel, exc_info=True)


def cached_session(gcs, cache_uri: str) -> str | None:
    """The session id is saved when Nextflow exits, so a run stopped before that (cancelled, its VM lost) leaves
    none; its cloud cache, <cache>/<session id>/<task hash>..., still names it. The session with the most cached
    tasks, if any."""
    counts: dict[str, int] = {}
    try:
        for o in gcs.list(cache_uri):
            part = o.uri[len(cache_uri):].split("/", 1)[0]
            if SESSION_ID.match(part):
                counts[part] = counts.get(part, 0) + 1
    except Exception:
        log.warning("could not list the Nextflow cache", exc_info=True)
        return None
    return max(counts, key=lambda k: (counts[k], k)) if counts else None


def resume_args(gcs, session_uri: str, run_id: str = "wrk-000000", clock=time.time) -> list[str]:
    """RAFT's own -resume needs .nextflow/history in the project folder, which a fresh VM lacks, and restoring it
    there makes RAFT refuse to set the project up ('existing project'). So name the session instead:
    -resume <id> with NXF_IGNORE_RESUME_HISTORY=true, which Nextflow allows for a cloud cache."""
    sid = (gcs.read_text(session_uri) or "").strip()
    if not SESSION_ID.match(sid):
        sid = cached_session(gcs, session_uri.rsplit("/", 1)[0] + "/nextflow-cache/") or ""
    # '=' form: argparse takes a separate value that starts with '-' for an option ("expected one argument").
    # Without the history file Nextflow cannot make up a run name, so one is given ("Missing workflow run name").
    if not SESSION_ID.match(sid):
        return []
    name = re.sub(r"[^a-z0-9]+", "-", f"igi-{run_id}-{int(clock())}".lower())
    return ["--no-resume", f"--nf-params=-resume {sid} -name {name}"]


def run(spec_uri: str, gcs=None, env: dict | None = None, popen=subprocess.Popen, home: Path | None = None) -> int:
    gcs = gcs or Gcs()
    env = dict(os.environ if env is None else env)
    spec = gcs.read_json(spec_uri)
    if spec is None:
        log.error("no run spec at the given URI")
        return 2
    errors = list(contracts.validator("run_spec").iter_errors(spec))
    run_dir = spec_uri.rsplit("/", 1)[0]
    status = Status(gcs, join(run_dir, "status.json"), spec.get("run_id", "wrk-000000"))
    if errors:
        status.set("failed", code="spec_invalid", message=f"{len(errors)} problem(s) in the run spec")
        return 2
    env["IGI_RUN_ID"] = spec["run_id"]
    wf = contracts.workflows_config()["workflows"][spec["workflow"]]
    status.set("starting", phase="engine", message="staging reads")
    status.start_heartbeat()
    try:
        return _run(spec, wf, env, gcs, status, run_dir, popen, home)
    except Exception as e:                       # report, never leave the status at running
        log.exception("runner failed")
        status.set("failed", code="runner_error", message=type(e).__name__)
        return 1
    finally:
        status.stop()


def _run(spec, wf, env, gcs, status, run_dir, popen, home) -> int:
    # 1. reads stay where they are; RAFT finds each library by its File_Prefix under the folders that hold them
    roots = input_roots(spec)
    clash = ambiguous_inputs(gcs, spec, roots)
    if clash:
        status.set("failed", code="inputs_ambiguous",
                   message=("another reads file shares a library's name prefix: " + "; ".join(clash))[:200])
        return 1
    # 2. RAFT home, Nextflow profile, manifest
    home = home or Path(env.get("IGI_RAFT_HOME", "/raft"))
    home.mkdir(parents=True, exist_ok=True)
    (home / ".nextflow").mkdir(exist_ok=True)
    (home / ".nextflow" / "config").write_text(nextflow_profile(env))
    manifest = home / "igi.manifest"
    manifest.write_text(raft_manifest.build(spec))
    names = raft_manifest.run_names(spec["libraries"])
    # NXF_ANSI_LOG=false: Nextflow's plain log ([PROCESS ..] lines, a [SUCCESS]/[FAILED] summary), which watch()
    # reads; in a container without a terminal Nextflow 26 otherwise draws its live table.
    penv = {**env, "HOME": str(home), "NXF_HOME": str(home / ".nextflow"), "PYTHONUNBUFFERED": "1", "NXF_ANSI_LOG": "false",
            "NXF_CLOUDCACHE_PATH": join(spec["workflows_uri"], "nextflow-cache")}
    # Google Batch sets CLOUDSDK_PYTHON=/usr/bin/python3 in every container; this image's Python is elsewhere,
    # and RAFT's gsutil copies fail on it.
    if penv.get("CLOUDSDK_PYTHON") and not Path(penv["CLOUDSDK_PYTHON"]).exists():
        penv["CLOUDSDK_PYTHON"] = shutil.which("python3", path=penv.get("PATH")) or sys.executable
    session_uri = join(spec["workflows_uri"], "nextflow-session")
    resume = resume_args(gcs, session_uri, spec["run_id"])
    if resume:
        penv["NXF_IGNORE_RESUME_HISTORY"] = "true"
    if not (home / ".raft.cfg").exists():
        subprocess.run(["raft", "setup", "-d"], cwd=home, env=penv, check=True, timeout=1800,
                       stdout=sys.stdout, stderr=subprocess.STDOUT)
    # 3. set the project up, retrying a setup that goes silent (dead gitlab.com connections); then run it
    deadline = time.monotonic() + float(env.get("IGI_RUN_HOURS", "48")) * 3600
    proj = home / "projects" / project_id(spec)

    def start(cmd):
        return popen(cmd, cwd=home, env=penv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    console: list[str] = []
    logs_uri = join(run_dir, "logs") + "/"
    done = threading.Event()

    live_uri = join(run_dir, "live.json")

    def save_now_and_then():
        # the live view every LIVE_SECONDS when the console has moved, the full logs every LOG_SAVE_MINUTES
        written, next_logs = -1, time.monotonic() + LOG_SAVE_MINUTES * 60
        while not done.wait(LIVE_SECONDS):
            if len(console) != written:
                written = len(console)
                write_live(gcs, live_uri, spec["run_id"], console, proj / "logs")
            if time.monotonic() >= next_logs:
                next_logs = time.monotonic() + LOG_SAVE_MINUTES * 60
                save_logs(gcs, logs_uri, proj, console)
    threading.Thread(target=save_now_and_then, daemon=True).start()
    try:
        for attempt in range(1, SETUP_ATTEMPTS + 1):
            if proj.exists():                           # a half-made local project refuses setup flags
                subprocess.run(["rm", "-rf", str(proj)], check=False)
            status.set("running", phase="engine", message=f"RAFT setup (attempt {attempt})")
            proc = start(setup_command(spec, wf, env, manifest, roots))
            seen = watch(proc, status, deadline, SETUP_SILENCE_MINUTES, console=console)
            if seen["result"] != "silent":
                break
            log.warning("RAFT printed nothing for %d minutes during setup; retrying", SETUP_SILENCE_MINUTES)
        if seen["result"] is not None or proc.wait() != 0 or not proj.is_dir():
            code = {"timeout": "run_timeout", "silent": "setup_stalled"}.get(seen["result"], "engine_failed")
            status.set("failed", code=code, message=failure_message(seen["tail"]) if seen["tail"] else "RAFT setup failed")
            return 1
        status.set("running", phase="engine", message="starting Nextflow" + (" (resuming)" if resume else ""))
        proc = start(run_command(spec, env, roots, resume, wf))
        seen = watch(proc, status, deadline, SETUP_SILENCE_MINUTES, trace_dir=proj / "logs", console=console)
        save_session(gcs, session_uri, home)
        session = last_session_status(home)
        ok = proc.wait() == 0 and seen["result"] in (None, "SUCCESS") and (
            session == "OK" or (session is None and seen.get("nextflow_ok")))
        if proc.wait() == 0 and seen["result"] is None and session != "OK":
            log.warning("RAFT exited 0 but the last Nextflow session is %s", session)
        if not ok:
            code = {"timeout": "run_timeout", "silent": "setup_stalled"}.get(seen["result"], "engine_failed")
            status.set("failed", code=code, message=failure_message(seen["tail"]),
                       tasks_completed=seen["completed"] + seen["cached"], tasks_cached=seen["cached"])
            return 1
        # 4. publish
        status.set("running", phase="summarizing", message="copying results")
        outputs_uri = join(spec["workflows_uri"], "outputs") + "/"
        files = publish(gcs, spec, names, outputs_uri)
        if not files:
            status.set("failed", code="no_outputs", message="the workflow finished but published no files")
            return 1
        gcs.write_json(join(run_dir, "outputs.json"), {"schema_version": 1, "run_id": spec["run_id"], "files": files})
        nf = ""
        try:
            nf = subprocess.run(["nextflow", "-version"], capture_output=True, text=True, timeout=120, env=penv).stdout
            nf = (re.search(r"version (\S+)", nf) or [None, ""])[1]
        except Exception:
            pass
        gcs.write_json(join(run_dir, "versions.json"), versions(spec, wf, env, nf))
        status.set("succeeded", phase="summarizing", message=f"{len(files)} files published",
                   tasks_completed=seen["completed"] + seen["cached"], tasks_cached=seen["cached"])
        return 0
    finally:
        done.set()
        write_live(gcs, live_uri, spec["run_id"], console, proj / "logs")
        save_logs(gcs, logs_uri, proj, console)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--spec", required=True, help="gs:// URI of run_spec.json")
    args = ap.parse_args(argv)
    return run(args.spec)


if __name__ == "__main__":
    sys.exit(main())
