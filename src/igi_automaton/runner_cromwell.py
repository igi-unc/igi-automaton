"""The Cromwell runner (build spec WP11): one run spec in; status, logs and outputs out, in <results_uri>_run/,
the same interface as the RAFT runner. It never calls the LIMS or Slack.

    igi-cromwell-runner --spec gs://<results>/<participant>/<workflow>/<run_id>/_run/run_spec.json

The image carries Cromwell and the workflow's source tree (WDL_ROOT, zipped for imports as WDL_IMPORTS). The
workflow's config entry names its WDL file and an inputs template from that tree (wdl, inputs_template). The run's
inputs are the template's, with three changes:
  - every gs:// reference keeps its path but moves to IGI_REFS_URI (gs://<refs>/<workflow refs folder>/), where the
    references were copied;
  - the reads, read groups and sample names come from the spec's libraries (tumor DNA, normal DNA, tumor RNA);
  - the participant's recorded HLA alleles, when there are any, are given as clinical alleles.

Settings arrive as environment variables set by the worker on the Batch job, as for the RAFT runner:
  IGI_GCP_PROJECT, IGI_GCP_REGION, IGI_REFS_URI, IGI_BATCH_NETWORK, IGI_BATCH_SUBNETWORK, IGI_BATCH_PRIVATE,
  IGI_BATCH_SPOT, IGI_BATCH_SERVICE_ACCOUNT, IGI_RUNNER_IMAGE, IGI_RUN_HOURS (default 96).

Layout: Cromwell's executions go under <workflows_uri>cromwell-executions/. Cromwell's database (call caching)
is kept in <workflows_uri>cromwell-db/ between attempts, so a retry in the same project reuses finished calls.
Outputs are copied to <results_uri><output name>/<file name>. Exit code 0 only on success.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import yaml

from . import contracts
from .gcs import Gcs, join
from .raft_manifest import lib_name
from .runner_raft import Status, now

log = logging.getLogger("igi.runner")

WDL_ROOT = Path(os.environ.get("IGI_WDL_ROOT", "/opt/workflow"))
WDL_IMPORTS = Path(os.environ.get("IGI_WDL_IMPORTS", "/opt/workflow.zip"))
CROMWELL_JAR = Path(os.environ.get("IGI_CROMWELL_JAR", "/opt/cromwell/cromwell.jar"))
WOMTOOL_JAR = Path(os.environ.get("IGI_WOMTOOL_JAR", "/opt/cromwell/womtool.jar"))
CROMWELL_VERSION = os.environ.get("IGI_CROMWELL_VERSION", "unknown")
LIVE_SECONDS = 30
LOG_SAVE_MINUTES = 10
LIVE_CONSOLE_LINES = 400
LIVE_TASKS = 300
GS_PREFIX = re.compile(r"^gs://[a-z0-9][a-z0-9._-]{1,220}/")
# Cromwell's job lines: "... [UUID(1f2bd1a2)immuno.somaticExome.mutect:3:1]: Status change from Running to Succeeded"
_TAG = r"\[(?:UUID\()?[0-9a-f]{8}[0-9a-f-]*\)?\s*([A-Za-z0-9_.]+):(-?\d+|NA):(\d+)\]"
JOB_STATUS = re.compile(_TAG + r":? Status change from (\S+) to (\w+)")
CACHE_HIT = re.compile(_TAG + r":? .*[Cc]all.?[Cc]ach(?:e|ing) hit")
WORKFLOW_DONE = re.compile(r"WorkflowManagerActor:? Workflow [0-9a-f-]+ (succeeded|failed|aborted)", re.I)
R1 = re.compile(r"(^|[._-])R1([._-]|$)")
R2 = re.compile(r"(^|[._-])R2([._-]|$)")


# ---------------------------------------------------------------- inputs

ROLES = {"tumor_dna": ("ad-",), "normal_dna": ("nd-",), "tumor_rna": ("ar-",)}


def root(lib: dict) -> int:
    """The library a row of sequencing data belongs to: a top-up's first data, else itself."""
    return lib.get("topup_of") or lib["library_id"]


