import Bettong.Sound

/-! Typed joint-linear reference semantics. Source authority and roster completeness
are external obligations; unit consistency is expressed at the typed boundary. -/
namespace BettongJoint
open Bettong Lean.Grind

structure Variable where
  unit : Nat
  low : Rat
  high : Rat
  whole : Bool

structure Constraint where
  reading : Nat
  requires : List Nat
  unit : Nat
  relation : Relation
  terms : List (Nat × Rat)
  constant : Rat

structure Plan where
  groups : List Nat
  admissible : List Nat
  variables : List Variable
  constraints : List Constraint

def unitsValid (p : Plan) : Prop :=
  ∀ c ∈ p.constraints, ∀ t ∈ c.terms,
    ∃ v, p.variables[t.1]? = some v ∧ v.unit = c.unit

def value (v : Variable) : Value := ⟨some v.low, some v.high, v.whole⟩
def equation (c : Constraint) : Equation := ⟨c.relation, c.terms, [], c.constant⟩
def enabled (r : Nat) (groups : List Nat) (c : Constraint) : Bool :=
  (c.reading == r) && c.requires.all (groups.contains ·)

def problem (p : Plan) (r : Nat) (groups : List Nat) : Problem :=
  ⟨p.variables.map value, [], (p.constraints.filter (enabled r groups)).map equation⟩

/-- The semantics refers directly to each typed variable and enabled constraint. -/
def valuation (p : Plan) (r : Nat) (groups : List Nat) (x : Nat → Rat) : Prop :=
  (∀ i v, p.variables[i]? = some v →
    v.low ≤ x i ∧ x i ≤ v.high ∧ (v.whole = true → ∃ n : Int, x i = (n : Rat))) ∧
  (∀ c ∈ p.constraints, enabled r groups c = true →
    match c.relation with
    | .eq => total x c.terms + c.constant = 0
    | .le => total x c.terms + c.constant ≤ 0
    | .ge => total x c.terms + c.constant ≥ 0)

def feasible (p : Plan) (r : Nat) (groups : List Nat) : Prop :=
  ∃ x, valuation p r groups x

/-- The same point, including all of its coordinates, satisfies the checked problem. -/
theorem valuation_iff_problem (p : Plan) (r : Nat) (groups : List Nat) (x : Nat → Rat) :
    valuation p r groups x ↔
      (∀ i (v : Value), (problem p r groups).values[i]? = some v → v.Allows (x i)) ∧
      (∀ q ∈ (problem p r groups).equations, q.Holds x (fun _ => 0)) := by
  constructor
  · intro ⟨hv, hc⟩
    constructor
    · intro i v h
      simp only [problem, List.getElem?_map, Option.map_eq_some_iff] at h
      obtain ⟨w, hw, rfl⟩ := h
      have hw' := hv i w hw
      simp only [value, Value.Allows, Option.some.injEq, cast_rat]
      exact ⟨fun _ h => h ▸ hw'.1, fun _ h => h ▸ hw'.2.1, hw'.2.2⟩
    · intro q hq
      simp only [problem, List.mem_map, List.mem_filter] at hq
      obtain ⟨c, ⟨hc', he⟩, rfl⟩ := hq
      have h := hc c hc' he
      cases hr : c.relation <;> simp [hr, equation, Equation.Holds, total, cast_rat] at h ⊢ <;> grind
  · intro ⟨hv, hc⟩
    constructor
    · intro i v hi
      have h := hv i (value v) (by simp [problem, hi])
      simpa [value, Value.Allows, cast_rat] using h
    · intro c hmem hen
      have h := hc (equation c) (by simp only [problem, List.mem_map, List.mem_filter]; exact ⟨c, ⟨hmem, hen⟩, rfl⟩)
      cases hr : c.relation <;> simp [hr, equation, Equation.Holds, total, cast_rat] at h ⊢ <;> grind

theorem feasible_iff_fits (p : Plan) (r : Nat) (groups : List Nat) :
    feasible p r groups ↔ Fits Rat (problem p r groups) := by
  constructor
  · rintro ⟨x, hx⟩
    obtain ⟨hv, he⟩ := (valuation_iff_problem p r groups x).mp hx
    exact ⟨x, fun _ => 0, hv, by simp [problem], he⟩
  · rintro ⟨x, e, hv, _, he⟩
    refine ⟨x, (valuation_iff_problem p r groups x).mpr ⟨hv, ?_⟩⟩
    intro q hq
    have h := he q hq
    simp only [problem, List.mem_map, List.mem_filter] at hq
    obtain ⟨c, _, rfl⟩ := hq
    simpa [equation, Equation.Holds, total] using h

