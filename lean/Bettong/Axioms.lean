import Bettong.Joint
import Bettong.Disposition
import Bettong.Correspondence
import Bettong.Fast

/-! The build fails if a proof is unfinished (`sorryAx`) or rests on anything but Lean's usual three axioms. -/

/-- info: 'Bettong.refuted_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.refuted_sound

/-- info: 'Bettong.point_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.point_sound

/-- info: 'Bettong.Fast.sum_range_complete' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.sum_range_complete

/-- info: 'Bettong.Fast.Group.attains_range' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.Group.attains_range

/-- info: 'Bettong.Fast.Group.attains_min_range' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.Group.attains_min_range

/-- info: 'Bettong.Fast.range_decision_iff' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.range_decision_iff

/-- info: 'Bettong.Fast.total_normalizeTerms' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.total_normalizeTerms

/-- info: 'Bettong.Fast.normalized_range_iff_fits' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.normalized_range_iff_fits

/-- info: 'Bettong.Fast.concrete_range_attained' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.concrete_range_attained

/-- info: 'Bettong.Fast.normalizeTerms_unique' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.Fast.normalizeTerms_unique

/-- info: 'BettongCorrespondence.joint_iff_prefix' depends on axioms: [propext] -/
#guard_msgs in #print axioms BettongCorrespondence.joint_iff_prefix

/-- info: 'BettongCorrespondence.zeroPrefix_iff_joint' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.zeroPrefix_iff_joint

/-- info: 'BettongCorrespondence.positions_length' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.positions_length

/-- info: 'BettongCorrespondence.positions_occurrences' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.positions_occurrences

/-- info: 'BettongCorrespondence.position_hit_iff' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.position_hit_iff

/-- info: 'BettongCorrespondence.hit_not_missing' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.hit_not_missing

/-- info: 'BettongCorrespondence.subset_bounds' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.subset_bounds

/-- info: 'BettongCorrespondence.selected_is_lower_plus_upper' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.selected_is_lower_plus_upper

/-- info: 'BettongCorrespondence.reportCheck_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongCorrespondence.reportCheck_sound

/-- info: 'BettongJoint.valuation_iff_problem' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.valuation_iff_problem

/-- info: 'BettongJoint.feasible_iff_fits' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.feasible_iff_fits

/-- info: 'BettongJoint.valuation_mono' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.valuation_mono

/-- info: 'BettongJoint.checked_roster' depends on axioms: [propext, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.checked_roster

/-- info: 'BettongJoint.deletion_implies_subset' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.deletion_implies_subset

/-- info: 'BettongJoint.checkConclusion_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.checkConclusion_sound

/-- info: 'BettongJoint.meterCheckConclusion_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.meterCheckConclusion_sound

/-- info: 'BettongJoint.disposition_correct' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.disposition_correct

/-- info: 'BettongJoint.disposition_accepts' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms BettongJoint.disposition_accepts
