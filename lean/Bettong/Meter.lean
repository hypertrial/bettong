import Bettong.Joint

/-! Work-metering primitives for typed conclusion checking. Each primitive
charges before the operation it performs. Parsing is a separate boundary. -/
namespace BettongJoint
open Bettong Lean.Grind

inductive MeterResult where
  | accepted (remaining : Nat)
  | invalid (remaining : Nat)
  | exhausted
  deriving Repr, BEq

/-- `none` means the budget was exhausted before the next action. -/
abbrev Metered (α : Type) := Nat → Option (α × Nat)

def charge : Metered Unit
  | 0 => none
  | n + 1 => some ((), n)

def meterPure (x : α) : Metered α := fun n => some (x, n)

def meterBind (m : Metered α) (f : α → Metered β) : Metered β := fun n => do
  let (x, n) ← m n
  f x n

/-- Fold the point's terms in the same right-to-left order as `sumAt`.
Each term visit, multiplication and addition consumes a unit. -/
def meterSumAt (x : Nat → Rat) : List (Nat × Rat) → Metered Rat
  | [] => meterPure 0
  | (i, a) :: rest =>
    meterBind charge fun _ =>
    meterBind (meterSumAt x rest) fun sum =>
    meterBind charge fun _ =>
    let product := a * x i
    meterBind charge fun _ => meterPure (product + sum)

theorem meterSumAt_correct (x : Nat → Rat) (terms : List (Nat × Rat))
    (before after : Nat) (result : Rat)
    (h : meterSumAt x terms before = some (result, after)) :
    result = sumAt x terms := by
  induction terms generalizing before after result with
  | nil =>
    simp [meterSumAt, meterPure, sumAt] at h ⊢
    exact h.1.symm
  | cons term rest ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterSumAt, meterBind, charge] at h
    | succ n =>
      simp only [meterSumAt, meterBind, charge] at h
      cases hm : meterSumAt x rest n with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨sum, left⟩
        have heq := ih n left sum hm
        cases left with
        | zero => simp [hm] at h
        | succ left =>
          cases left with
          | zero => simp [hm] at h
          | succ left =>
            simp [hm, meterPure] at h
            change sum = List.foldr (fun (i, a) acc => a * x i + acc) 0 rest at heq
            simp only [sumAt, List.foldr_cons]
            rw [← heq, h.1]

/-- Check a typed variable's bounds and integrality in `Value.admits` order. -/
def meterVariable (v : Variable) (point : Rat) : Metered Bool :=
  meterBind charge fun _ =>
  meterBind charge fun _ =>
  if v.low ≤ point then
    meterBind charge fun _ =>
    if point ≤ v.high then
      if v.whole then
        meterBind charge fun _ => meterPure (point.den == 1)
      else meterPure true
    else meterPure false
  else meterPure false

theorem meterVariable_correct (v : Variable) (point : Rat) (before after : Nat)
    (result : Bool) (h : meterVariable v point before = some (result, after)) :
    result = (value v).admits point := by
  cases before with
  | zero => simp [meterVariable, meterBind, charge] at h
  | succ n =>
    cases n with
    | zero => simp [meterVariable, meterBind, charge] at h
    | succ n =>
      by_cases lo : v.low ≤ point
      · cases n with
        | zero => simp [meterVariable, meterBind, charge, lo] at h
        | succ n =>
          by_cases hi : point ≤ v.high
          · cases hw : v.whole with
            | false => simp [meterVariable, meterBind, charge, meterPure, lo, hi, hw, value, Value.admits] at h ⊢; exact h.1
            | true =>
              cases n with
              | zero => simp [meterVariable, meterBind, charge, lo, hi, hw] at h
              | succ n => simp [meterVariable, meterBind, charge, meterPure, lo, hi, hw, value, Value.admits] at h ⊢; exact h.1.symm
          · simp [meterVariable, meterBind, charge, meterPure, lo, hi, value, Value.admits] at h ⊢; exact h.1
      · simp [meterVariable, meterBind, charge, meterPure, lo, value, Value.admits] at h ⊢; exact h.1

/-- Check point coordinates, stopping at the first failed coordinate. -/
def meterVariables : List Variable → List Rat → Metered Bool
  | [], [] => meterPure true
  | v :: vs, point :: points =>
    meterBind charge fun _ =>
    meterBind (meterVariable v point) fun ok =>
    if ok then meterVariables vs points else meterPure false
  | _, _ => meterBind charge fun _ => meterPure false

theorem meterVariables_correct (vs : List Variable) (points : List Rat)
    (before after : Nat) (result : Bool)
    (h : meterVariables vs points before = some (result, after)) :
    result = (vs.length == points.length &&
      ((vs.map value).zip points).all (fun (v, point) => v.admits point)) := by
  induction vs generalizing points before after result with
  | nil =>
    cases points with
    | nil => simp [meterVariables, meterPure] at h ⊢; exact h.1
    | cons point points =>
      cases before <;> simp [meterVariables, meterBind, charge, meterPure] at h ⊢
      exact h.1
  | cons v vs ih =>
    cases points with
    | nil =>
      cases before <;> simp [meterVariables, meterBind, charge, meterPure] at h ⊢
      exact h.1
    | cons point points =>
      cases before with
      | zero => simp [meterVariables, meterBind, charge] at h
      | succ before =>
       simp only [meterVariables, meterBind, charge] at h
       cases hm : meterVariable v point before with
       | none => simp [hm] at h
       | some pair =>
        rcases pair with ⟨ok, left⟩
        have hv := meterVariable_correct v point before left ok hm
        cases ok with
        | false =>
          simp [hm, meterPure] at h
          simp only [List.length_cons, List.map_cons, List.zip_cons_cons,
            List.all_cons]
          simp [← hv, h.1]
        | true =>
          simp [hm] at h

          have ht := ih points left after result h
          simp only [List.length_cons, List.map_cons, List.zip_cons_cons,
            List.all_cons]
          simp [← hv, ht]

/-- Check one reconstructed equation. Joint problems have no extremes. -/
def meterEquation (x : Nat → Rat) (c : Constraint) : Metered Bool :=
  meterBind charge fun _ =>
  meterBind (meterSumAt x c.terms) fun sum =>
  meterBind charge fun _ =>
  let withExtremes := sum + 0
  meterBind charge fun _ =>
  let total := withExtremes + c.constant
  meterBind charge fun _ => meterPure (c.relation.test total)

theorem meterEquation_correct (x : Nat → Rat) (c : Constraint)
    (before after : Nat) (result : Bool)
    (h : meterEquation x c before = some (result, after)) :
    result = c.relation.test (sumAt x c.terms + sumAt (fun _ => 0) [] + c.constant) := by
  cases before with
  | zero => simp [meterEquation, meterBind, charge] at h
  | succ before =>
    simp only [meterEquation, meterBind, charge] at h
    cases hm : meterSumAt x c.terms before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨sum, left⟩
      have hs := meterSumAt_correct x c.terms before left sum hm
      cases left with
      | zero => simp [hm] at h
      | succ left =>
        cases left with
        | zero => simp [hm] at h
        | succ left =>
          cases left with
          | zero => simp [hm] at h
          | succ left =>
            simp [hm, meterPure] at h
            simp only [sumAt, List.foldr_nil]
            change sum = List.foldr (fun (i, a) acc => a * x i + acc) 0 c.terms at hs
            rw [← hs, h.1]

/-- Membership visits candidates in list order and stops on the first match. -/
def meterContains (needle : Nat) : List Nat → Metered Bool
  | [] => meterPure false
  | candidate :: rest =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    if candidate == needle then meterPure true else meterContains needle rest

theorem meterContains_correct (needle : Nat) (xs : List Nat) (before after : Nat)
    (result : Bool) (h : meterContains needle xs before = some (result, after)) :
    result = xs.contains needle := by
  induction xs generalizing before after result with
  | nil => simp [meterContains, meterPure] at h ⊢; exact h.1
  | cons candidate rest ih =>
    cases before with
    | zero => simp [meterContains, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterContains, meterBind, charge] at h
      | succ before =>
        by_cases he : candidate = needle
        · subst candidate
          simp [meterContains, meterBind, charge, meterPure] at h ⊢
          exact h.1
        · have hne : needle ≠ candidate := Ne.symm he
          simp [meterContains, meterBind, charge, he, hne] at h ⊢
          exact ih before after result h

/-- Every required group must be present, with each visit charged. -/
def meterRequires (groups : List Nat) : List Nat → Metered Bool
  | [] => meterPure true
  | g :: rest =>
    meterBind charge fun _ =>
    meterBind (meterContains g groups) fun present =>
    if present then meterRequires groups rest else meterPure false

