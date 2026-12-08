# worker (WP4, WP5, WP8)

Cloud Run service: `/events/storage`, `/events/batch`, `/tick`. Stateless: every handler recomputes
from the LIMS API (`contracts/openapi/lims-automation.yaml`) and is safe to repeat.
