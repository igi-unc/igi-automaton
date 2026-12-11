# worker (WP4, WP5, WP8)

Cloud Run service: `/events/storage`, `/events/batch`, `/tick`. Stateless: every handler recomputes
from the LIMS API (`contracts/openapi/lims-automation.yaml`) and is safe to repeat.

Code: `src/igi_automaton/worker/`. Image: `worker/Dockerfile`, built from the repository root.

## Ingest (WP4)

`ingest.py` turns vendor uploads into promoted files, delivery states and library proposals:

- A delivery is `<vendor folder>/<delivery folder>/` in the incoming bucket. Vendor folders come from
  the environment file's `vendors`; anything else is ignored.
- Manifests: md5sum lists (`md5sums.txt`, `checksums.txt`, BSD `MD5 (f) = h` lines) and `<file>.md5`
  sidecars. Paths are relative to the manifest's folder. A file named like a manifest that holds no
  checksum lines is an ordinary file.
- Each listed file's MD5 is that of exactly the generation that landed. Cloud Storage stores one
  for objects uploaded in one piece. Parts uploads (`gcloud storage cp` and `gsutil` split large
  files by default) carry only a CRC32C, so `checksums.py` reads them: up to 1 GiB in the tick,
  larger ones in a Batch job (`hasher.py`, the worker image, `component=hasher` label). That job
  writes `checksums/<bucket>/<object>.g<generation>.json` to the data bucket, which the next tick
  reads. While a job runs the file stays `landed` and the Queue shows the delivery under
  "Arriving". Three attempts that end without a record open a `checksum_failed` task. A match is
  promoted at once: copied to `deliveries/<delivery id>/<relative path>` in the data bucket only if that
  generation is still live, the copy's size and CRC32C checked, the LIMS told, then the incoming
  object deleted. A file replaced mid-way is verified again from the start.
- Manifests are promoted last, once everything they list is promoted.
- Unlisted files wait (a `file_unlisted` task) until a manifest lists them or a person closes the
  delivery unverified; then they are promoted with their computed hash recorded.
- Timeouts (`config/workflows.yaml`, overridable per environment): a listed file missing
  `manifest_missing_hours` after the last upload makes the delivery `incomplete` (a task); no
  manifest after `no_manifest_hours` raises a task.
- When every file is promoted, the worker proposes libraries and moves the delivery to
  `awaiting_association`. Read files are grouped by name (read, lane and sample-number parts
  removed). An output ID in a path matches its submitted library exactly; a LIMS number matches when
  exactly one submitted library of that tube has a compatible platform. Otherwise a new library is
  proposed with unsure fields left empty.
- Sample sheets (`samplesheets.py`): when file names carry no output ID, a delivery can include
  `sample_sheet.tsv` (or `samplesheet.csv`, `sample_map.tsv`, ...) with a header row and columns
  `file` (path or pattern relative to the sheet) and `output_id`; optional `lims_number` and
  `library_type` must agree with the submitted library or the files are left to the person
  confirming. The sheet needs a checksum like any file and is read once promoted. A sheet added to
  a delivery already awaiting association makes the worker propose again (evidence `sample_sheet`).
  An output ID in a file name that the sheet contradicts leaves the files to the person.

Not yet: sample-ID evidence (`/api/pattern`), Illumina `SampleSheet.csv` sections, and Slack notices (WP8).

## Tests

`tests/test_ingest.py` runs the build spec's ingest scenarios 1 to 8 against a fake LIMS, and also
against the real igi-lims app when `IGI_LIMS_DIR` names a checkout whose requirements are installed
in this virtualenv:

    IGI_LIMS_DIR=~/dev/igi-lims .venv/bin/pytest tests/test_ingest.py