def roles(spec: dict) -> dict[str, list[dict]]:
    """{tumor_dna, normal_dna, tumor_rna: [sequencing data]}: exactly one library of each (the worker's launch rule),
    with all of its data (a top-up is one more read group of the same sample)."""
    out: dict[str, list[dict]] = {}
    for lib in spec["libraries"]:
        for role, prefixes in ROLES.items():
            if lib["library_type"].startswith(prefixes):
                if role in out and root(out[role][0]) != root(lib):
                    raise ValueError(f"more than one {role.replace('_', ' ')} library ({lib_name(out[role][0])}, "
                                     f"{lib_name(lib)})")
                out.setdefault(role, []).append(lib)
    missing = [r.replace("_", " ") for r in ROLES if r not in out]
    if missing:
        raise ValueError("no " + " or ".join(missing) + " library")
    return out


def sequence(lib: dict) -> dict:
    """One SequenceData: a FASTQ pair (R1/R2 by name) or one BAM."""
    uris = sorted(f["uri"] for f in lib["files"])
    names = [u.rsplit("/", 1)[-1] for u in uris]
    if len(uris) == 1 and names[0].lower().endswith(".bam"):
        return {"bam": uris[0]}
    r1 = [u for u, n in zip(uris, names) if R1.search(n)]
    r2 = [u for u, n in zip(uris, names) if R2.search(n)]
    if len(uris) != 2 or len(r1) != 1 or len(r2) != 1:
        raise ValueError(f"{lib_name(lib)}: expected one R1 and one R2 FASTQ or one BAM, found {len(uris)} file(s)")
    return {"fastq1": r1[0], "fastq2": r2[0]}


def _rebase(value, refs_uri: str):
    if isinstance(value, str) and GS_PREFIX.match(value):
        return refs_uri.rstrip("/") + "/" + GS_PREFIX.sub("", value)
    if isinstance(value, list):
        return [_rebase(v, refs_uri) for v in value]
    if isinstance(value, dict):
        return {k: _rebase(v, refs_uri) for k, v in value.items()}
    return value


def inputs(spec: dict, template: dict, refs_uri: str, workflow: str = "immuno") -> dict:
    """The run's inputs: the template with references moved to refs_uri, and this participant's reads, names and
    HLA alleles. Template keys are <workflow>.<input>."""
    k = lambda name: f"{workflow}.{name}"
    # keys outside the workflow's namespace (the 1.6.0 template has two) are not inputs Cromwell would take
    out = _rebase({key: v for key, v in template.items() if key.startswith(workflow + ".")}, refs_uri)
    libs = roles(spec)
    part = spec["participant"]
    keys = {"tumor_dna": ("tumor_sequence", "tumor_sample_name"), "normal_dna": ("normal_sequence", "normal_sample_name"),
            "tumor_rna": ("rna_sequence", "sample_name")}
    for role, (seq_key, name_key) in keys.items():
        sample = f"{part}-{role.replace('_', '-')}"
        old = (template.get(k(seq_key)) or [{}])[0].get("readgroup", "@RG")
        prefix = "@RG\t" if old.startswith("@RG") else ""        # the template's form: RNA's read group has no @RG
        out[k(seq_key)] = []
        for lib in libs[role]:                                  # one read group per sequencing data
            lb = f"lib-{int(root(lib)):06d}"                    # the library; PU its sequencing data (output ID)
            rg = (f"{prefix}ID:{sample}-{lib_name(lib)}\tPU:{lib_name(lib)}\t"
                  f"SM:{sample}\tLB:{lb}\tPL:Illumina\tCN:IGI")
            out[k(seq_key)].append({"sequence": sequence(lib), "readgroup": rg})
        out[k(name_key)] = sample
    for key in ("clinical_mhc_classI_alleles", "clinical_mhc_classII_alleles"):
        out.pop(k(key), None)
    if spec.get("hla_alleles"):
        out[k("clinical_mhc_classI_alleles")] = list(spec["hla_alleles"])
    if spec.get("hla_class_ii_alleles"):                         # ImmunoNX takes class II without the HLA- prefix
        out[k("clinical_mhc_classII_alleles")] = [a.removeprefix("HLA-") for a in spec["hla_class_ii_alleles"]]
    return out


