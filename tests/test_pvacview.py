"""services/pvacview/igi_preload.py: the patch that lets a link open one run's pVACseq report in pVACview.

The real server.R comes from pVACtools at build time; these tests use the lines the patch anchors on, as
pVACtools 6.1.2 has them, and check that a pVACview that moved them fails the build instead of shipping
an app that ignores the link."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "services" / "pvacview" / "igi_preload.py"
SERVER = """server <- function(input, output, session) {
  df <- reactiveValues(selectedRow = 1)
  #Option 1: User uploaded main aggregate report file
  observeEvent(input$mainDataInput$datapath, {
    mainData <- read.table(input$mainDataInput$datapath, sep = "\\t",  header = FALSE)
  })
  #Option 1: User uploaded metrics file
  observeEvent(input$metricsDataInput, {
    df$metricsData <- fromJSON(input$metricsDataInput$datapath)
  })
  observeEvent(input$additionalDataInput, {
    addData <- read.table(input$additionalDataInput$datapath, sep = "\\t",  header = FALSE)
  })
}
"""


def preload():
    spec = importlib.util.spec_from_file_location("igi_preload", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_upload_observers_watch_paths_a_link_can_set(tmp_path):
    f = tmp_path / "server.R"
    f.write_text(SERVER)
    preload().main(str(f))
    out = f.read_text()
    assert "observeEvent(main_path(), priority = 2, {" in out and "read.table(main_path(), sep" in out
    assert "observeEvent(metrics_path(), priority = 1, {" in out and "fromJSON(metrics_path())" in out
    assert "read.table(additional_path(), sep" in out
    # uploads still feed them, and only <participant>/immunonx/<run id> under the mount is opened
    assert "main_path(input$mainDataInput$datapath)" in out
    assert '"^[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}/immunonx/[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}$"' in out
    assert out.index("main_path <- reactiveVal(NULL)") < out.index("observeEvent(main_path()")


def test_a_pvacview_that_moved_the_code_fails_the_build(tmp_path):
    f = tmp_path / "server.R"
    f.write_text(SERVER.replace("observeEvent(input$metricsDataInput, {", "observeEvent(input$metrics, {"))
    with pytest.raises(SystemExit, match="expected one"):
        preload().main(str(f))