theorem meterRequires_correct (groups requires : List Nat) (before after : Nat)
    (result : Bool) (h : meterRequires groups requires before = some (result, after)) :
    result = requires.all (groups.contains ·) := by
  induction requires generalizing before after result with
  | nil => simp [meterRequires, meterPure] at h ⊢; exact h.1
  | cons g rest ih =>
    cases before with
    | zero => simp [meterRequires, meterBind, charge] at h
    | succ before =>
      simp only [meterRequires, meterBind, charge] at h
      cases hm : meterContains g groups before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨present, left⟩
        have hp := meterContains_correct g groups before left present hm
        cases present with
        | false =>
          simp [hm, meterPure] at h
          simp only [List.all_cons]
          rw [← hp]
          simp [h.1]
        | true =>
          simp [hm] at h
          have ht := ih left after result h
          simp only [List.all_cons]
          rw [← hp]
          simpa using ht

def meterEnabled (r : Nat) (groups : List Nat) (c : Constraint) : Metered Bool :=
  meterBind charge fun _ =>
  meterBind charge fun _ =>
  if c.reading == r then meterRequires groups c.requires else meterPure false

theorem meterEnabled_correct (r : Nat) (groups : List Nat) (c : Constraint)
    (before after : Nat) (result : Bool)
    (h : meterEnabled r groups c before = some (result, after)) :
    result = enabled r groups c := by
  cases before with
  | zero => simp [meterEnabled, meterBind, charge] at h
  | succ before =>
    cases before with
    | zero => simp [meterEnabled, meterBind, charge] at h
    | succ before =>
      by_cases he : c.reading = r
      · simp [meterEnabled, meterBind, charge, he] at h
        have hr := meterRequires_correct groups c.requires before after result h
        simpa [enabled, he] using hr
      · simp [meterEnabled, meterBind, charge, meterPure, he] at h
        simp [enabled, he, h.1]

/-- Visit every term while rebuilding an enabled equation. -/
def meterTerms : List (Nat × Rat) → Metered (List (Nat × Rat))
  | [] => meterPure []
  | t :: ts =>
    meterBind charge fun _ =>
    meterBind (meterTerms ts) fun rest => meterPure (t :: rest)

theorem meterTerms_correct (terms : List (Nat × Rat)) (before after : Nat)
    (result : List (Nat × Rat))
    (h : meterTerms terms before = some (result, after)) : result = terms := by
  induction terms generalizing before after result with
  | nil => simp [meterTerms, meterPure] at h; exact h.1
  | cons t ts ih =>
    cases before with
    | zero => simp [meterTerms, meterBind, charge] at h
    | succ before =>
      simp only [meterTerms, meterBind, charge] at h
      cases hm : meterTerms ts before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨resultTail, left⟩
        have ht := ih before left resultTail hm
        simp [hm, meterPure] at h
        rw [← h.1, ht]

def meterValues : List Variable → Metered (List Value)
  | [] => meterPure []
  | v :: vs =>
    meterBind charge fun _ =>
    meterBind (meterValues vs) fun rest => meterPure (value v :: rest)

theorem meterValues_correct (vs : List Variable) (before after : Nat) (result : List Value)
    (h : meterValues vs before = some (result, after)) : result = vs.map value := by
  induction vs generalizing before after result with
  | nil => simp [meterValues, meterPure] at h; exact h.1
  | cons v vs ih =>
    cases before with
    | zero => simp [meterValues, meterBind, charge] at h
    | succ before =>
      simp only [meterValues, meterBind, charge] at h
      cases hm : meterValues vs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨tail, left⟩
        have ht := ih before left tail hm
        simp [hm, meterPure] at h
        simp [← h.1, ht]

def meterEquations (r : Nat) (groups : List Nat) : List Constraint → Metered (List Equation)
  | [] => meterPure []
  | c :: cs =>
    meterBind (meterEnabled r groups c) fun active =>
    if active then
      meterBind (meterTerms c.terms) fun terms =>
      meterBind (meterEquations r groups cs) fun rest =>
      meterPure (⟨c.relation, terms, [], c.constant⟩ :: rest)
    else meterEquations r groups cs

theorem meterEquations_correct (r : Nat) (groups : List Nat) (cs : List Constraint)
    (before after : Nat) (result : List Equation)
    (h : meterEquations r groups cs before = some (result, after)) :
    result = (cs.filter (enabled r groups)).map equation := by
  induction cs generalizing before after result with
  | nil => simp [meterEquations, meterPure] at h; exact h.1
  | cons c cs ih =>
    simp only [meterEquations, meterBind] at h
    cases hm : meterEnabled r groups c before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨active, left⟩
      have he := meterEnabled_correct r groups c before left active hm
      cases active with
      | false =>
        simp [hm] at h
        have ht := ih left after result h
        simp only [List.filter_cons, ← he, Bool.false_eq_true, ↓reduceIte]
        exact ht
      | true =>
        simp [hm, meterBind] at h
        cases hterms : meterTerms c.terms left with
        | none => simp [hterms] at h
        | some pair =>
          rcases pair with ⟨terms, left'⟩
          have htc := meterTerms_correct c.terms left left' terms hterms
          simp [hterms] at h
          cases hrest : meterEquations r groups cs left' with
          | none => simp [hrest] at h
          | some pair =>
            rcases pair with ⟨tail, left''⟩
            have hc := ih left' left'' tail hrest
            simp [hrest, meterPure] at h
            simp only [List.filter_cons, ← he, ↓reduceIte, List.map_cons]
            simpa [equation, htc, hc] using h.1.symm

def meterProblem (p : Plan) (r : Nat) (groups : List Nat) : Metered Problem :=
  meterBind (meterValues p.variables) fun values =>
  meterBind (meterEquations r groups p.constraints) fun equations =>
  meterPure ⟨values, [], equations⟩

theorem meterProblem_correct (p : Plan) (r : Nat) (groups : List Nat)
    (before after : Nat) (result : Problem)
    (h : meterProblem p r groups before = some (result, after)) :
    result = problem p r groups := by
  simp only [meterProblem, meterBind] at h
  cases hv : meterValues p.variables before with
  | none => simp [hv] at h
  | some pair =>
    rcases pair with ⟨values, left⟩
    have hvc := meterValues_correct p.variables before left values hv
    simp [hv] at h
    cases he : meterEquations r groups p.constraints left with
    | none => simp [he] at h
    | some pair =>
      rcases pair with ⟨equations, left'⟩
      have hec := meterEquations_correct r groups p.constraints left left' equations he
      simp [he, meterPure] at h
      simpa [problem, hvc, hec] using h.1.symm

/-- Point lookup charges every certificate coordinate visited, including repeat
visits to the same coordinate by different terms. -/
def meterPointAt : List Rat → Nat → Metered Rat
  | [], _ => meterPure 0
  | point :: points, i =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    match i with
    | 0 => meterPure point
    | i + 1 => meterBind charge fun _ => meterPointAt points i

theorem meterPointAt_correct (points : List Rat) (i before after : Nat) (result : Rat)
    (h : meterPointAt points i before = some (result, after)) :
    result = points[i]?.getD 0 := by
  induction points generalizing i before after result with
  | nil => simp [meterPointAt, meterPure] at h ⊢; exact h.1.symm
  | cons point points ih =>
    cases before with
    | zero => simp [meterPointAt, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterPointAt, meterBind, charge] at h
      | succ before =>
       cases i with
       | zero => simp [meterPointAt, meterBind, charge, meterPure] at h ⊢; exact h.1.symm
       | succ i =>
        cases before with
        | zero => simp [meterPointAt, meterBind, charge] at h
        | succ before =>
         simp [meterPointAt, meterBind, charge] at h ⊢
         exact ih i before after result h

/-- A concrete point sum also meters the coordinate lookups. -/
def meterPointSum (points : List Rat) : List (Nat × Rat) → Metered Rat
  | [] => meterPure 0
  | (i, a) :: rest =>
    meterBind charge fun _ =>
    meterBind (meterPointSum points rest) fun sum =>
    meterBind (meterPointAt points i) fun point =>
    meterBind charge fun _ =>
    let product := a * point
    meterBind charge fun _ => meterPure (product + sum)

theorem meterPointSum_correct (points : List Rat) (terms : List (Nat × Rat))
    (before after : Nat) (result : Rat)
    (h : meterPointSum points terms before = some (result, after)) :
    result = sumAt (fun i => points[i]?.getD 0) terms := by
  induction terms generalizing before after result with
  | nil => simp [meterPointSum, meterPure, sumAt] at h ⊢; exact h.1.symm
  | cons term rest ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterPointSum, meterBind, charge] at h
    | succ before =>
      simp only [meterPointSum, meterBind, charge] at h
      cases hs : meterPointSum points rest before with
      | none => simp [hs] at h
      | some pair =>
        rcases pair with ⟨sum, left⟩
        have hsum := ih before left sum hs
        simp [hs] at h
        cases hp : meterPointAt points i left with
        | none => simp [hp] at h
        | some pair =>
          rcases pair with ⟨point, left'⟩
          have hpoint := meterPointAt_correct points i left left' point hp
          cases left' with
          | zero => simp [hp] at h
          | succ left' =>
            cases left' with
            | zero => simp [hp] at h
            | succ left' =>
              simp [hp, meterPure] at h
              change sum = List.foldr (fun (i, a) acc => a * points[i]?.getD 0 + acc) 0 rest at hsum
              simp only [sumAt, List.foldr_cons]
              rw [← hsum, ← hpoint, h.1]