def placeholders(inp: dict) -> list[str]:
    """Template values the run did not fill in (the template's own placeholders, e.g. TUMOR_DNA_R1_PATH)."""
    bad = []

    def walk(key, v):
        if isinstance(v, str) and re.fullmatch(r"[A-Z0-9_]+_PATH|[A-Z][A-Za-z]*-SAMPLE-NAME", v) and key not in bad:
            bad.append(key)
        elif isinstance(v, list):
            for x in v:
                walk(key, x)
        elif isinstance(v, dict):
            for x in v.values():
                walk(key, x)
    for key, v in inp.items():
        walk(key, v)
    return bad


# ---------------------------------------------------------------- Cromwell settings

def _hocon(s: str) -> str:
    return json.dumps(s)


def cloud_sdk_image(env: dict) -> str:
    """The Cloud CLI image Cromwell runs beside each task to copy its files (built from runners/cromwell/cloud-sdk).
    Cromwell 92's own default, cloud-sdk:461.0.0-alpine, has been pruned from Google's registry, and Google's current
    Alpine image lacks the python3 Cromwell's setup steps call: either way every task fails before it starts."""
    image = env.get("IGI_CLOUD_SDK_IMAGE")
    if not image:
        raise ValueError("no Cloud CLI image for Cromwell's tasks: set images.cloud_sdk in the environment file "
                         "(build it from runners/cromwell/cloud-sdk)")
    return image


def cromwell_conf(spec: dict, env: dict, db_dir: Path) -> str:
    """Cromwell on Google Batch, single-workflow mode, with a file database for call caching."""
    sdk = cloud_sdk_image(env)
    lines = ['include required(classpath("application"))',
             'google { application-name = "igi-cromwell", auths = [{ name = "application-default", scheme = "application_default" }], '
             f'cloud-sdk-image-url = {_hocon(sdk)} }}',
             'engine.filesystems { gcs.auth = "application-default", local.enabled = true }',
             'backend.default = "batch"',
             'backend.providers.batch {',
             '  actor-factory = "cromwell.backend.google.batch.GcpBatchBackendLifecycleActorFactory"',
             '  config {',
             f'    project = {_hocon(env["IGI_GCP_PROJECT"])}',
             f'    root = {_hocon(join(spec["workflows_uri"], "cromwell-executions"))}',
             f'    batch {{ auth = "application-default", location = {_hocon(env["IGI_GCP_REGION"])}'
             + (f', compute-service-account = {_hocon(env["IGI_BATCH_SERVICE_ACCOUNT"])}' if env.get("IGI_BATCH_SERVICE_ACCOUNT") else "")
             + ' }',
             f'    filesystems.gcs {{ auth = "application-default", project = {_hocon(env["IGI_GCP_PROJECT"])}, '
             'caching.duplication-strategy = "reference" }']
    if env.get("IGI_BATCH_NETWORK"):
        vpc = f'network-name = {_hocon(env["IGI_BATCH_NETWORK"])}'
        if env.get("IGI_BATCH_SUBNETWORK"):
            vpc += f', subnetwork-name = {_hocon(env["IGI_BATCH_SUBNETWORK"])}'
        lines.append(f'    virtual-private-cloud {{ {vpc} }}')
    lines += ['  }', '}',
              'call-caching { enabled = true, invalidate-bad-cache-results = true }',
              'database {',
              '  profile = "slick.jdbc.HsqldbProfile$"',
              '  db {',
              '    driver = "org.hsqldb.jdbcDriver"',
              f'    url = "jdbc:hsqldb:file:{db_dir}/cromwell;shutdown=false;hsqldb.default_table_type=cached;'
              'hsqldb.tx=mvcc;hsqldb.result_max_memory_rows=10000;hsqldb.large_data=true;hsqldb.applog=1;'
              'hsqldb.lob_compressed=true;hsqldb.script_format=3"',
              '    connectionTimeout = 120000',
              '    numThreads = 1',
              '  }',
              '}']
    return "\n".join(lines) + "\n"


def zones(env: dict) -> str:
    """The zones task VMs may use. A task without a zones attribute gets Cromwell's default, us-central1-b, which
    Batch refuses for jobs in any other region, so every run sets them, all inside the Batch region."""
    zs = (env.get("IGI_BATCH_ZONES") or "").split()
    if not zs:
        raise ValueError("no task zones: set batch.zones in the environment file")
    wrong = [z for z in zs if not z.startswith(env["IGI_GCP_REGION"] + "-")]
    if wrong:
        raise ValueError(f"zones outside {env['IGI_GCP_REGION']}: {' '.join(wrong)}")
    return " ".join(zs)


