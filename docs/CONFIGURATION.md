# Configuration and secrets

Both IGI repositories are public. Each environment's real settings and every secret live outside
them.

## What goes where

| Kind | Example | Where it lives |
| --- | --- | --- |
| Rules and policy | quiet minutes, QC gate, limits | `config/workflows.yaml` (in the repository) |
| Environment settings | project id, region, bucket names, LIMS URL, Slack channel id, vendor codes | One YAML file per environment, shaped like `config/environment.example.yaml`, stored **outside** the repository: in Secret Manager (below) or a private location the human lead names |
| Secrets | LIMS write token, Slack bot token | **Secret Manager** only. Files name them by secret id. |

## Secret Manager in brief

Secret Manager is the Google Cloud service for passwords, tokens and keys. A *secret* has a name;
each value you store is a *version*. Access is controlled per secret with IAM, so only the service
that needs a token can read it, and every read is logged. Services such as Cloud Run read the value at
start-up; nothing is written into an image, a file or a log.

One-time setup by a person, with `gcloud` (from the `gcloud` conda environment):

```bash
gcloud config set project <your-project-id>
gcloud services enable secretmanager.googleapis.com

# Create a secret and store its first value, read from a prompt so it never enters shell history
read -rs TOKEN && printf %s "$TOKEN" | gcloud secrets create lims-api-write-token \
    --replication-policy=automatic --data-file=- && unset TOKEN

# Store the environment file itself as a secret (it is not secret, but it must stay private)
gcloud secrets create igi-env-sandbox --replication-policy=automatic \
    --data-file=/path/outside/the/repo/sandbox.yaml

# Rotate: add a new version; services pick up "latest" on their next start
read -rs TOKEN && printf %s "$TOKEN" | gcloud secrets versions add lims-api-write-token --data-file=- && unset TOKEN

# List names (never values)
gcloud secrets list
```

WP1's Terraform creates the empty secrets and grants each service account access to only the ones
it needs. People add the values; Terraform never holds them, so they are not in Terraform state.

## The private denylist

`igi-check-sensitive` also refuses any literal listed in a private file: real project ids, bucket
names, vendor and people names. Keep it at `~/.config/igi-automaton/denylist.txt` (or point
`$IGI_SENSITIVE_DENYLIST` at it), one entry per line. It never enters a repository; CI does not
have it, so add entries on every machine you commit from.