/-- A point equation uses the concrete, metered point lookup. -/
def meterPointEquation (points : List Rat) (c : Constraint) : Metered Bool :=
  meterBind charge fun _ =>
  meterBind (meterPointSum points c.terms) fun sum =>
  meterBind charge fun _ =>
  let withExtremes := sum + 0
  meterBind charge fun _ =>
  let total := withExtremes + c.constant
  meterBind charge fun _ => meterPure (c.relation.test total)

theorem meterPointEquation_correct (points : List Rat) (c : Constraint)
    (before after : Nat) (result : Bool)
    (h : meterPointEquation points c before = some (result, after)) :
    result = c.relation.test (sumAt (fun i => points[i]?.getD 0) c.terms +
      sumAt (fun _ => 0) [] + c.constant) := by
  cases before with
  | zero => simp [meterPointEquation, meterBind, charge] at h
  | succ before =>
    simp only [meterPointEquation, meterBind, charge] at h
    cases hm : meterPointSum points c.terms before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨sum, left⟩
      have hs := meterPointSum_correct points c.terms before left sum hm
      cases left with
      | zero => simp [hm] at h
      | succ left =>
        cases left with
        | zero => simp [hm] at h
        | succ left =>
          cases left with
          | zero => simp [hm] at h
          | succ left =>
            simp [hm, meterPure] at h
            simp only [sumAt, List.foldr_nil]
            change sum = List.foldr (fun (i, a) acc => a * points[i]?.getD 0 + acc) 0 c.terms at hs
            rw [← hs, h.1]

/-- Check enabled constraints in plan order. -/
def meterConstraintPoints (r : Nat) (groups : List Nat) (points : List Rat) :
    List Constraint → Metered Bool
  | [] => meterPure true
  | c :: cs =>
    meterBind (meterEnabled r groups c) fun active =>
    if active then
      meterBind (meterPointEquation points c) fun ok =>
      if ok then meterConstraintPoints r groups points cs else meterPure false
    else meterConstraintPoints r groups points cs

theorem meterConstraintPoints_correct (r : Nat) (groups : List Nat) (points : List Rat)
    (cs : List Constraint) (before after : Nat) (result : Bool)
    (h : meterConstraintPoints r groups points cs before = some (result, after)) :
    result = ((cs.filter (enabled r groups)).map equation).all (fun q =>
      q.relation.test (sumAt (fun i => points[i]?.getD 0) q.values +
        sumAt (fun _ => 0) q.extremes + q.constant)) := by
  induction cs generalizing before after result with
  | nil => simp [meterConstraintPoints, meterPure] at h ⊢; exact h.1
  | cons c cs ih =>
    simp only [meterConstraintPoints, meterBind] at h
    cases hm : meterEnabled r groups c before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨active, left⟩
      have he := meterEnabled_correct r groups c before left active hm
      cases active with
      | false =>
        simp [hm] at h
        have ht := ih left after result h
        simp only [List.filter_cons, ← he, Bool.false_eq_true, ↓reduceIte]
        exact ht
      | true =>
        simp [hm, meterBind] at h
        cases hc : meterPointEquation points c left with
        | none => simp [hc] at h
        | some pair =>
          rcases pair with ⟨ok, left'⟩
          have heq := meterPointEquation_correct points c left left' ok hc
          cases ok with
          | false =>
            simp [hc, meterPure] at h
            simp only [List.filter_cons, ← he, ↓reduceIte, List.map_cons, List.all_cons, equation]
            rw [← heq]
            simp [h.1]
          | true =>
            simp [hc] at h
            have ht := ih left' after result h
            simp only [List.filter_cons, ← he, ↓reduceIte, List.map_cons, List.all_cons, equation]
            rw [← heq]
            simpa using ht

/-- Check variable declarations, charging each declaration and comparison. -/
def meterPlanBounds : List Variable → Metered Bool
  | [] => meterPure true
  | v :: vs =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    if v.low ≤ v.high then meterPlanBounds vs else meterPure false

theorem meterPlanBounds_correct (vs : List Variable) (before after : Nat) (result : Bool)
    (h : meterPlanBounds vs before = some (result, after)) :
    result = vs.all (fun v => decide (v.low ≤ v.high)) := by
  induction vs generalizing before after result with
  | nil => simp [meterPlanBounds, meterPure] at h ⊢; exact h.1
  | cons v vs ih =>
    cases before with
    | zero => simp [meterPlanBounds, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterPlanBounds, meterBind, charge] at h
      | succ before =>
        by_cases hb : v.low ≤ v.high
        · simp [meterPlanBounds, meterBind, charge, hb] at h
          have ht := ih before after result h
          simp only [List.all_cons, decide_eq_true hb, Bool.true_and]
          exact ht
        · simp [meterPlanBounds, meterBind, charge, meterPure, hb] at h
          simp [hb, h.1]

/-- Duplicate checking uses the same first-match search as membership. -/
def meterNodup : List Nat → Metered Bool
  | [] => meterPure true
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterContains x xs) fun found =>
    if found then meterPure false else meterNodup xs

theorem meterNodup_correct (xs : List Nat) (before after : Nat) (result : Bool)
    (h : meterNodup xs before = some (result, after)) : result = decide xs.Nodup := by
  induction xs generalizing before after result with
  | nil => simp [meterNodup, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterNodup, meterBind, charge] at h
    | succ before =>
      simp only [meterNodup, meterBind, charge] at h
      cases hm : meterContains x xs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨found, left⟩
        have hf := meterContains_correct x xs before left found hm
        cases found with
        | false =>
          have hn : x ∉ xs := by simpa using hf.symm
          simp [hm] at h
          have ht := ih left after result h
          simpa [List.nodup_cons, hn] using ht
        | true =>
          have hn : x ∈ xs := by simpa using hf.symm
          simp [hm, meterPure] at h
          simp [List.nodup_cons, hn, h.1]

/-- Lookup in the typed variable roster, charging every declaration visited. -/
def meterVariableAt : List Variable → Nat → Metered (Option Variable)
  | [], _ => meterPure none
  | v :: vs, i =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    match i with
    | 0 => meterPure (some v)
    | i + 1 => meterBind charge fun _ => meterVariableAt vs i

theorem meterVariableAt_correct (vs : List Variable) (i before after : Nat)
    (result : Option Variable)
    (h : meterVariableAt vs i before = some (result, after)) : result = vs[i]? := by
  induction vs generalizing i before after result with
  | nil => simp [meterVariableAt, meterPure] at h ⊢; exact h.1.symm
  | cons v vs ih =>
    cases before with
    | zero => simp [meterVariableAt, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterVariableAt, meterBind, charge] at h
      | succ before =>
       cases i with
       | zero => simp [meterVariableAt, meterBind, charge, meterPure] at h ⊢; exact h.1.symm
       | succ i =>
        cases before with
        | zero => simp [meterVariableAt, meterBind, charge] at h
        | succ before =>
         simp [meterVariableAt, meterBind, charge] at h ⊢
         exact ih i before after result h

def meterTermUnits (vs : List Variable) (unit : Nat) : List (Nat × Rat) → Metered Bool
  | [] => meterPure true
  | (i, _) :: ts =>
    meterBind charge fun _ =>
    meterBind (meterVariableAt vs i) fun entry =>
    match entry with
    | none => meterPure false
    | some v =>
      meterBind charge fun _ =>
      if v.unit == unit then meterTermUnits vs unit ts else meterPure false

theorem meterTermUnits_correct (vs : List Variable) (unit : Nat) (terms : List (Nat × Rat))
    (before after : Nat) (result : Bool)
    (h : meterTermUnits vs unit terms before = some (result, after)) :
    result = terms.all (fun t => (vs[t.1]?).any fun v => v.unit == unit) := by
  induction terms generalizing before after result with
  | nil => simp [meterTermUnits, meterPure] at h ⊢; exact h.1
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterTermUnits, meterBind, charge] at h
    | succ before =>
      simp only [meterTermUnits, meterBind, charge] at h
      cases hm : meterVariableAt vs i before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨entry, left⟩
        have he := meterVariableAt_correct vs i before left entry hm
        cases entry with
        | none =>
          simp [hm, meterPure] at h
          simp only [List.all_cons]
          rw [← he]
          simp [h.1]
        | some v =>
          cases left with
          | zero => simp [hm, meterBind, charge] at h
          | succ left =>
            by_cases hu : v.unit = unit
            · simp [hm, meterBind, charge, hu] at h
              have ht := ih left after result h
              simp only [List.all_cons]
              rw [← he]
              simpa [hu] using ht
            · simp [hm, meterBind, charge, meterPure, hu] at h
              simp only [List.all_cons]
              rw [← he]
              simp [hu, h.1]

