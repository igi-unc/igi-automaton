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