def workflow_options(spec: dict, env: dict) -> dict:
    return {"default_runtime_attributes": {"preemptible": 1 if env.get("IGI_BATCH_SPOT", "1") == "1" else 0,
                                           "maxRetries": 2, "noAddress": env.get("IGI_BATCH_PRIVATE", "1") == "1",
                                           "zones": zones(env)},
            "final_workflow_log_dir": join(spec["workflows_uri"], "cromwell-logs") + "/",
            "write_to_cache": True, "read_from_cache": True,
            "google_labels": {"igi-run": spec["run_id"], "igi-participant": spec["participant"].lower(),
                              "app": "igi-automaton"}}


def cromwell_command(wf: dict, work: Path, heap_gb: int) -> list[str]:
    return ["java", f"-Xmx{heap_gb}g", f"-Dconfig.file={work / 'cromwell.conf'}", "-jar", str(CROMWELL_JAR), "run",
            str(WDL_ROOT / wf["wdl"]), "--inputs", str(work / "inputs.json"), "--options", str(work / "options.json"),
            "--imports", str(WDL_IMPORTS), "--metadata-output", str(work / "metadata.json")]


def check_inputs(wf: dict, work: Path) -> str | None:
    """womtool's verdict on the WDL with these inputs (missing or unexpected inputs), before any VM starts.
    None when they pass, or when the image has no womtool (tests)."""
    if not WOMTOOL_JAR.exists():
        return None
    done = subprocess.run(["java", "-jar", str(WOMTOOL_JAR), "validate", str(WDL_ROOT / wf["wdl"]),
                           "--inputs", str(work / "inputs.json")], capture_output=True, text=True, timeout=600)
    if done.returncode == 0:
        return None
    lines = [l for l in (done.stdout + "\n" + done.stderr).splitlines() if l.strip()]
    return "womtool: " + ("; ".join(lines[:3]) or f"exit {done.returncode}")


# ---------------------------------------------------------------- following Cromwell

class Jobs:
    """Cromwell's calls from its log: the latest status of each, and how many came from the call cache."""

    def __init__(self):
        self.status: dict[str, str] = {}
        self.order: list[str] = []
        self.cached: set[str] = set()

    def read(self, line: str) -> None:
        m = JOB_STATUS.search(line)
        if m:
            key = f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
            if key not in self.status:
                self.order.append(key)
            self.status[key] = m.group(5)
            return
        m = CACHE_HIT.search(line)
        if m:
            key = f"{m.group(1)}:{m.group(2)}:{m.group(3)}"
            if key not in self.status:
                self.order.append(key)
            self.status[key] = "Succeeded"
            self.cached.add(key)

    def counts(self) -> dict:
        done = sum(1 for s in self.status.values() if s in ("Succeeded", "Done"))
        return {"tasks_completed": done, "tasks_cached": len(self.cached), "tasks_total": None}

    def live(self) -> tuple[list[dict], dict]:
        rows = [{"name": k[:500], "status": ("CACHED" if k in self.cached else self.status[k])[:32]}
                for k in self.order[-LIVE_TASKS:]]
        counts: dict[str, int] = {}
        for k in self.order:
            s = "CACHED" if k in self.cached else self.status[k]
            counts[s] = counts.get(s, 0) + 1
        return rows, counts


def live_view(run_id: str, console: list[str], jobs: Jobs) -> dict:
    tasks, counts = jobs.live()
    return {"schema_version": 1, "run_id": run_id, "updated": now(),
            "console": [line[:2000] for line in list(console)[-LIVE_CONSOLE_LINES:]],
            "console_lines": len(console), "tasks": tasks, "task_counts": counts}


# ---------------------------------------------------------------- outputs

def output_files(outputs: dict) -> list[tuple[str, str]]:
    """[(output name, gs:// URI)] for every file among Cromwell's workflow outputs (arrays and structs walked)."""
    found: list[tuple[str, str]] = []

    def walk(name, v):
        if isinstance(v, str) and v.startswith("gs://"):
            found.append((name, v))
        elif isinstance(v, list):
            for x in v:
                walk(name, x)
        elif isinstance(v, dict):
            for x in v.values():
                walk(name, x)
    for name, v in sorted(outputs.items()):
        walk(name.split(".", 1)[-1], v)
    return found