def meterUnits (p : Plan) : List Constraint → Metered Bool
  | [] => meterPure true
  | c :: cs =>
    meterBind charge fun _ =>
    meterBind (meterTermUnits p.variables c.unit c.terms) fun valid =>
    if valid then meterUnits p cs else meterPure false

theorem meterUnits_correct (p : Plan) (cs : List Constraint) (before after : Nat)
    (result : Bool) (h : meterUnits p cs before = some (result, after)) :
    result = cs.all (fun c => c.terms.all fun t =>
      (p.variables[t.1]?).any fun v => v.unit == c.unit) := by
  induction cs generalizing before after result with
  | nil => simp [meterUnits, meterPure] at h ⊢; exact h.1
  | cons c cs ih =>
    cases before with
    | zero => simp [meterUnits, meterBind, charge] at h
    | succ before =>
      simp only [meterUnits, meterBind, charge] at h
      cases hm : meterTermUnits p.variables c.unit c.terms before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨valid, left⟩
        have hv := meterTermUnits_correct p.variables c.unit c.terms before left valid hm
        cases valid with
        | false =>
          simp [hm, meterPure] at h
          simp only [List.all_cons]
          rw [← hv]
          simp [h.1]
        | true =>
          simp [hm] at h
          have ht := ih left after result h
          simp only [List.all_cons]
          rw [← hv]
          simpa using ht

/-- Visit terms while extracting variable indices for duplicate checking. -/
def meterTermIndices : List (Nat × Rat) → Metered (List Nat)
  | [] => meterPure []
  | (i, _) :: ts =>
    meterBind charge fun _ =>
    meterBind (meterTermIndices ts) fun rest => meterPure (i :: rest)

theorem meterTermIndices_correct (terms : List (Nat × Rat)) (before after : Nat)
    (result : List Nat) (h : meterTermIndices terms before = some (result, after)) :
    result = terms.map Prod.fst := by
  induction terms generalizing before after result with
  | nil => simp [meterTermIndices, meterPure] at h; exact h.1
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterTermIndices, meterBind, charge] at h
    | succ before =>
      simp only [meterTermIndices, meterBind, charge] at h
      cases hm : meterTermIndices terms before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨tail, left⟩
        have ht := ih before left tail hm
        simp [hm, meterPure] at h
        simp [← h.1, ht]

def meterNonzero : List (Nat × Rat) → Metered Bool
  | [] => meterPure true
  | (_, a) :: ts =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    if a != 0 then meterNonzero ts else meterPure false

theorem meterNonzero_correct (terms : List (Nat × Rat)) (before after : Nat)
    (result : Bool) (h : meterNonzero terms before = some (result, after)) :
    result = terms.all (fun t => t.2 != 0) := by
  induction terms generalizing before after result with
  | nil => simp [meterNonzero, meterPure] at h ⊢; exact h.1
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterNonzero, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterNonzero, meterBind, charge] at h
      | succ before =>
        cases ha : (a != 0) with
        | false =>
          simp [meterNonzero, meterBind, charge, meterPure, ha] at h
          simp only [List.all_cons]
          rw [ha]
          simp [h.1]
        | true =>
          simp [meterNonzero, meterBind, charge, ha] at h
          have ht := ih before after result h
          simp only [List.all_cons]
          rw [ha]
          simpa using ht

def meterPlanConstraint (groups : List Nat) (c : Constraint) : Metered Bool :=
  meterBind charge fun _ =>
  meterBind (meterNodup c.requires) fun unique =>
  if !unique then meterPure false else
  meterBind (meterRequires groups c.requires) fun inScope =>
  if !inScope then meterPure false else
  match c.terms with
  | [] => meterPure false
  | _ :: _ =>
    meterBind (meterTermIndices c.terms) fun indices =>
    meterBind (meterNodup indices) fun uniqueTerms =>
    if uniqueTerms then meterNonzero c.terms else meterPure false

theorem meterPlanConstraint_correct (groups : List Nat) (c : Constraint)
    (before after : Nat) (result : Bool)
    (h : meterPlanConstraint groups c before = some (result, after)) :
    result = (decide c.requires.Nodup && c.requires.all groups.contains &&
      !c.terms.isEmpty && decide (c.terms.map Prod.fst).Nodup &&
      c.terms.all (fun t => t.2 != 0)) := by
  cases before with
  | zero => simp [meterPlanConstraint, meterBind, charge] at h
  | succ before =>
    simp only [meterPlanConstraint, meterBind, charge] at h
    cases hn : meterNodup c.requires before with
    | none => simp [hn] at h
    | some pair =>
      rcases pair with ⟨unique, left⟩
      have hnc := meterNodup_correct c.requires before left unique hn
      cases unique with
      | false =>
        simp [hn, meterPure] at h
        simp only [← hnc, Bool.false_and]
        exact h.1
      | true =>
        simp [hn, meterBind] at h
        cases hs : meterRequires groups c.requires left with
        | none => simp [hs] at h
        | some pair =>
          rcases pair with ⟨inScope, left2⟩
          have hsc := meterRequires_correct groups c.requires left left2 inScope hs
          cases inScope with
          | false =>
            simp [hs, meterPure] at h
            simp only [← hnc, ← hsc, Bool.true_and, Bool.false_and]
            exact h.1
          | true =>
            simp [hs] at h
            cases ht : c.terms with
            | nil =>
              simp [ht, meterPure] at h
              simp [h.1]
            | cons t ts =>
              simp [ht, meterBind] at h
              cases hi : meterTermIndices (t :: ts) left2 with
              | none => simp [hi] at h
              | some pair =>
                rcases pair with ⟨indices, left3⟩
                have hic := meterTermIndices_correct (t :: ts) left2 left3 indices hi
                simp [hi] at h
                cases hd : meterNodup indices left3 with
                | none => simp [hd] at h
                | some pair =>
                  rcases pair with ⟨distinct, left4⟩
                  have hdc := meterNodup_correct indices left3 left4 distinct hd
                  cases distinct with
                  | false =>
                    simp [hd, meterPure] at h
                    simp only [← hnc, ← hsc, List.isEmpty_cons, Bool.not_false,
                      Bool.true_and]
                    rw [← hic, ← hdc]
                    simp [h.1]
                  | true =>
                    simp [hd] at h
                    have hz := meterNonzero_correct (t :: ts) left4 after result h
                    simp only [← hnc, ← hsc, List.isEmpty_cons, Bool.not_false,
                      Bool.true_and]
                    rw [← hic, ← hdc]
                    simpa using hz

def meterPlanConstraints (groups : List Nat) : List Constraint → Metered Bool
  | [] => meterPure true
  | c :: cs =>
    meterBind (meterPlanConstraint groups c) fun valid =>
    if valid then meterPlanConstraints groups cs else meterPure false

theorem meterPlanConstraints_correct (groups : List Nat) (cs : List Constraint)
    (before after : Nat) (result : Bool)
    (h : meterPlanConstraints groups cs before = some (result, after)) :
    result = cs.all (fun c => decide c.requires.Nodup && c.requires.all groups.contains &&
      !c.terms.isEmpty && decide (c.terms.map Prod.fst).Nodup &&
      c.terms.all (fun t => t.2 != 0)) := by
  induction cs generalizing before after result with
  | nil => simp [meterPlanConstraints, meterPure] at h ⊢; exact h.1
  | cons c cs ih =>
    simp only [meterPlanConstraints, meterBind] at h
    cases hm : meterPlanConstraint groups c before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨valid, left⟩
      have hv := meterPlanConstraint_correct groups c before left valid hm
      cases valid with
      | false =>
        simp [hm, meterPure] at h
        simp only [List.all_cons]
        rw [← hv]
        simp [h.1]
      | true =>
        simp [hm] at h
        have ht := ih left after result h
        simp only [List.all_cons]
        rw [← hv]
        simpa using ht

def meterCheckPlanRaw (p : Plan) : Metered Bool :=
  match p.groups with
  | [] => meterPure false
  | _ :: _ =>
    meterBind (meterNodup p.groups) fun uniqueGroups =>
    if !uniqueGroups then meterPure false else
    meterBind (meterNodup p.admissible) fun uniqueReadings =>
    if !uniqueReadings then meterPure false else
    meterBind (meterPlanBounds p.variables) fun bounds =>
    if bounds then meterPlanConstraints p.groups p.constraints else meterPure false

