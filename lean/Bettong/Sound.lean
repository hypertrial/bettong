import Bettong.Check

/-!
# The checker is right

`refuted_sound`: a problem that `checkRefuted` accepts does not fit, over any linearly ordered field, so in
particular not over the rational or the real numbers.
`point_sound`: a problem that `checkPoint` accepts fits, over the rational numbers.
-/

namespace Bettong
open Lean.Grind

-- The lemmas that need no order still name one, so that all of them are stated over the same `K`.
set_option linter.unusedSectionVars false

attribute [local instance] Semiring.natCast Ring.intCast

/-! ## Rationals inside a field -/

section Cast
variable {K : Type u} [Field K] [LE K] [LT K] [Std.IsLinearOrder K] [Std.LawfulOrderLT K] [OrderedRing K]

theorem den_ne_zero (d : Nat) (h : d ≠ 0) : (d : K) ≠ 0 := Field.natCast_ne_zero h

theorem den_pos (q : Rat) : (0 : K) < (q.den : K) := OrderedRing.pos_natCast_of_pos _ q.den_pos

/-- Any way to write a rational as a fraction gives the same number of `K`. -/
theorem cast_mkRat (n : Int) (d : Nat) (h : d ≠ 0) : cast (mkRat n d) = (n : K) / (d : K) := by
  have key := (Rat.mkRat_eq_iff (mkRat n d).den_nz h).1 (Rat.mkRat_self (mkRat n d))
  have key : (((mkRat n d).num * (d : Int) : Int) : K) = ((n * ((mkRat n d).den : Int) : Int) : K) := by rw [key]
  rw [Ring.intCast_mul, Ring.intCast_mul, Ring.intCast_natCast, Ring.intCast_natCast] at key
  have h1 := den_ne_zero (K := K) d h
  have h2 := den_ne_zero (K := K) _ (mkRat n d).den_nz
  unfold cast
  grind

theorem cast_add (a b : Rat) : (cast (a + b) : K) = cast a + cast b := by
  have h1 := den_ne_zero (K := K) _ a.den_nz
  have h2 := den_ne_zero (K := K) _ b.den_nz
  rw [Rat.add_def', cast_mkRat _ _ (Nat.mul_ne_zero a.den_nz b.den_nz), Ring.intCast_add, Ring.intCast_mul,
    Ring.intCast_mul, Ring.intCast_natCast, Ring.intCast_natCast, Semiring.natCast_mul]
  unfold cast
  grind