def publish(gcs, spec: dict, outputs: dict, sample_libs: dict[str, int]) -> list[dict]:
    """Copy each output file to <results_uri><output name>/<file name>; one outputs.json entry per file."""
    files, seen = [], set()
    for name, uri in output_files(outputs):
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:100] or "output"
        dst = join(spec["results_uri"], safe, uri.rsplit("/", 1)[-1])
        if dst in seen:
            continue
        seen.add(dst)
        copied = gcs.copy(uri, dst)
        kind = re.sub(r"[^a-z0-9_.-]+", "_", f"immunonx.{safe.lower()}")[:64]
        entry = {"uri": dst, "md5": copied.md5 or gcs.md5(dst), "size": copied.size,
                 "kind": kind if re.match(r"^[a-z][a-z0-9_.-]{1,63}$", kind) else "file"}
        base = uri.rsplit("/", 1)[-1]
        for sample, lid in sample_libs.items():
            if base.startswith(sample + ".") or base.startswith(sample + "_"):
                entry["library_id"] = lid
                break
        files.append(entry)
    return files


def versions(spec: dict, wf: dict, env: dict) -> dict:
    return {"schema_version": 1, "run_id": spec["run_id"],
            "workflow": {"name": spec["workflow"], "version": spec["version"]},
            "engine": {"name": "cromwell", "version": CROMWELL_VERSION},
            "runner_image": env.get("IGI_RUNNER_IMAGE") or "unknown@sha256:" + "0" * 64,
            "images": [], "references": [{"name": f"{spec['workflow']}-references", "version": "copied",
                                         "uri": env["IGI_REFS_URI"].rstrip("/") + "/"}]}


# ---------------------------------------------------------------- the database between attempts

def restore_db(gcs, uri: str, db_dir: Path) -> bool:
    data = gcs.read_bytes(uri)
    if not data:
        return False
    db_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_dir.parent / "cromwell-db.tgz"
    tmp.write_bytes(data)
    with tarfile.open(tmp) as t:
        t.extractall(db_dir.parent, filter="data")
    return True


def save_db(gcs, uri: str, db_dir: Path) -> None:
    if not db_dir.is_dir():
        return
    tmp = db_dir.parent / "cromwell-db.tgz"
    with tarfile.open(tmp, "w:gz") as t:
        t.add(db_dir, arcname=db_dir.name)
    try:
        gcs.write_bytes(uri, tmp.read_bytes())
    except Exception:
        log.warning("could not save Cromwell's database", exc_info=True)


# ---------------------------------------------------------------- the run

def run(spec_uri: str, gcs=None, env: dict | None = None, popen=subprocess.Popen, work: Path | None = None) -> int:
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
    wf = contracts.workflows_config()["workflows"][spec["workflow"]]
    status.set("starting", phase="engine", message="preparing Cromwell")
    status.start_heartbeat()
    try:
        return _run(spec, wf, env, gcs, status, run_dir, popen, work or Path(env.get("IGI_WORK_DIR", "/work")))
    except Exception as e:
        log.exception("runner failed")
        status.set("failed", code="runner_error", message=type(e).__name__)
        return 1
    finally:
        status.stop()


