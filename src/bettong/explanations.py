"""Static, data-independent explanations of selected stable codes."""

from bettong.errors import ValidationError

# Text here is deliberately independent of contracts, paths and investigation data.
_ENTRIES: dict[str, tuple[str, str]] = {
    "conclusion_binding": (
        "A conclusion frame does not match the pinned question or its evidence.",
        "Compare the request, plan, claim and response seals against the retained pins.",
    ),
    "conclusion_checker_timeout": (
        "The conclusion checker exceeded its reservation.",
        "Retain the attempt and review the remaining budget before retrying.",
    ),
    "conclusion_checker_unavailable": (
        "The pinned conclusion checker could not start.",
        "Check that the verified platform wheel and executable are available.",
    ),
    "conclusion_installation": (
        "The checker or its proof inventory differs from the required installation.",
        "Restore the pinned wheel and check its build receipt before replay.",
    ),
    "conclusion_invalid": (
        "A conclusion record is malformed or noncanonical.",
        "Validate the exact fields, types and canonical encoding for this protocol.",
    ),
    "conclusion_limit": (
        "The conclusion exceeds a checker or reservation limit.",
        "Check complete frame sizes, work and time against the frozen limits.",
    ),
    "conclusion_protocol": (
        "The checker exited unsuccessfully or returned an invalid sequence of frames.",
        "Inspect the checker version, exit status and response framing before replay.",
    ),
    "conclusion_unsupported": (
        "The requested semantics, protocol or claim form is unsupported.",
        "Check the installed proof inventory and the frozen claim profile.",
    ),
    "conclusion_roster": (
        "The supplied premises differ from the required query roster.",
        "Check for duplicate, missing, extra or substituted query identities.",
    ),
    "conclusion_evidence_invalid": (
        "A certificate or displayed result failed its check.",
        "Reconstruct the pinned question and recheck each original premise.",
    ),
    "scope_required": (
        "A required scope decision or authorization is missing.",
        "Check authority, members, edition, units and assigned checks. Only use --exploratory for authorized exploratory work.",
    ),
    "vault_busy": ("Another process has locked this private vault.", "Retry after that process finishes."),
    "reference_invalid": (
        "The reference must identify a receipt in the private vault.",
        "Use --ref audit or another short lowercase name.",
    ),
    "reference_exists": (
        "This reference already has a receipt.",
        "Check --status. Resume or choose another reference.",
    ),
    "binding_mismatch": (
        "A record differs from its authenticated binding.",
        "Check the assignment, authorized view and predecessor pins.",
    ),
    "record_invalid": (
        "The supplied record does not meet its contract.",
        "Check required fields, types, keys and canonical encoding.",
    ),
    "profile_limit": (
        "The request exceeds the supported limits.",
        "Check the frozen profile before dispatch.",
    ),
    "independence_lost": (
        "The required separation between roles is unavailable.",
        "Preserve exposure history and obtain an eligible assignment.",
    ),
    "commitment_conflict": (
        "The proposed transition conflicts with a stored commitment.",
        "Recover the original receipt using the identical authorized request.",
    ),
    "coverage_mismatch": (
        "The work and the expected inventory differ.",
        "Check missing, extra and repeated obligations.",
    ),
    "guard_changed": (
        "A guard differs from the independently established requirement.",
        "Recheck the eligibility rule, inputs and recorded decision.",
    ),
    "reader_unqualified": (
        "Independent reader checks are incomplete.",
        "Verify the installation, controls and shared decoder checks.",
    ),
    "review_stale": (
        "The finding or its retained review evidence no longer matches the authenticated record.",
        "Recheck the handoff, review history and evidence before disclosing the decision.",
    ),
    "restore_invalid": (
        "The relocated evidence failed destination verification.",
        "Check the complete file inventory, private permissions, destination grant and deadline.",
    ),
    "host_denied": ("The host could not authorize access.", "Verify the host grant and the approved scope."),
    "control_failed": (
        "The synthetic result differs from the independent expectation.",
        "Resolve the discrepancy before using live inputs.",
    ),
    "declaration_missing": (
        "Missing reconcile.json.",
        "Create the declaration beside the authorized inputs.",
    ),
    "declaration_invalid_ids": ("Invalid identifiers.", "Provide unique exact text identifiers."),
    "declaration_invalid_path": (
        "Invalid inspection path.",
        "Check the file exists and use its authorized basename.",
    ),
    "declaration_invalid_claim": ("Invalid table claim.", "Choose sum, count, min, max or mean."),
    "declaration_unknown_field": ("The declaration has an unsupported field.", "Consult the profile schema."),
    "reconciliation_timeout": (
        "The proof checker exceeded its deadline. No result was accepted.",
        "Check the installation and available resources before resuming the checkpoint.",
    ),
    "revision_blocked": (
        "The later edition has a verdict listed in the declared blocking policy.",
        "Check the detailed comparison and preserve the trusted baseline.",
    ),
    "reconciliation_invalid": (
        "The declaration or a local table does not meet the bounded reconciliation profile.",
        "Check file names, dialect, columns, sizes and exact text IDs against the installed guide.",
    ),
    "reconciliation_mismatch": (
        "A plan, reader, checkpoint or evidence binding did not match.",
        "Restore the independently pinned inputs and original receipt or start a new plan.",
    ),
    "population_required": (
        "The expected groups, IDs or basis are missing.",
        "Obtain the authorized population and exactness rule before calculating any totals.",
    ),
    "reconciliation_unverified": (
        "The exact calculation or its proof could not be verified.",
        "Check the pinned installation, proof and inputs before relying on any result.",
    ),
    "native_binding_invalid": (
        "A native input or asset binding is invalid.",
        "Check the frozen bindings and independently pinned assets.",
    ),
    "native_unsupported": (
        "This claim is not supported by the native route.",
        "Use an applicable supported route and its required checks.",
    ),
    "native_limit": (
        "Native work exceeded a supported bound.",
        "Inspect the claim and declared limits before running again.",
    ),
    "native_mismatch": (
        "Native results or evidence did not agree.",
        "Investigate the mismatch before accepting any decision.",
    ),
    "native_sample_invalid": (
        "The native sampling receipt or selection is invalid.",
        "Recheck the committed candidate, selection and independent verification.",
    ),
    "native_regression_mismatch": (
        "Native regression results differ from the expected results.",
        "Investigate the inputs and expected results before proceeding.",
    ),
    "engine_invalid": (
        "The installed engine or its response is invalid.",
        "Check the installed engine, proof and request bindings.",
    ),
    "engine_mismatch": (
        "Engine evidence does not agree with the expected binding.",
        "Inspect the engine and independently pinned evidence.",
    ),
    "engine_unavailable": (
        "The required engine is unavailable.",
        "Install the required verified engine and check its bindings.",
    ),
    "engine_timeout": (
        "The engine did not finish within its deadline.",
        "Inspect the work budget and retry if appropriate.",
    ),
    "stream_invalid": (
        "The streamed input or execution is invalid.",
        "Check the stream, its bindings and execution limits.",
    ),
    "stream_mismatch": (
        "Streamed inputs, results or evidence do not agree.",
        "Investigate the complete mismatch before accepting results.",
    ),
    "stream_transfer_invalid": (
        "The portable stream transfer failed validation.",
        "Check the trusted digest, files and transfer bindings.",
    ),
    "stream_delivery_preflight": (
        "Stream delivery did not pass its preflight.",
        "Check destination, storage and delivery requirements.",
    ),
    "stream_formatter_unsupported": (
        "The formatter is not supported for this streamed operation.",
        "Use a supported formatter for the declared output.",
    ),
    "rules_invalid": (
        "The declared rule set is invalid.",
        "Correct the rule set using the reported validation details.",
    ),
    "rows_invalid": (
        "Rows do not meet the declared input requirements.",
        "Correct the rows or their declared schema.",
    ),
    "unit_too_large": (
        "A unit exceeds the permitted work bound.",
        "Inspect the unit and the applicable declared limits.",
    ),
    "solver_missing": (
        "The requested solver is unavailable.",
        "Install the required solver and retry the check.",
    ),
    "invalid_timeout": (
        "The requested solver timeout is invalid.",
        "Provide a timeout accepted by the solver interface.",
    ),
    "unknown_engine": ("The requested solver engine is not recognized.", "Select a supported solver engine."),
    "problem_too_large": (
        "The problem exceeds the supported work bound.",
        "Inspect the claim and input size; do not treat it as decided.",
    ),
    "missing_value": ("A required value is missing.", "Check the source value and declared missing codes."),
    "not_a_number": (
        "A required numeric value could not be parsed.",
        "Check the original value and the declared numeric format.",
    ),
    "unlisted_code": (
        "A value is not among the declared codes.",
        "Check the source and the declared allowed codes.",
    ),
    "decimals_unclear": (
        "The printed value does not determine the required decimal precision.",
        "Check the source spelling and precision rules.",
    ),
    "negative_radius": ("An uncertainty radius is negative.", "Check the source and declared radius."),
    "not_whole": (
        "A value required to be whole is not whole.",
        "Check the value and the declared whole-number requirement.",
    ),
    "outside_range": (
        "A value falls outside its declared range.",
        "Check the original value and the declared range.",
    ),
    "nothing_selected": (
        "A required selection contains no values.",
        "Check the selection and source records.",
    ),
    "missing_key": ("A required record key is missing.", "Check the declared keys and source records."),
    "repeated_key": (
        "A record key is repeated.",
        "Resolve the duplicate against the source and declared keys.",
    ),
    "unexpected_records": (
        "The records do not match the declared expectation.",
        "Reconcile the records with the declared frame.",
    ),
    "repeated_row": (
        "A reported table has more than one row.",
        "Reconcile the reported rows with the source.",
    ),
    "no_records": ("A required record table has no rows.", "Check the source and declared frame."),
    "too_many_splits": (
        "The solver exceeded its case-splitting bound.",
        "Inspect the problem and its configured limits; do not treat it as decided.",
    ),
    "too_many_cases": (
        "The problem exceeds the allowed number of cases.",
        "Inspect the claim and case limit; do not treat it as decided.",
    ),
    "number_too_long": (
        "A number exceeds a solver size bound.",
        "Inspect the source values and solver limits.",
    ),
    "solver_gave_up": (
        "The solver did not decide the problem.",
        "Investigate the solver outcome; do not cite it as decided.",
    ),
    "timeout": (
        "The solver reached its time limit.",
        "Inspect the budget and retry if appropriate; do not cite it as decided.",
    ),
    "certificate_too_large": (
        "The certificate exceeds its allowed size or work bound.",
        "Inspect the problem and certificate limits.",
    ),
    "value_not_tested": (
        "The reading's value was not tested for a decision.",
        "Inspect the reading and its certificate; do not infer a verdict.",
    ),
    "declared_late": (
        "The reading was declared late under the applicable rules.",
        "Review its timing and the contract's lateness rules.",
    ),
}


