# infra (WP1)

Terraform for one IGI environment. Everything an environment differs by is read from its
environment file (`contracts/schemas/config/environment.schema.json`), which lives outside the
repository; nothing in this directory names a real project, bucket or person.

```
make bootstrap ENV=sandbox   # once: the private, versioned state bucket
make plan ENV=sandbox        # what would change
make deploy ENV=sandbox      # apply that plan
make destroy ENV=sandbox     # sandbox only
```

| File | What it makes |
| --- | --- |
| `main.tf` | inputs, project services |
| `storage.tf` | the six buckets and who may do what in each |
| `iam.tf` | one service account per component, project-level roles, data-access audit logs |
| `vendors.tf` | one account per vendor, create/delete in its own incoming folder only |
| `messaging.tf` | Pub/Sub topics and push subscriptions, storage notifications, dead letters, the tick |
| `network.tf` | IGI's VPC; private services access so Cloud SQL has a private address only |
| `services.tf` | Artifact Registry, secrets, Cloud SQL, the LIMS and worker on Cloud Run |

## `iam_mode`

`least_privilege` (default; the only mode allowed in production) is the design in the build spec.
The deployer needs to grant access: Project IAM Admin, Role Administrator and Logging Admin on the
project, or Owner.

`shared_editor` is for a sandbox where the deployer may create resources but not grant access. Every
component runs as the project's default Compute account and nothing is granted. What changes:

| Missing | Instead |
| --- | --- |
| Storage events | the worker lists the incoming bucket on each tick (`IGI_POLL_INCOMING=1`) |
| Public LIMS URL | `gcloud run services proxy <prefix>-lims --region <region>` |
| pVACview behind the LIMS's Identity-Aware Proxy | `gcloud run services proxy <prefix>-pvacview --region <region> --port 8081`, with `pvacview.url: http://localhost:8081` so the LIMS links there |
| Vendor accounts and folders | the vendor simulator uploads with the developer's credentials |
| Secret Manager (Editor cannot read secret values) | generated values are plain service settings; no Slack |
| Dead-letter topic | push messages retry until they expire; the tick reconciles |
| Data-access audit logs, separate identities | none: synthetic data only |

Switching a sandbox to `least_privilege` is a change to the environment file and `make deploy`;
the generated secrets move into Secret Manager.

Generated secrets are also in Terraform state, so the state bucket is private. In a shared project,
prefer a dedicated project: data-access audit logs are a project-wide setting.
