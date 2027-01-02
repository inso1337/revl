#!/bin/sh
# The formal gate (make formal, ci.yml — see formal/STATUS.md).
#
# 1. the L0/L1/L2 import layering (formal/scripts/layering_gate.py);
# 2. the non-vacuity registry (formal/scripts/nonvacuity_gate.py);
# 3. the oracle summary against the table it restates
#    (formal/scripts/oracle_summary.py, issue #2739);
# 4. lake build over the Lean package;
# 5. CheckAxioms.lean's `#print axioms` output through the axioms gate
#    (no sorryAx, no project-defined axioms, no missing theorem);
# 6. the same axioms gate over harness/Oracle.lean's own `#print axioms`
#    block — that file is outside the RevL library root, so it is outside
#    CheckAxioms.lean and outside the layering gate, and its bridge
#    theorems are what make the differential oracle bite;
# 7. the harness census (formal/harness/diff_corpus.py), which also fails a
#    row kind whose corpus has no accepted or no refused document.
#
# When $GITHUB_STEP_SUMMARY is set, a proof-status table (theorems per
# guarantee, oracle rows, accepted and refused documents per row kind) is
# appended to it on every exit, a failure or a skip included
# (formal/scripts/proof_summary.py, issue #2745).
#
# Steps 1 and 2 need no toolchain and always run. Item 418 step 8: the
# axioms gate cannot tell a load-bearing theorem from a vacuous one, and
# the layering STATUS.md called "enforced by imports" was enforced by
# nothing.
#
# A missing elan/lake skips LOUDLY, with exit code 77, never a false green,
# matching the pre-merge discipline in the Makefile. This lives in a script, not
# Makefile recipe lines, because each recipe line is its own shell: an
# `exit 0` skip-guard inside the Makefile cannot stop the target.
set -e
cd "$(dirname "$0")/.." # formal/

# A summary of a previous run must not pass for this one's.
rm -f .axioms.out .oracle-axioms.out harness/out/row_census.json

summarize() {
  rc=$?
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    python3 scripts/proof_summary.py --exit-code "$rc" \
      >> "$GITHUB_STEP_SUMMARY" || true
  fi
  exit "$rc"
}
trap summarize EXIT

# These two need no toolchain, so they run before the elan guard: a
# machine without lake still gets the layering and non-vacuity verdicts.
python3 scripts/layering_gate.py
python3 scripts/nonvacuity_gate.py
python3 scripts/oracle_summary.py --check

# elan installs lake in ~/.elan/bin and adds that to PATH only from a shell
# profile, so a shell that never sourced it has elan installed and no lake on
# PATH. Look there before calling the toolchain missing (issue #1864).
if ! command -v lake >/dev/null 2>&1 && [ -x "$HOME/.elan/bin/lake" ]; then
  PATH="$HOME/.elan/bin:$PATH"
  export PATH
fi

# Exit 77 (the automake "skipped" code) rather than 0, so a caller can tell a
# skip from a pass: tools/pre_merge.sh prints SKIPPED for it and counts it as
# skipped, never "ok" (issue #2209). `make formal` maps it back to success.
if ! command -v lake >/dev/null 2>&1; then
  echo "SKIP (loud): elan/lake not installed, so the formal proofs were NOT checked"
  exit 77
fi