# Additional entries are static summaries reviewed against their emitters.
_ENTRIES.update(
    {
        "claim_unknown": (
            "The requested claim is not declared.",
            "Select a claim declared in the applicable rules.",
        ),
        "reading_unknown": (
            "The requested reading is not declared for the claim.",
            "Select a reading declared for that claim.",
        ),
        "no_row": ("A required reported table has no row.", "Check the reported table and its source."),
        "attestation_incomplete": (
            "The attestation lacks required checks.",
            "Have an independent verifier complete the missing checks and attest again.",
        ),
        "attestation_outdated": (
            "The attestation or edition no longer matches the current state.",
            "Inspect the current candidate and complete the required fresh attestation or promotion.",
        ),
        "attestation_subject_mismatch": (
            "The attestation identifies a different subject.",
            "Have a verifier check and attest the current subject.",
        ),
        "candidate_mismatch": (
            "The candidate does not match its required evidence or trust bindings.",
            "Investigate and rebuild the candidate before independent attestation.",
        ),
        "certificate_invalid": (
            "A solver answer failed its certificate check.",
            "Do not accept the answer; report the failure as a Bettong defect.",
        ),
        "checker_changed": (
            "The checker or a pinned checker file changed.",
            "Restore the pinned checker and use a fresh process, or declare a new contract version.",
        ),
        "checker_file_unlisted": (
            "The checker loaded a file outside its declared file list.",
            "Declare the checker and required helpers in the contract.",
        ),
        "checker_missing": (
            "A required lab checker was not supplied.",
            "Supply the required checker and rerun the phase.",
        ),
        "contract_drift": (
            "A contract differs from its frozen or opened content.",
            "Restore the pinned contract or create a new contract version.",
        ),
        "contract_invalid": (
            "The contract does not meet its validation requirements.",
            "Inspect the validation details and correct the contract.",
        ),
        "contract_mismatch": (
            "An audit was made under a different contract.",
            "Rebuild the audit under the applicable contract.",
        ),
        "contract_not_frozen": (
            "The required contract is not frozen.",
            "Freeze the contract or restore the ledger that pinned it.",
        ),
        "contract_pin_mismatch": (
            "The contract does not match its frozen pin.",
            "Restore the frozen contract text and verify its ledger binding.",
        ),
        "contract_unsealed": (
            "The contract is not sealed with its content hash.",
            "Freeze the contract using the supported workflow.",
        ),
        "conversion_invalid": (
            "Conversion inputs or the frozen conversion rules are invalid or disagree.",
            "Check source spelling, occurrence order, units and exact conversion rules.",
        ),
        "correction_not_supported": (
            "The requested correction is not supported by the recorded history.",
            "Restore the history or use a correction supported by an independent finding.",
        ),
        "data_in_repository": (
            "The destination is exposed to a remote-backed Git checkout.",
            "Use a safely ignored destination or one outside the checkout.",
        ),
        "data_root_not_absolute": (
            "The data root is not an absolute path.",
            "Provide an absolute data-root path.",
        ),
        "data_root_not_writable": (
            "The data directory is not writable.",
            "Check the directory and its permissions.",
        ),
        "data_root_shared": (
            "The data root contains state for multiple investigations.",
            "Use a separate data root for each investigation.",
        ),
        "duplicate_source": (
            "Multiple source requests yielded identical bytes.",
            "Request each distinct source file once.",
        ),
        "duplicate_unit": ("The expected units include a duplicate.", "List each expected unit once."),
        "edition_elsewhere": (
            "The recorded edition is not in this data root.",
            "Use the data root that promoted the edition.",
        ),
        "evidence_missing": (
            "The required evidence has not been recorded.",
            "Complete the required checking phase and verify the evidence is present.",
        ),
        "example_changed": (
            "The worked example or one of its pinned files is missing or changed.",
            "Restore the pinned files or use a new contract version.",
        ),
        "example_outside": (
            "The example is outside its permitted contract folder.",
            "Place the example and its files beside the contract as required.",
        ),
        "explanation_unknown": (
            "No reviewed explanation is available for the supplied code.",
            "Consult the original error in a safe environment.",
        ),
        "exploratory_not_promotable": (
            "A preliminary manifest cannot be attested as a final result.",
            "Freeze the contract and run the investigation under it.",
        ),
        "formatter_missing": (
            "A required formatter was not supplied.",
            "Supply the formatter used for the candidate and rerun the check.",
        ),
        "frozen_contract_missing": (
            "A frozen ledger version has no matching contract file.",
            "Restore the frozen contract from trusted history.",
        ),
        "git_check_failed": (
            "Git protection for the destination could not be established.",
            "Repair the Git checkout or use an appropriate destination outside it.",
        ),
        "interrupted": ("The command was interrupted.", "Check its state and retry if appropriate."),
        "invalid_timeout": (
            "The timeout is not a positive finite duration.",
            "Provide a supported positive timeout.",
        ),
        "ledger_missing": (
            "The required ledger is missing.",
            "Restore the appropriate ledger or use the matching data root.",
        ),
        "no_negative_controls": (
            "The required negative controls do not include a contradictory expected outcome.",
            "Add a suitable negative control under the applicable contract.",
        ),
        "no_promoted_edition": (
            "There is no promoted edition to correct.",
            "Check the edition state and promote an eligible edition first.",
        ),
        "no_synthetic_cases": (
            "The lab did not provide synthetic cases.",
            "Provide synthetic cases before running its demo.",
        ),
        "not_verifier": (
            "The acting role is not the required verifier.",
            "Use a verifier in an independent session.",
        ),
        "operator_unknown": (
            "The operator sessions are not known, so separation cannot be established.",
            "Supply the recorded operator sessions for the subject.",
        ),
        "population_invalid": (
            "The population search, projection or allocation is invalid or unverifiable.",
            "Reconcile the complete pinned projections and frozen bounds.",
        ),
        "preliminary_not_allowed": (
            "The contract does not allow a preliminary manifest.",
            "Use an applicable frozen contract and its publication rules.",
        ),
        "python_unsupported": (
            "This operation requires a supported Python version.",
            "Use the Python version required by the installed Bettong release.",
        ),
        "reason_missing": (
            "The correction lacks a required reason.",
            "Provide the reason for the correction.",
        ),
        "replay_inconclusive": (
            "Replay did not establish a complete verified result.",
            "Inspect the replay evidence and unresolved checks; do not cite it as fully verified.",
        ),
        "same_session": (
            "The requested role or judgment is not independent of prior participation.",
            "Use an appropriately independent role and fresh session.",
        ),
        "solver_missing": (
            "The required solver is unavailable.",
            "Install the solver required by the contract and retry.",
        ),
        "store_closed": ("The store is closed.", "Reopen the store before writing."),
        "store_locked": (
            "Another writer holds the store lock.",
            "Wait for the other writer to finish before retrying.",
        ),
        "store_readonly": (
            "The store is open read-only.",
            "Open it for writing if the operation is authorized.",
        ),
        "stream_formatter_unsupported": (
            "The stream operation does not support the requested formatter.",
            "Use the built-in formatter required by the streaming profile.",
        ),
        "trusted_digest_mismatch": (
            "A supplied trust digest does not match the applicable evidence or operation.",
            "Check the independent trust anchor and the evidence it is meant to identify.",
        ),
        "worked_example_mismatch": (
            "The worked example and independent check disagree.",
            "Investigate against the source documents; do not edit either solely to force agreement.",
        ),
    }
)


