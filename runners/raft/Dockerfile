# The RAFT runner (WP6): the Google Batch head job of every RAFT run. Build from the repository root:
#   docker build -f runners/raft/Dockerfile -t igi-runner-raft .
# RAFT ships no runner image (the build spec expected containers/raft-runner/Dockerfile), so this one is ours:
# RAFT from its repository at a pinned commit, the Nextflow it requires, gsutil, and this package.
FROM python:3.11-slim-bookworm

# RAFT 1.5.4-dev at the commit that reads FASTQs and BAMs in place (--fastqs-in-place, --bams-bucket); the
# runner passes both, so an older RAFT will not do.
ARG RAFT_REPO=https://gitlab.com/reproducible-analyses-framework-and-tools/raft.git
ARG RAFT_COMMIT=6c6bc115d8033735e878f47a3aae059696b6e186
# RAFT 1.5.4-dev requires Nextflow 26.04.6 (raft/utils.py RAFT_REQUIRED_NEXTFLOW_VERSION) and sets NXF_VER to it.
ARG NEXTFLOW_VERSION=26.04.6
ARG NF_GOOGLE_VERSION=1.27.3
# RAFT checks for Apptainer, wget and bzip2 before every command (raft/__main__.py check_system_dependencies).
# Batch tasks run in Docker, so Apptainer is never used here, but bypassing the check would also skip its
# Nextflow and Java checks.
ARG APPTAINER_VERSION=1.3.6

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive \
    CLOUDSDK_PYTHON=/usr/local/bin/python3
# CLOUDSDK_PYTHON: the apt google-cloud-cli's gsutil looks for /usr/bin/python3, which this base image lacks;
# RAFT copies outputs back with gsutil after Nextflow finishes.

# Java for Nextflow, git for RAFT's module fetches, procps for Nextflow's task monitor, gsutil for RAFT,
# wget, bzip2 and Apptainer for RAFT's dependency check.
RUN apt-get update \
 && apt-get install -y --no-install-recommends openjdk-17-jre-headless git curl ca-certificates procps gnupg wget bzip2 \
 && curl -fsSL -o /tmp/apptainer.deb \
      "https://github.com/apptainer/apptainer/releases/download/v${APPTAINER_VERSION}/apptainer_${APPTAINER_VERSION}_amd64.deb" \
 && apt-get install -y --no-install-recommends /tmp/apptainer.deb && rm /tmp/apptainer.deb \
 && curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg | gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg \
 && echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \
      > /etc/apt/sources.list.d/google-cloud-sdk.list \
 && apt-get update && apt-get install -y --no-install-recommends google-cloud-cli \
 && rm -rf /var/lib/apt/lists/*

# RAFT pulls in the PyPI `nextflow` 23.10 wrapper, which cannot launch Nextflow 26 ("exec: --: invalid
# option"): remove it, then install the real launcher (the -dist build carries its own runtime).
RUN pip install "reproducible-analyses-framework-and-tools @ git+${RAFT_REPO}@${RAFT_COMMIT}" \
 && rm -f "$(command -v nextflow)" \
 && curl -fsSL -o /usr/local/bin/nextflow \
      "https://github.com/nextflow-io/nextflow/releases/download/v${NEXTFLOW_VERSION}/nextflow-${NEXTFLOW_VERSION}-dist" \
 && chmod 755 /usr/local/bin/nextflow

# Nextflow's runtime and the Google plugin in the image, so a run does not download them.
ENV NXF_PLUGINS_DIR=/opt/nextflow/plugins
RUN NXF_HOME=/opt/nextflow NXF_VER=${NEXTFLOW_VERSION} nextflow -version \
 && NXF_HOME=/opt/nextflow nextflow plugin install "nf-google@${NF_GOOGLE_VERSION}" \
 && chmod -R a+rX /opt/nextflow

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
COPY config ./config
RUN pip install -e ".[runner]" && raft --version && apptainer --version && gsutil version

ENTRYPOINT ["igi-raft-runner"]