lake build
lake env lean CheckAxioms.lean > .axioms.out 2>&1 || { cat .axioms.out; exit 1; }
cat .axioms.out
python3 scripts/axioms_gate.py \
  RevL.G1.declared_only_access \
  RevL.G2.linkOK_provision_disjoint \
  RevL.G2.linkOK_requires_closed \
  RevL.G2.realm_separation_admitted \
  RevL.G2.same_realm_conflict_refused \
  RevL.G2.source_linkOK_ir_disjoint \
  RevL.G2.ir_disjoint_iff_source_disjoint \
  RevL.G2.tenants_ir_kept \
  RevL.G2.tenants_ir_disjoint \
  RevL.G2.isolate_entry_is_load_bearing \
  RevL.G2.lost_realm_is_caught_by_kept \
  RevL.G2.template_exclusion_is_load_bearing \
  RevL.G3.depPath_rank_lt \
  RevL.G3.no_dependency_cycles \
  RevL.G3.linkOK_layeredBy_rankOf \
  RevL.G3.linkOK_layered \
  RevL.G3.linkOK_no_cycles \
  RevL.G3.self_provision_refused \
  RevL.G3.mutual_cycle_refused \
  RevL.G3.layering_exists_for_admitted \
  RevL.Lemmas.linkOK_append_tail \
  RevL.Lemmas.linkOK_append_of_admittedOver \
  RevL.Lemmas.append_compose_witness \
  RevL.Lemmas.append_conflict_refused \
  RevL.G4.inverse_or_emit \
  RevL.G5.teardown_registers_nothing \
  RevL.G6.confinement \
  RevL.Semantics.replays_or_discharges \
  RevL.Semantics.phase_lengths_add \
  RevL.Semantics.teardown_length \
  RevL.G7.replay_table \
  RevL.G7.replayed_complete \
  RevL.G7.teardown_replays_all \
  RevL.G7.replayed_sound \
  RevL.G7.teardown_only_witnessed \
  RevL.G7.commit_discharges_transactional \
  RevL.G7.commit_discharges_compensation \
  RevL.G7.commit_replays_only_brackets \
  RevL.G7.abort_replays_every_transactional \
  RevL.G7.bracket_replays_under_every_settling_verdict \
  RevL.G7.teardown_eq_reversed_inverses \
  RevL.G7.compensations_drain_after_the_proof_pass \
  RevL.G7.phase1_is_lifo \
  RevL.G7.phase2_is_lifo \
  RevL.G7.commit_runs_the_bracket_only \
  RevL.G7.abort_runs_the_proof_pass_then_the_drain \
  RevL.G7.verdict_is_load_bearing \
  RevL.G7.commit_discharge_is_not_vacuous \
  RevL.Semantics.disposition_trichotomy \
  RevL.Semantics.halted_strands_every_kind \
  RevL.Semantics.replayed_length \
  RevL.Semantics.book_lengths_add \
  RevL.G7.estop_replays_nothing \
  RevL.G7.estop_discharges_nothing \
  RevL.G7.estop_strands_everything \
  RevL.G7.estop_strands_the_bracket \
  RevL.G7.halt_inventory_is_total \
  RevL.G7.halt_ambiguity_is_at_most_one \
  RevL.G7.halt_books_are_total \
  RevL.G7.estop_is_load_bearing \
  RevL.G7.mid_abort_halt_cut_is_not_vacuous \
  RevL.G7.settles_iff_not_halted \
  RevL.G7.settles_iff_strands_nothing \
  RevL.G7.settling_strands_nothing \
  RevL.G7.bracket_replays_exactly_when_settling \
  RevL.G7.bracket_is_replayed_or_stranded \
  RevL.G8.boundary_enumerates_emissions \
  RevL.G8.boundary_only_declared \
  RevL.CrossTier.cross_tier_agreement \
  RevL.CrossTier.six_tier_agreement \
  RevL.CrossTier.annotation_necessary \
  RevL.CapCeilings.cap_order_partial \
  RevL.CapCeilings.attenuation_monotone \
  RevL.CapCeilings.lineage_ceiling_le \
  RevL.CapCeilings.spend_within_budget \
  RevL.CapCeilings.budget_never_exceeds_root_ceiling \
  RevL.CapCeilings.confinement_within_ceiling \
  RevL.CapCeilings.no_star_amplification \
  RevL.CapCeilings.parameter_widening_refused \
  RevL.CapCeilings.ceiling_check_not_subsumed \
  RevL.Cardinality.runs_le_bound \
  RevL.Cardinality.cardinality_not_vacuous \
  RevL.Cardinality.witness_seq_runs \
  RevL.Cardinality.witness_branch_runs \
  RevL.Cardinality.witness_branch_other_arm_runs \
  RevL.Cardinality.witness_loop_runs \
  RevL.Cardinality.body_bound_bounds_runs \
  RevL.Cardinality.witness_body_runs \
  RevL.R4.residue_is_exactly_what_remains \
  RevL.R4.abort_leaves_no_residue \
  RevL.R4.residue_complete \
  RevL.R4.residue_sound \
  RevL.R4.txn_run \
  RevL.R4.emit_run \
  RevL.R4.residue_necessary \
  RevL.R4.emission_is_not_replayed \
  RevL.A8.revert_on_failure \
  RevL.A8.trace_reads_back_as_abort \
  RevL.A8.committed_transaction_is_retained \
  RevL.A8.commit_replays_no_inverse \
  RevL.A8.outcome_trichotomy \
  RevL.A8.crash_cut_converges \
  RevL.A8.commit_record_is_the_decision \
  RevL.A8.approved_decides_the_crash_window \
  RevL.A8.fence_before_apply_at_every_cut \
  RevL.A8.at_most_once_across_crash \
  RevL.A8.declared_idempotent_replay_free \
  RevL.A8.double_apply_observable \
  RevL.A8.crash_cut_witness \
  RevL.A8.commit_witness \
  RevL.A8.mixed_disposition_admitted \
  RevL.A8.abort_drops_deferred \
  RevL.A8.abort_run_drops_deferred \
  RevL.A8.commit_discharges_deferred \
  RevL.A8.commit_run_queue_empty \
  RevL.A8.commit_run_discharges_deferred \
  RevL.A8.deferred_abort_run \
  RevL.A8.deferred_commit_run \
  RevL.A8.deferred_commit_run_from_queued \
  RevL.A8.commit_flush_is_discharged_or_owed \
  RevL.A8.flush_residue_run \
  RevL.A8.flush_crash_cut_witness \
  RevL.A8.flush_hypotheses_are_inhabited \
  RevL.A8.split_complete_is_sem \
  RevL.A8.crash_window_recovery \
  RevL.A8.orphan_is_invisible_to_recovery \
  RevL.A8.window_breaks_exact_residue \
  RevL.A8.crash_window_witness \
  RevL.A8.window_hypotheses_are_inhabited \
  RevL.A8.window_log_is_the_log_before_the_mutation \
  RevL.A8.mutate_witness \
  RevL.A8.revert_witness \
  RevL.A8.revert_witness_restores \
  RevL.CapCeilings.derived_held_tokens_are_declared_keys \
  RevL.CapCeilings.derived_reach_is_emit_surface \
  RevL.CapCeilings.unnameable_receiver_is_star \
  RevL.CapCeilings.derived_lineage \
  RevL.CapCeilings.derived_attenuation_monotone \
  RevL.CapCeilings.derived_lineage_ceiling_le \
  RevL.CapCeilings.derived_budget_never_exceeds_root_ceiling \
  RevL.CapCeilings.derived_confinement_within_ceiling \
  RevL.CapCeilings.derived_no_star_amplification \
  RevL.CapCeilings.derivation_non_vacuous \
  RevL.CapCeilings.same_key_different_boundary_refused \
  RevL.CapCeilings.same_key_undeclared_boundary_refused \
  RevL.CapCeilings.derivation_refuses_unnameable \
  RevL.CapCeilings.derived_ceiling_check_not_subsumed \
  RevL.G9.origin_persists_or_is_declassified \
  RevL.G9.no_authority_from_untrusted \
  RevL.G9.untrusted_gains_no_authority \
  RevL.G9.declassification_is_the_only_escape \
  RevL.G9.secret_persists \
  RevL.G9.secret_confined \
  RevL.G9.confidential_needs_declassification \
  RevL.G9.flow_declassifiers_granted \
  RevL.G9.untrusted_author_needs_granted_declassifier \
  RevL.G9.declassifier_must_be_declared \
  RevL.G9.taint_surface_within_declared_context \
  RevL.G9.no_untrusted_without_a_declared_source \
  RevL.G9.g9_not_vacuous \
  RevL.G9.secret_rules_not_vacuous \
  RevL.G9.authority_refusal_is_not_universal \
  RevL.G9.sink_rules_are_distinct \
  RevL.G9.secret_refusal_is_load_bearing \
  RevL.G9.secret_noninterference \
  RevL.G9.leak_needs_declassifier \
  RevL.G9.execution_labels_match_the_flow \
  RevL.G9.endorse_gate_preserves_foreign_origins \
  RevL.G9.noninterference_witness \
  RevL.G9.declassify_breaks_noninterference \
  RevL.G9.unadmitted_secret_endorse_breaks_noninterference \
  RevL.Lemmas.reach_mono_fuel \
  RevL.Lemmas.reaches_le \
  RevL.Lemmas.reach_exact \
  RevL.Lemmas.reach_le_trans \
  RevL.Lemmas.reachCaps_sound \
  RevL.Lemmas.reachCaps_complete \
  RevL.G4Classified.inverse_or_emit_classified \
  RevL.G4Classified.program_mutations_carry_inverse_or_marker \
  RevL.G4Classified.reached_crossing_is_classified \
  RevL.G4Classified.reached_crossing_carries_inverse_or_marker \
  RevL.G4Classified.raw_mutation_is_representable \
  RevL.G4Classified.g4_not_vacuous \
  RevL.G4Classified.fn_wrapper_still_crosses \
  RevL.G5Classified.registrations_seq \
  RevL.G5Classified.registrations_zero_iff \
  RevL.G5Classified.inverse_reaches_no_emission \
  RevL.G5Classified.admitted_inverse_registers_nothing \
  RevL.G5Classified.admitted_inverse_body_registers_nothing \
  RevL.G5Classified.pureOnly_run \
  RevL.G5Classified.clean_inverse_run_logs_nothing \
  RevL.G5Classified.admitted_inverse_run_logs_nothing \
  RevL.G5Classified.registrations_depends_on_its_argument \
  RevL.G5Classified.registrations_counts \
  RevL.G5Classified.sneaky_undo_is_refused \
  RevL.G5Classified.fold_must_run_to_stability \
  RevL.G5Classified.sneaky_inverse_run_emits \
  RevL.G5Classified.clean_inverse_run_is_silent \
  RevL.G5Classified.g5_row_not_vacuous \
  RevL.G8Classified.surface_enumerates_reached_crossings \
  RevL.G8Classified.surface_only_declared_crossings \
  RevL.G8Classified.surface_implies_crossing \
  RevL.G8Classified.effect_carrying_emission_is_on_the_surface \
  RevL.G8Classified.surface_agrees_with_an_honest_marker \
  RevL.G8Classified.raw_leak_is_on_the_surface \
  RevL.G8Classified.g8_surface_is_not_universal \
  RevL.G8Classified.witness_surface_traces_to_its_declaration \
  RevL.G8Classified.g8_row_not_vacuous \
  RevL.G1.g1_not_vacuous \
  RevL.G3.g3_not_vacuous \
  RevL.G4.g4_shape_not_vacuous \
  RevL.G5.registrations_ignores_its_argument \
  RevL.G6.g6_not_vacuous \
  RevL.G6.g6_row_not_vacuous \
  RevL.G8.g8_marker_level_not_vacuous \
  RevL.CrossTier.conformance_hypotheses_are_inhabited \
  RevL.CapCeilings.capceilings_hypotheses_are_inhabited \
  RevL.CapCeilings.ceiling_lineage_is_inhabited \
  RevL.G9.g9_context_hypotheses_are_inhabited \
  RevL.R4.r4_side_conditions_are_inhabited \
  RevL.A8.a8_hypotheses_are_inhabited \
  RevL.A9.a9B_iff \
  RevL.A9.noDoubleInstallB_iff \
  RevL.A9.installed_block_is_slot \
  RevL.A9.undeclared_block_is_no_slot \
  RevL.A9.installed_block_uniquely_provided \
  RevL.A9.installed_slots_nodup \
  RevL.A9.a9_not_vacuous \
  RevL.A9.a9_rules_are_distinct \
  RevL.A9.a9_row_not_vacuous \
  RevL.A9.blocksDeclaredB_iff \
  RevL.A9.declaredInstalledB_iff \
  RevL.A9.declared_uninstalled_refused \
  RevL.A9.unrouted_needs_a_block \
  RevL.A9.routed_installs_without_block \
  RevL.A9.a9_converse_not_vacuous \
  RevL.A9.a9_directions_are_distinct \
  RevL.A2.a2Fold_iff \
  RevL.A2.a2B_iff \
  RevL.A2.labels_distinct \
  RevL.A2.stack_all_brackets \
  RevL.A2.phase1_of_brackets \
  RevL.A2.stack_of_no_acquire \
  RevL.A2.stack_shape \
  RevL.A2.proof_pass_is_withdrawals_then_releases \
  RevL.A2.withdrawals_precede_releases \
  RevL.A2.teardown_labels \
  RevL.A2.fixture_refused \
  RevL.A2.fixture_release_before_withdrawal \
  RevL.A2.fixture_opens_the_window \
  RevL.A2.a2_not_vacuous \
  RevL.G4Deferred.legalB_iff \
  RevL.G4Deferred.deferredB_iff \
  RevL.G4Deferred.value_never_legal \
  RevL.G4Deferred.body_reach_refused \
  RevL.G4Deferred.refused_of_mem \
  RevL.G4Deferred.fixtures_decided \
  RevL.G4Deferred.deferred_not_vacuous \
  RevL.G4EmissionValue.legalB_iff \
  RevL.G4EmissionValue.emissionValueB_iff \
  RevL.G4EmissionValue.value_never_legal \
  RevL.G4EmissionValue.arrow_in_fn_refused \
  RevL.G4EmissionValue.call_always_legal \
  RevL.G4EmissionValue.refused_of_mem \
  RevL.G4EmissionValue.fixtures_decided \
  RevL.G4EmissionValue.emission_value_not_vacuous \
  RevL.G4Approval.coversB_iff \
  RevL.G4Approval.edgeCoversB_iff \
  RevL.G4Approval.crossingB_iff \
  RevL.G4Approval.no_edge_iff_nothing_required \
  RevL.G4Approval.uncovered_required_refused \
  RevL.G4Approval.unrequired_needs_no_edge \
  RevL.G4Approval.covering_edge_admits \
  RevL.G4Approval.globMatch_star_any \
  RevL.G4Approval.approval_not_vacuous \
  RevL.G4Approval.approval_row_not_vacuous \
  RevL.G6Binding.okB_iff \
  RevL.G6Binding.bindingB_iff \
  RevL.G6Binding.visibleB_iff \
  RevL.G6Binding.seed_rebind_refused \
  RevL.G6Binding.rebind_refused \
  RevL.G6Binding.inner_shadow_refused \
  RevL.G6Binding.fixtures_decided \
  RevL.G6Binding.binding_not_vacuous \
  RevL.G1Access.accessB_iff \
  RevL.G1Access.undeclared_refused \
  RevL.G1Access.access_mono \
  RevL.G1Access.declaring_admits \
  RevL.G1Access.fixtures_decided \
  RevL.G1Access.g1_access_not_vacuous \
  RevL.G1Access.classify_ok_iff \
  RevL.G1Access.scopeAccessB_iff \
  RevL.G1Access.componentAccessB_iff \
  RevL.G1Access.scopeAccess_iff_roots_declared \
  RevL.G1Access.undeclared_root_refuses_scope \
  RevL.G1Access.scope_access_mono \
  RevL.G1Access.other_scope_local_does_not_resolve \
  RevL.G1Access.same_use_two_classes \
  RevL.G1Access.file_kinds_resolve_without_a_requirement \
  RevL.G1Access.g1_scope_access_not_vacuous \
  RevL.G1Access.scopeEventsB_iff \
  RevL.G1Access.componentEventsB_iff \
  RevL.G1Access.block_fixtures_decided \
  RevL.G1Access.block_scope_bites \
  RevL.G1Access.g1_block_scope_not_vacuous \
  RevL.G4AcquirePosition.legalB_iff \
  RevL.G4AcquirePosition.other_refused \
  RevL.G4AcquirePosition.acquirePositionB_iff \
  RevL.G4AcquirePosition.refused_of_mem \
  RevL.G4AcquirePosition.fixtures_decided \
  RevL.G4AcquirePosition.acquire_position_not_vacuous \
  RevL.G1Coverage.coversAccessB_iff \
  RevL.G1Coverage.scopeParamNames_eq \
  RevL.G1Coverage.coversAccessBodyB_iff \
  RevL.G1Coverage.coversAccessB_self \
  RevL.G1Coverage.walk_covers \
  RevL.G1Coverage.reachIn_callSvc \
  RevL.G1Coverage.scope_param_names_keep_every_qualifier \
  RevL.G1Coverage.witnessBody_scopes \
  RevL.G1Coverage.witnessBody_is_admitted \
  RevL.G1Coverage.walkOf_is_the_walk \
  RevL.G1Coverage.coversAccessB_admits_the_full_walk \
  RevL.G1Coverage.coversAccessB_refuses_a_walk_that_drops_the_activation_scope \
  RevL.G1Coverage.coversAccessB_refuses_a_shortened_walk \
  RevL.G1Coverage.coversAccessB_refuses_a_walk_that_strips_a_param \
  RevL.G1Coverage.coversAccessB_refuses_a_walk_that_seeds_an_extra_param \
  RevL.G1Coverage.coversAccessB_refuses_a_scope_the_body_does_not_have \
  RevL.G1Coverage.g1Coverage_not_vacuous \
  RevL.A1Async.reachB_iff \
  RevL.A1Async.reach_mono \
  RevL.A1Async.reaches_iff \
  RevL.A1Async.siteB_iff \
  RevL.A1Async.teardown_suspension_refused \
  RevL.A1Async.await_without_async_refused \
  RevL.A1Async.await_pairing_exact \
  RevL.A1Async.sigB_iff \
  RevL.A1Async.fixtures_decided \
  RevL.A1Async.a1_not_vacuous \
  RevL.Prelude.preludeB_iff \
  RevL.Prelude.prelude_after_action_refused \
  RevL.Prelude.preludes_first_admitted \
  RevL.Prelude.interceptB_iff \
  RevL.Prelude.intercept_provision_refused \
  RevL.Prelude.methodB_iff \
  RevL.Prelude.undeclared_method_refused \
  RevL.Prelude.fixtures_decided \
  RevL.Prelude.prelude_rules_not_vacuous \
  RevL.ModelPlace.placeB_iff \
  RevL.ModelPlace.off_device_refused \
  RevL.ModelPlace.open_origin_anywhere \
  RevL.ModelPlace.on_device_admitted \
  RevL.ModelPlace.fixtures_decided \
  RevL.ModelPlace.placement_not_vacuous \
  RevL.ModelCouncil.splitB_iff \
  RevL.ModelCouncil.admitting_refused \
  RevL.ModelCouncil.split_admitted \
  RevL.ModelCouncil.deny_admitted \
  RevL.ModelCouncil.unknown_tie_not_this_row \
  RevL.ModelCouncil.fixtures_decided \
  RevL.ModelCouncil.council_not_vacuous \
  RevL.G9Flow.admitsB_iff \
  RevL.G9Flow.g9RowB_iff \
  RevL.G9Flow.reported_walk_reaches_the_reported_label \
  RevL.G9Flow.escapeFlow \
  RevL.G9Flow.labelOfString_is_the_label \
  RevL.G9Flow.corpus_rows_decided \
  RevL.G9Flow.escape_moves_the_label \
  RevL.G9Flow.g9_not_vacuous \
  RevL.G9Coverage.coversB_iff \
  RevL.G9Coverage.coversBodyB_iff \
  RevL.G9Coverage.coversB_self \
  RevL.G9Coverage.walk_covers \
  RevL.G9Coverage.reachIn_callSvc \
  RevL.G9Coverage.scope_origins_exclude_plain_and_trusted \
  RevL.G9Coverage.witnessBody_scopes \
  RevL.G9Coverage.witnessBody_is_admitted \
  RevL.G9Coverage.walkOf_is_the_walk \
  RevL.G9Coverage.coversB_admits_the_full_walk \
  RevL.G9Coverage.coversB_refuses_a_walk_that_drops_the_activation_scope \
  RevL.G9Coverage.coversB_refuses_a_shortened_walk \
  RevL.G9Coverage.coversB_refuses_a_walk_that_strips_a_secret_param \
  RevL.G9Coverage.coversB_refuses_a_walk_that_seeds_a_trusted_param \
  RevL.G9Coverage.coversB_refuses_a_scope_the_body_does_not_have \
  RevL.G9Coverage.g9Coverage_not_vacuous \
  RevL.GRetain.holdsB_iff \
  RevL.GRetain.rowB_iff \
  RevL.GRetain.hold_clears_the_deadline \
  RevL.GRetain.reaches_iff \
  RevL.GRetain.corpus_sink_scope_is_modelled \
  RevL.GRetain.unmodelled_sink_scope_has_no_sink \
  RevL.GRetain.corpus_walk_does_not_reach_another_sink \
  RevL.GRetain.corpus_row_decided \
  RevL.GRetain.retain_not_vacuous \
  RevL.G4Inverse.rowB_iff \
  RevL.G4Inverse.requiredInverse_none_off_the_tables \
  RevL.G4Inverse.extern_arm_is_the_declared_inverse \
  RevL.G4Inverse.host_release_table \
  RevL.G4Inverse.write_inverse_table \
  RevL.G4Inverse.kindOfString_is_the_kind \
  RevL.G4Inverse.unmodelled_acquisition_has_no_inverse \
  RevL.G4Inverse.extern_arm_never_falls_off_a_table \
  RevL.G4Inverse.corpus_rows_refused \
  RevL.G4Inverse.corpus_rows_flip_at_the_demanded_spelling \
  RevL.G4Inverse.corpus_host_row_flips_when_the_demand_leaves_the_table \
  RevL.G4Inverse.corpus_write_row_flips_when_the_receiver_moves \
  RevL.G4Inverse.corpus_row_verbs_are_the_tables \
  RevL.G4Inverse.g4_inverse_not_vacuous \
  RevL.G4Witnessed.legalB_iff \
  RevL.G4Witnessed.swB_iff \
  RevL.G4Witnessed.legalCols_iff \
  RevL.G4Witnessed.unmodelled_classification_is_refused \
  RevL.G4Witnessed.other_head_never_refused \
  RevL.G4Witnessed.witnessed_undo_refused \
  RevL.G4Witnessed.refused_of_mem \
  RevL.G4Witnessed.corpus_columns_decided \
  RevL.G4Witnessed.corpus_sites_decided \
  RevL.G4Witnessed.corpus_flip_is_the_undo_column \
  RevL.G4Witnessed.witnessed_site_undo_not_vacuous \
  RevL.A5.registersB_iff \
  RevL.A5.claimsNothingB_iff \
  RevL.A5.legalB_iff \
  RevL.A5.a5B_iff \
  RevL.A5.not_legal_of_legalB_false \
  RevL.A5.legalToken_iff \
  RevL.A5.legalCols_iff \
  RevL.A5.compensatable_without_compensate_refused \
  RevL.A5.no_inverse_may_not_declare \
  RevL.A5.reversible_untouched \
  RevL.A5.rung_is_not_an_escape_hatch \
  RevL.A5.valuation_does_not_move_the_class \
  RevL.A5.outside_the_family_is_out_of_the_row \
  RevL.A5.fixtures_decided \
  RevL.A5.a5_not_vacuous \
  RevL.Fanout.par_run_is_a_sequential_run \
  RevL.Fanout.group_abort_leaves_exactly_the_emissions \
  RevL.Fanout.group_abort_reverts_when_nothing_crossed \
  RevL.Fanout.both_interleavings_are_taken \
  RevL.Fanout.over_fired_witnessed_member_is_undone \
  RevL.Fanout.over_fired_emission_is_residue \
  RevL.A5.witness_bites < .axioms.out