theorem meterCheckPlanRaw_correct (p : Plan) (before after : Nat) (result : Bool)
    (h : meterCheckPlanRaw p before = some (result, after)) : result = checkPlan p := by
  cases hg : p.groups with
  | nil =>
    simp [meterCheckPlanRaw, hg, meterPure] at h
    simp [checkPlan, hg, h.1]
  | cons g gs =>
    simp [meterCheckPlanRaw, hg, meterBind] at h
    cases hn : meterNodup (g :: gs) before with
    | none => simp [hn] at h
    | some pair =>
      rcases pair with ⟨unique, left⟩
      have hnc := meterNodup_correct (g :: gs) before left unique hn
      cases unique with
      | false =>
        simp [hn, meterPure] at h
        simp only [checkPlan, hg, List.isEmpty_cons, Bool.not_false, Bool.true_and]
        rw [← hnc]
        simp [h.1]
      | true =>
        simp [hn, meterBind] at h
        cases hr : meterNodup p.admissible left with
        | none => simp [hr] at h
        | some pair =>
          rcases pair with ⟨readings, left2⟩
          have hrc := meterNodup_correct p.admissible left left2 readings hr
          cases readings with
          | false =>
            simp [hr, meterPure] at h
            simp only [checkPlan, hg, List.isEmpty_cons, Bool.not_false, Bool.true_and]
            rw [← hnc, ← hrc]
            simp [h.1]
          | true =>
            simp [hr, meterBind] at h
            cases hb : meterPlanBounds p.variables left2 with
            | none => simp [hb] at h
            | some pair =>
              rcases pair with ⟨bounds, left3⟩
              have hbc := meterPlanBounds_correct p.variables left2 left3 bounds hb
              cases bounds with
              | false =>
                simp [hb, meterPure] at h
                simp only [checkPlan, hg, List.isEmpty_cons, Bool.not_false, Bool.true_and]
                rw [← hnc, ← hrc, ← hbc]
                simp [h.1]
              | true =>
                simp [hb] at h
                have hc := meterPlanConstraints_correct (g :: gs) p.constraints left3 after result h
                simp only [checkPlan, hg, List.isEmpty_cons, Bool.not_false, Bool.true_and]
                rw [← hnc, ← hrc, ← hbc]
                simpa using hc

def meterCheckPlan (p : Plan) : Metered Bool :=
  meterBind charge fun _ => meterCheckPlanRaw p

theorem meterCheckPlan_correct (p : Plan) (before after : Nat) (result : Bool)
    (h : meterCheckPlan p before = some (result, after)) : result = checkPlan p := by
  cases before with
  | zero => simp [meterCheckPlan, meterBind, charge] at h
  | succ before =>
    simp [meterCheckPlan, meterBind, charge] at h
    exact meterCheckPlanRaw_correct p before after result h

/-- Validate the indices in an enabled equation without an unmetered lookup. -/
def meterTermIndicesValid (vs : List Variable) : List (Nat × Rat) → Metered Bool
  | [] => meterPure true
  | (i, _) :: ts =>
    meterBind charge fun _ =>
    meterBind (meterVariableAt vs i) fun entry =>
    match entry with
    | none => meterPure false
    | some _ => meterTermIndicesValid vs ts

theorem meterTermIndicesValid_correct (vs : List Variable) (terms : List (Nat × Rat))
    (before after : Nat) (result : Bool)
    (h : meterTermIndicesValid vs terms before = some (result, after)) :
    result = terms.all (fun t => t.1 < vs.length) := by
  induction terms generalizing before after result with
  | nil => simp [meterTermIndicesValid, meterPure] at h ⊢; exact h.1
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterTermIndicesValid, meterBind, charge] at h
    | succ before =>
      simp only [meterTermIndicesValid, meterBind, charge] at h
      cases hm : meterVariableAt vs i before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨entry, left⟩
        have he := meterVariableAt_correct vs i before left entry hm
        cases entry with
        | none =>
          have hi : ¬ i < vs.length := by simpa using he.symm
          simp [hm, meterPure] at h
          simp [hi, h.1]
        | some v =>
          have hi : i < vs.length := (List.getElem?_eq_some_iff.1 he.symm).1
          simp [hm] at h
          have ht := ih left after result h
          simp only [List.all_cons]
          simpa [hi] using ht

def meterPointValidity (p : Plan) (r : Nat) (groups : List Nat) :
    List Constraint → Metered Bool
  | [] => meterPure true
  | c :: cs =>
    meterBind (meterEnabled r groups c) fun active =>
    if active then
      meterBind (meterTermIndicesValid p.variables c.terms) fun valid =>
      if valid then meterPointValidity p r groups cs else meterPure false
    else meterPointValidity p r groups cs

theorem meterPointValidity_correct (p : Plan) (r : Nat) (groups : List Nat)
    (cs : List Constraint) (before after : Nat) (result : Bool)
    (h : meterPointValidity p r groups cs before = some (result, after)) :
    result = (cs.filter (enabled r groups)).all (fun c =>
      c.terms.all (fun t => t.1 < p.variables.length)) := by
  induction cs generalizing before after result with
  | nil => simp [meterPointValidity, meterPure] at h ⊢; exact h.1
  | cons c cs ih =>
    simp only [meterPointValidity, meterBind] at h
    cases hm : meterEnabled r groups c before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨active, left⟩
      have he := meterEnabled_correct r groups c before left active hm
      cases active with
      | false =>
        simp [hm] at h
        have ht := ih left after result h
        simp only [List.filter_cons, ← he, Bool.false_eq_true, ↓reduceIte]
        exact ht
      | true =>
        simp [hm, meterBind] at h
        cases hv : meterTermIndicesValid p.variables c.terms left with
        | none => simp [hv] at h
        | some pair =>
          rcases pair with ⟨valid, left2⟩
          have hvc := meterTermIndicesValid_correct p.variables c.terms left left2 valid hv
          cases valid with
          | false =>
            simp [hv, meterPure] at h
            simp only [List.filter_cons, ← he, ↓reduceIte, List.all_cons]
            rw [← hvc]
            simp [h.1]
          | true =>
            simp [hv] at h
            have ht := ih left2 after result h
            simp only [List.filter_cons, ← he, ↓reduceIte, List.all_cons]
            rw [← hvc]
            simpa using ht

def meterCheckPoint (p : Plan) (r : Nat) (groups : List Nat) (points : List Rat) : Metered Bool :=
  meterBind (meterPointValidity p r groups p.constraints) fun valid =>
  if !valid then meterPure false else
  meterBind (meterVariables p.variables points) fun values =>
  if values then meterConstraintPoints r groups points p.constraints else meterPure false

theorem checkPoint_joint (p : Plan) (r : Nat) (groups : List Nat) (points : List Rat) :
    checkPoint (problem p r groups) points =
      ((p.constraints.filter (enabled r groups)).all (fun c =>
        c.terms.all (fun t => t.1 < p.variables.length)) &&
       (p.variables.length == points.length &&
        ((p.variables.map value).zip points).all (fun (v, point) => v.admits point)) &&
       ((p.constraints.filter (enabled r groups)).map equation).all (fun q =>
        q.relation.test (sumAt (fun i => points[i]?.getD 0) q.values +
          sumAt (fun _ => 0) q.extremes + q.constant))) := by
  have hlen : (points.length == p.variables.length) = (p.variables.length == points.length) := by
    apply Bool.eq_iff_iff.mpr
    simp only [beq_iff_eq]
    exact eq_comm
  simp [checkPoint, Problem.valid, problem, equation, List.all_map, Bool.and_assoc, hlen]

theorem meterCheckPoint_correct (p : Plan) (r : Nat) (groups : List Nat) (points : List Rat)
    (before after : Nat) (result : Bool)
    (h : meterCheckPoint p r groups points before = some (result, after)) :
    result = checkPoint (problem p r groups) points := by
  simp only [meterCheckPoint, meterBind] at h
  cases hm : meterPointValidity p r groups p.constraints before with
  | none => simp [hm] at h
  | some pair =>
    rcases pair with ⟨valid, left⟩
    have hv := meterPointValidity_correct p r groups p.constraints before left valid hm
    cases valid with
    | false =>
      simp [hm, meterPure] at h
      rw [checkPoint_joint, ← hv]
      simp [h.1]
    | true =>
      simp [hm, meterBind] at h
      cases hvs : meterVariables p.variables points left with
      | none => simp [hvs] at h
      | some pair =>
        rcases pair with ⟨values, left2⟩
        have hvc := meterVariables_correct p.variables points left left2 values hvs
        cases values with
        | false =>
          simp [hvs, meterPure] at h
          rw [checkPoint_joint, ← hv, ← hvc]
          simp [h.1]
        | true =>
          simp [hvs] at h
          have hc := meterConstraintPoints_correct r groups points p.constraints left2 after result h
          rw [checkPoint_joint, ← hv, ← hvc]
          simpa using hc

/-- Insert or add one coefficient, charging comparisons and rational addition. -/
def meterAddTerm (i : Nat) (a : Rat) : List (Nat × Rat) → Metered (List (Nat × Rat))
  | [] => meterPure [(i, a)]
  | (j, b) :: rest =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    if i < j then meterPure ((i, a) :: (j, b) :: rest) else
    meterBind charge fun _ =>
    if i = j then
      meterBind charge fun _ => meterPure ((j, a + b) :: rest)
    else
      meterBind (meterAddTerm i a rest) fun tail => meterPure ((j, b) :: tail)

