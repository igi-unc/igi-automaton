# pVACview as a service: pVACtools' R Shiny app for browsing pVACseq neoantigen candidates, the version
# ImmunoNX runs (analysis-wdls v1.6.0 uses griffithlab/pvactools:6.1.2), with the results bucket mounted
# read-only at /results by Cloud Run. Build from the repository root:
#   docker build -f services/pvacview/Dockerfile .
# The app as pVACtools ships it, plus one change (igi_preload.py): ?run=<participant>/immunonx/<run id>
# opens that run's pVACseq report straight from the mount. The upload page works as before.

# pVACtools v6.1.2, checked against its commit.
FROM python:3.12-slim AS source
ARG PVACTOOLS_REPO=https://github.com/griffithlab/pVACtools.git
ARG PVACTOOLS_TAG=v6.1.2
ARG PVACTOOLS_COMMIT=08b34eb8de35125520671490ca4cdc17797b360a
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "${PVACTOOLS_TAG}" "${PVACTOOLS_REPO}" /src \
 && test "$(git -C /src rev-parse HEAD)" = "${PVACTOOLS_COMMIT}"
COPY services/pvacview/igi_preload.py /igi_preload.py
# app.R (unquoted source() calls) and the Python launcher are not used: runApp reads ui.R and server.R.
RUN cp -r /src/pvactools/tools/pvacview /app \
 && rm -f /app/app.R /app/*.py /app/Dockerfile /app/gcloud_service.sh \
 && python /igi_preload.py /app/server.R

# The app's R packages, as pVACtools' own pvacview/Dockerfile installs them. rocker pins CRAN to a dated
# snapshot for its R version, so the versions are fixed by this tag.
FROM rocker/shiny-verse:4.6.1
RUN R -e "install.packages(c('shiny', 'shinyjs', 'shinythemes', 'plotly', 'ggplot2', 'DT', 'reshape2', \
      'jsonlite', 'tibble', 'tidyr', 'plyr', 'dplyr', 'stringr', 'purrr', 'data.table', 'curl', \
      'shinydashboard', 'shinydashboardPlus', 'shinycssloaders', 'fresh', 'RCurl', 'shinyWidgets', \
      'colourpicker', 'remotes'))" \
 && R -e "remotes::install_github('eclarke/ggbeeswarm', ref = 'v0.6.1', upgrade = 'never')" \
 && R -e "for (p in c('shiny', 'shinydashboardPlus', 'ggbeeswarm', 'RCurl', 'colourpicker')) library(p, character.only = TRUE)"
COPY --from=source /app /app
# A home and a writable sass cache for bslib, so R does not fall back to temp dirs with warnings.
RUN useradd --system --create-home --uid 10001 pvacview && mkdir /app/app_cache && chown pvacview /app/app_cache
USER pvacview
ENV IGI_RESULTS_DIR=/results
EXPOSE 8080
WORKDIR /app
CMD ["R", "-e", "shiny::runApp('/app', host = '0.0.0.0', port = as.integer(Sys.getenv('PORT', '8080')))"]
