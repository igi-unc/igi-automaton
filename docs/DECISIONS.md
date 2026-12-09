# Decisions

## Settled by the human lead

| Date | Decision |
| --- | --- |
| 2026-12-08 | Build against IGI Sample Nomenclature **v2.3**: fixed 39-character sample ID, timepoint DPNNNN/DMNNNN, assay tag ROLE-ASSAY-PLATFORM, output ID SQNNNNN/MSNNNNN. igi-lims moves from v2.1 to v2.3 as part of WP2. |

## Made in WP0, waiting for the human lead

Each is built so that changing it is a contract change, not a redesign.

| # | Where v2.3 and the build spec meet | What WP0 assumes |
| --- | --- | --- |
| W1 | v2.3 Section 6 says files are renamed on ingest; the build spec says objects in the data bucket are never renamed or re-copied, and files are promoted before anyone confirms what they are. | The data bucket keeps original paths. The LIMS stores the v2.3 name as `canonical_name` on each file once the library is confirmed; runners may stage files under it. |
| W2 | v2.3 sets tumor or normal per output, never from the specimen code (AML blood is tumor). The build spec's association check compares the tube's specimen. | Role comes from the library type the user confirms. The association check compares the tube's material with the type's `accepted_materials` only. |
| W3 | v2.3 adds LIMS-issued output IDs; the build spec has none. | `output_id` is an optional field on each library. A file name carrying one gives an exact proposal (`evidence: output_id`). Whether the LIMS issues output IDs before submission is a WP2 question. |
| W4 | The 15 LENS library types have no v2.3 tags. | One-to-one mapping in `contracts/library_types.yaml`. PacBio uses the proposed platform PCB. v2.3's T-SCVDJ-ONT has no LENS input type. |
| W5 | Accepted tube materials per library type. | Proposed lists in `contracts/library_types.yaml`; a mismatch needs a stated reason, never blocks. |

## Open decisions of the build spec (defaults in `config/workflows.yaml`)

| # | Default |
| --- | --- |
| 1 | Tumor and normal DNA must be the same assay (`matched_dna_assay: true`). |
| 2 | Workflow bucket files kept 90 days after the participant's last run of that workflow. |
| 3 | Only `pass` clears the QC gate. |
| 4 | Existing LIMS accounts over HTTPS. |
| 5 | RAFT details: settled by WP6 with the RAFT owner. |
| 6 | Same-person check believed to be in RAFT QC (Somalier); WP7 confirms. `identity_unassessable_types` starts as `[ar-tcr-tumor]`. |
| 7 | One library per type per participant; a second raises a task. |
| 8 | A new workflow version applies to later runs only. |
| 9 | Standard storage class, private channel. |
| 10 | OpenVax2 and Exacto runners wait for phase 3. |

## Infrastructure (WP1)

- Terraform with the Google provider 8.x; state per environment in a private, versioned bucket made
  by `make bootstrap`, never in the repository.
- `iam_mode: shared_editor` exists so a sandbox can be built where the deployer cannot grant access
  (2026-12-08). Production requires `least_privilege`; the schema enforces it.
- Project services are never disabled on destroy (they may be shared).
- The data bucket's retention policy is set in production but never locked by Terraform.
- Open: should the LIMS be reachable only from UNC's network and VPN (tablets on campus included)?
  If so: an external HTTPS load balancer in front of the LIMS with a Cloud Armor allow-list of UNC's
  ranges (from UNC ITS), and/or Identity-Aware Proxy with institutional accounts. Neither needs the
  VPC, which holds only the database. Not available in `shared_editor` mode.

## LIMS automation API (WP2 part 2, igi-lims)

- The LIMS carries copies of `contracts/library_types.yaml`, `contracts/notifications/templates.yaml`
  and `config/workflows.yaml` in `lims/contracts/`; `flask init-db` (run by every deploy) loads the
  `library_type` code list from them. A contract change therefore ships with a LIMS release. igi-lims
  `tests/test_automation_api.py::test_contracts_are_igi_automatons` fails when the copies drift (set
  `IGI_AUTOMATON_DIR` to a checkout).
- The worker's generated token is the LIMS's write token (`LIMS_API_WRITE_TOKEN`). The automation API
  accepts it alone, reads included, and refuses browser sessions, so nobody can make a worker move
  without the reason a session-only action records.
- Output IDs (W3): a confirmed library keeps the output ID its file names carry; otherwise the LIMS
  issues the next `SQnnnnn` at confirmation. Output IDs are never reused, withdrawn libraries included.
- `canonical_name` (W1) is `<sample ID>_<tag>_<output ID>` followed by the run's part of the original
  name (what follows the output ID), or by `_` and the whole original name when it carries none. It is
  the one field in the API that contains a sample ID, by definition; it is returned by
  `GET /api/deliveries/{id}` for runners to stage files under and must never reach Slack or logs.
- Assignee roles: `admins` are active admin accounts, `confirmers` active user and admin accounts,
  `subscribers_*` accounts in `notification_subscription` (pages for it arrive in WP3). Mentions use
  `account.slack_user_id`; accounts without one are skipped.
- Dedupe keys are lowercase: participant IDs go in as `p105`.
- A library blocked by QC does not flag the QC runs that judged it; a withdrawn library flags every run
  that used it.
