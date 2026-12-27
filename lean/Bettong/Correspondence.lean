import Std

/-!
Mathematical model of correspondence and sensitivity. Assumes complete ordered
input, exact reader agreement, common units and a complete target prefix. Does
not establish parsing, input bounds, source identity, Python refinement or any
installed checker. Integers are unbounded and bounds are per component.
-/
namespace BettongCorrespondence

def joint (width : Nat) (target candidate : List Int) : Bool :=
  decide (target.take width = candidate.take width)

theorem joint_iff_prefix (width : Nat) (target candidate : List Int) :
    joint width target candidate = true ↔ target.take width = candidate.take width := by
  simp [joint]

/-- The comparison of signed target-minus-candidate differences with zero.
Short, unequal prefixes are refused, as are unequal compared components. -/
def zeroPrefix : Nat → List Int → List Int → Bool
  | 0, _, _ => true
  | _ + 1, [], [] => true
  | n + 1, a :: xs, b :: ys => (a - b == 0) && zeroPrefix n xs ys
  | _ + 1, _, _ => false

theorem zeroPrefix_iff_joint (width : Nat) (target candidate : List Int) :
    zeroPrefix width target candidate = joint width target candidate := by
  induction width generalizing target candidate with
  | zero => simp [zeroPrefix, joint]
  | succ n ih =>
    cases target <;> cases candidate <;>
      apply Bool.eq_iff_iff.mpr <;>
      simp [zeroPrefix, joint, ih, Int.sub_eq_zero]

/-- Acceptance checks every difference and the joint-prefix verdict. -/
def reportCheck (width : Nat) (expected : Bool) (target candidate differences : List Int) : Bool :=
  decide (differences = List.zipWith (· - ·) target candidate) &&
    (zeroPrefix width target candidate == expected)

theorem reportCheck_sound (width : Nat) (expected : Bool)
    (target candidate differences : List Int)
    (accepted : reportCheck width expected target candidate differences = true) :
    differences = List.zipWith (· - ·) target candidate ∧
      (expected = true ↔ target.take width = candidate.take width) := by
  simp only [reportCheck, Bool.and_eq_true, decide_eq_true_eq, beq_iff_eq] at accepted
  refine ⟨accepted.1, ?_⟩
  rw [← joint_iff_prefix, ← zeroPrefix_iff_joint, accepted.2]

structure Slot where
  occurrence : Nat
  subject : Nat
  values : List (Option Int)
  deriving DecidableEq, Repr
structure Position where
  occurrence : Nat
  subject : Nat
  missing : Bool
  hit : Bool
  deriving DecidableEq, Repr

def position (width : Nat) (subject : Nat) (target : List (Option Int)) (s : Slot) : Position :=
  ⟨s.occurrence, s.subject, (s.values.take width).contains none,
    decide (s.subject ≠ subject ∧ s.values.take width = target.take width)⟩

def positions (width : Nat) (subject : Nat) (target : List (Option Int)) (slots : List Slot) : List Position :=
  slots.map (position width subject target)

theorem positions_length (width : Nat) (subject : Nat) (target : List (Option Int)) (slots : List Slot) :
    (positions width subject target slots).length = slots.length := by
  simp [positions]

theorem positions_occurrences (width : Nat) (subject : Nat) (target : List (Option Int)) (slots : List Slot) :
    (positions width subject target slots).map Position.occurrence = slots.map Slot.occurrence := by
  simp [positions, position, List.map_map]

theorem position_hit_iff (width : Nat) (subject : Nat) (target : List (Option Int)) (s : Slot) :
    (position width subject target s).hit = true ↔
      s.subject ≠ subject ∧ s.values.take width = target.take width := by
  simp [position]

theorem hit_not_missing (width : Nat) (subject : Nat) (target : List (Option Int)) (s : Slot)
    (complete : (target.take width).contains none = false)
    (hit : (position width subject target s).hit = true) :
    (position width subject target s).missing = false := by
  have same := (position_hit_iff width subject target s).mp hit |>.2
  change (s.values.take width).contains none = false
  rw [same]
  exact complete

def selectedShift : List (Int × Bool) → Int
  | [] => 0
  | (d, use) :: rest => (if use then d else 0) + selectedShift rest

def lower : List (Int × Bool) → Int
  | [] => 0
  | (d, use) :: rest => (if use then min 0 d else 0) + lower rest

def upper : List (Int × Bool) → Int
  | [] => 0
  | (d, use) :: rest => (if use then max 0 d else 0) + upper rest

/-- Any subset of the selected rows, independently chosen for this component. -/
def subsetShift : List (Int × Bool × Bool) → Int
  | [] => 0
  | (d, _, pick) :: rest => (if pick then d else 0) + subsetShift rest

def allowed : List (Int × Bool × Bool) → Prop
  | [] => True
  | (_, use, pick) :: rest => (pick = true → use = true) ∧ allowed rest

def selectedRows (xs : List (Int × Bool × Bool)) : List (Int × Bool) :=
  xs.map fun (d, use, _) => (d, use)

theorem subset_bounds (xs : List (Int × Bool × Bool)) (h : allowed xs) :
    lower (selectedRows xs) ≤ subsetShift xs ∧ subsetShift xs ≤ upper (selectedRows xs) := by
  induction xs with
  | nil => simp [lower, upper, subsetShift, selectedRows]
  | cons x xs ih =>
    obtain ⟨d, use, pick⟩ := x
    have ht : allowed xs := (show (_ ∧ allowed xs) from h).2
    have bounds := ih ht
    cases use <;> cases pick <;>
      simp_all [allowed, selectedRows, lower, upper, subsetShift, Int.min_def, Int.max_def] <;> omega

theorem selected_is_lower_plus_upper (xs : List (Int × Bool)) :
    selectedShift xs = lower xs + upper xs := by
  induction xs with
  | nil => simp [selectedShift, lower, upper]
  | cons x xs ih =>
    obtain ⟨d, use⟩ := x
    cases use <;> simp_all [selectedShift, lower, upper, Int.min_def, Int.max_def] <;> omega

end BettongCorrespondence
