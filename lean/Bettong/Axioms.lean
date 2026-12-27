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