theorem meterAddTerm_correct (i : Nat) (a : Rat) (terms : List (Nat × Rat))
    (before after : Nat) (result : List (Nat × Rat))
    (h : meterAddTerm i a terms before = some (result, after)) :
    result = addTerm i a terms := by
  induction terms generalizing before after result with
  | nil => simp [meterAddTerm, meterPure, addTerm] at h ⊢; exact h.1.symm
  | cons term terms ih =>
    rcases term with ⟨j, b⟩
    cases before with
    | zero => simp [meterAddTerm, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterAddTerm, meterBind, charge] at h
      | succ before =>
        by_cases hlt : i < j
        · simp [meterAddTerm, meterBind, charge, meterPure, addTerm, hlt] at h ⊢
          exact h.1.symm
        · cases before with
          | zero => simp [meterAddTerm, meterBind, charge, hlt] at h
          | succ before =>
            by_cases heq : i = j
            · cases before with
              | zero => simp [meterAddTerm, meterBind, charge, heq] at h
              | succ before =>
                simp [meterAddTerm, meterBind, charge, meterPure, addTerm, heq] at h ⊢
                exact h.1.symm
            · simp [meterAddTerm, meterBind, charge, hlt, heq] at h
              cases hm : meterAddTerm i a terms before with
              | none => simp [hm] at h
              | some pair =>
                rcases pair with ⟨tail, left⟩
                have ht := ih before left tail hm
                simp [hm, meterPure] at h
                simp [addTerm, hlt, heq, ← h.1, ht]

/-- Add scaled coefficients in the same right-to-left order as combination. -/
def meterScaleTerms (m : Rat) : List (Nat × Rat) → List (Nat × Rat) → Metered (List (Nat × Rat))
  | [], sum => meterPure sum
  | (i, a) :: rest, sum =>
    meterBind charge fun _ =>
    meterBind (meterScaleTerms m rest sum) fun tail =>
    meterBind charge fun _ =>
    let scaled := m * a
    meterAddTerm i scaled tail

theorem meterScaleTerms_correct (m : Rat) (terms sum : List (Nat × Rat))
    (before after : Nat) (result : List (Nat × Rat))
    (h : meterScaleTerms m terms sum before = some (result, after)) :
    result = terms.foldr (fun (i, a) acc => addTerm i (m * a) acc) sum := by
  induction terms generalizing before after result with
  | nil => simp [meterScaleTerms, meterPure] at h ⊢; exact h.1.symm
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterScaleTerms, meterBind, charge] at h
    | succ before =>
      simp only [meterScaleTerms, meterBind, charge] at h
      cases hm : meterScaleTerms m terms sum before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨tail, left⟩
        have ht := ih before left tail hm
        cases left with
        | zero => simp [hm] at h
        | succ left =>
          simp [hm] at h
          have ha := meterAddTerm_correct i (m * a) tail left after result h
          simp only [List.foldr_cons]
          simpa [ht] using ha

/-- Execute a certificate row combination, stopping at the same malformed input
as `combination`. -/
def meterCombination : List Row → Nat → List (Nat × Rat) → Metered (Option Row)
  | _, _, [] => meterPure (some ⟨[], 0⟩)
  | [], _, _ :: _ => meterBind charge fun _ => meterPure none
  | row :: rows, next, (n, m) :: rest =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    if n = next then
      meterBind charge fun _ =>
      if 0 < m then
        meterBind charge fun _ =>
        meterBind (meterCombination rows (next + 1) rest) fun combined =>
        match combined with
        | none => meterPure none
        | some sum =>
          meterBind (meterScaleTerms m row.terms sum.terms) fun terms =>
          meterBind charge fun _ =>
          let bound := m * row.bound
          meterBind charge fun _ => meterPure (some ⟨terms, bound + sum.bound⟩)
      else meterPure none
    else
      meterBind charge fun _ =>
      meterCombination rows (next + 1) ((n, m) :: rest)

theorem meterCombination_correct (rows : List Row) (next : Nat) (terms : List (Nat × Rat))
    (before after : Nat) (result : Option Row)
    (h : meterCombination rows next terms before = some (result, after)) :
    result = combination rows next terms := by
  induction rows generalizing next terms before after result with
  | nil =>
    cases terms with
    | nil => simp [meterCombination, meterPure, combination] at h ⊢; exact h.1.symm
    | cons term terms =>
      cases before <;> simp [meterCombination, meterBind, charge, meterPure, combination] at h ⊢
      exact h.1.symm
  | cons row rows ih =>
    cases terms with
    | nil => simp [meterCombination, meterPure, combination] at h ⊢; exact h.1.symm
    | cons term terms =>
      rcases term with ⟨n, m⟩
      cases before with
      | zero => simp [meterCombination, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterCombination, meterBind, charge] at h
        | succ before =>
          cases before with
          | zero => simp [meterCombination, meterBind, charge] at h
          | succ before =>
            by_cases he : n = next
            · cases before with
              | zero => simp [meterCombination, meterBind, charge, he] at h
              | succ before =>
                by_cases hp : 0 < m
                · cases before with
                  | zero => simp [meterCombination, meterBind, charge, he, hp] at h
                  | succ before =>
                    simp [meterCombination, meterBind, charge, he, hp] at h
                    cases hm : meterCombination rows (next + 1) terms before with
                    | none => simp [hm] at h
                    | some pair =>
                      rcases pair with ⟨combined, left⟩
                      have hc := ih (next + 1) terms before left combined hm
                      cases combined with
                      | none =>
                        simp [hm, meterPure] at h
                        simp [combination, he, hp, ← hc, ← h.1]
                      | some sum =>
                        simp [hm, meterBind] at h
                        cases hs : meterScaleTerms m row.terms sum.terms left with
                        | none => simp [hs] at h
                        | some pair =>
                          rcases pair with ⟨scaled, left2⟩
                          have hsc := meterScaleTerms_correct m row.terms sum.terms left left2 scaled hs
                          cases left2 with
                          | zero => simp [hs, charge] at h
                          | succ left2 =>
                            cases left2 with
                            | zero => simp [hs, charge] at h
                            | succ left2 =>
                              simp [hs, charge, meterPure] at h
                              simp [combination, he, hp, ← hc, hsc, ← h.1]
                · simp [meterCombination, meterBind, charge, meterPure, he, hp, combination] at h ⊢
                  exact h.1.symm
            · cases before with
              | zero => simp [meterCombination, meterBind, charge, he] at h
              | succ before =>
                simp [meterCombination, meterBind, charge, he] at h
                have hc := ih (next + 1) ((n, m) :: terms) before after result h
                simpa [combination, he] using hc

def meterZeroTerms : List (Nat × Rat) → Metered Bool
  | [] => meterPure true
  | (_, a) :: ts =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    if a == 0 then meterZeroTerms ts else meterPure false

theorem meterZeroTerms_correct (terms : List (Nat × Rat)) (before after : Nat)
    (result : Bool) (h : meterZeroTerms terms before = some (result, after)) :
    result = terms.all (fun t => t.2 == 0) := by
  induction terms generalizing before after result with
  | nil => simp [meterZeroTerms, meterPure] at h ⊢; exact h.1
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterZeroTerms, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterZeroTerms, meterBind, charge] at h
      | succ before =>
        cases ha : (a == 0) with
        | false =>
          simp [meterZeroTerms, meterBind, charge, meterPure, ha] at h
          simp only [List.all_cons]
          rw [ha]
          simp [h.1]
        | true =>
          simp [meterZeroTerms, meterBind, charge, ha] at h
          have ht := ih before after result h
          simp only [List.all_cons]
          rw [ha]
          simpa using ht

def meterAppendRow : List Row → Row → Metered (List Row)
  | [], row => meterPure [row]
  | first :: rest, row =>
    meterBind charge fun _ =>
    meterBind (meterAppendRow rest row) fun tail => meterPure (first :: tail)

theorem meterAppendRow_correct (rows : List Row) (row : Row) (before after : Nat)
    (result : List Row) (h : meterAppendRow rows row before = some (result, after)) :
    result = rows ++ [row] := by
  induction rows generalizing before after result with
  | nil => simp [meterAppendRow, meterPure] at h ⊢; exact h.1.symm
  | cons first rest ih =>
    cases before with
    | zero => simp [meterAppendRow, meterBind, charge] at h
    | succ before =>
      simp only [meterAppendRow, meterBind, charge] at h
      cases hm : meterAppendRow rest row before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨tail, left⟩
        have ht := ih before left tail hm
        simp [hm, meterPure] at h
        simp [← h.1, ht]

