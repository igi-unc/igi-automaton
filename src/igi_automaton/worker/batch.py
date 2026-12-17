"""Google Batch, as the worker uses it: start one runner head job per run attempt, read its state,
delete it on cancel. The head job runs on a standard (non-spot) VM; its Nextflow tasks are further
Batch jobs the engine creates (build spec, Runner interface)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# Batch job states, reduced to what the worker acts on.
RUNNING = {"QUEUED", "SCHEDULED", "RUNNING", "STATE_UNSPECIFIED"}
SUCCEEDED, FAILED, GONE = "SUCCEEDED", "FAILED", "GONE"


def job_id(run_id: str, attempt: int) -> str:
    """igi-wrk-000184-1: lowercase, starts with a letter, at most 63 characters (Batch's rule)."""
    jid = f"igi-{run_id}-{attempt}".lower()
    assert re.fullmatch(r"[a-z][a-z0-9-]{0,62}", jid), jid
    return jid


@dataclass
class HeadJob:
    job_id: str
    image: str
    args: list[str]
    env: dict[str, str]
    labels: dict[str, str]
    machine_type: str = "e2-standard-2"
    network: str | None = None
    subnetwork: str | None = None
    private: bool = True
    service_account: str | None = None
    max_run_hours: int = 72
    cpu_milli: int = 1500
    memory_mib: int = 5000
    boot_disk_gb: int = 50


class Batch:
    def __init__(self, project: str, region: str, client=None):
        if client is None:
            from google.cloud import batch_v1
            client = batch_v1.BatchServiceClient()
        self._c, self.project, self.region = client, project, region

    @property
    def _parent(self):
        return f"projects/{self.project}/locations/{self.region}"

    def create(self, h: HeadJob) -> str:
        """Create the head job; an existing job of the same id counts as created (a repeated tick)."""
        from google.api_core.exceptions import AlreadyExists
        from google.cloud import batch_v1 as b
        runnable = b.Runnable(container=b.Runnable.Container(image_uri=h.image, commands=h.args))
        task = b.TaskSpec(runnables=[runnable], max_retry_count=0, max_run_duration=f"{h.max_run_hours * 3600}s",
                          compute_resource=b.ComputeResource(cpu_milli=h.cpu_milli, memory_mib=h.memory_mib),
                          environment=b.Environment(variables=h.env))
        policy = b.AllocationPolicy.InstancePolicy(
            machine_type=h.machine_type, provisioning_model=b.AllocationPolicy.ProvisioningModel.STANDARD,
            boot_disk=b.AllocationPolicy.Disk(size_gb=h.boot_disk_gb))
        alloc = b.AllocationPolicy(instances=[b.AllocationPolicy.InstancePolicyOrTemplate(policy=policy)],
                                   location=b.AllocationPolicy.LocationPolicy(allowed_locations=[f"regions/{self.region}"]),
                                   labels=h.labels)
        if h.service_account:
            alloc.service_account = b.ServiceAccount(email=h.service_account)
        if h.network or h.subnetwork:
            alloc.network = b.AllocationPolicy.NetworkPolicy(network_interfaces=[b.AllocationPolicy.NetworkInterface(
                network=h.network or "", subnetwork=h.subnetwork or "", no_external_ip_address=h.private)])
        job = b.Job(task_groups=[b.TaskGroup(task_count=1, task_spec=task)], allocation_policy=alloc, labels=h.labels,
                    logs_policy=b.LogsPolicy(destination=b.LogsPolicy.Destination.CLOUD_LOGGING))
        try:
            self._c.create_job(parent=self._parent, job=job, job_id=h.job_id)
        except AlreadyExists:
            pass
        return h.job_id

    def state(self, jid: str) -> str:
        from google.api_core.exceptions import NotFound
        try:
            job = self._c.get_job(name=f"{self._parent}/jobs/{jid}")
        except NotFound:
            return GONE
        name = job.status.state.name
        return name if name in (SUCCEEDED, FAILED) else ("DELETION_IN_PROGRESS" if name == "DELETION_IN_PROGRESS" else "RUNNING")

    def delete(self, jid: str) -> None:
        from google.api_core.exceptions import NotFound
        try:
            self._c.delete_job(name=f"{self._parent}/jobs/{jid}")
        except NotFound:
            pass


@dataclass
class FakeBatch:
    jobs: dict[str, HeadJob] = field(default_factory=dict)
    states: dict[str, str] = field(default_factory=dict)

    def create(self, h: HeadJob) -> str:
        self.jobs.setdefault(h.job_id, h)
        self.states.setdefault(h.job_id, "RUNNING")
        return h.job_id

    def state(self, jid: str) -> str:
        return self.states.get(jid, GONE)

    def delete(self, jid: str) -> None:
        self.states[jid] = GONE
