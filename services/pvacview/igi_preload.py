"""Patches pVACview's server.R so a link can open one ImmunoNX run's pVACseq report.

    <pVACview URL>/?run=<participant>/immunonx/<run id>[&class=II]

reads <run>/pVACseq/*.MHC_I.all_epitopes.aggregated.tsv and its .metrics.json (class II with class=II),
with the other class as the additional report, from the results bucket mounted at IGI_RESULTS_DIR, and
loads the Cancer Gene Census hotspot list pVACview ships as the genes of interest. The upload page works
as before: the three upload observers now watch a path that either an upload or the link sets.

Every replacement must match exactly once, so a pVACtools upgrade that moves this code fails the build
instead of shipping an app that silently ignores the link.

usage: python igi_preload.py server.R
"""
import sys

PRELOAD = r'''
  ## IGI: the report's files come from an upload or from the link (?run=...); see igi_preload.py.
  main_path <- reactiveVal(NULL)
  metrics_path <- reactiveVal(NULL)
  additional_path <- reactiveVal(NULL)
  observeEvent(input$mainDataInput$datapath, main_path(input$mainDataInput$datapath))
  observeEvent(input$metricsDataInput, metrics_path(input$metricsDataInput$datapath))
  observeEvent(input$additionalDataInput, additional_path(input$additionalDataInput$datapath))
  observeEvent(session$clientData$url_search, once = TRUE, {
    q <- parseQueryString(session$clientData$url_search)
    run <- q[["run"]]
    if (is.null(run)) return()
    # <participant>/immunonx/<run id>: no segment starts with a dot, so the path stays in the mount
    if (!grepl("^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}/immunonx/[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$", run)) {
      showNotification("Not a run this viewer can open.", type = "error", duration = NULL)
      return()
    }
    first <- if (identical(q[["class"]], "II")) "MHC_II" else "MHC_I"
    other <- if (first == "MHC_I") "MHC_II" else "MHC_I"
    dir <- file.path(Sys.getenv("IGI_RESULTS_DIR", "/results"), run, "pVACseq")
    pick <- function(suffix) {
      found <- Sys.glob(file.path(dir, paste0("*.", suffix)))
      if (length(found) == 1) found else NULL
    }
    main <- pick(paste0(first, ".all_epitopes.aggregated.tsv"))
    metrics <- pick(paste0(first, ".all_epitopes.aggregated.metrics.json"))
    if (is.null(main) || is.null(metrics)) {
      showNotification(paste("No", sub("_", " class ", first), "pVACseq report in", run), type = "error", duration = NULL)
      return()
    }
    df$gene_list <- read.table("data/cancer_census_hotspot_gene_list.tsv", sep = "\t", header = FALSE,
                               stringsAsFactors = FALSE, check.names = FALSE)
    main_path(main)
    metrics_path(metrics)
    additional_path(pick(paste0(other, ".all_epitopes.aggregated.tsv")))
    showNotification(paste("Loaded", run, sub("_", " class ", first)), duration = 8)
    updateTabItems(session, "tabs", "explore")
  })
'''

EDITS = [
    # where: just before the first upload observer
    ("  #Option 1: User uploaded main aggregate report file\n",
     PRELOAD + "  #Option 1: User uploaded main aggregate report file\n"),
    ("  observeEvent(input$mainDataInput$datapath, {\n",
     "  observeEvent(main_path(), priority = 2, {\n"),
    ("    mainData <- read.table(input$mainDataInput$datapath, sep",
     "    mainData <- read.table(main_path(), sep"),
    ("  observeEvent(input$metricsDataInput, {\n    df$metricsData <- fromJSON(input$metricsDataInput$datapath)\n",
     "  observeEvent(metrics_path(), priority = 1, {\n    df$metricsData <- fromJSON(metrics_path())\n"),
    ("  observeEvent(input$additionalDataInput, {\n    addData <- read.table(input$additionalDataInput$datapath, sep",
     "  observeEvent(additional_path(), {\n    addData <- read.table(additional_path(), sep"),
]


def main(path: str) -> None:
    text = open(path, encoding="utf-8").read()
    for old, new in EDITS:
        n = text.count(old)
        if n != 1:
            sys.exit(f"igi_preload: expected one {old.strip()[:60]!r} in {path}, found {n}")
        text = text.replace(old, new)
    open(path, "w", encoding="utf-8").write(text)


if __name__ == "__main__":
    main(sys.argv[1])