def _run(spec, wf, env, gcs, status, run_dir, popen, work: Path) -> int:
    work.mkdir(parents=True, exist_ok=True)
    template = yaml.safe_load((WDL_ROOT / wf["inputs_template"]).read_text())
    try:
        inp = inputs(spec, template, env["IGI_REFS_URI"])
    except ValueError as e:
        status.set("failed", code="inputs_invalid", message=str(e)[:200])
        return 1
    left = placeholders(inp)
    if left:
        status.set("failed", code="inputs_invalid", message="inputs not filled in: " + ", ".join(left)[:180])
        return 1
    gcs.write_json(join(run_dir, "cromwell_inputs.json"), inp)
    (work / "inputs.json").write_text(json.dumps(inp, indent=1))
    problem = check_inputs(wf, work)
    if problem:
        status.set("failed", code="inputs_invalid", message=problem[:200])
        return 1
    (work / "options.json").write_text(json.dumps(workflow_options(spec, env), indent=1))
    db_dir = work / "cromwell-db"
    db_uri = join(spec["workflows_uri"], "cromwell-db.tgz")
    resumed = restore_db(gcs, db_uri, db_dir)
    (work / "cromwell.conf").write_text(cromwell_conf(spec, env, db_dir))

    console: list[str] = []
    jobs = Jobs()
    done = threading.Event()
    logs_uri = join(run_dir, "logs") + "/"
    live_uri = join(run_dir, "live.json")

    def write_live():
        try:
            gcs.write_json(live_uri, live_view(spec["run_id"], console, jobs))
        except Exception as e:
            log.warning("live view write failed: %s", type(e).__name__)

    def save_logs():
        try:
            gcs.write_text(join(logs_uri, "cromwell-console.log"), "\n".join(list(console)) + "\n")
        except Exception:
            log.warning("could not save the console log", exc_info=True)

    def now_and_then():
        written, next_logs = -1, time.monotonic() + LOG_SAVE_MINUTES * 60
        while not done.wait(LIVE_SECONDS):
            if len(console) != written:
                written = len(console)
                write_live()
                c = jobs.counts()
                status.set("running", phase="engine", tasks_completed=c["tasks_completed"],
                           tasks_cached=c["tasks_cached"], message=(console[-1] if console else "")[:200])
            if time.monotonic() >= next_logs:
                next_logs = time.monotonic() + LOG_SAVE_MINUTES * 60
                save_logs()
                save_db(gcs, db_uri, db_dir)
    threading.Thread(target=now_and_then, daemon=True).start()

    deadline = time.monotonic() + float(env.get("IGI_RUN_HOURS", "96")) * 3600
    heap = max(2, int(float(env.get("IGI_CROMWELL_HEAP_GB", "6"))))
    status.set("running", phase="engine", message="starting Cromwell" + (" (reusing finished calls)" if resumed else ""))
    proc = popen(cromwell_command(wf, work, heap), cwd=work, env=env, stdout=subprocess.PIPE,
                 stderr=subprocess.STDOUT, text=True, bufsize=1)
    timed_out = False

    def watchdog():
        nonlocal timed_out
        while proc.poll() is None:
            if time.monotonic() > deadline:
                timed_out = True
                proc.terminate()
                return
            time.sleep(30)
    threading.Thread(target=watchdog, daemon=True).start()
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            console.append(line)
            jobs.read(line)
            sys.stdout.write(line + "\n")
        code = proc.wait()
        meta = json.loads((work / "metadata.json").read_text()) if (work / "metadata.json").exists() else {}
        c = jobs.counts()
        if timed_out or code != 0 or meta.get("status") != "Succeeded":
            failures = meta.get("failures") or []
            msg = (failures[0].get("message") if failures else "") or next(
                (l for l in reversed(console) if re.search(r"error|exception|failed", l, re.I)), "Cromwell failed")
            status.set("failed", code="run_timeout" if timed_out else "engine_failed", message=str(msg)[:200],
                       tasks_completed=c["tasks_completed"], tasks_cached=c["tasks_cached"])
            return 1
        status.set("running", phase="summarizing", message="copying results")
        # a sample's outputs belong to its library: with a top-up, the library's first data
        names = {f"{spec['participant']}-{r.replace('_', '-')}": root(libs[0]) for r, libs in roles(spec).items()}
        files = publish(gcs, spec, meta.get("outputs") or {}, names)
        if not files:
            status.set("failed", code="no_outputs", message="the workflow finished but published no files")
            return 1
        gcs.write_json(join(run_dir, "outputs.json"), {"schema_version": 1, "run_id": spec["run_id"], "files": files})
        gcs.write_json(join(run_dir, "versions.json"), versions(spec, wf, env))
        status.set("succeeded", phase="summarizing", message=f"{len(files)} files published",
                   tasks_completed=c["tasks_completed"], tasks_cached=c["tasks_cached"])
        return 0
    finally:
        done.set()
        write_live()
        save_logs()
        save_db(gcs, db_uri, db_dir)
        if (work / "metadata.json").exists():
            try:
                gcs.write_text(join(logs_uri, "cromwell-metadata.json"), (work / "metadata.json").read_text())
            except Exception:
                log.warning("could not save Cromwell's metadata", exc_info=True)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="igi-cromwell-runner")
    p.add_argument("--spec", required=True)
    return run(p.parse_args(argv).spec)


if __name__ == "__main__":
    sys.exit(main())
