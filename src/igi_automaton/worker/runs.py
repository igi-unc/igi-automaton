"""Workflow runs (WP5): queue QC after confirmation, launch queued runs on Google Batch, follow them to
the end. Called on every tick (and on a Batch event, which is only a wake-up); every step recomputes
from LIMS state and is safe to repeat.

1. QC: a participant with confirmed libraries and no QC run queued or running gets one run over all of
   them (build spec, QC and the gate). Libraries confirmed while a QC run is active wait for the next.
1b. Rule workflows (auto: true): the LIMS reports, per participant, analysis group and workflow, whether
   the eligible libraries meet the requirements (GET /api/automation/plans). A ready plan with nothing in
   flight, past its quiet period, is queued as an automatic run of that group; one that waits only for
   HLA alleles opens a task, which a person settles by recording the alleles or, for a workflow that
   types HLA itself, by bypassing. The idempotency key keeps a set from running twice.
2. Launch: queued runs, oldest first, while the concurrent-run limit has room and (for automatic runs)
   launches are not paused. The run spec goes to <results_uri>_run/run_spec.json; one Batch head job
   runs the runner on it. A QC run's libraries move to qc_running; the participant's libraries that already
   passed QC go with it as earlier identity profiles (prior_libraries).
3. Follow: a running run's _run/status.json becomes the LIMS progress; the Batch job's state decides
   the end. After a QC run, quick-qc's verdicts are posted per library and each library moves to
   eligible or blocked. A failed run is never relaunched automatically: a person retries it.
4. Summarize (build spec, Results): a succeeded run of a workflow that has a summarizer, with no summary or one
   from an older version of it, is summarized from its published files and the summary sent to the LIMS; a
   few runs per tick.

Logs carry run ids and counts, never file names.
"""
from __future__ import annotations

import re

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .. import contracts, raft_manifest, summaries
from ..gcs import join
from . import batch as B
from .lims import Conflict, Lims, LimsError
from .qc_results import find, inferred_sex, not_assessable, recorded_sex, results as qc_results
from .settings import Settings

log = logging.getLogger("igi.worker.runs")
ACTIVE = ["queued", "running"]
RUN_ROLES = ["subscribers_runs", "admins"]          # a failed or silent run
ADMINS = ["admins"]                                 # an identity FAIL (build spec, QC and the gate)
CONFIRMERS = ["confirmers"]                         # HLA alleles a rule workflow waits for
SUMMARIES_PER_TICK = 2
SUMMARY_READ_MAX = 64 * 1024 * 1024                 # a summarizer never downloads a file bigger than this


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_minutes(ts: str | None) -> float:
    if not ts:
        return 0.0
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - t).total_seconds() / 60


@dataclass
class Summary:
    queued: int = 0
    launched: int = 0
    progressed: int = 0
    succeeded: int = 0
    failed: int = 0
    summarized: int = 0
    problems: list[str] = field(default_factory=list)


