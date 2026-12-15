# The Cromwell runner (WP11): the Google Batch head job of every WDL run. Build from the repository root:
#   docker build -f runners/cromwell/Dockerfile -t igi-runner-cromwell .
# Cromwell in single-workflow mode on Google Batch, the workflow's source tree (ImmunoNX: wustl-oncology
# analysis-wdls at a release tag, MIT licence), womtool to check a run's inputs, and this package.
FROM python:3.11-slim-bookworm

ARG CROMWELL_VERSION=92
ARG CROMWELL_SHA256=e0e3a050d4124e81369a79059e5774142b2f06bd89df4a0b035f559db85cedf5
ARG WOMTOOL_SHA256=99cd3675c48696470f4d4e8b397fc613d7b342eb2ef2fa96f86db114bd9ed5f8
# ImmunoNX: analysis-wdls v1.6.0 (the newest release GitHub marks stable), checked against its commit.
ARG WDL_REPO=https://github.com/wustl-oncology/analysis-wdls.git
ARG WDL_TAG=v1.6.0
ARG WDL_COMMIT=fa34f48fb52d96455ff92aaf7f4f1b6492deb513

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive \
    IGI_CROMWELL_VERSION=${CROMWELL_VERSION} IGI_CROMWELL_JAR=/opt/cromwell/cromwell.jar \
    IGI_WOMTOOL_JAR=/opt/cromwell/womtool.jar IGI_WDL_ROOT=/opt/workflow IGI_WDL_IMPORTS=/opt/workflow.zip \
    IGI_WORK_DIR=/work

RUN apt-get update \
 && apt-get install -y --no-install-recommends openjdk-17-jre-headless git curl ca-certificates zip procps \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /opt/cromwell \
 && curl -fsSL -o /opt/cromwell/cromwell.jar \
      "https://github.com/broadinstitute/cromwell/releases/download/${CROMWELL_VERSION}/cromwell-${CROMWELL_VERSION}.jar" \
 && curl -fsSL -o /opt/cromwell/womtool.jar \
      "https://github.com/broadinstitute/cromwell/releases/download/${CROMWELL_VERSION}/womtool-${CROMWELL_VERSION}.jar" \
 && echo "${CROMWELL_SHA256}  /opt/cromwell/cromwell.jar" | sha256sum -c - \
 && echo "${WOMTOOL_SHA256}  /opt/cromwell/womtool.jar" | sha256sum -c -

# The source tree as the release has it; definitions/ zipped as analysis-wdls' zip_wdls.sh does, for --imports.
RUN git clone --depth 1 --branch "${WDL_TAG}" "${WDL_REPO}" /opt/workflow \
 && test "$(git -C /opt/workflow rev-parse HEAD)" = "${WDL_COMMIT}" \
 && rm -rf /opt/workflow/.git \
 && cd /opt/workflow/definitions && zip -qr /opt/workflow.zip . \
 && java -jar /opt/cromwell/womtool.jar validate /opt/workflow/definitions/immuno.wdl

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
COPY contracts ./contracts
COPY config ./config
RUN pip install -e ".[runner]" && mkdir -p /work

ENTRYPOINT ["igi-cromwell-runner"]