/-- Adding selected groups only enables constraints, so a larger query relaxes
in the reverse direction, without changing its valuation. -/
theorem valuation_mono (p : Plan) (r : Nat) (s t : List Nat)
    (subset : ∀ g ∈ s, g ∈ t) (x : Nat → Rat)
    (h : valuation p r t x) : valuation p r s x := by
  refine ⟨h.1, ?_⟩
  intro c hc hs
  apply h.2 c hc
  simp only [enabled, Bool.and_eq_true, List.all_eq_true, List.contains_iff_mem] at hs ⊢
  exact ⟨hs.1, fun g hg => subset g (hs.2 g hg)⟩

/-- A checked point denotes exactly the displayed coordinates, not just some
other point whose existence follows from satisfiability. -/
theorem checked_point_valuation (p : Plan) (r : Nat) (groups : List Nat) (pt : List Rat)
    (h : checkPoint (problem p r groups) pt = true) :
    valuation p r groups (fun i => pt[i]?.getD 0) := by
  simp only [checkPoint, Bool.and_eq_true, beq_iff_eq] at h
  obtain ⟨⟨⟨_, hlength⟩, hvalues⟩, hequations⟩ := h
  let x (i : Nat) : Rat := pt[i]?.getD 0
  apply (valuation_iff_problem p r groups x).mpr
  constructor
  · intro i v hv
    obtain ⟨hi, _⟩ := List.getElem?_eq_some_iff.1 hv
    have hp : pt[i]? = some pt[i] := List.getElem?_eq_getElem (hlength ▸ hi)
    have hz : (v, pt[i]) ∈ (problem p r groups).values.zip pt :=
      List.mem_iff_getElem?.2 ⟨i, by simp [List.getElem?_zip_eq_some, hv, hp]⟩
    simp only [x, hp, Option.getD_some]
    exact v.admits_allows _ (List.all_eq_true.1 hvalues _ hz)
  · intro q hq
    have hq' := List.all_eq_true.1 hequations q hq
    simp only [sumAt_eq] at hq'
    simp only [Equation.Holds, cast_rat]
    cases hr : q.relation <;> rw [hr] at hq' <;> simpa [Relation.test, x, problem] using hq'

theorem checked_refutation (p : Plan) (r : Nat) (groups : List Nat) (cert : Certificate)
    (h : checkRefuted (problem p r groups) cert = true) : ¬ feasible p r groups := by
  intro hf
  exact refuted_sound Rat _ cert h ((feasible_iff_fits p r groups).mp hf)

abbrev Query := Nat × List Nat
abbrev Requirement := Query × Bool

def pairs : List Nat → List (List Nat)
  | [] => []
  | a :: rest => (rest.map fun b => [a, b]) ++ pairs rest

def deletions (groups : List Nat) : List (List Nat) :=
  groups.map fun g => groups.filter (· != g)

inductive Claim where
  | feasible (r : Nat) (groups : List Nat) (point : List Rat)
  | infeasible (r : Nat) (groups : List Nat)
  | pairwise (r : Nat) (groups : List Nat)
  | minimal (r : Nat) (groups : List Nat)
  | possible (r : Nat) (groups : List Nat) (point : List Rat)
  | impossibleAll (readings : List Nat) (groups : List Nat)

def sat (r : Nat) (groups : List Nat) : Requirement := ((r, groups), true)
def unsat (r : Nat) (groups : List Nat) : Requirement := ((r, groups), false)

def roster : Claim → List Requirement
  | .feasible r gs _ | .possible r gs _ => [sat r gs]
  | .infeasible r gs => [sat r [], unsat r gs]
  | .pairwise r gs => [sat r []] ++ gs.map (fun g => sat r [g]) ++
      (pairs gs).map (sat r) ++ [unsat r gs]
  | .minimal r gs => [sat r [], unsat r gs] ++ (deletions gs).map (sat r)
  | .impossibleAll rs gs => rs.flatMap fun r => [sat r [], unsat r gs]

/-- Identity-bound premises; duplicates in the derived roster require one answer.
The caller must separately establish that `readings` is the complete, nonempty
admissible roster and that selected groups and named readings are in scope. -/
def covered (answers : Requirement → Prop) (claim : Claim) : Prop :=
  ∀ req, answers req ↔ req ∈ roster claim

def answersSound (p : Plan) (answers : Requirement → Prop) : Prop :=
  ∀ r gs, (answers (sat r gs) → feasible p r gs) ∧
          (answers (unsat r gs) → ¬ feasible p r gs)

