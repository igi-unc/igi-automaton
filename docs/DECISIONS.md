# Decisions

## Settled by the human lead

| Date | Decision |
| --- | --- |
| 2026-12-08 | Build against IGI Sample Nomenclature **v2.3**: fixed 39-character sample ID, timepoint DPNNNN/DMNNNN, assay tag ROLE-ASSAY-PLATFORM, output ID SQNNNNN/MSNNNNN. igi-lims moves from v2.1 to v2.3 as part of WP2. |

## W1-W5, settled by the human lead on 2026-12-09

| # | Question | Decision |
| --- | --- | --- |
| W1 | Rename files on ingest (v2.3 Section 6)? | Superseded on 2026-12-16: files stay in incoming (held) until a person confirms the delivery; the worker then copies them into the data bucket under the name confirmation gives (`data_name`: a reads file's v2.3 name, any other file's relative path). The 2026-12-09 answer (keep original names, copy on arrival) still describes deliveries copied before then. |
| W2 | Tumor or normal: library type or tube? | The tube's specimen, checked against the library type's role at confirmation. Tumor specimens come from the LIMS configuration, per cohort where needed (AML blood and marrow are tumor). A disagreement needs a reason. |
| W3 | Output IDs | Issued by the LIMS when a user records a sequencing submission: one library per requested type, created before data arrives, its output ID on the facility's sample sheet. Data with no submitted library gets an output ID at confirmation. Build spec updated. |
| W4 | Library types to v2.3 tags | One-to-one, as in `contracts/library_types.yaml`. |
| W5 | Accepted tube materials | Every library is a LIB record in the LIMS, made in-house (a labelled tube) or by the facility (a record derived from the tube handed over, held by the facility). The check walks up from the LIB past LIB and CDN steps: the first material reached must be in the type's `source_materials`. LIB and CDN join the LIMS material list. |

## Open decisions of the build spec (defaults in `config/workflows.yaml`)

| # | Default |
| --- | --- |
| 1 | Tumor and normal DNA must be the same assay (`matched_dna_assay: true`). |
| 2 | Workflow bucket files kept 90 days after the participant's last run of that workflow. |
| 3 | Only `pass` clears the QC gate. |
| 4 | Existing LIMS accounts over HTTPS. |
| 5 | RAFT details: settled by WP6 with the RAFT owner. |
| 6 | Same-person check is quick-qc's somalier `identity.patient` (WP7). `identity_unassessable_types` is `[ar-tcr-tumor]`: settled by the lead on 2026-12-14, a TCR library is not identity-checked (it covers too few somalier sites). The worker turns such a library's `identity.*` WARN or FAIL into NA, keeping quick-qc's verdict in the reason, and takes its QC status from the other checks. |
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
- LIMS access (settled by the human lead on 2026-12-10, closing the spec's open decision 4):
  Identity-Aware Proxy in front of the LIMS. People sign in with their UNC account through UNC
  single sign-on (Duo included) and must belong to an allowed Google group; the LIMS keeps its own
  accounts and roles behind the proxy. No VPN. Network location alone is not identity, so a Cloud
  Armor allow-list of UNC ranges (external HTTPS load balancer, ranges from UNC ITS) is only an
  optional second layer, added if UNC policy requires it. The worker passes the proxy with its
  service account's identity token, as well as the LIMS write token. Shared devices (print station,
  tablets) need a UNC account in the allowed group. Enabling the proxy grants Google's IAP service
  the invoker role on the LIMS and the group access, so it is not available in `shared_editor`
  mode; until then the sandbox LIMS is reached through `gcloud run services proxy`. Later: the LIMS
  may trust the proxy's signed identity so people sign in once.

## LIMS automation API (WP2 part 2, igi-lims)

- The LIMS carries copies of `contracts/library_types.yaml`, `contracts/notifications/templates.yaml`
  and `config/workflows.yaml` in `lims/contracts/`; `flask init-db` (run by every deploy) loads the
  `library_type` code list from them. A contract change therefore ships with a LIMS release. igi-lims
  `tests/test_automation_api.py::test_contracts_are_igi_automatons` fails when the copies drift (set
  `IGI_AUTOMATON_DIR` to a checkout).
- The worker's generated token is the LIMS's write token (`LIMS_API_WRITE_TOKEN`). The automation API
  accepts it alone, reads included, and refuses browser sessions, so nobody can make a worker move
  without the reason a session-only action records.
- Output IDs (W3): issued when a submission is recorded (`POST /submissions`, session only), or at
  confirmation for data that arrived with no submission. Never reused, withdrawn libraries included.
- Libraries (W5): a submission names the tube handed over. A LIB tube is the library (made in-house);
  any other tube gets a LIB record derived from it, held by the facility, status Shipped. A library
  made from an extract used up at the facility is recorded anyway (the depleted-parent rule is
  waived for it, with the reason in the audit log). QC results are posted on the LIB record.
- `canonical_name` (W1) is `<LIB sample ID>_<tag>_<output ID>` followed by the run's part of the original
  name (what follows the output ID), or by `_` and the whole original name when it carries none. It is
  the one field in the API that contains a sample ID, by definition; it is returned by
  `GET /api/deliveries/{id}` and must never reach Slack or logs. Since 2026-12-16 it is also the
  file's object name in the data bucket (`data_name`); two files of one delivery that would share it take
  their subfolder after the output ID.
- Assignee roles: `admins` are active admin accounts, `confirmers` active user and admin accounts,
  `subscribers_*` accounts in `notification_subscription` (pages for it arrive in WP3). Mentions use
  `account.slack_user_id`; accounts without one are skipped.
- Dedupe keys are lowercase: participant IDs go in as `p105`.
- A library blocked by QC does not flag the QC runs that judged it; a withdrawn library flags every run
  that used it.