_ENTRIES.update(
    {
        "actor_invalid": (
            "The acting identity or role is invalid.",
            "Provide a known role and nonempty agent and session IDs.",
        ),
        "adapter_failed": (
            "A lab adapter failed.",
            "Inspect the adapter failure and correct the adapter before retrying.",
        ),
        "attestation_not_recorded": (
            "The required matching attestation is not recorded or cannot be reconciled.",
            "Restore the matching ledger and evidence or have an independent verifier attest again.",
        ),
        "audit_mismatch": (
            "The audit differs from its required evidence or rebuild.",
            "Investigate the mismatch and rebuild the affected phases.",
        ),
        "budget_exceeded": (
            "The operation would exceed an applicable budget.",
            "Stop and inspect the budget and required work under the contract.",
        ),
        "citation_not_found": (
            "A citation was invalid or its quotation was not found.",
            "Check the citation and quote the source text accurately.",
        ),
        "claim_coverage_below_minimum": (
            "The named claims lack sufficient decided coverage.",
            "Inspect the missing units and applicable coverage requirement.",
        ),
        "claim_invalid": (
            "The claim result violates its declared requirements.",
            "Correct the checker and rebuild its results.",
        ),
        "command_changed": (
            "A pinned program or command differs from its recorded binding.",
            "Restore the pinned program or establish a new applicable binding and rerun affected checks.",
        ),
        "command_not_allowed": (
            "The requested command or timeout is not permitted by the contract.",
            "Use the contract's declared independent command and timeout.",
        ),
        "contract_missing": (
            "The required contract could not be found.",
            "Supply or restore the applicable contract.",
        ),
        "contract_version_frozen": (
            "The contract version is already frozen.",
            "Restore the frozen text or create a new contract version.",
        ),
        "contract_version_older": (
            "The contract version is older than the promoted edition's version.",
            "Use the applicable current contract for the operation.",
        ),
        "contradiction_in_doubt": (
            "A contradiction remains in doubt.",
            "Complete independent review and resolve the finding before qualification.",
        ),
        "contradictions_unreviewed": (
            "Required contradictions have not been reviewed.",
            "Complete the required independent contradiction reviews.",
        ),
        "correction_not_opened": (
            "A promoted edition exists without the required open correction.",
            "Open an authorized correction and rerun its required phases.",
        ),
        "correspondence_invalid": (
            "The correspondence inputs or comparison are invalid.",
            "Check the ordered frame, source spelling, units and reader agreement.",
        ),
        "count_mismatch": (
            "Stored counts differ from the evidence.",
            "Investigate and rebuild the audit from the evidence.",
        ),
        "csv_column_unknown": (
            "A requested CSV column is not available in evidence rows.",
            "Choose a supported declared CSV column.",
        ),
        "data_env_invalid": (
            "The configured data environment variable name is invalid.",
            "Use a permitted uppercase environment variable name.",
        ),
        "data_root_missing": (
            "The required data root does not exist.",
            "Check the data-root path and restore or create it as appropriate.",
        ),
        "data_root_unsafe": (
            "The data root is not a safe real directory.",
            "Use the real directory holding the store and check its identity.",
        ),
        "disclosure_denied": (
            "The requested disclosure or summary is not permitted for this edition or destination.",
            "Check the edition, privacy restrictions and destination.",
        ),
        "document_changed": (
            "A pinned document file is missing or changed.",
            "Restore the pinned document or declare a new contract version.",
        ),
        "earlier_results_missing": (
            "A required earlier edition result or its inputs are missing.",
            "Restore the original ledger and complete store from trusted history.",
        ),
        "edition_committed": (
            "A private edition has already been committed.",
            "Check the delivery or resume it against the trusted promotion event.",
        ),
        "edition_contract_missing": (
            "The publication's contract cannot be found.",
            "Restore the contract under which the edition was made.",
        ),
        "edition_not_in_ledger": (
            "No readable ledger records this file as a promoted edition.",
            "Restore and verify the correct ledger and edition evidence.",
        ),
        "edition_unpublished": (
            "A recorded publication or retirement notice is missing or inconsistent.",
            "Reconcile the publication with the ledger and restore or complete promotion safely.",
        ),
        "editions_invalid": (
            "The edition plan, reader data, receipt or encoding is invalid.",
            "Reconcile the edition inputs and recorded bindings.",
        ),
        "event_field_reserved": (
            "An event attempted to set fields reserved for the ledger.",
            "Remove reserved fields and let the ledger supply them.",
        ),
        "evidence_mismatch": (
            "Evidence and its required index or recorded facts do not agree.",
            "Investigate the mismatch and rebuild the affected checking and audit phases.",
        ),
        "example_incomplete": (
            "The worked example is missing required content.",
            "Have the author complete it independently from the documents.",
        ),
        "example_missing": (
            "The ledger has no matching author record for the worked example.",
            "Have the appropriate author record the required example.",
        ),
        "example_objection": (
            "The worked example contains unresolved objections.",
            "Examine the objections and source documents and correct what is wrong.",
        ),
        "fetch_failed": (
            "A source fetch did not complete successfully.",
            "Inspect the fetch failure and source configuration before retrying.",
        ),
        "field_unknown": (
            "A requested field is not recognized in the applicable declaration.",
            "Use a field declared for the operation.",
        ),
        "file_exists": (
            "The requested new file already exists.",
            "Choose an unused destination and preserve existing evidence.",
        ),
        "file_missing": (
            "A required file or parent directory is missing.",
            "Check the path and restore or create the required file or directory as appropriate.",
        ),
        "file_unreadable": (
            "A required file cannot be read as a regular file.",
            "Check the file type, path and permissions.",
        ),
        "findings_missing": (
            "Required findings or review assets are missing or disagree with a rebuild.",
            "Restore and verify the original review and qualification assets.",
        ),
        "formatter_invalid": (
            "The supplied formatter or its output is invalid.",
            "Check the formatter binding and correct the formatter.",
        ),
        "formatter_unavailable": (
            "The specified formatter could not be loaded.",
            "Check that the declared formatter is importable and correctly named.",
        ),
        "frame_mismatch": (
            "The population frame does not match its required binding or earlier phase.",
            "Investigate the frame and rerun affected phases from the appropriate reader step.",
        ),
        "golden_drift": (
            "A golden file or its contents differ from the pinned contract.",
            "Restore the pinned golden file or use an authorized new contract version.",
        ),
        "golden_too_large": (
            "The golden regression declaration exceeds its supported size.",
            "Reduce the golden fixture within the declared limits.",
        ),
        "host_not_registered": (
            "An allowed host has no registered source endpoint.",
            "Reconcile the allowed hosts and registered endpoints.",
        ),
        "internal": (
            "An unexpected internal condition or failure occurred.",
            "Preserve safe diagnostic information and report the failure for investigation.",
        ),
        "invalid_command": (
            "The independent command is malformed.",
            "Supply the executable and its arguments in the required command format.",
        ),
        "invalid_digest": (
            "A digest or key is not a valid lowercase SHA-256 value.",
            "Supply the correct 64-character lowercase SHA-256 value.",
        ),
        "invalid_json": (
            "The supplied JSON is invalid or violates JSON input constraints.",
            "Provide valid UTF-8 JSON with unique keys and finite values.",
        ),
        "invalid_pointer": (
            "The requested store pointer is not recognized.",
            "Use a supported pointer name.",
        ),
        "invalid_rational": (
            "A rational number is malformed or exceeds its supported form.",
            "Provide a supported integer, fraction or plain decimal representation.",
        ),
        "invalid_usage": (
            "The recorded usage counters are malformed.",
            "Provide valid nonnegative counters in the required fields.",
        ),
        "investigation_mismatch": (
            "The ledger or evidence belongs to a different investigation.",
            "Use and verify the ledger and evidence for the intended investigation.",
        ),
        "kit_not_empty": (
            "The replay kit destination is not new or empty.",
            "Choose an unused or empty permitted destination.",
        ),
        "kit_unlisted_file": (
            "The kit contains evidence not listed by its audit.",
            "Do not rely on the kit; obtain or build a complete verified copy.",
        ),
        "lateness_mismatch": (
            "The reading or decision timing does not match the recorded ledger.",
            "Restore the original evidence and ledger and rerun affected checks.",
        ),
        "ledger_moved": (
            "The ledger changed during an operation.",
            "Re-read the ledger and retry against its current verified head.",
        ),
        "ledger_symlinked": ("The ledger path is a symbolic link.", "Use the verified real ledger path."),
        "ledger_tampered": (
            "The ledger does not verify.",
            "Stop using it and restore a verified ledger from trusted history.",
        ),
        "ledger_torn": (
            "The ledger ends with a partial append.",
            "Follow ledger recovery instructions and preserve the verified complete lines.",
        ),
        "not_canonical": (
            "The payload cannot be represented as canonical JSON.",
            "Use supported JSON values and canonical encoding.",
        ),
        "not_qualified": (
            "The investigation has not passed the required qualification checks.",
            "Inspect the failed or missing checks and complete qualification.",
        ),
        "object_corrupt": (
            "A stored object does not match its digest or integrity requirements.",
            "Restore the original object from a trusted source and verify it.",
        ),
        "object_missing": (
            "The requested object or evidence record cannot be found.",
            "Check the digest and restore or ingest the correct object.",
        ),
        "object_too_large": (
            "An object or pack exceeds a supported size limit.",
            "Inspect the applicable limit and provide or restore a valid object.",
        ),
        "out_of_frame": (
            "A result refers to a claim or unit outside the declared frame.",
            "Reconcile the expected frame and keep only authorized claim-unit pairs.",
        ),
        "pack_invalid": (
            "An evidence pack is malformed.",
            "Provide a valid pack in the required canonical format.",
        ),
        "path_unsafe": (
            "A path fails the applicable safety requirements.",
            "Inspect the path and use a safe real destination.",
        ),
        "phase_out_of_order": (
            "A prerequisite phase is missing or the operation is out of order.",
            "Complete and verify the required preceding phase first.",
        ),
        "platform_unsupported": (
            "The platform lacks a required supported capability.",
            "Use a platform and filesystem supported by the operation.",
        ),
        "pointer_corrupt": (
            "A stored pointer is corrupt.",
            "Restore or reset it to a verified asset using the supported workflow.",
        ),
        "pointer_refused": (
            "Validation rejected the asset for a pointer.",
            "Correct and validate the asset before updating the pointer.",
        ),
        "previous_version_not_frozen": (
            "The preceding contract version is not frozen as required.",
            "Freeze the preceding version or correct the version sequence.",
        ),
        "projection_invalid": (
            "The diagnostic projection or its binding is invalid.",
            "Reconcile the complete projection, format and trusted receipt.",
        ),
        "publication_conflict": (
            "A publication destination conflicts with recorded or expected content.",
            "Reconcile the current promotion and destination without overwriting existing evidence.",
        ),
        "publication_malformed": (
            "A publication file could not be verified.",
            "Restore the correct publication from trusted evidence or resolve the invalid file safely.",
        ),
        "readers_disagree": (
            "Independent readers disagree or changed after comparison.",
            "Investigate the differences and repeat the complete reader comparison.",
        ),
        "reading_not_supported": (
            "A declared reading is unsupported by its cited documents or rules.",
            "Correct the reading or cite its support in an appropriate contract version.",
        ),
        "record_too_large": (
            "An evidence record exceeds the supported size limit.",
            "Inspect the record and declared unit boundaries before rebuilding evidence.",
        ),
        "redecider_failed": (
            "The independent re-decider failed to provide a usable answer.",
            "Inspect the declared independent command, timeout and failure details.",
        ),
        "redecider_missing": (
            "The required independent re-decider is unavailable.",
            "Install or provide the binary named by the applicable contract.",
        ),
        "redirect_limit": (
            "Source fetching exceeded the permitted redirect limit.",
            "Use an allowed direct source endpoint if appropriate.",
        ),
        "registry_invalid": (
            "The data-source registry is invalid.",
            "Correct the registry and its source IDs and references.",
        ),
        "relative_data_path": (
            "A data path includes a prohibited relative parent step.",
            "Use an absolute data path under the declared data root.",
        ),
        "reports_invalid": (
            "Report inputs, comparison or ledger bindings are invalid.",
            "Reconcile the report inputs, comparison and ledger bindings.",
        ),
        "request_invalid": (
            "The source request list or one of its requests is invalid.",
            "Correct the declared source requests and their source IDs.",
        ),
        "restricted_source": (
            "The requested operation is incompatible with source privacy restrictions.",
            "Use the authorized private workflow and applicable restrictions.",
        ),
        "role_not_allowed": (
            "The acting role is not permitted to perform the phase.",
            "Use an authorized role and satisfy session independence requirements.",
        ),
        "rule_not_effective": (
            "No declared reading applies to the unit's effective date.",
            "Check the date and applicable rules and source documents.",
        ),
        "scaffold_collision": (
            "Scaffolding would collide with existing files.",
            "Choose another destination or resolve the existing files safely.",
        ),
        "schema_invalid": (
            "An input does not match its required schema.",
            "Inspect the validation details and correct the input.",
        ),
        "second_method_missing": (
            "A required independent second method was not supplied.",
            "Supply the required independent method and rerun the phase.",
        ),
        "second_reader_changed": (
            "A pinned second-reader file is missing or changed.",
            "Restore the pinned reader or use a properly declared new version.",
        ),
        "second_reader_failed": (
            "The second reader did not complete successfully.",
            "Inspect its private failure details and correct the reader before retrying.",
        ),
        "second_reader_invalid": (
            "The second reader produced invalid output.",
            "Correct the reader output and repeat the independent comparison.",
        ),
        "second_reader_missing": (
            "The second reader or a required program could not be started.",
            "Restore or install the declared reader and check its command.",
        ),
        "second_reader_timeout": (
            "The second reader exceeded its deadline.",
            "Inspect its performance and the applicable contract timeout.",
        ),
        "sensitivity_invalid": (
            "Sensitivity analysis inputs or comparison are invalid.",
            "Reconcile the sensitivity inputs and declared comparison.",
        ),
        "shared_file_invalid": (
            "Existing shared scaffold files fail validation.",
            "Repair or safely resolve the shared files before scaffolding.",
        ),
        "slug_invalid": (
            "The investigation slug is invalid or reserved.",
            "Choose a valid unused slug in the required format.",
        ),
        "source_invalid": (
            "A declared source or source reference is invalid.",
            "Correct the source declaration and use an allowed source reference.",
        ),
        "source_not_registered": (
            "A request names an unregistered source.",
            "Register the applicable source before requesting it.",
        ),
        "state_mismatch": (
            "Saved run state does not match the contract or recognized checkpoint.",
            "Restore the matching trusted state and inspect the checkpoint.",
        ),
        "store_cap_exceeded": (
            "The store or required private scratch would exceed its available cap.",
            "Inspect storage admission and authorized capacity before proceeding.",
        ),
        "store_path_unsafe": (
            "The store or scratch path has unsafe or unexpected contents.",
            "Inspect the real store and scratch paths and restore a safe layout.",
        ),
        "synthetic_mismatch": (
            "Synthetic checker verdicts differ from their expected outcomes.",
            "Investigate the cases and checker before relying on its results.",
        ),
        "system_invalid": (
            "The supplied exact rational system or problem is invalid.",
            "Correct the system structure, variables and exact rational inputs.",
        ),
        "target_missing": (
            "The required target directory does not exist.",
            "Create the permitted target directory or correct the path.",
        ),
        "unexpected_unit": (
            "A result contains a unit outside the declared expected set.",
            "Reconcile the unit against the contract and evidence.",
        ),
        "usage_invalid": (
            "Command arguments or their combination are invalid.",
            "Check the command help and provide valid arguments.",
        ),
        "validation_input_missing": (
            "Validation requires additional supporting inputs.",
            "Supply the required contract, audit or evidence inputs together.",
        ),
        "verdict_mismatch": (
            "A declared decision or verdict is invalid or inconsistent.",
            "Investigate and rebuild the affected evidence before using it.",
        ),
        "verdicts_disagree": (
            "Independent verdicts disagree.",
            "Investigate the difference against source evidence; do not force agreement.",
        ),
        "worker_failed": (
            "A worker failed or did not return a valid response.",
            "Inspect the worker failure and retry only after resolving it.",
        ),
        "write_failed": (
            "A required output could not be written or committed.",
            "Check the destination, capacity and operation state before retrying.",
        ),
    }
)