/-- Refute one case. The tree and all accessed rows and coefficients are charged. -/
def meterTree (vs : List Variable) (rows : List Row) : Tree → Metered Bool
  | .combine terms =>
    meterBind charge fun _ =>
    meterBind (meterCombination rows 0 terms) fun combined =>
    match combined with
    | none => meterPure false
    | some sum =>
      meterBind (meterZeroTerms sum.terms) fun zero =>
      if zero then
        meterBind charge fun _ => meterPure (decide (sum.bound < 0))
      else meterPure false
  | .split v c low high =>
    meterBind charge fun _ =>
    meterBind (meterVariableAt vs v) fun entry =>
    match entry with
    | none => meterPure false
    | some variableValue =>
      if !variableValue.whole then meterPure false else
      meterBind (meterAppendRow rows ⟨[(v, 1)], c⟩) fun lowRows =>
      meterBind (meterTree vs lowRows low) fun lowResult =>
      if !lowResult then meterPure false else
      meterBind charge fun _ =>
      let negCut : Rat := -(c : Rat)
      meterBind charge fun _ =>
      let highCut := negCut - 1
      meterBind (meterAppendRow rows ⟨[(v, -1)], highCut⟩) fun highRows =>
      meterTree vs highRows high

theorem meterTree_correct (vs : List Variable) (tree : Tree) (rows : List Row)
    (before after : Nat) (result : Bool)
    (h : meterTree vs rows tree before = some (result, after)) :
    result = tree.refutes (fun i => (vs[i]?).any (·.whole)) rows := by
  induction tree generalizing rows before after result with
  | combine terms =>
    cases before with
    | zero => simp [meterTree, meterBind, charge] at h
    | succ before =>
      simp only [meterTree, meterBind, charge] at h
      cases hm : meterCombination rows 0 terms before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨combined, left⟩
        have hc := meterCombination_correct rows 0 terms before left combined hm
        cases combined with
        | none =>
          simp [hm, meterPure] at h
          simp [Tree.refutes, ← hc, h.1]
        | some sum =>
          simp [hm, meterBind] at h
          cases hz : meterZeroTerms sum.terms left with
          | none => simp [hz] at h
          | some pair =>
            rcases pair with ⟨zero, left2⟩
            have hzc := meterZeroTerms_correct sum.terms left left2 zero hz
            cases zero with
            | false =>
              simp [hz, meterPure] at h
              simp [Tree.refutes, ← hc, ← hzc, h.1]
            | true =>
              cases left2 with
              | zero => simp [hz, meterBind, charge] at h
              | succ left2 =>
                simp [hz, meterBind, charge, meterPure] at h
                simp [Tree.refutes, ← hc, ← hzc, ← h.1]
  | split v c low high ihlow ihhigh =>
    cases before with
    | zero => simp [meterTree, meterBind, charge] at h
    | succ before =>
      simp only [meterTree, meterBind, charge] at h
      cases hm : meterVariableAt vs v before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨entry, left⟩
        have hv := meterVariableAt_correct vs v before left entry hm
        cases entry with
        | none =>
          simp [hm, meterPure] at h
          simp [Tree.refutes, ← hv, h.1]
        | some var =>
          cases hw : var.whole with
          | false =>
            simp [hm, meterPure, hw] at h
            simp [Tree.refutes, ← hv, hw, h.1]
          | true =>
            simp [hm, meterBind, hw] at h
            cases hl : meterAppendRow rows ⟨[(v, 1)], c⟩ left with
            | none => simp [hl] at h
            | some pair =>
              rcases pair with ⟨lowRows, left2⟩
              have hlc := meterAppendRow_correct rows ⟨[(v, 1)], c⟩ left left2 lowRows hl
              simp [hl] at h
              cases hlow : meterTree vs lowRows low left2 with
              | none => simp [hlow] at h
              | some pair =>
                rcases pair with ⟨lowResult, left3⟩
                have hlowc := ihlow lowRows left2 left3 lowResult hlow
                cases lowResult with
                | false =>
                  simp [hlow, meterPure] at h
                  simp [Tree.refutes, ← hv, hw, ← hlc, ← hlowc, h.1]
                | true =>
                  cases left3 with
                  | zero => simp [hlow, meterBind, charge] at h
                  | succ left3 =>
                    cases left3 with
                    | zero => simp [hlow, meterBind, charge] at h
                    | succ left3 =>
                      simp [hlow, meterBind, charge] at h
                      cases hh : meterAppendRow rows ⟨[(v, -1)], -(c : Rat) - 1⟩ left3 with
                      | none => simp [hh] at h
                      | some pair =>
                        rcases pair with ⟨highRows, left4⟩
                        have hhc := meterAppendRow_correct rows ⟨[(v, -1)], -(c : Rat) - 1⟩ left3 left4 highRows hh
                        simp [hh] at h
                        have hhigh := ihhigh highRows left4 after result h
                        simp [Tree.refutes, ← hv, hw, ← hlc, ← hlowc, ← hhc, ← hhigh]

/-- Build the lower and upper bound rows for each typed variable. -/
def meterLimitRows : Nat → List Variable → Metered (List Row)
  | _, [] => meterPure []
  | next, v :: vs =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    let low := -v.low
    meterBind charge fun _ =>
    meterBind (meterLimitRows (next + 1) vs) fun rest =>
    meterPure (⟨[(next, -1)], low⟩ :: ⟨[(next, 1)], v.high⟩ :: rest)

theorem meterLimitRows_correct (next : Nat) (vs : List Variable) (before after : Nat)
    (result : List Row) (h : meterLimitRows next vs before = some (result, after)) :
    result = limitRows next (vs.map value) := by
  induction vs generalizing next before after result with
  | nil => simp [meterLimitRows, meterPure, limitRows] at h ⊢; exact h.1
  | cons v vs ih =>
    cases before with
    | zero => simp [meterLimitRows, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterLimitRows, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterLimitRows, meterBind, charge] at h
        | succ before =>
          simp only [meterLimitRows, meterBind, charge] at h
          cases hm : meterLimitRows (next + 1) vs before with
          | none => simp [hm] at h
          | some pair =>
            rcases pair with ⟨tail, left⟩
            have ht := ih (next + 1) before left tail hm
            simp [hm, meterPure] at h
            simp [limitRows, value, ← h.1, ht]

def meterNegateTerms : List (Nat × Rat) → Metered (List (Nat × Rat))
  | [] => meterPure []
  | (i, a) :: ts =>
    meterBind charge fun _ =>
    meterBind charge fun _ =>
    let neg := -a
    meterBind (meterNegateTerms ts) fun rest => meterPure ((i, neg) :: rest)

theorem meterNegateTerms_correct (terms : List (Nat × Rat)) (before after : Nat)
    (result : List (Nat × Rat))
    (h : meterNegateTerms terms before = some (result, after)) :
    result = terms.map (fun (i, a) => (i, -a)) := by
  induction terms generalizing before after result with
  | nil => simp [meterNegateTerms, meterPure] at h; exact h.1
  | cons term terms ih =>
    rcases term with ⟨i, a⟩
    cases before with
    | zero => simp [meterNegateTerms, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterNegateTerms, meterBind, charge] at h
      | succ before =>
        simp only [meterNegateTerms, meterBind, charge] at h
        cases hm : meterNegateTerms terms before with
        | none => simp [hm] at h
        | some pair =>
          rcases pair with ⟨tail, left⟩
          have ht := ih before left tail hm
          simp [hm, meterPure] at h
          simp [← h.1, ht]

def meterEquationRowsRaw (c : Constraint) : Metered (List Row) :=
  match c.relation with
  | .eq =>
    meterBind charge fun _ =>
    let negativeConstant := -c.constant
    meterBind (meterTerms c.terms) fun below =>
    meterBind (meterNegateTerms c.terms) fun above =>
    meterPure [⟨below, negativeConstant⟩, ⟨above, c.constant⟩]
  | .le =>
    meterBind charge fun _ =>
    let negativeConstant := -c.constant
    meterBind (meterTerms c.terms) fun below =>
    meterPure [⟨below, negativeConstant⟩]
  | .ge =>
    meterBind (meterNegateTerms c.terms) fun above =>
    meterPure [⟨above, c.constant⟩]

theorem meterEquationRowsRaw_correct (c : Constraint) (before after : Nat) (result : List Row)
    (h : meterEquationRowsRaw c before = some (result, after)) :
    result = equationRows [] (equation c) := by
  cases hr : c.relation with
  | eq =>
    cases before with
    | zero => simp [meterEquationRowsRaw, hr, meterBind, charge] at h
    | succ before =>
      simp only [meterEquationRowsRaw, hr, meterBind, charge] at h
      cases hb : meterTerms c.terms before with
      | none => simp [hb] at h
      | some pair =>
        rcases pair with ⟨below, left⟩
        have hbc := meterTerms_correct c.terms before left below hb
        simp [hb] at h
        cases ha : meterNegateTerms c.terms left with
        | none => simp [ha] at h
        | some pair =>
          rcases pair with ⟨above, left2⟩
          have hac := meterNegateTerms_correct c.terms left left2 above ha
          simp [ha, meterPure] at h
          simp [equationRows, equation, hr, hbc, hac, ← h.1]
  | le =>
    cases before with
    | zero => simp [meterEquationRowsRaw, hr, meterBind, charge] at h
    | succ before =>
      simp only [meterEquationRowsRaw, hr, meterBind, charge] at h
      cases hb : meterTerms c.terms before with
      | none => simp [hb] at h
      | some pair =>
        rcases pair with ⟨below, left⟩
        have hbc := meterTerms_correct c.terms before left below hb
        simp [hb, meterPure] at h
        simp [equationRows, equation, hr, hbc, ← h.1]
  | ge =>
    simp only [meterEquationRowsRaw, hr, meterBind] at h
    cases ha : meterNegateTerms c.terms before with
    | none => simp [ha] at h
    | some pair =>
      rcases pair with ⟨above, left⟩
      have hac := meterNegateTerms_correct c.terms before left above ha
      simp [ha, meterPure] at h
      simp [equationRows, equation, hr, hac, ← h.1]

