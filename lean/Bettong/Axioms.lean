import Bettong.Sound

/-! The build fails if a proof is unfinished (`sorryAx`) or rests on anything but Lean's usual three axioms. -/

/-- info: 'Bettong.refuted_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.refuted_sound

/-- info: 'Bettong.point_sound' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms Bettong.point_sound