_ENTRIES.update(
    {
        "attestation_mismatch": (
            "The attestation does not match the manifest or its recorded review facts.",
            "Reconcile the attestation with the independently verified manifest and review evidence.",
        ),
        "claim_digest_mismatch": (
            "The claim digest does not match manifest content.",
            "Check the independently trusted claim digest and the manifest bytes.",
        ),
        "csv_mismatch": (
            "The published CSV differs from a rebuild of its evidence.",
            "Investigate and rebuild the CSV from verified evidence.",
        ),
        "derivation_mismatch": (
            "Derived publication text differs from its evidence.",
            "Investigate the derivation and rebuild it from verified evidence.",
        ),
        "draft_has_claims": (
            "A draft manifest contains publication claims or files that it must not contain.",
            "Correct the draft manifest under the declared publication rules.",
        ),
        "duplicate_record": (
            "The input contains duplicate evidence records.",
            "Reconcile duplicates against the source and declared frame.",
        ),
        "edition_missing": (
            "A required promoted edition file is missing.",
            "Restore the correct edition from trusted publication history.",
        ),
        "evidence_inconsistent": (
            "An evidence record is internally inconsistent with its required fields or source.",
            "Investigate its bindings and rebuild evidence from the source.",
        ),
        "expected_units_invalid": (
            "The expected-unit declaration is invalid.",
            "Correct the claim and unit pairs against the contract.",
        ),
        "figure_mismatch": (
            "A figure is missing, unexpected or differs from regeneration.",
            "Investigate the formatter and rebuild the figure from verified evidence.",
        ),
        "file_mismatch": (
            "A publication file does not match its manifest digest.",
            "Restore the verified file or rebuild the publication.",
        ),
        "file_name_invalid": (
            "The manifest lists a disallowed publication filename.",
            "Use only the filenames permitted by the publication format.",
        ),
        "finding_invalid": (
            "A review finding is malformed or inconsistent.",
            "Correct the finding and its required review bindings.",
        ),
        "host_not_allowed": (
            "The source host is not allowed by the contract.",
            "Use a source endpoint permitted by the applicable contract.",
        ),
        "kit_audit_mismatch": (
            "The replay kit and audit do not agree.",
            "Investigate the kit, audit and complete evidence before relying on them.",
        ),
        "kit_digest_mismatch": (
            "A replay-kit file does not match its expected digest.",
            "Restore a verified kit from trusted evidence.",
        ),
        "kit_missing_file": ("A required replay-kit file is missing.", "Restore the complete verified kit."),
        "kit_not_qualified": (
            "The kit's publication fails a required qualification gate.",
            "Inspect the gate failures and complete the required checks.",
        ),
        "kit_path_unsafe": (
            "The kit path is not a safe real directory.",
            "Use a verified real kit directory.",
        ),
        "kit_source_uncited": (
            "The manifest omits a source used by the evidence.",
            "Reconcile the source citations and rebuild the manifest.",
        ),
        "kit_sums_invalid": (
            "The kit checksum list is invalid or inconsistent.",
            "Restore a complete verified kit with its correct checksum list.",
        ),
        "kit_too_large": (
            "A kit file or pack exceeds a supported limit.",
            "Inspect the applicable kit limits and rebuild a valid kit.",
        ),
        "lab_claim_unsupported": (
            "The selected execution plan cannot use a lab callback claim.",
            "Use supported declared rules and the applicable independent checks.",
        ),
        "ledger_required": (
            "The private replay requires its recorded ledger.",
            "Supply the matching verified ledger under the private workflow.",
        ),
        "not_promotable": (
            "The candidate failed one or more promotion gates.",
            "Resolve the failed gates, then qualify and attest again.",
        ),
        "observation_invalid": (
            "An observation violates the declared frame or input requirements.",
            "Correct or reconcile the observations against the contract.",
        ),
        "payload_mismatch": (
            "A derivation payload does not match its recorded reference.",
            "Restore the pinned payload and verify its evidence binding.",
        ),
        "port_not_allowed": (
            "The source URL uses a port not allowed by fetch policy.",
            "Use a permitted endpoint under the contract's source policy.",
        ),
        "reference_mismatch": (
            "The native decisions disagree with the independent reference.",
            "Investigate the complete discrepancy before accepting decisions.",
        ),
        "review_mismatch": (
            "Published review history and totals do not agree.",
            "Restore and reconcile the independent review evidence.",
        ),
        "seal_mismatch": (
            "An evidence seal does not match its content.",
            "Restore the original evidence or rebuild it from verified inputs.",
        ),
        "slow_limit_exceeded": (
            "The frame exceeds its frozen slow-claim solver limit.",
            "Inspect the frame and the committed solver allocation.",
        ),
        "slow_limit_invalid": (
            "The declared slow-claim limit is invalid.",
            "Provide valid limits for declared slow claims under the supported bounds.",
        ),
        "status_not_allowed": (
            "The manifest status is incompatible with the contract mode.",
            "Use a status permitted by the applicable contract.",
        ),
        "superseded_edition_missing": (
            "A required superseded edition file is missing.",
            "Restore the verified earlier edition and its history.",
        ),
        "url_invalid": (
            "The source URL is malformed or contains prohibited characters.",
            "Provide a valid source URL under the fetch policy.",
        ),
        "url_not_https": ("The source URL does not use HTTPS.", "Use a permitted HTTPS source endpoint."),
        "url_userinfo": (
            "The source URL contains user information.",
            "Remove credentials from the URL and use the supported credential mechanism.",
        ),
        "reader_invalid": (
            "The configured reader adapter is malformed or lacks its required interface.",
            "Supply a valid reader adapter using the documented interface.",
        ),
        "reader_unavailable": (
            "The configured reader adapter could not be loaded.",
            "Check that the declared reader is importable and available.",
        ),
        "checker_invalid": (
            "The configured checker adapter is malformed or lacks its required interface.",
            "Supply a valid checker adapter using the documented interface.",
        ),
        "checker_unavailable": (
            "The configured checker adapter could not be loaded.",
            "Check that the declared checker is importable and available.",
        ),
        "validation_failed": (
            "Input or evidence failed validation.",
            "Inspect the validation details in a safe environment and correct the input.",
        ),
        "blocked": (
            "The operation cannot proceed because a required condition is unresolved.",
            "Inspect and resolve the blocking condition before retrying.",
        ),
        "policy_denied": (
            "The requested operation is denied by policy.",
            "Check the applicable contract and policy before proceeding.",
        ),
        "precondition_failed": (
            "A required precondition is missing or not satisfied.",
            "Inspect and satisfy the precondition before retrying.",
        ),
        "invalid_number": (
            "The native engine could not parse a required number.",
            "Check the exact numeric input and its supported format.",
        ),
        "work_limit": (
            "The native engine reached a configured work bound.",
            "Inspect the request and its applicable work limits.",
        ),
        "invalid_problem": (
            "The native engine received an invalid problem.",
            "Check the normalized problem and its constraints.",
        ),
        "unsupported_problem": (
            "The native engine does not support the requested problem shape.",
            "Use a supported route and preserve its required checks.",
        ),
        "invalid_request": (
            "The native engine request is malformed or unsupported.",
            "Check the engine protocol and normalized request.",
        ),
        "arithmetic_disagreement": (
            "Independent native arithmetic checks disagree.",
            "Stop and investigate the discrepancy before accepting a result.",
        ),
        "input_error": (
            "The native engine could not read its input.",
            "Check the input file and its access permissions.",
        ),
        "input_too_large": (
            "The native engine input exceeds its supported size.",
            "Inspect the request and applicable size bounds.",
        ),
        "batch_error": (
            "The native engine batch operation failed.",
            "Inspect the batch inputs, bindings and private diagnostics.",
        ),
        "stream_error": (
            "The native engine stream operation failed.",
            "Inspect the stream inputs, bindings and private diagnostics.",
        ),
        "output_error": (
            "The native engine could not produce its output.",
            "Check the output destination, capacity and engine diagnostics.",
        ),
        "invalid_arguments": (
            "The native engine was invoked with invalid arguments.",
            "Use the documented engine invocation and supported arguments.",
        ),
    }
)


_ENTRIES["unknown_schema"] = (
    "The requested schema is not recognized.",
    "Choose a schema supported by this Bettong release.",
)


def explain(code: str) -> dict[str, str]:
    """Return only reviewed static text; unknown input is never echoed."""
    entry = _ENTRIES.get(code)
    if entry is None:
        raise ValidationError(
            "No explanation is available for this code.",
            code="explanation_unknown",
            next_action="Consult the documentation or the original error in a safe environment.",
        )
    return {"code": code, "description": entry[0], "next_action": entry[1]}