class Runs:
    def __init__(self, settings: Settings, lims: Lims, gcs, batch):
        self.s, self.lims, self.gcs, self.batch = settings, lims, gcs, batch

    # ---------------------------------------------------------------- settings
    @property
    def wfs(self) -> dict:
        return self.s.workflows["workflows"]

    def _qc_workflows(self) -> list[str]:
        return [n for n, w in self.wfs.items() if w["trigger"] == "on_confirmation" and w.get("auto", True)]

    def uris(self, run: dict) -> tuple[str, str]:
        """workflows_uri is the run's RAFT project, <workflows bucket>/projects/<project id>/, named by the run id.
        A retry (same idempotency key, attempt > 1) resumes in the project of the attempt before it, unless it was
        asked to start from scratch (fresh); a run that supersedes another reuses that one's. The engine then
        resumes in the same work directory."""
        b = self.s.buckets
        workflows = f"gs://{b['workflows']}/projects/{run['run_id']}/"
        if run.get("fresh"):
            pass
        elif (run.get("attempt") or 1) > 1 or run.get("supersedes"):
            key, attempt = run.get("idempotency_key"), run.get("attempt") or 1
            others = self.lims.runs(workflow=run["workflow"], participant=run["participant"])
            earlier = [r for r in others if key and r.get("idempotency_key") == key and (r.get("attempt") or 1) < attempt]
            earlier.sort(key=lambda r: r.get("attempt") or 1, reverse=True)
            earlier = earlier[:1] + [r for r in others if run.get("supersedes") and r["run_id"] == run["supersedes"]]
            for prev in earlier:
                if re.match(rf"^gs://{re.escape(b['workflows'])}/projects/[^/]+/$", prev.get("workflows_uri") or ""):
                    workflows = prev["workflows_uri"]
                    break
        results = f"gs://{b['results']}/{run['participant']}/{run['workflow']}/{run['run_id']}/"
        return workflows, results

    # ---------------------------------------------------------------- the tick
    def tick(self) -> Summary:
        out = Summary()
        for step in (self.queue_qc, self.queue_due, self.launch_queued, self.follow_running, self.summarize):
            try:
                step(out)
            except LimsError as e:
                out.problems.append(f"{step.__name__}: LIMS HTTP {e.status}")
                log.error("%s: %s", step.__name__, e)
        return out

    # ---------------------------------------------------------------- 1. QC
    def queue_qc(self, out: Summary) -> None:
        for wf in self._qc_workflows():
            confirmed = self.lims.libraries(["confirmed"])
            if not confirmed:
                return
            busy = {r["participant"] for r in self.lims.runs(ACTIVE, workflow=wf)}
            by_part: dict[str, list[int]] = {}
            for lib in confirmed:
                if lib.get("participant") and lib.get("data_ready", True):    # copied into the data bucket
                    by_part.setdefault(lib["participant"], []).append(lib["library_id"])
            for part, ids in sorted(by_part.items()):
                if part in busy:
                    continue
                w = self.wfs[wf]
                key = contracts.idempotency_key(wf, w["version"], ids, w.get("params") or {})
                body = {"workflow": wf, "version": w["version"], "runner": w["runner"], "participant": part,
                        "input_library_ids": sorted(ids), "idempotency_key": key, "supersedes": None,
                        "params": w.get("params") or {}, "bypass_ids": []}
                try:
                    run = self.lims.create_run(body)
                except Conflict:
                    continue          # this set was run before (failed or done): a person retries it
                out.queued += 1
                log.info("queued %s run %s (%d libraries)", wf, run["run_id"], len(ids))

    # ---------------------------------------------------------------- 1b. rule workflows
    def queue_due(self, out: Summary) -> None:
        auto = {n: w for n, w in self.wfs.items() if w.get("trigger") == "rule" and w.get("auto")}
        if not auto or self.lims.automation_state().get("paused"):
            return
        for p in self.lims.plans():
            w = auto.get(p["workflow"])
            if w is None:
                continue
            if not p["ready"]:
                if p.get("waiting") == ["hla_alleles"]:
                    self.lims.open_task("hla_alleles_needed", {"type": "participant", "id": p["participant"]},
                                        f"hla_alleles_needed:{p['participant'].lower()}", CONFIRMERS)
                continue
            if _age_minutes(p.get("eligible_set_changed_at")) < (w.get("quiet_minutes") or 0):
                continue
            ids = sorted(p["input_library_ids"])
            params = {**(w.get("params") or {}), **({"group": p["group"]} if p.get("group") else {})}
            body = {"workflow": p["workflow"], "version": w["version"], "runner": w["runner"],
                    "participant": p["participant"], "input_library_ids": ids,
                    "idempotency_key": contracts.idempotency_key(p["workflow"], w["version"], ids, params),
                    "supersedes": p.get("last_run"), "params": params, "bypass_ids": p.get("bypass_ids") or []}
            try:
                run = self.lims.create_run(body)
            except Conflict:
                continue          # this set ran before, or something is in flight: nothing to do
            out.queued += 1
            log.info("queued %s run %s for group %s (%d libraries)", p["workflow"], run["run_id"], p.get("group"), len(ids))

    # ---------------------------------------------------------------- 2. launch
    def launch_queued(self, out: Summary) -> None:
        state = self.lims.automation_state()
        limit = state.get("max_concurrent_runs") or self.s.workflows["limits"]["max_concurrent_runs"]
        running = len(self.lims.runs(["running"]))
        for run in sorted(self.lims.runs(["queued"]), key=lambda r: r["created_at"]):
            if running >= limit:
                return
            if state.get("paused") and run["trigger"] == "auto":
                continue
            if run.get("cancel_requested"):
                self.lims.update_run(run["run_id"], {"state": "cancelled", "ended": now()})
                continue
            try:
                self.launch(run)
            except LimsError:
                raise
            except Exception as e:                 # bad image, quota, spec problem: the launch never started
                log.error("launch of %s failed: %s", run["run_id"], type(e).__name__)
                self.lims.update_run(run["run_id"], {"state": "failed", "detail_code": "launch_failed", "ended": now()})
                self._task_run_failed(run)
                out.failed += 1
                continue
            running += 1
            out.launched += 1

    def prior_libraries(self, run: dict) -> list[dict]:
        """A QC run's earlier libraries: the participant's other libraries whose newest QC passed and whose
        same-person check passed (no bypass), with the identity files their QC run published. quick-qc compares the
        run's libraries with them without reading their reads, so a re-QC of a few libraries still checks them
        against the rest of the participant. Rows for quick-qc's prior_samples.tsv (raft_manifest.prior_samples)."""
        if run["workflow"] not in self._qc_workflows() or not self.wfs[run["workflow"]].get("prior_identity_param"):
            return []
        inputs = set(run["input_library_ids"])
        qc_runs = {r["run_id"]: r for r in self.lims.runs(workflow=run["workflow"], participant=run["participant"])}
        outputs: dict[str, list[dict]] = {}
        priors = []
        for lib in self.lims.participant_libraries(run["participant"])["libraries"]:
            qc, ident = lib.get("qc") or {}, lib.get("identity") or {}
            if lib["library_id"] in inputs or lib.get("state") != "eligible" or ident.get("status") != "PASS" \
                    or qc.get("status") not in self.s.workflows["gate"]["qc_pass_statuses"]:
                continue
            src = qc_runs.get(qc.get("run_id"))
            if not src or src.get("state") != "succeeded" or not src.get("results_uri"):
                continue
            if src["run_id"] not in outputs:
                outputs[src["run_id"]] = (self.gcs.read_json(join(src["results_uri"], "_run", "outputs.json"))
                                          or {"files": []})["files"]
            mine = [f["uri"] for f in outputs[src["run_id"]] if f.get("library_id") == lib["library_id"]]
            extract = [u for u in mine if u.endswith(".somalier_extract.gz")]
            pileup = [u for u in mine if u.endswith(".identity.pileup")]
            barcodes = [u for u in mine if u.endswith(".barcodes.tsv.gz")]   # a VDJ library's cells meet these
            if len(extract) != 1:
                log.warning("run %s: L%s has no identity profile from %s; not compared", run["run_id"],
                            lib["library_id"], src["run_id"])
                continue
            # <Dataset>__<Patient_Name>__<Run_Name>.somalier_extract.gz: the name its profile carries
            run_name = extract[0].rsplit("/", 1)[-1][:-len(".somalier_extract.gz")].split("__")[-1]
            priors.append({"library_id": lib["library_id"], "library_type": lib["library_type"], "run_name": run_name,
                           "somalier_extract": extract[0], "pileup": pileup[0] if len(pileup) == 1 else None,
                           "barcodes": barcodes[0] if len(barcodes) == 1 else None,
                           "label": f"{raft_manifest.lib_name(lib)}, QC {src['run_id']}"})
        return priors

    def write_prior_identity(self, run: dict, results_uri: str) -> str | None:
        """Writes <results_uri>_run/prior/prior_samples.tsv; its folder, or None when there are no earlier libraries."""
        priors = self.prior_libraries(run)
        if not priors:
            return None
        folder = join(results_uri, "_run", "prior") + "/"
        self.gcs.write_text(join(folder, "prior_samples.tsv"), raft_manifest.prior_samples(run["participant"], priors))
        log.info("run %s: %d earlier libraries compared", run["run_id"], len(priors))
        return folder

    def spec(self, run: dict, workflows_uri: str, results_uri: str, prior_identity: str | None = None) -> dict:
        libs, bypasses = [], []
        wanted = set(run["input_library_ids"])
        found: dict[int, dict] = {}
        part = self.lims.participant_libraries(run["participant"])
        for lib in part["libraries"]:
            if lib["library_id"] in wanted:
                found[lib["library_id"]] = lib
        deliveries: dict[str, dict] = {}
        for lid in sorted(wanted):
            lib = found.get(lid)
            if lib is None or not lib.get("delivery_id"):
                raise ValueError(f"library {lid} has no delivery")
            d = deliveries.get(lib["delivery_id"]) or self.lims.delivery_detail(lib["delivery_id"])
            deliveries[lib["delivery_id"]] = d
            files = [{"uri": f["data_uri"], "md5": f["computed_md5"], "size": f["size"]}
                     for f in d["files"] if f["library_id"] == lid and not f["ignored"] and f["data_uri"]]
            if not files:
                raise ValueError(f"library {lid} has no promoted files")
            entry = {"library_id": lid, "lims_number": lib["lims_number"], "library_type": lib["library_type"],
                     "files": sorted(files, key=lambda f: f["uri"])}
            if lib.get("output_id"):
                entry["output_id"] = lib["output_id"]
            if lib.get("topup_of") and self.wfs[run["workflow"]].get("trigger") != "on_confirmation":
                entry["topup_of"] = lib["topup_of"]     # analyses pool a library's data; QC judges each on its own
            libs.append(entry)
            bypasses += lib.get("bypasses") or []
        spec = {"schema_version": 1, "run_id": run["run_id"], "attempt": run["attempt"], "workflow": run["workflow"],
                "version": run["version"], "runner": run["runner"], "participant": run["participant"],
                "idempotency_key": run["idempotency_key"], "libraries": libs,
                "workflows_uri": workflows_uri, "results_uri": results_uri, "params": run.get("params") or {},
                "bypasses": bypasses}
        if run.get("supersedes"):
            spec["supersedes"] = run["supersedes"]
        if (run.get("params") or {}).get("group"):
            spec["group"] = run["params"]["group"]
        if part.get("hla_alleles"):
            spec["hla_alleles"] = list(part["hla_alleles"])
        if part.get("hla_class_ii_alleles"):
            spec["hla_class_ii_alleles"] = list(part["hla_class_ii_alleles"])
        if part.get("sex"):
            spec["sex"] = part["sex"]
        if part.get("oncotree_code") or part.get("tumor_type"):
            spec["tumor_type"] = {k: part[v] for k, v in (("oncotree_code", "oncotree_code"), ("text", "tumor_type"))
                                  if part.get(v)}
        if prior_identity:
            spec["prior_identity"] = prior_identity
        contracts.validate("run_spec", spec)
        if run["runner"] == "raft":
            raft_manifest.build(spec)           # refuse a spec RAFT could not run (duplicate names, unknown type)
        return spec

    def head_job(self, run: dict, spec_uri: str) -> B.HeadJob:
        env = self.s.environment
        bt = env.get("batch") or {}
        image = (env.get("images") or {}).get(f"runner_{run['runner']}")
        if not image:
            raise ValueError(f"no runner image for {run['runner']} in the environment file")
        wf = self.wfs.get(run["workflow"]) or {}
        vars_ = {"IGI_GCP_PROJECT": env["gcp"]["project_id"], "IGI_GCP_REGION": env["gcp"]["region"],
                 "IGI_REFS_URI": f"gs://{self.s.buckets['refs']}/{wf.get('refs') or run['runner']}", "IGI_RUNNER_IMAGE": image,
                 "IGI_BATCH_PRIVATE": "1" if bt.get("use_private_address", True) else "0",
                 "IGI_BATCH_SPOT": "1" if bt.get("spot_tasks", True) else "0"}
        for k, var in (("network", "IGI_BATCH_NETWORK"), ("subnetwork", "IGI_BATCH_SUBNETWORK"),
                       ("service_account", "IGI_BATCH_SERVICE_ACCOUNT"), ("max_task_cpus", "IGI_MAX_CPUS"),
                       ("max_task_memory_gb", "IGI_MAX_MEM_GB")):
            if bt.get(k):
                vars_[var] = str(bt[k])
        if env.get("images", {}).get("cloud_sdk"):
            vars_["IGI_CLOUD_SDK_IMAGE"] = env["images"]["cloud_sdk"]
        if bt.get("zones"):
            vars_["IGI_BATCH_ZONES"] = " ".join(bt["zones"])
        sizing = {}
        m = re.fullmatch(r"[a-z0-9]+-(standard|highmem)-(\d+)", wf.get("head_machine_type") or "")
        if m:                                   # the task's request fits the machine, leaving room for Batch's agent
            n, per = int(m.group(2)), 4096 if m.group(1) == "standard" else 8192
            sizing.update(cpu_milli=n * 1000 - 500, memory_mib=n * per - 2048)
            vars_["IGI_CROMWELL_HEAP_GB"] = str(max(2, (n * per - 2048) // 1024 - 2))
        if wf.get("run_hours"):
            vars_["IGI_RUN_HOURS"] = str(wf["run_hours"])
            sizing["max_run_hours"] = int(wf["run_hours"]) + 2        # the runner stops the engine first
        return B.HeadJob(job_id=B.job_id(run["run_id"], run["attempt"]), image=image, args=["--spec", spec_uri],
                         env=vars_, labels={"app": "igi-automaton", "component": "runner", "igi-run": run["run_id"],
                                            "igi-workflow": run["workflow"].replace("_", "-")},
                         machine_type=wf.get("head_machine_type") or bt.get("head_machine_type", "e2-standard-2"),
                         network=bt.get("network"), **sizing,
                         subnetwork=bt.get("subnetwork"), private=bt.get("use_private_address", True),
                         service_account=bt.get("service_account"))

    def launch(self, run: dict) -> None:
        workflows_uri, results_uri = self.uris(run)
        if run.get("workflows_uri") != workflows_uri or run.get("results_uri") != results_uri:
            run = self.lims.update_run(run["run_id"], {"workflows_uri": workflows_uri, "results_uri": results_uri})
        spec = self.spec(run, workflows_uri, results_uri, self.write_prior_identity(run, results_uri))
        spec_uri = join(results_uri, "_run", "run_spec.json")
        self.gcs.write_json(spec_uri, spec)
        jid = self.batch.create(self.head_job(run, spec_uri))
        if run["workflow"] in self._qc_workflows():
            for lib in spec["libraries"]:
                try:
                    self.lims.set_library_state(lib["library_id"], "qc_running", run_id=run["run_id"])
                except Conflict:
                    pass                          # already qc_running (a repeated tick)
        # the manifest goes with the move to running, so the LIMS run page shows what the engine was given
        body = {"state": "running", "batch_job_id": jid, "started": now(),
                "progress": {"tasks_completed": 0, "phase": "engine", "message": "starting the runner"}}
        if run["runner"] == "raft":
            body["manifest"] = raft_manifest.build(spec)
        self.lims.update_run(run["run_id"], body)
        log.info("launched %s run %s as %s", run["workflow"], run["run_id"], jid)

    # ---------------------------------------------------------------- 3. follow
    def follow_running(self, out: Summary) -> None:
        stale = self.s.timeouts.get("runner_stale_minutes", 30)
        for run in self.lims.runs(["running"]):
            run_dir = join(run["results_uri"], "_run")
            status = self.gcs.read_json(join(run_dir, "status.json")) or {}
            detail = status.get("detail") or {}
            if run.get("cancel_requested"):
                self.batch.delete(run["batch_job_id"])
                self.lims.update_run(run["run_id"], {"state": "cancelled", "ended": now()})
                self._release_qc(run)
                continue
            job = self.batch.state(run["batch_job_id"])
            if job == B.SUCCEEDED and status.get("state") == "succeeded":
                self.finish(run, out)
                continue
            if job in (B.SUCCEEDED, B.FAILED, B.GONE):
                code = detail.get("code") or ("runner_no_status" if job == B.SUCCEEDED else
                                              "batch_job_gone" if job == B.GONE else "batch_job_failed")
                self._fail(run, code, detail, out)
                continue
            if status:
                patch = {"tasks_completed": int(detail.get("tasks_completed") or 0),
                         "phase": detail.get("phase") if detail.get("phase") in ("engine", "summarizing") else "engine"}
                for k in ("tasks_total", "tasks_cached"):
                    if detail.get(k) is not None:
                        patch[k] = int(detail[k])
                if detail.get("message"):
                    patch["message"] = str(detail["message"])[:500]
                self.lims.update_run(run["run_id"], {"progress": patch})
                out.progressed += 1
            if _age_minutes(status.get("updated") or run.get("started")) > stale:
                self.lims.open_task("run_stale", {"type": "run", "id": run["run_id"]}, f"run_stale:{run['run_id']}",
                                    RUN_ROLES)

    def finish(self, run: dict, out: Summary) -> None:
        outputs = self.gcs.read_json(join(run["results_uri"], "_run", "outputs.json")) or {"files": []}
        if run["workflow"] in self._qc_workflows():
            self.post_qc(run, outputs["files"])
        detail = (self.gcs.read_json(join(run["results_uri"], "_run", "status.json")) or {}).get("detail") or {}
        self.lims.update_run(run["run_id"], {"state": "succeeded", "ended": now(), "progress": {
            "tasks_completed": int(detail.get("tasks_completed") or 0), "tasks_cached": int(detail.get("tasks_cached") or 0),
            "phase": "summarizing", "message": f"{len(outputs['files'])} result files published"}})
        out.succeeded += 1
        log.info("run %s succeeded (%d files)", run["run_id"], len(outputs["files"]))

    # ---------------------------------------------------------------- 4. summaries
    def summarize(self, out: Summary, table: dict | None = None) -> None:
        table = summaries.summarizers() if table is None else table
        for workflow, (name, fn) in table.items():
            for run in self.lims.runs(["succeeded"], workflow=workflow):
                if "summary" not in run:                # a LIMS without summaries
                    return
                if (run["summary"] or {}).get("summarizer") == name or not run.get("results_uri"):
                    continue
                if out.summarized >= SUMMARIES_PER_TICK:
                    return
                body = self.summary(run, name, fn)
                try:
                    self.lims.put_summary(run["run_id"], body)
                except LimsError as e:
                    if e.status != 400:
                        raise
                    log.error("run %s: the LIMS refused its summary: %s", run["run_id"], e)
                    self.lims.put_summary(run["run_id"], summaries.failed(name, "the LIMS refused the summary"))
                out.summarized += 1
                log.info("run %s summarized (%s, %s)", run["run_id"], name, body["status"])

    def summary(self, run: dict, name: str, fn) -> dict:
        outputs = self.gcs.read_json(join(run["results_uri"], "_run", "outputs.json"))
        if not outputs or not isinstance(outputs.get("files"), list):
            return summaries.failed(name, "the run's list of result files (outputs.json) could not be read")
        sizes = {f["uri"]: f.get("size") or 0 for f in outputs["files"]}

        def read(uri: str) -> bytes | None:
            if sizes.get(uri, 0) > SUMMARY_READ_MAX:
                raise ValueError("too big to summarize")
            return self.gcs.read_bytes(uri)
        return fn(run, summaries.Files(run["results_uri"], outputs["files"], read))

    def post_qc(self, run: dict, files: list[dict]) -> None:
        """quick-qc's verdicts to the LIMS, then each library to eligible or blocked."""
        spec = self.gcs.read_json(join(run["results_uri"], "_run", "run_spec.json"))
        names = raft_manifest.run_names(spec["libraries"])
        metrics = {}
        for f in files:
            if f["uri"].endswith(".metrics.json") and f.get("library_id"):
                metrics[f["library_id"]] = self.gcs.read_json(f["uri"])
        samples = self.gcs.read_text(find(files, "qc_samples.tsv")) if find(files, "qc_samples.tsv") else None
        res = qc_results(samples,
                         self.gcs.read_text(find(files, "qc_checks.tsv")) if find(files, "qc_checks.tsv") else None,
                         names, self.s.workflows["gate"]["identity_check"], metrics)
        sexes = inferred_sex(samples, names)
        recorded = self.lims.participant_libraries(run["participant"]).get("sex")
        report = find(files, "qc_report.html")
        unassessable = set(self.s.workflows["gate"].get("identity_unassessable_types") or [])
        for lib in spec["libraries"]:
            r = res.get(lib["library_id"])
            if r is not None and lib["library_type"] in unassessable:
                not_assessable(r, lib["library_type"])
            if r is not None and lib["library_type"].startswith(("ad-", "nd-")):     # DNA: RNA sex is expression
                recorded_sex(r, sexes.get(lib["library_id"]), recorded)
            if r is None:                                   # not in the report: QC did not judge it
                self.lims.set_library_state(lib["library_id"], "confirmed", run_id=run["run_id"],
                                            reason_code="qc_run_failed")
                continue
            if report:
                r["report_uri"] = report
            body = {"workflow_id": run["workflow"], "workflow_version": run["version"], "workflow_run_id": run["run_id"],
                    "instance": "igi", "results": [r]}
            try:
                self.lims.post_qc(lib["lims_number"], body)
            except LimsError as e:
                if e.status != 400 or "metrics" not in r:
                    raise
                r.pop("metrics")                            # keep the verdict even if a metric is refused
                self.lims.post_qc(lib["lims_number"], body)
            self._judge(run, lib, r)

    def _judge(self, run: dict, lib: dict, r: dict) -> None:
        ident = next((c["status"] for c in r["checks"] if c["check"] == self.s.workflows["gate"]["identity_check"]), "NA")
        try:
            self.lims.set_library_state(lib["library_id"], "eligible", run_id=run["run_id"], reason_code="qc_pass")
            return
        except Conflict:
            pass                                            # the gate says no: QC or identity did not pass
        code = "identity_fail" if ident == "FAIL" else "qc_fail"
        self.lims.set_library_state(lib["library_id"], "blocked", run_id=run["run_id"], reason_code=code)
        if ident == "FAIL":
            self.lims.open_task("identity_failed", {"type": "library", "id": lib["library_id"]},
                                f"identity_failed:{lib['library_id']}:{run['run_id']}", ADMINS)

    def _fail(self, run: dict, code: str, detail: dict, out: Summary) -> None:
        body = {"state": "failed", "ended": now(), "detail_code": code if code.replace("_", "").isalnum() else "failed"}
        if detail.get("message"):
            body["progress"] = {"tasks_completed": int(detail.get("tasks_completed") or 0),
                                "message": str(detail["message"])[:500]}
        try:
            self.lims.update_run(run["run_id"], body)
        except LimsError:
            body.pop("progress", None)
            self.lims.update_run(run["run_id"], body)
        self._release_qc(run)
        self._task_run_failed(run)
        out.failed += 1
        log.warning("run %s failed: %s", run["run_id"], code)

    def _release_qc(self, run: dict) -> None:
        """A QC run that ended without verdicts returns its libraries to confirmed (they wait for a retry)."""
        if run["workflow"] not in self._qc_workflows():
            return
        for lid in run["input_library_ids"]:
            try:
                self.lims.set_library_state(lid, "confirmed", run_id=run["run_id"], reason_code="qc_run_failed")
            except Conflict:
                pass

    def _task_run_failed(self, run: dict) -> None:
        self.lims.open_task("run_failed", {"type": "run", "id": run["run_id"]}, f"run_failed:{run['run_id']}",
                            RUN_ROLES)