# The oracle's bridge theorems (harness/Oracle.lean) are outside the RevL
# library root, so CheckAxioms.lean cannot reach them and the layering gate
# does not walk them. Elaborate the file a second time, without `--run`, to
# collect its own `#print axioms` block: these are the proofs the
# differential oracle's verdicts rest on, and they get the same treatment as
# everything else.
lake env lean harness/Oracle.lean > .oracle-axioms.out 2>&1 \
  || { cat .oracle-axioms.out; exit 1; }
cat .oracle-axioms.out
python3 scripts/axioms_gate.py \
  RevLOracle.heads_exprOfHeads \
  RevLOracle.confinedB_iff \
  RevLOracle.bodyNames_bodyOfHeads \
  RevLOracle.stmtSurfaceB_iff \
  RevLOracle.registrationsB_iff \
  RevLOracle.linkOKB_iff \
  RevLOracle.irdisjointB_iff \
  RevLOracle.irKeptB_iff \
  RevLOracle.pathPrefixB_iff \
  RevLOracle.pleqB_iff \
  RevLOracle.mem_keys_of_lookupV \
  RevLOracle.lookupV_isSome_of_mem_keys \
  RevLOracle.coversB_iff \
  RevLOracle.resourceOKB_iff \
  RevLOracle.ceilingOKB_iff \
  RevLOracle.attenuatesB_iff \
  RevLOracle.mem_replayedLabels_iff \
  RevLOracle.mem_dischargedLabels_iff \
  RevLOracle.mem_strandedLabels_iff \
  RevLOracle.row_is_total \
  RevLOracle.replayedLabels_phase_order \
  RevLOracle.outcomeName_inj \
  RevLOracle.mem_replayed_iff \
  RevLOracle.mem_reported_iff \
  RevLOracle.replayedSeqLabels_eq \
  RevLOracle.reportedSeqLabels_eq \
  RevLOracle.replayedSeqLabels_nil_of_not_rolledBack \
  RevLOracle.discharged_not_reissued \
  RevLOracle.fenced_not_reissued \
  RevLOracle.declared_idempotent_reissued \
  RevLOracle.reportedSeqLabels_nil_iff_clean \
  RevLOracle.mem_owedOf_iff \
  RevLOracle.owedSeqLabels_nil_of_unapproved \
  RevLOracle.mem_flushedOf_iff \
  RevLOracle.skCut_is_a_run \
  RevLOracle.pending_survives_recovery \
  RevLOracle.a9RowB_iff \
  RevLOracle.parseStep_stepName \
  RevLOracle.a2OKB_iff \
  RevLOracle.deferredOKB_iff \
  RevLOracle.emissionValueOKB_iff \
  RevLOracle.approvalRowB_iff \
  RevLOracle.bindingRowB_iff \
  RevLOracle.accessRowB_iff \
  RevLOracle.scopeAccessRowB_iff \
  RevLOracle.scopeEventsRowB_iff \
  RevLOracle.componentEventsRowB_iff \
  RevLOracle.acquirePositionRowB_iff \
  RevLOracle.className_inj \
  RevLOracle.asyncRowB_iff \
  RevLOracle.sigRowB_iff \
  RevLOracle.preludeRowB_iff \
  RevLOracle.interceptRowB_iff \
  RevLOracle.methodRowB_iff \
  RevLOracle.placeRowB_iff \
  RevLOracle.modelReachB_iff \
  RevLOracle.councilRowB_iff \
  RevLOracle.g9RowB_iff \
  RevLOracle.gcRowB_iff \
  RevLOracle.accessCoverageRowB_iff \
  RevLOracle.cardRowB_iff \
  RevLOracle.retainRowB_iff RevLOracle.gretainRowB_iff \
  RevLOracle.g4InvRowB_iff RevLOracle.g4invRowB_iff \
  RevLOracle.swRowB_iff RevLOracle.swRowBAll_iff \
  RevLOracle.a5RowB_iff RevLOracle.a5RowBAll_iff < .oracle-axioms.out

python3 harness/diff_corpus.py