/-- Every required identity is supported, including background, singleton,
pair, deletion and complete-reading premises. -/
theorem roster_sound (p : Plan) (claim : Claim) (answers : Requirement → Prop)
    (coverage : covered answers claim) (sound : answersSound p answers) :
    ∀ req ∈ roster claim,
      match req with
      | ((r, gs), true) => feasible p r gs
      | ((r, gs), false) => ¬ feasible p r gs := by
  intro ⟨⟨r, gs⟩, verdict⟩ h
  have ha := (coverage _).2 h
  cases verdict with
  | false => exact (sound r gs).2 ha
  | true => exact (sound r gs).1 ha

inductive Evidence where
  | point (values : List Rat)
  | refutation (certificate : Certificate)

structure Premise where
  query : Query
  evidence : Evidence

def requirement (premise : Premise) : Requirement :=
  (premise.query, match premise.evidence with | .point _ => true | .refutation _ => false)

def checkPremise (p : Plan) (premise : Premise) : Bool :=
  match premise.query, premise.evidence with
  | (r, gs), .point point => checkPoint (problem p r gs) point
  | (r, gs), .refutation cert => checkRefuted (problem p r gs) cert

def checkRoster (claim : Claim) (premises : List Premise) : Bool :=
  let supplied := premises.map requirement
  (roster claim).all supplied.contains && supplied.all (roster claim).contains &&
    decide (premises.map Premise.query).Nodup

def checkPremises (p : Plan) (claim : Claim) (premises : List Premise) : Bool :=
  checkRoster claim premises && premises.all (checkPremise p)

def supplied (premises : List Premise) (req : Requirement) : Prop :=
  ∃ premise ∈ premises, requirement premise = req

theorem checked_roster (claim : Claim) (premises : List Premise)
    (h : checkRoster claim premises = true) : covered (supplied premises) claim := by
  simp only [checkRoster, Bool.and_eq_true, List.all_eq_true, List.contains_iff_mem] at h
  intro req
  constructor
  · rintro ⟨entry, he, rfl⟩
    exact h.1.2 _ (List.mem_map_of_mem he)
  · intro hr
    obtain ⟨entry, he, heq⟩ := List.mem_map.1 (h.1.1 req hr)
    exact ⟨entry, he, heq⟩

theorem checked_answers_sound (p : Plan) (premises : List Premise)
    (h : premises.all (checkPremise p) = true) : answersSound p (supplied premises) := by
  intro r gs
  constructor
  · rintro ⟨⟨⟨r', gs'⟩, evidence⟩, hm, he⟩
    have hp := List.all_eq_true.1 h _ hm
    cases evidence with
    | point pt =>
      simp only [requirement, sat, Prod.mk.injEq, and_true] at he
      rcases he with ⟨rfl, rfl⟩
      exact ⟨_, checked_point_valuation p r' gs' pt hp⟩
    | refutation cert => simp [requirement, sat] at he
  · rintro ⟨⟨⟨r', gs'⟩, evidence⟩, hm, he⟩
    have hp := List.all_eq_true.1 h _ hm
    cases evidence with
    | point pt => simp [requirement, unsat] at he
    | refutation cert =>
      simp only [requirement, unsat, Prod.mk.injEq, and_true] at he
      rcases he with ⟨rfl, rfl⟩
      exact checked_refutation p r' gs' cert hp

theorem checkPremises_sound (p : Plan) (claim : Claim) (premises : List Premise)
    (h : checkPremises p claim premises = true) :
    ∀ req ∈ roster claim,
      match req with
      | ((r, gs), true) => feasible p r gs
      | ((r, gs), false) => ¬ feasible p r gs := by
  simp only [checkPremises, Bool.and_eq_true] at h
  exact roster_sound p claim _ (checked_roster claim premises h.1) (checked_answers_sound p premises h.2)

/-- Logical consequences for each constructor, conditional on scope validation
and, for displayed points, the separate exact point binding below. -/
def claimFacts (p : Plan) : Claim → Prop
  | .feasible r gs _ | .possible r gs _ => feasible p r gs
  | .infeasible r gs => feasible p r [] ∧ ¬ feasible p r gs
  | .pairwise r gs => feasible p r [] ∧ (∀ g ∈ gs, feasible p r [g]) ∧
      (∀ pair ∈ pairs gs, feasible p r pair) ∧ ¬ feasible p r gs
  | .minimal r gs => feasible p r [] ∧ ¬ feasible p r gs ∧
      (∀ deletion ∈ deletions gs, feasible p r deletion)
  | .impossibleAll rs gs => ∀ r ∈ rs, feasible p r [] ∧ ¬ feasible p r gs