theorem cast_mul (a b : Rat) : (cast (a * b) : K) = cast a * cast b := by
  have h1 := den_ne_zero (K := K) _ a.den_nz
  have h2 := den_ne_zero (K := K) _ b.den_nz
  rw [Rat.mul_def', cast_mkRat _ _ (Nat.mul_ne_zero a.den_nz b.den_nz), Ring.intCast_mul, Semiring.natCast_mul]
  unfold cast
  grind

theorem cast_int (n : Int) : (cast (n : Rat) : K) = (n : K) := by
  have : ((1 : Nat) : K) = 1 := Semiring.natCast_one
  simp only [cast, Rat.num_intCast, Rat.den_intCast]
  grind

theorem int_le {m n : Int} (h : m ≤ n) : (m : K) ≤ (n : K) := by
  have := OrderedRing.nonneg_intCast_of_nonneg (R := K) (n - m) (by omega)
  rw [Ring.intCast_sub] at this
  grind

theorem cast_neg (a : Rat) : (cast (-a) : K) = -cast a := by
  simp only [cast, Rat.neg_num, Rat.neg_den, Ring.intCast_neg]
  grind

theorem cast_zero : (cast 0 : K) = 0 := (cast_int 0).trans Ring.intCast_zero
theorem cast_one : (cast 1 : K) = 1 := (cast_int 1).trans Ring.intCast_one

theorem cast_pos {a : Rat} (h : 0 < a) : (0 : K) < cast a := by
  have hn : 0 < a.num := by have := (Rat.lt_iff 0 a).1 h; simpa using this
  have h1 : (0 : K) < (a.num : K) := OrderedRing.pos_intCast_of_pos _ hn
  have h2 := Field.IsOrdered.inv_pos_iff.2 (den_pos (K := K) a)
  have := OrderedRing.mul_pos h1 h2
  unfold cast
  grind

theorem cast_neg_of_neg {a : Rat} (h : a < 0) : (cast a : K) < 0 := by
  have := cast_pos (K := K) (a := -a) (by grind)
  rw [cast_neg] at this
  grind

end Cast

/-- Between rationals the conversion changes nothing. -/
theorem cast_rat (q : Rat) : (cast q : Rat) = q := by
  have : (q.num : Rat) / (q.den : Rat) = q := by rw [← Rat.mkRat_eq_div, Rat.mkRat_self]
  exact this

/-! ## Rows -/

section Rows
variable {K : Type u} [Field K] [LE K] [LT K] [Std.IsLinearOrder K] [Std.LawfulOrderLT K] [OrderedRing K]
variable (x : Nat → K)

def Row.Holds (r : Row) : Prop := total x r.terms ≤ cast r.bound

theorem total_append (s t : List (Nat × Rat)) : total x (s ++ t) = total x s + total x t := by
  induction s with
  | nil => simp only [List.nil_append, total]; grind
  | cons h s ih => obtain ⟨i, a⟩ := h; simp only [List.cons_append, total, ih]; grind

theorem total_neg (s : List (Nat × Rat)) : total x (s.map fun (i, a) => (i, -a)) = -total x s := by
  induction s with
  | nil => simp only [List.map_nil, total]; grind
  | cons h s ih => obtain ⟨i, a⟩ := h; simp only [List.map_cons, total, ih, cast_neg]; grind

theorem total_addTerm (i : Nat) (a : Rat) (s : List (Nat × Rat)) :
    total x (addTerm i a s) = cast a * x i + total x s := by
  induction s with
  | nil => rfl
  | cons h s ih =>
    obtain ⟨j, b⟩ := h
    simp only [addTerm]
    split
    · rfl
    · split
      · next h => subst h; simp only [total, cast_add]; grind
      · simp only [total, ih]; grind

theorem total_addTerms (m : Rat) (s t : List (Nat × Rat)) :
    total x (s.foldr (fun (i, a) terms => addTerm i (m * a) terms) t) = cast m * total x s + total x t := by
  induction s with
  | nil => simp only [List.foldr_nil, total]; grind
  | cons h s ih => obtain ⟨i, a⟩ := h; simp only [List.foldr_cons, total_addTerm, ih, total, cast_mul]; grind

theorem total_zero (s : List (Nat × Rat)) (h : s.all (·.2 == 0) = true) : total x s = 0 := by
  induction s with
  | nil => rfl
  | cons t s ih =>
    obtain ⟨i, a⟩ := t
    simp only [List.all_cons, Bool.and_eq_true, beq_iff_eq] at h
    simp only [total, ih h.2, h.1, cast_zero]
    grind

theorem combination_holds (rows : List Row) (next : Nat) (terms : List (Nat × Rat)) (sum : Row)
    (h : combination rows next terms = some sum) (holds : ∀ r ∈ rows, r.Holds x) : sum.Holds x := by
  fun_induction combination rows next terms generalizing sum with
  | case1 => cases h; simp only [Row.Holds, total, cast_zero]; grind
  | case2 => cases h
  | case3 row rows next m rest pos ih =>
    simp only [Option.map_eq_some_iff] at h
    obtain ⟨s, hs, rfl⟩ := h
    have h1 := ih s hs (fun r hr => holds r (List.mem_cons_of_mem _ hr))
    have h2 := holds row List.mem_cons_self
    have h3 := OrderedRing.mul_le_mul_of_nonneg_left h2 (Std.le_of_lt (cast_pos (K := K) pos))
    simp only [Row.Holds, total_addTerms, cast_add, cast_mul] at *
    grind
  | case4 => cases h
  | case5 row rows next n m rest _ ih => exact ih sum h (fun r hr => holds r (List.mem_cons_of_mem _ hr))

theorem refutes_sound (whole : Nat → Bool) (integral : ∀ v, whole v = true → ∃ n : Int, x v = (n : K))
    (tree : Tree) (rows : List Row) (h : tree.refutes whole rows = true) : ¬ ∀ r ∈ rows, r.Holds x := by
  induction tree generalizing rows with
  | combine terms =>
    intro holds
    simp only [Tree.refutes] at h
    split at h
    · cases h
    · next sum hs =>
      simp only [Bool.and_eq_true, decide_eq_true_eq] at h
      have h1 := combination_holds x rows 0 terms sum hs holds
      have h2 := cast_neg_of_neg (K := K) h.2
      simp only [Row.Holds, total_zero x _ h.1] at h1
      grind
  | split v c low high ihl ihh =>
    intro holds
    simp only [Tree.refutes, Bool.and_eq_true] at h
    obtain ⟨n, hn⟩ := integral v h.1.1
    -- The new row holds in one of the two branches, and that branch is refuted.
    by_cases hc : n ≤ c
    · refine ihl _ h.1.2 fun r hr => ?_
      rcases List.mem_append.1 hr with hr | hr
      · exact holds r hr
      · have h1 : (n : K) ≤ (c : K) := int_le hc
        simp only [List.mem_singleton] at hr
        subst hr
        simp only [Row.Holds, total, cast_one, cast_int, hn]
        grind
    · refine ihh _ h.2 fun r hr => ?_
      rcases List.mem_append.1 hr with hr | hr
      · exact holds r hr
      · have h1 : ((c + 1 : Int) : K) ≤ (n : K) := int_le (by omega)
        rw [Ring.intCast_add, Ring.intCast_one] at h1
        simp only [List.mem_singleton] at hr
        subst hr
        simp only [Row.Holds, total, Rat.sub_eq_add_neg, cast_add, cast_neg, cast_one, cast_int, hn]
        grind

/-! ## The rows of a case hold when the problem fits and the case is the right one -/

theorem limitRows_hold (vs : List Value) (next : Nat)
    (h : ∀ (i : Nat) (v : Value), vs[i]? = some v → v.Allows (x (next + i))) : ∀ r ∈ limitRows next vs, r.Holds x := by
  induction vs generalizing next with
  | nil => intro r hr; cases hr
  | cons v vs ih =>
    intro r hr
    have hv := h 0 v rfl
    simp only [limitRows, List.mem_append, Option.mem_toList, Option.map_eq_some_iff] at hr
    rcases hr with (⟨q, hq, rfl⟩ | ⟨q, hq, rfl⟩) | hr
    · have := hv.1 q hq
      simp only [Row.Holds, total, cast_neg, cast_one]
      grind
    · have := hv.2.1 q hq
      simp only [Row.Holds, total, cast_one]
      grind
    · refine ih (next + 1) (fun i w hw => ?_) r hr
      have := h (i + 1) w (by simpa using hw)
      rwa [show next + 1 + i = next + (i + 1) by omega]

/-- Some case names, for every extreme, a member that attains it. -/
theorem exists_choice (es : List Extreme) (e : Nat → K)
    (h : ∀ (j : Nat) (m : Extreme), es[j]? = some m → m.IsAttained x (e j)) :
    ∃ c ∈ choices es, (∀ j, j < es.length → e j = x (c[j]?.getD 0)) ∧ ∀ r ∈ choiceRows es c, r.Holds x := by
  induction es generalizing e with
  | nil => exact ⟨[], List.mem_singleton.2 rfl, fun j hj => absurd hj (by simp), fun r hr => by cases hr⟩
  | cons m es ih =>
    obtain ⟨⟨i, hi, hx⟩, bounds⟩ := h 0 m rfl
    obtain ⟨c, hc, hv, hr⟩ := ih (fun j => e (j + 1)) (fun j m' hm => h (j + 1) m' (by simpa using hm))
    refine ⟨i :: c, ?_, ?_, ?_⟩
    · simp only [choices, List.mem_flatMap, List.mem_map]
      exact ⟨i, hi, c, hc, rfl⟩
    · intro j hj
      cases j with
      | zero => exact hx
      | succ j => simpa using hv j (by simpa using hj)
    · intro r hmem
      simp only [choiceRows, List.mem_append, List.mem_map, List.mem_filter] at hmem
      rcases hmem with ⟨k, ⟨hk, _⟩, rfl⟩ | hmem
      · have hb := bounds k hk
        rw [hx] at hb
        split <;> simp_all only [ite_true, Row.Holds, total, cast_neg, cast_one, cast_zero] <;> grind
      · exact hr r hmem

theorem total_choice (e : Nat → K) (c : List Nat) (s : List (Nat × Rat))
    (h : ∀ t ∈ s, e t.1 = x (c[t.1]?.getD 0)) :
    total x (s.map fun (j, a) => (c[j]?.getD 0, a)) = total e s := by
  induction s with
  | nil => rfl
  | cons t s ih =>
    obtain ⟨j, a⟩ := t
    simp only [List.map_cons, total, ih (fun t ht => h t (List.mem_cons_of_mem _ ht)), h (j, a) List.mem_cons_self]

theorem equationRows_hold (e : Nat → K) (c : List Nat) (q : Equation)
    (h : ∀ t ∈ q.extremes, e t.1 = x (c[t.1]?.getD 0)) (holds : q.Holds x e) :
    ∀ r ∈ equationRows c q, r.Holds x := by
  have ht := total_choice x e c q.extremes h
  intro r hr
  simp only [Equation.Holds] at holds
  simp only [equationRows] at hr
  split at hr <;> simp_all only [List.mem_cons, List.not_mem_nil, or_false] <;>
    first
    | (rcases hr with rfl | rfl <;> simp only [Row.Holds, total_neg, total_append, ht, cast_neg] <;> grind)
    | (subst hr; simp only [Row.Holds, total_neg, total_append, ht, cast_neg]; grind)

theorem checkCases_mem (p : Problem) (cs : List (List Nat)) (trees : Certificate)
    (h : checkCases p cs trees = true) (c : List Nat) (hc : c ∈ cs) :
    ∃ tree : Tree, tree.refutes (fun v => p.values[v]?.any (·.whole)) (caseRows p c) = true := by
  fun_induction checkCases p cs trees with
  | case1 => cases hc
  | case2 c' cs t ts ih =>
    simp only [Bool.and_eq_true] at h
    rcases List.mem_cons.1 hc with rfl | hc
    · exact ⟨t, h.1⟩
    · exact ih h.2 hc
  | case3 => cases h

end Rows

/-! ## The two theorems -/

theorem refuted_sound (K : Type u) [Field K] [LE K] [LT K] [Std.IsLinearOrder K] [Std.LawfulOrderLT K]
    [OrderedRing K] (p : Problem) (c : Certificate) : checkRefuted p c = true → ¬ Fits K p := by
  intro h ⟨x, e, hvalues, hextremes, hequations⟩
  simp only [checkRefuted, Bool.and_eq_true] at h
  obtain ⟨choice, hmem, hchoice, hrows⟩ := exists_choice x p.extremes e hextremes
  obtain ⟨tree, htree⟩ := checkCases_mem p _ c h.2 choice hmem
  refine refutes_sound x _ ?_ tree _ htree ?_
  · intro v hv
    simp only [Option.any_eq_true] at hv
    obtain ⟨value, hvalue, hwhole⟩ := hv
    exact (hvalues v value hvalue).2.2 hwhole
  · intro r hr
    simp only [caseRows, List.mem_append, List.mem_flatMap] at hr
    rcases hr with (hr | hr) | ⟨q, hq, hr⟩
    · exact limitRows_hold x p.values 0 (fun i v hv => by simpa using hvalues i v hv) r hr
    · exact hrows r hr
    · refine equationRows_hold x e choice q (fun t ht => hchoice _ ?_) (hequations q hq) r hr
      have := h.1
      simp only [Problem.valid, Bool.and_eq_true, List.all_eq_true, decide_eq_true_eq] at this
      exact (this.2 q hq).2 t ht

theorem sumAt_eq (x : Nat → Rat) (s : List (Nat × Rat)) : sumAt x s = total x s := by
  induction s with
  | nil => rfl
  | cons h s ih => obtain ⟨i, a⟩ := h; simp only [total, cast_rat, ← ih]; rfl

theorem best_spec (isMax : Bool) (a : Rat) (s : List Rat) :
    best isMax a s ∈ a :: s ∧ ∀ b ∈ a :: s, if isMax then b ≤ best isMax a s else best isMax a s ≤ b := by
  induction s with
  | nil => cases isMax <;> simp [best]
  | cons c s ih =>
    simp only [best, List.foldr_cons, List.mem_cons] at *
    cases isMax <;> grind

theorem Extreme.at_isAttained (x : Nat → Rat) (m : Extreme) (h : m.members ≠ []) : m.IsAttained x (m.at x) := by
  unfold Extreme.IsAttained Extreme.at
  split
  · contradiction
  · next i rest hm =>
    have := best_spec m.isMax (x i) (rest.map x)
    rw [← List.map_cons (f := x)] at this
    rw [hm]
    refine ⟨?_, fun k hk => this.2 _ (List.mem_map_of_mem hk)⟩
    obtain ⟨k, hk, he⟩ := List.mem_map.1 this.1
    exact ⟨k, hk, he.symm⟩

theorem Value.admits_allows (v : Value) (t : Rat) (h : v.admits t = true) : v.Allows t := by
  simp only [Value.admits, Bool.and_eq_true, Option.all_eq_true, decide_eq_true_eq, Bool.or_eq_true,
    Bool.not_eq_true', beq_iff_eq] at h
  refine ⟨fun q hq => ?_, fun q hq => ?_, fun hw => ⟨t.num, ?_⟩⟩
  · rw [cast_rat]; exact h.1.1 q hq
  · rw [cast_rat]; exact h.1.2 q hq
  · have := h.2.resolve_left (by simp [hw])
    exact Rat.ext rfl this

theorem point_sound (p : Problem) (pt : List Rat) : checkPoint p pt = true → Fits Rat p := by
  intro h
  simp only [checkPoint, Bool.and_eq_true, beq_iff_eq] at h
  obtain ⟨⟨⟨hvalid, hlength⟩, hvalues⟩, hequations⟩ := h
  let x (i : Nat) : Rat := pt[i]?.getD 0
  refine ⟨x, fun j => (p.extremes.map (Extreme.at x))[j]?.getD 0, fun i v hv => ?_, fun j m hm => ?_, fun q hq => ?_⟩
  · obtain ⟨hi, _⟩ := List.getElem?_eq_some_iff.1 hv
    have hp : pt[i]? = some pt[i] := List.getElem?_eq_getElem (hlength ▸ hi)
    have hz : (v, pt[i]) ∈ p.values.zip pt :=
      List.mem_iff_getElem?.2 ⟨i, by simp [List.getElem?_zip_eq_some, hv, hp]⟩
    simp only [x, hp, Option.getD_some]
    exact v.admits_allows _ (List.all_eq_true.1 hvalues _ hz)
  · simp only [List.getElem?_map, hm, Option.map_some, Option.getD_some]
    refine m.at_isAttained _ ?_
    simp only [Problem.valid, Bool.and_eq_true, List.all_eq_true] at hvalid
    have := (hvalid.1 m (List.mem_of_getElem? hm)).1.1
    simpa using this
  · have := List.all_eq_true.1 hequations q hq
    simp only [sumAt_eq] at this
    simp only [Equation.Holds, cast_rat]
    cases hr : q.relation <;> rw [hr] at this <;> simpa [Relation.test, x] using this

end Bettong
