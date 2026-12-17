# The image Cromwell runs beside every task to copy its files in and out (google.cloud-sdk-image-url).
# Cromwell 92's own default (cloud-sdk:461.0.0-alpine) has been pruned from Google's registry, and the current
# Alpine Cloud CLI image has no python3, which Cromwell's setup runnables call (python3 -c '...base64...').
FROM gcr.io/google.com/cloudsdktool/google-cloud-cli:596.0.0-alpine@sha256:47bab51509456999ef2c9b7e9ff86f55a830b269b34d8e837018616808f52f9a
RUN apk add --no-cache python3 \
 && python3 -c 'import base64; print(base64.b64decode("b2s=").decode())' \
 && gsutil version >/dev/null && gcloud storage --help >/dev/null