theorem claimFacts_of_checked (p : Plan) (claim : Claim) (premises : List Premise)
    (h : checkPremises p claim premises = true) : claimFacts p claim := by
  have hs := checkPremises_sound p claim premises h
  cases claim with
  | feasible r gs pt | possible r gs pt =>
    exact hs (sat r gs) (by simp [roster])
  | infeasible r gs =>
    exact ⟨hs (sat r []) (by simp [roster]), hs (unsat r gs) (by simp [roster])⟩
  | pairwise r gs =>
    refine ⟨hs (sat r []) (by simp [roster]), ?_, ?_, hs (unsat r gs) (by simp [roster])⟩
    · intro g hg
      exact hs (sat r [g]) (by simp [roster]; exact Or.inr (Or.inl ⟨g, hg, rfl⟩))
    · intro pair hp
      exact hs (sat r pair) (by simp [roster]; exact Or.inr (Or.inr (Or.inl ⟨pair, hp, rfl⟩)))
  | minimal r gs =>
    refine ⟨hs (sat r []) (by simp [roster]), hs (unsat r gs) (by simp [roster]), ?_⟩
    intro deletion hd
    exact hs (sat r deletion) (by simp [roster]; exact Or.inr (Or.inr ⟨deletion, hd, rfl⟩))
  | impossibleAll rs gs =>
    intro r hr
    constructor
    · exact hs (sat r []) (by simp [roster]; exact ⟨r, hr, Or.inl rfl⟩)
    · exact hs (unsat r gs) (by simp [roster]; exact ⟨r, hr, Or.inr rfl⟩)

/-- The displayed point must be the same point carried by the matching premise. -/
def checkDisplay (claim : Claim) (premises : List Premise) : Bool :=
  match claim with
  | .feasible r gs point | .possible r gs point =>
      premises.any fun premise =>
        match premise.evidence with
        | .point values => (premise.query == (r, gs)) && (values == point)
        | .refutation _ => false
  | _ => true

theorem checked_display (p : Plan) (r : Nat) (gs : List Nat) (point : List Rat)
    (premises : List Premise) (checks : premises.all (checkPremise p) = true)
    (display : checkDisplay (.feasible r gs point) premises = true) :
    valuation p r gs (fun i => point[i]?.getD 0) := by
  simp only [checkDisplay, List.any_eq_true] at display
  obtain ⟨⟨⟨r', gs'⟩, evidence⟩, hm, hd⟩ := display
  have hc := List.all_eq_true.1 checks _ hm
  cases evidence with
  | refutation cert => contradiction
  | point values =>
    simp only [Bool.and_eq_true, beq_iff_eq, Prod.mk.injEq] at hd
    obtain ⟨⟨rfl, rfl⟩, rfl⟩ := hd
    exact checked_point_valuation p r' gs' values hc

/-- A feasible one-group deletion supplies every smaller subset that omits
that group with the same witness. -/
theorem deletion_implies_subset (p : Plan) (r : Nat) (groups s : List Nat) (g : Nat)
    (inside : ∀ x ∈ s, x ∈ groups) (omits : g ∉ s)
    (h : feasible p r (groups.filter (· != g))) : feasible p r s := by
  obtain ⟨x, hx⟩ := h
  refine ⟨x, valuation_mono p r s _ ?_ x hx⟩
  intro a ha
  simp only [List.mem_filter, bne_iff_ne]
  exact ⟨inside a ha, fun eq => omits (eq ▸ ha)⟩

/-- Scope rosters are supplied by the typed plan; their external authority and
completeness are host obligations. -/
def selectedGroups : Claim → List Nat
  | .feasible _ gs _ | .infeasible _ gs | .pairwise _ gs | .minimal _ gs
  | .possible _ gs _ | .impossibleAll _ gs => gs

def scopeCheck (p : Plan) (claim : Claim) : Bool :=
  let gs := selectedGroups claim
  (!gs.isEmpty) && decide gs.Nodup && gs.all p.groups.contains &&
  match claim with
  | .feasible r _ _ | .infeasible r _ | .minimal r _ | .possible r _ _ =>
      p.admissible.contains r
  | .pairwise r gs => p.admissible.contains r && decide (3 ≤ gs.length)
  | .impossibleAll rs _ => (!rs.isEmpty) && (rs == p.admissible)