def meterEquationRows (c : Constraint) : Metered (List Row) :=
  meterBind charge fun _ => meterEquationRowsRaw c

theorem meterEquationRows_correct (c : Constraint) (before after : Nat) (result : List Row)
    (h : meterEquationRows c before = some (result, after)) :
    result = equationRows [] (equation c) := by
  cases before with
  | zero => simp [meterEquationRows, meterBind, charge] at h
  | succ before =>
    simp [meterEquationRows, meterBind, charge] at h
    exact meterEquationRowsRaw_correct c before after result h

def meterAppendRows : List Row → List Row → Metered (List Row)
  | [], rest => meterPure rest
  | row :: rows, rest =>
    meterBind charge fun _ =>
    meterBind (meterAppendRows rows rest) fun tail => meterPure (row :: tail)

theorem meterAppendRows_correct (rows rest : List Row) (before after : Nat)
    (result : List Row) (h : meterAppendRows rows rest before = some (result, after)) :
    result = rows ++ rest := by
  induction rows generalizing before after result with
  | nil => simp [meterAppendRows, meterPure] at h; exact h.1.symm
  | cons row rows ih =>
    cases before with
    | zero => simp [meterAppendRows, meterBind, charge] at h
    | succ before =>
      simp only [meterAppendRows, meterBind, charge] at h
      cases hm : meterAppendRows rows rest before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨tail, left⟩
        have ht := ih before left tail hm
        simp [hm, meterPure] at h
        simp [← h.1, ht]

def meterConstraintRows (r : Nat) (groups : List Nat) : List Constraint → Metered (List Row)
  | [] => meterPure []
  | c :: cs =>
    meterBind (meterEnabled r groups c) fun active =>
    if active then
      meterBind (meterEquationRows c) fun first =>
      meterBind (meterConstraintRows r groups cs) fun rest =>
      meterAppendRows first rest
    else meterConstraintRows r groups cs

theorem meterConstraintRows_correct (r : Nat) (groups : List Nat) (cs : List Constraint)
    (before after : Nat) (result : List Row)
    (h : meterConstraintRows r groups cs before = some (result, after)) :
    result = ((cs.filter (enabled r groups)).map equation).flatMap (equationRows []) := by
  induction cs generalizing before after result with
  | nil => simp [meterConstraintRows, meterPure] at h; exact h.1
  | cons c cs ih =>
    simp only [meterConstraintRows, meterBind] at h
    cases hm : meterEnabled r groups c before with
    | none => simp [hm] at h
    | some pair =>
      rcases pair with ⟨active, left⟩
      have he := meterEnabled_correct r groups c before left active hm
      cases active with
      | false =>
        simp [hm] at h
        have ht := ih left after result h
        simp only [List.filter_cons, ← he, Bool.false_eq_true, ↓reduceIte]
        exact ht
      | true =>
        simp [hm, meterBind] at h
        cases hf : meterEquationRows c left with
        | none => simp [hf] at h
        | some pair =>
          rcases pair with ⟨first, left2⟩
          have hfc := meterEquationRows_correct c left left2 first hf
          simp [hf] at h
          cases hr : meterConstraintRows r groups cs left2 with
          | none => simp [hr] at h
          | some pair =>
            rcases pair with ⟨rest, left3⟩
            have hrc := ih left2 left3 rest hr
            simp [hr] at h
            have ha := meterAppendRows_correct first rest left3 after result h
            simp only [List.filter_cons, ← he, ↓reduceIte, List.map_cons, List.flatMap_cons]
            simpa [hfc, hrc] using ha

def meterCaseRows (p : Plan) (r : Nat) (groups : List Nat) : Metered (List Row) :=
  meterBind (meterLimitRows 0 p.variables) fun bounds =>
  meterBind (meterConstraintRows r groups p.constraints) fun constraints =>
  meterAppendRows bounds constraints

theorem meterCaseRows_correct (p : Plan) (r : Nat) (groups : List Nat)
    (before after : Nat) (result : List Row)
    (h : meterCaseRows p r groups before = some (result, after)) :
    result = caseRows (problem p r groups) [] := by
  simp only [meterCaseRows, meterBind] at h
  cases hb : meterLimitRows 0 p.variables before with
  | none => simp [hb] at h
  | some pair =>
    rcases pair with ⟨bounds, left⟩
    have hbc := meterLimitRows_correct 0 p.variables before left bounds hb
    simp [hb] at h
    cases hc : meterConstraintRows r groups p.constraints left with
    | none => simp [hc] at h
    | some pair =>
      rcases pair with ⟨constraints, left2⟩
      have hcc := meterConstraintRows_correct r groups p.constraints left left2 constraints hc
      simp [hc] at h
      have ha := meterAppendRows_correct bounds constraints left2 after result h
      simpa [caseRows, problem, choiceRows, hbc, hcc] using ha

/-- Joint problems have no extremes, so exactly one refutation tree is required. -/
def meterCheckRefuted (p : Plan) (r : Nat) (groups : List Nat) (cert : Certificate) : Metered Bool :=
  meterBind (meterPointValidity p r groups p.constraints) fun valid =>
  if !valid then meterPure false else
  meterBind charge fun _ =>
  match cert with
  | [tree] =>
    meterBind (meterCaseRows p r groups) fun rows =>
    meterTree p.variables rows tree
  | _ => meterPure false

theorem checkRefuted_joint (p : Plan) (r : Nat) (groups : List Nat) (cert : Certificate) :
    checkRefuted (problem p r groups) cert =
      ((p.constraints.filter (enabled r groups)).all (fun c =>
        c.terms.all (fun t => t.1 < p.variables.length)) &&
      match cert with
      | [tree] => tree.refutes (fun i => (p.variables[i]?).any (·.whole))
          (caseRows (problem p r groups) [])
      | _ => false) := by
  cases cert with
  | nil => simp [checkRefuted, Problem.valid, problem, choices, checkCases]
  | cons tree trees =>
    cases trees with
    | nil =>
      have he : (fun (i : Nat) => (p.variables[i]?.map value).any Value.whole) =
          (fun i => (p.variables[i]?).any Variable.whole) := by
        funext i
        cases p.variables[i]? <;> rfl
      simp [checkRefuted, Problem.valid, problem, choices, checkCases, equation,
        List.all_map, List.getElem?_map, he]
    | cons tree2 rest => simp [checkRefuted, Problem.valid, problem, choices, checkCases]

theorem meterCheckRefuted_correct (p : Plan) (r : Nat) (groups : List Nat)
    (cert : Certificate) (before after : Nat) (result : Bool)
    (h : meterCheckRefuted p r groups cert before = some (result, after)) :
    result = checkRefuted (problem p r groups) cert := by
  simp only [meterCheckRefuted, meterBind] at h
  cases hm : meterPointValidity p r groups p.constraints before with
  | none => simp [hm] at h
  | some pair =>
    rcases pair with ⟨valid, left⟩
    have hv := meterPointValidity_correct p r groups p.constraints before left valid hm
    cases valid with
    | false =>
      simp [hm, meterPure] at h
      rw [checkRefuted_joint, ← hv]
      simp [h.1]
    | true =>
      simp [hm, meterBind] at h
      cases left with
      | zero => simp [charge] at h
      | succ left =>
       simp [charge] at h
       cases cert with
       | nil =>
         simp [meterPure] at h
         rw [checkRefuted_joint, ← hv]
         simp [h.1]
       | cons tree trees =>
         cases trees with
         | cons tree2 rest =>
           simp [meterPure] at h
           rw [checkRefuted_joint, ← hv]
           simp [h.1]
         | nil =>
           simp [meterBind] at h
           cases hr : meterCaseRows p r groups left with
           | none => simp [hr] at h
           | some pair =>
             rcases pair with ⟨rows, left2⟩
             have hrc := meterCaseRows_correct p r groups left left2 rows hr
             simp [hr] at h
             have ht := meterTree_correct p.variables tree rows left2 after result h
             rw [checkRefuted_joint, ← hv]
             simpa [hrc] using ht
end BettongJoint