/-- The complete admissible roster here is the one supplied by the plan. -/
def scopeMeaning (p : Plan) (claim : Claim) : Prop :=
  let gs := selectedGroups claim
  gs ≠ [] ∧ gs.Nodup ∧ (∀ g ∈ gs, g ∈ p.groups) ∧
  match claim with
  | .feasible r _ _ | .infeasible r _ | .minimal r _ | .possible r _ _ => r ∈ p.admissible
  | .pairwise r gs => r ∈ p.admissible ∧ 3 ≤ gs.length
  | .impossibleAll rs _ => rs ≠ [] ∧ rs = p.admissible

theorem scopeCheck_sound (p : Plan) (claim : Claim) (h : scopeCheck p claim = true) :
    scopeMeaning p claim := by
  cases claim <;>
    simp only [scopeCheck, scopeMeaning, selectedGroups, Bool.and_eq_true,
      List.all_eq_true, List.contains_iff_mem, Bool.not_eq_true',
      beq_iff_eq, decide_eq_true_eq] at h ⊢ <;>
    rcases h with ⟨⟨⟨ha, hb⟩, hc⟩, hd⟩ <;>
    simp at ha hd <;>
    exact ⟨ha, of_decide_eq_true hb, hc, hd⟩

def checkUnits (p : Plan) : Bool :=
  p.constraints.all fun c => c.terms.all fun t =>
    (p.variables[t.1]?).any fun v => v.unit == c.unit

theorem checkUnits_sound (p : Plan) (h : checkUnits p = true) : unitsValid p := by
  simp only [checkUnits, List.all_eq_true, Option.any_eq_true, beq_iff_eq] at h
  intro c hc t ht
  exact h c hc t ht

def planValid (p : Plan) : Prop :=
  p.groups ≠ [] ∧ p.groups.Nodup ∧ p.admissible.Nodup ∧
  (∀ v ∈ p.variables, v.low ≤ v.high) ∧
  (∀ c ∈ p.constraints, c.requires.Nodup ∧
    (∀ g ∈ c.requires, g ∈ p.groups) ∧ c.terms ≠ [] ∧
    (c.terms.map Prod.fst).Nodup ∧ (∀ t ∈ c.terms, t.2 ≠ 0))

def checkPlan (p : Plan) : Bool :=
  (!p.groups.isEmpty) && decide p.groups.Nodup && decide p.admissible.Nodup &&
  p.variables.all (fun v => decide (v.low ≤ v.high)) &&
  p.constraints.all (fun c =>
    decide c.requires.Nodup && c.requires.all p.groups.contains && !c.terms.isEmpty &&
    decide (c.terms.map Prod.fst).Nodup && c.terms.all (fun t => t.2 != 0))

theorem checkPlan_sound (p : Plan) (h : checkPlan p = true) : planValid p := by
  simp only [checkPlan, Bool.and_eq_true, List.all_eq_true, List.contains_iff_mem,
    Bool.not_eq_true', decide_eq_true_eq, bne_iff_ne] at h
  rcases h with ⟨⟨⟨⟨hg, hn⟩, hr⟩, hv⟩, hc⟩
  refine ⟨?_, hn, hr, hv, ?_⟩
  · simpa using hg
  · intro c cm
    obtain ⟨⟨⟨⟨ho, hd⟩, ht⟩, hi⟩, hz⟩ := hc c cm
    refine ⟨ho, hd, ?_, hi, hz⟩
    simpa using ht

def checkConclusion (p : Plan) (claim : Claim) (premises : List Premise) : Bool :=
  checkPlan p && checkUnits p && scopeCheck p claim && checkPremises p claim premises && checkDisplay claim premises

/-- Acceptance establishes typed unit consistency, scope validation, every
constructor's required mathematical facts and exact displayed point. -/
theorem checkConclusion_sound (p : Plan) (claim : Claim) (premises : List Premise)
    (h : checkConclusion p claim premises = true) :
    planValid p ∧ unitsValid p ∧ scopeMeaning p claim ∧ claimFacts p claim ∧
    (∀ r gs pt, (claim = .feasible r gs pt ∨ claim = .possible r gs pt) →
      valuation p r gs (fun i => pt[i]?.getD 0)) := by
  simp only [checkConclusion, Bool.and_eq_true] at h
  refine ⟨checkPlan_sound p h.1.1.1.1, checkUnits_sound p h.1.1.1.2, scopeCheck_sound p claim h.1.1.2,
    claimFacts_of_checked p claim premises h.1.2, ?_⟩
  intro r gs pt he
  have checks : premises.all (checkPremise p) = true := by
    have hp := h.1.2
    simp only [checkPremises, Bool.and_eq_true] at hp
    exact hp.2
  rcases he with he | he
  · subst claim
    exact checked_display p r gs pt premises checks h.2
  · subst claim
    exact checked_display p r gs pt premises checks h.2

end BettongJoint
