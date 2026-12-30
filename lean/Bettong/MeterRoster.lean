import Bettong.Meter

/-! Metered conclusion components. A completed result is linked to the
existing typed checker; exhausted work returns none. -/
namespace BettongJoint
open Bettong

def meterPremise (p : Plan) (premise : Premise) : Metered Bool :=
  meterBind charge fun _ =>
  match premise.query, premise.evidence with
  | (r, gs), .point point => meterCheckPoint p r gs point
  | (r, gs), .refutation cert => meterCheckRefuted p r gs cert

theorem meterPremise_correct (p : Plan) (premise : Premise) (before after : Nat) (result : Bool)
    (h : meterPremise p premise before = some (result, after)) :
    result = checkPremise p premise := by
  cases before with
  | zero => simp [meterPremise, meterBind, charge] at h
  | succ before =>
    rcases premise with ⟨⟨r, gs⟩, evidence⟩
    cases evidence with
    | point point =>
      simp only [meterPremise, meterBind, charge] at h
      exact meterCheckPoint_correct p r gs point before after result h
    | refutation cert =>
      simp only [meterPremise, meterBind, charge] at h
      exact meterCheckRefuted_correct p r gs cert before after result h

def meterPremises (p : Plan) : List Premise → Metered Bool
  | [] => meterPure true
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterPremise p x) fun valid =>
    if valid then meterPremises p xs else meterPure false

theorem meterPremises_correct (p : Plan) (xs : List Premise) (before after : Nat) (result : Bool)
    (h : meterPremises p xs before = some (result, after)) :
    result = xs.all (checkPremise p) := by
  induction xs generalizing before after result with
  | nil => simp [meterPremises, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterPremises, meterBind, charge] at h
    | succ before =>
      simp only [meterPremises, meterBind, charge] at h
      cases hm : meterPremise p x before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨valid, left⟩
        have hp := meterPremise_correct p x before left valid hm
        cases valid with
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

/-- Compare two lists, charging each visited element and comparison. -/
def meterEqNats : List Nat → List Nat → Metered Bool
  | xs, ys =>
    meterBind charge fun _ => meterBind charge fun _ =>
    match xs, ys with
    | [], [] => meterPure true
    | [], _ :: _ | _ :: _, [] => meterPure false
    | a :: as, b :: bs =>
      meterBind charge fun _ =>
      if a == b then meterEqNats as bs else meterPure false

theorem meterEqNats_correct (xs ys : List Nat) (before after : Nat) (result : Bool)
    (h : meterEqNats xs ys before = some (result, after)) : result = (xs == ys) := by
  induction xs generalizing ys before after result with
  | nil =>
    cases ys with
    | nil =>
      cases before with
      | zero => simp [meterEqNats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqNats, meterBind, charge] at h
        | succ before => simp [meterEqNats, meterBind, charge, meterPure] at h ⊢; exact h.1
    | cons y ys =>
      cases before with
      | zero => simp [meterEqNats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqNats, meterBind, charge] at h
        | succ before => simp [meterEqNats, meterBind, charge, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases ys with
    | nil =>
      cases before with
      | zero => simp [meterEqNats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqNats, meterBind, charge] at h
        | succ before => simp [meterEqNats, meterBind, charge, meterPure] at h ⊢; exact h.1
    | cons y ys =>
      cases before with
      | zero => simp [meterEqNats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqNats, meterBind, charge] at h
        | succ before =>
          cases before with
          | zero => simp [meterEqNats, meterBind, charge] at h
          | succ before =>
            by_cases eq : x = y
            · subst y
              simp [meterEqNats, meterBind, charge] at h ⊢
              exact ih ys before after result h
            · simp [meterEqNats, meterBind, charge, eq, meterPure] at h
              simp [eq, h.1]

/-- Combine checks without evaluating the second after a failed first check. -/
def meterAnd (a b : Metered Bool) : Metered Bool :=
  meterBind a fun first => if first then b else meterPure false

theorem meterAnd_correct (a b : Metered Bool) (x y : Bool)
    (ha : ∀ n m r, a n = some (r, m) → r = x)
    (hb : ∀ n m r, b n = some (r, m) → r = y)
    (before after : Nat) (result : Bool)
    (h : meterAnd a b before = some (result, after)) : result = (x && y) := by
  simp only [meterAnd, meterBind] at h
  cases he : a before with
  | none => simp [he] at h
  | some pair =>
    rcases pair with ⟨first, left⟩
    have hx := ha before left first he
    cases first with
    | false =>
      simp [he, meterPure] at h
      rw [← hx]
      simp [h.1]
    | true =>
      simp [he] at h
      have hy := hb left after result h
      rw [← hx]
      simpa using hy

def meterNonempty (xs : List Nat) : Metered Bool :=
  meterBind charge fun _ => meterPure (!xs.isEmpty)

theorem meterNonempty_correct (xs : List Nat) (before after : Nat) (result : Bool)
    (h : meterNonempty xs before = some (result, after)) : result = !xs.isEmpty := by
  cases before <;> simp [meterNonempty, meterBind, charge, meterPure] at h
  cases hleft : xs.isEmpty <;> simp [hleft] at h ⊢ <;> exact h.1

/-- Inspect at most three cells without a numeric counter. -/
def meterAtLeastThree (xs : List Nat) : Metered Bool :=
  meterBind charge fun _ =>
  match xs with
  | [] => meterPure false
  | _ :: ys =>
    meterBind charge fun _ =>
    match ys with
    | [] => meterPure false
    | _ :: zs =>
      meterBind charge fun _ =>
      match zs with
      | [] => meterPure false
      | _ :: _ => meterPure true

theorem meterAtLeastThree_correct (xs : List Nat) (before after : Nat) (result : Bool)
    (h : meterAtLeastThree xs before = some (result, after)) :
    result = decide (3 ≤ xs.length) := by
  cases before with
  | zero => simp [meterAtLeastThree, meterBind, charge] at h
  | succ before =>
    cases xs with
    | nil => simp [meterAtLeastThree, meterBind, charge, meterPure] at h ⊢; exact h.1
    | cons x xs =>
      cases before with
      | zero => simp [meterAtLeastThree, meterBind, charge] at h
      | succ before =>
        cases xs with
        | nil => simp [meterAtLeastThree, meterBind, charge, meterPure] at h ⊢; exact h.1
        | cons y ys =>
          cases before with
          | zero => simp [meterAtLeastThree, meterBind, charge] at h
          | succ before =>
            cases ys <;> simp [meterAtLeastThree, meterBind, charge, meterPure] at h ⊢ <;> exact h.1

def meterScopeReading (p : Plan) : Claim → Metered Bool
  | .feasible r _ _ | .infeasible r _ | .minimal r _ | .possible r _ _ =>
    meterContains r p.admissible
  | .pairwise r gs =>
    meterAnd (meterContains r p.admissible)
      (meterAtLeastThree gs)
  | .impossibleAll rs _ => meterAnd (meterNonempty rs) (meterEqNats rs p.admissible)

def scopeReading (p : Plan) : Claim → Bool
  | .feasible r _ _ | .infeasible r _ | .minimal r _ | .possible r _ _ => p.admissible.contains r
  | .pairwise r gs => p.admissible.contains r && decide (3 ≤ gs.length)
  | .impossibleAll rs _ => (!rs.isEmpty) && (rs == p.admissible)

theorem meterScopeReading_correct (p : Plan) (claim : Claim) (before after : Nat) (result : Bool)
    (h : meterScopeReading p claim before = some (result, after)) :
    result = scopeReading p claim := by
  cases claim with
  | feasible r gs point => exact meterContains_correct r p.admissible before after result h
  | infeasible r gs => exact meterContains_correct r p.admissible before after result h
  | minimal r gs => exact meterContains_correct r p.admissible before after result h
  | possible r gs point => exact meterContains_correct r p.admissible before after result h
  | pairwise r gs =>
    exact meterAnd_correct _ _ _ _ (meterContains_correct r p.admissible) (meterAtLeastThree_correct gs)
      before after result h
  | impossibleAll rs gs =>
    exact meterAnd_correct _ _ _ _ (meterNonempty_correct rs) (meterEqNats_correct rs p.admissible)
      before after result h

def meterScope (p : Plan) (claim : Claim) : Metered Bool :=
  let gs := selectedGroups claim
  meterAnd (meterNonempty gs) (meterAnd (meterNodup gs)
    (meterAnd (meterRequires p.groups gs) (meterScopeReading p claim)))

theorem meterScope_correct (p : Plan) (claim : Claim) (before after : Nat) (result : Bool)
    (h : meterScope p claim before = some (result, after)) : result = scopeCheck p claim := by
  have hc := meterAnd_correct _ _ _ _
    (meterNonempty_correct (selectedGroups claim))
    (meterAnd_correct _ _ _ _
      (meterNodup_correct (selectedGroups claim))
      (meterAnd_correct _ _ _ _
        (meterRequires_correct p.groups (selectedGroups claim))
        (meterScopeReading_correct p claim))) before after result h
  cases claim <;> simpa only [scopeCheck, scopeReading, selectedGroups, Bool.and_assoc] using hc

def meterQueryEq (a b : Query) : Metered Bool :=
  meterBind charge fun _ =>
  if a.1 == b.1 then meterEqNats a.2 b.2 else meterPure false

theorem meterQueryEq_correct (a b : Query) (before after : Nat) (result : Bool)
    (h : meterQueryEq a b before = some (result, after)) : result = (a == b) := by
  rcases a with ⟨r, gs⟩
  rcases b with ⟨r', gs'⟩
  cases before with
  | zero => simp [meterQueryEq, meterBind, charge] at h
  | succ before =>
    by_cases same : r = r'
    · subst r'
      simp [meterQueryEq, meterBind, charge] at h
      have hh := meterEqNats_correct gs gs' before after result h
      simpa [BEq.beq, instBEqProd] using hh
    · simp [meterQueryEq, meterBind, charge, same, meterPure] at h
      simp [same, h.1]

def meterRequirementEq (a b : Requirement) : Metered Bool :=
  meterBind (meterQueryEq a.1 b.1) fun same =>
  if same then meterBind charge fun _ => meterPure (a.2 == b.2) else meterPure false

theorem meterRequirementEq_correct (a b : Requirement) (before after : Nat) (result : Bool)
    (h : meterRequirementEq a b before = some (result, after)) : result = (a == b) := by
  rcases a with ⟨qa, va⟩
  rcases b with ⟨qb, vb⟩
  simp only [meterRequirementEq, meterBind] at h
  cases he : meterQueryEq qa qb before with
  | none => simp [he] at h
  | some pair =>
    rcases pair with ⟨same, left⟩
    have hc := meterQueryEq_correct qa qb before left same he
    cases same with
    | false =>
      simp [he, meterPure] at h
      change result = ((qa == qb) && (va == vb))
      rw [← hc]
      simp [h.1]
    | true =>
      simp [he, meterBind] at h
      cases left with
      | zero => simp [charge] at h
      | succ left =>
        simp [charge, meterPure] at h
        change result = ((qa == qb) && (va == vb))
        rw [← hc]
        simpa using h.1.symm

def meterRequirementContains (needle : Requirement) : List Requirement → Metered Bool
  | [] => meterPure false
  | candidate :: rest =>
    meterBind charge fun _ =>
    meterBind (meterRequirementEq needle candidate) fun same =>
    if same then meterPure true else meterRequirementContains needle rest

theorem meterRequirementContains_correct (needle : Requirement) (xs : List Requirement)
    (before after : Nat) (result : Bool)
    (h : meterRequirementContains needle xs before = some (result, after)) :
    result = xs.contains needle := by
  induction xs generalizing before after result with
  | nil => simp [meterRequirementContains, meterPure] at h ⊢; exact h.1
  | cons candidate rest ih =>
    cases before with
    | zero => simp [meterRequirementContains, meterBind, charge] at h
    | succ before =>
      simp only [meterRequirementContains, meterBind, charge] at h
      cases he : meterRequirementEq needle candidate before with
      | none => simp [he] at h
      | some pair =>
        rcases pair with ⟨same, left⟩
        have hc := meterRequirementEq_correct needle candidate before left same he
        cases same with
        | false =>
          simp [he] at h
          have ht := ih left after result h
          simp only [List.contains_cons]
          rw [← hc]
          simpa using ht
        | true =>
          simp [he, meterPure] at h
          simp only [List.contains_cons]
          rw [← hc]
          simp [h.1]

/-- Check every required identity against a separately supplied roster. -/
def meterCovered (expected supplied : List Requirement) : Metered Bool :=
  let rec go : List Requirement → Metered Bool
    | [] => meterPure true
    | x :: xs =>
      meterBind charge fun _ =>
      meterBind (meterRequirementContains x supplied) fun found =>
      if found then go xs else meterPure false
  go expected

theorem meterCovered_correct (expected supplied : List Requirement)
    (before after : Nat) (result : Bool)
    (h : meterCovered expected supplied before = some (result, after)) :
    result = expected.all (supplied.contains ·) := by
  unfold meterCovered at h
  induction expected generalizing before after result with
  | nil => simp [meterCovered.go, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterCovered.go, meterBind, charge] at h
    | succ before =>
      simp only [meterCovered.go, meterBind, charge] at h
      cases hm : meterRequirementContains x supplied before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨found, left⟩
        have hf := meterRequirementContains_correct x supplied before left found hm
        cases found with
        | false =>
          simp [hm, meterPure] at h
          simp only [List.all_cons]
          rw [← hf]
          simp [h.1]
        | true =>
          simp [hm] at h
          have ht := ih left after result h
          simp only [List.all_cons]
          rw [← hf]
          simpa using ht

def meterQueryContains (needle : Query) : List Query → Metered Bool
  | [] => meterPure false
  | candidate :: rest =>
    meterBind charge fun _ =>
    meterBind (meterQueryEq needle candidate) fun same =>
    if same then meterPure true else meterQueryContains needle rest

theorem meterQueryContains_correct (needle : Query) (xs : List Query)
    (before after : Nat) (result : Bool)
    (h : meterQueryContains needle xs before = some (result, after)) :
    result = xs.contains needle := by
  induction xs generalizing before after result with
  | nil => simp [meterQueryContains, meterPure] at h ⊢; exact h.1
  | cons candidate rest ih =>
    cases before with
    | zero => simp [meterQueryContains, meterBind, charge] at h
    | succ before =>
      simp only [meterQueryContains, meterBind, charge] at h
      cases he : meterQueryEq needle candidate before with
      | none => simp [he] at h
      | some pair =>
        rcases pair with ⟨same, left⟩
        have hc := meterQueryEq_correct needle candidate before left same he
        cases same with
        | false =>
          simp [he] at h
          have ht := ih left after result h
          simp only [List.contains_cons]
          rw [← hc]
          simpa using ht
        | true =>
          simp [he, meterPure] at h
          simp only [List.contains_cons]
          rw [← hc]
          simp [h.1]

def meterQueryNodup : List Query → Metered Bool
  | [] => meterPure true
  | q :: qs =>
    meterBind charge fun _ =>
    meterBind (meterQueryContains q qs) fun duplicate =>
    if duplicate then meterPure false else meterQueryNodup qs

theorem meterQueryNodup_correct (qs : List Query) (before after : Nat) (result : Bool)
    (h : meterQueryNodup qs before = some (result, after)) : result = decide qs.Nodup := by
  induction qs generalizing before after result with
  | nil => simp [meterQueryNodup, meterPure] at h ⊢; exact h.1
  | cons q qs ih =>
    cases before with
    | zero => simp [meterQueryNodup, meterBind, charge] at h
    | succ before =>
      simp only [meterQueryNodup, meterBind, charge] at h
      cases hm : meterQueryContains q qs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨duplicate, left⟩
        have hf := meterQueryContains_correct q qs before left duplicate hm
        cases duplicate with
        | false =>
          simp [hm] at h
          have ht := ih left after result h
          have hnot : q ∉ qs := by simpa using hf.symm
          simp [List.nodup_cons, hnot, ← ht]
        | true =>
          simp [hm, meterPure] at h
          have hin : q ∈ qs := by simpa using hf.symm
          simp [List.nodup_cons, hin, h.1]

def meterRequirements : List Premise → Metered (List Requirement)
  | [] => meterPure []
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterRequirements xs) fun rest =>
    meterPure (requirement x :: rest)

theorem meterRequirements_correct (xs : List Premise) (before after : Nat) (result : List Requirement)
    (h : meterRequirements xs before = some (result, after)) : result = xs.map requirement := by
  induction xs generalizing before after result with
  | nil => simp [meterRequirements, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterRequirements, meterBind, charge] at h
    | succ before =>
      simp only [meterRequirements, meterBind, charge] at h
      cases hm : meterRequirements xs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨rest, left⟩
        have hr := ih before left rest hm
        simp [hm, meterPure] at h
        simp [← hr, h.1]

def meterQueries : List Premise → Metered (List Query)
  | [] => meterPure []
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterQueries xs) fun rest =>
    meterPure (x.query :: rest)

theorem meterQueries_correct (xs : List Premise) (before after : Nat) (result : List Query)
    (h : meterQueries xs before = some (result, after)) : result = xs.map Premise.query := by
  induction xs generalizing before after result with
  | nil => simp [meterQueries, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterQueries, meterBind, charge] at h
    | succ before =>
      simp only [meterQueries, meterBind, charge] at h
      cases hm : meterQueries xs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨rest, left⟩
        have hr := ih before left rest hm
        simp [hm, meterPure] at h
        simp [← hr, h.1]

/-- Check a supplied pair of already metered lists against a derived roster. -/
def meterRosterLists (expected supplied : List Requirement) (queries : List Query) : Metered Bool :=
  meterAnd (meterCovered expected supplied)
    (meterAnd (meterCovered supplied expected) (meterQueryNodup queries))

theorem meterRosterLists_correct (expected supplied : List Requirement) (queries : List Query)
    (before after : Nat) (result : Bool)
    (h : meterRosterLists expected supplied queries before = some (result, after)) :
    result = (expected.all supplied.contains && supplied.all expected.contains && decide queries.Nodup) := by
  have hc := meterAnd_correct _ _ _ _ (meterCovered_correct expected supplied)
    (meterAnd_correct _ _ _ _ (meterCovered_correct supplied expected) (meterQueryNodup_correct queries))
    before after result h
  simpa only [Bool.and_assoc] using hc

/-- Map while charging each visited list cell. -/
def meterMap {α β : Type} (f : α → β) : List α → Metered (List β)
  | [] => meterPure []
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterMap f xs) fun rest => meterPure (f x :: rest)

theorem meterMap_correct {α β : Type} (f : α → β) (xs : List α)
    (before after : Nat) (result : List β)
    (h : meterMap f xs before = some (result, after)) : result = xs.map f := by
  induction xs generalizing before after result with
  | nil => simp [meterMap, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterMap, meterBind, charge] at h
    | succ before =>
      simp only [meterMap, meterBind, charge] at h
      cases hm : meterMap f xs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨rest, left⟩
        have hr := ih before left rest hm
        simp [hm, meterPure] at h
        simp [← hr, h.1]

def meterAppend {α : Type} : List α → List α → Metered (List α)
  | [], ys => meterPure ys
  | x :: xs, ys =>
    meterBind charge fun _ =>
    meterBind (meterAppend xs ys) fun rest => meterPure (x :: rest)

theorem meterAppend_correct {α : Type} (xs ys : List α)
    (before after : Nat) (result : List α)
    (h : meterAppend xs ys before = some (result, after)) : result = xs ++ ys := by
  induction xs generalizing before after result with
  | nil => simp [meterAppend, meterPure] at h ⊢; exact h.1.symm
  | cons x xs ih =>
    cases before with
    | zero => simp [meterAppend, meterBind, charge] at h
    | succ before =>
      simp only [meterAppend, meterBind, charge] at h
      cases hm : meterAppend xs ys before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨rest, left⟩
        have hr := ih before left rest hm
        simp [hm, meterPure] at h
        simp [← hr, h.1]

def meterDropGroup (g : Nat) : List Nat → Metered (List Nat)
  | [] => meterPure []
  | x :: xs =>
    meterBind charge fun _ => meterBind charge fun _ =>
    meterBind (meterDropGroup g xs) fun rest =>
    if x != g then meterPure (x :: rest) else meterPure rest

theorem meterDropGroup_correct (g : Nat) (xs : List Nat)
    (before after : Nat) (result : List Nat)
    (h : meterDropGroup g xs before = some (result, after)) : result = xs.filter (· != g) := by
  induction xs generalizing before after result with
  | nil => simp [meterDropGroup, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterDropGroup, meterBind, charge] at h
    | succ before =>
      cases before with
      | zero => simp [meterDropGroup, meterBind, charge] at h
      | succ before =>
        simp only [meterDropGroup, meterBind, charge] at h
        cases hm : meterDropGroup g xs before with
        | none => simp [hm] at h
        | some pair =>
          rcases pair with ⟨rest, left⟩
          have hr := ih before left rest hm
          by_cases eq : x = g
          · subst x
            simp [hm, meterPure] at h
            simp [← hr, h.1]
          · simp [hm, meterPure, eq] at h
            simp [eq, ← hr, h.1]

def meterDeletionsFrom (groups : List Nat) : List Nat → Metered (List (List Nat))
  | [] => meterPure []
  | g :: gs =>
    meterBind charge fun _ =>
    meterBind (meterDropGroup g groups) fun selected =>
    meterBind (meterDeletionsFrom groups gs) fun rest => meterPure (selected :: rest)

theorem meterDeletionsFrom_correct (groups gs : List Nat)
    (before after : Nat) (result : List (List Nat))
    (h : meterDeletionsFrom groups gs before = some (result, after)) :
    result = gs.map (fun g => groups.filter (· != g)) := by
  induction gs generalizing before after result with
  | nil => simp [meterDeletionsFrom, meterPure] at h ⊢; exact h.1
  | cons g gs ih =>
    cases before with
    | zero => simp [meterDeletionsFrom, meterBind, charge] at h
    | succ before =>
      simp only [meterDeletionsFrom, meterBind, charge] at h
      cases hd : meterDropGroup g groups before with
      | none => simp [hd] at h
      | some pair =>
        rcases pair with ⟨selected, left⟩
        have hdc := meterDropGroup_correct g groups before left selected hd
        simp [hd] at h
        cases hm : meterDeletionsFrom groups gs left with
        | none => simp [hm] at h
        | some pair =>
          rcases pair with ⟨rest, left2⟩
          have hr := ih left left2 rest hm
          simp [hm, meterPure] at h
          simp [← hdc, ← hr, h.1]

def meterPairs : List Nat → Metered (List (List Nat))
  | [] => meterPure []
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterMap (fun y => [x, y]) xs) fun first =>
    meterBind (meterPairs xs) fun rest => meterAppend first rest

theorem meterPairs_correct (xs : List Nat) (before after : Nat) (result : List (List Nat))
    (h : meterPairs xs before = some (result, after)) : result = pairs xs := by
  induction xs generalizing before after result with
  | nil => simp [meterPairs, meterPure, pairs] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterPairs, meterBind, charge] at h
    | succ before =>
      simp only [meterPairs, meterBind, charge] at h
      cases hm : meterMap (fun y => [x, y]) xs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨first, left⟩
        have hmc := meterMap_correct (fun y => [x, y]) xs before left first hm
        simp [hm] at h
        cases hr : meterPairs xs left with
        | none => simp [hr] at h
        | some pair =>
          rcases pair with ⟨rest, left2⟩
          have hrc := ih left left2 rest hr
          simp [hr] at h
          have hc := meterAppend_correct first rest left2 after result h
          simpa [pairs, hmc, hrc] using hc

/-- Compose a metered transformation with a metered consumer. -/
theorem meterBind_correct {α β : Type} (a : Metered α) (f : α → Metered β)
    (value : α) (expected : β)
    (ha : ∀ n m r, a n = some (r, m) → r = value)
    (hf : ∀ n m r, f value n = some (r, m) → r = expected)
    (before after : Nat) (result : β)
    (h : meterBind a f before = some (result, after)) : result = expected := by
  simp only [meterBind] at h
  cases he : a before with
  | none => simp [he] at h
  | some pair =>
    rcases pair with ⟨first, left⟩
    have hv := ha before left first he
    subst first
    simp [he] at h
    exact hf left after result h

def meterPairwiseRoster (r : Nat) (gs : List Nat) : Metered (List Requirement) :=
  meterBind (meterMap (fun g => sat r [g]) gs) fun singles =>
  meterBind (meterPairs gs) fun ps =>
  meterBind (meterMap (sat r) ps) fun pairwise =>
  meterBind (meterAppend pairwise [unsat r gs]) fun tail =>
  meterBind (meterAppend singles tail) fun middle =>
  meterPure (sat r [] :: middle)

theorem meterPairwiseRoster_correct (r : Nat) (gs : List Nat)
    (before after : Nat) (result : List Requirement)
    (h : meterPairwiseRoster r gs before = some (result, after)) :
    result = [sat r []] ++ gs.map (fun g => sat r [g]) ++
      (pairs gs).map (sat r) ++ [unsat r gs] := by
  unfold meterPairwiseRoster at h
  apply meterBind_correct _ _ _ _ (meterMap_correct (fun g => sat r [g]) gs) _ before after result h
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterPairs_correct gs) _ n m v hv
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterMap_correct (sat r) (pairs gs)) _ n m v hv
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterAppend_correct _ _) _ n m v hv
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterAppend_correct _ _) _ n m v hv
  intro n m v hv
  simp [meterPure] at hv
  simpa using hv.1.symm

def meterMinimalRoster (r : Nat) (gs : List Nat) : Metered (List Requirement) :=
  meterBind (meterDeletionsFrom gs gs) fun ds =>
  meterBind (meterMap (sat r) ds) fun single =>
  meterPure (sat r [] :: unsat r gs :: single)

theorem meterMinimalRoster_correct (r : Nat) (gs : List Nat)
    (before after : Nat) (result : List Requirement)
    (h : meterMinimalRoster r gs before = some (result, after)) :
    result = [sat r [], unsat r gs] ++ (deletions gs).map (sat r) := by
  unfold meterMinimalRoster at h
  apply meterBind_correct _ _ _ _ (meterDeletionsFrom_correct gs gs) _ before after result h
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterMap_correct (sat r) _) _ n m v hv
  intro n m v hv
  simp [meterPure] at hv
  simpa [deletions] using hv.1.symm

def meterAllReadings (gs : List Nat) : List Nat → Metered (List Requirement)
  | [] => meterPure []
  | r :: rs =>
    meterBind charge fun _ =>
    meterBind (meterAllReadings gs rs) fun rest =>
    meterPure (sat r [] :: unsat r gs :: rest)

theorem meterAllReadings_correct (gs rs : List Nat) (before after : Nat) (result : List Requirement)
    (h : meterAllReadings gs rs before = some (result, after)) :
    result = rs.flatMap (fun r => [sat r [], unsat r gs]) := by
  induction rs generalizing before after result with
  | nil => simp [meterAllReadings, meterPure] at h ⊢; exact h.1
  | cons r rs ih =>
    cases before with
    | zero => simp [meterAllReadings, meterBind, charge] at h
    | succ before =>
      simp only [meterAllReadings, meterBind, charge] at h
      cases hm : meterAllReadings gs rs before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨rest, left⟩
        have hr := ih before left rest hm
        simp [hm, meterPure] at h
        simp [← hr, h.1]

def meterRoster (claim : Claim) : Metered (List Requirement) :=
  meterBind charge fun _ =>
  match claim with
  | .feasible r gs _ | .possible r gs _ => meterPure [sat r gs]
  | .infeasible r gs => meterPure [sat r [], unsat r gs]
  | .pairwise r gs => meterPairwiseRoster r gs
  | .minimal r gs => meterMinimalRoster r gs
  | .impossibleAll rs gs => meterAllReadings gs rs

theorem meterRoster_correct (claim : Claim) (before after : Nat) (result : List Requirement)
    (h : meterRoster claim before = some (result, after)) : result = roster claim := by
  cases before with
  | zero => simp [meterRoster, meterBind, charge] at h
  | succ before =>
    cases claim with
    | feasible r gs point => simp [meterRoster, meterBind, charge, meterPure, roster] at h ⊢; exact h.1.symm
    | infeasible r gs => simp [meterRoster, meterBind, charge, meterPure, roster] at h ⊢; exact h.1.symm
    | pairwise r gs =>
      simp only [meterRoster, meterBind, charge] at h
      exact meterPairwiseRoster_correct r gs before after result h
    | minimal r gs =>
      simp only [meterRoster, meterBind, charge] at h
      exact meterMinimalRoster_correct r gs before after result h
    | possible r gs point => simp [meterRoster, meterBind, charge, meterPure, roster] at h ⊢; exact h.1.symm
    | impossibleAll rs gs =>
      simp only [meterRoster, meterBind, charge] at h
      exact meterAllReadings_correct gs rs before after result h

def meterCheckRoster (claim : Claim) (premises : List Premise) : Metered Bool :=
  meterBind (meterRoster claim) fun expected =>
  meterBind (meterRequirements premises) fun supplied =>
  meterBind (meterQueries premises) fun queries =>
  meterRosterLists expected supplied queries

theorem meterCheckRoster_correct (claim : Claim) (premises : List Premise)
    (before after : Nat) (result : Bool)
    (h : meterCheckRoster claim premises before = some (result, after)) :
    result = checkRoster claim premises := by
  unfold meterCheckRoster at h
  apply meterBind_correct _ _ _ _ (meterRoster_correct claim) _ before after result h
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterRequirements_correct premises) _ n m v hv
  intro n m v hv
  apply meterBind_correct _ _ _ _ (meterQueries_correct premises) _ n m v hv
  intro n m v hv
  exact meterRosterLists_correct _ _ _ n m v hv

def meterEqRats : List Rat → List Rat → Metered Bool
  | xs, ys =>
    meterBind charge fun _ => meterBind charge fun _ =>
    match xs, ys with
    | [], [] => meterPure true
    | [], _ :: _ | _ :: _, [] => meterPure false
    | a :: as, b :: bs =>
      meterBind charge fun _ =>
      if a == b then meterEqRats as bs else meterPure false

theorem meterEqRats_correct (xs ys : List Rat) (before after : Nat) (result : Bool)
    (h : meterEqRats xs ys before = some (result, after)) : result = (xs == ys) := by
  induction xs generalizing ys before after result with
  | nil =>
    cases ys with
    | nil =>
      cases before with
      | zero => simp [meterEqRats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqRats, meterBind, charge] at h
        | succ before => simp [meterEqRats, meterBind, charge, meterPure] at h ⊢; exact h.1
    | cons y ys =>
      cases before with
      | zero => simp [meterEqRats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqRats, meterBind, charge] at h
        | succ before => simp [meterEqRats, meterBind, charge, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases ys with
    | nil =>
      cases before with
      | zero => simp [meterEqRats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqRats, meterBind, charge] at h
        | succ before => simp [meterEqRats, meterBind, charge, meterPure] at h ⊢; exact h.1
    | cons y ys =>
      cases before with
      | zero => simp [meterEqRats, meterBind, charge] at h
      | succ before =>
        cases before with
        | zero => simp [meterEqRats, meterBind, charge] at h
        | succ before =>
          cases before with
          | zero => simp [meterEqRats, meterBind, charge] at h
          | succ before =>
            by_cases eq : x = y
            · subst y
              simp [meterEqRats, meterBind, charge] at h ⊢
              exact ih ys before after result h
            · simp [meterEqRats, meterBind, charge, eq, meterPure] at h
              simp [eq, h.1]

def displayMatch (r : Nat) (gs : List Nat) (point : List Rat) (premise : Premise) : Bool :=
  match premise.evidence with
  | .point values => (premise.query == (r, gs)) && (values == point)
  | .refutation _ => false

def meterDisplayMatch (r : Nat) (gs : List Nat) (point : List Rat) (premise : Premise) : Metered Bool :=
  meterBind charge fun _ =>
  match premise.evidence with
  | .point values => meterAnd (meterQueryEq premise.query (r, gs)) (meterEqRats values point)
  | .refutation _ => meterPure false

theorem meterDisplayMatch_correct (r : Nat) (gs : List Nat) (point : List Rat) (premise : Premise)
    (before after : Nat) (result : Bool)
    (h : meterDisplayMatch r gs point premise before = some (result, after)) :
    result = displayMatch r gs point premise := by
  cases before with
  | zero => simp [meterDisplayMatch, meterBind, charge] at h
  | succ before =>
    rcases premise with ⟨q, ev⟩
    cases ev with
    | point values =>
      simp only [meterDisplayMatch, meterBind, charge] at h
      exact meterAnd_correct _ _ _ _ (meterQueryEq_correct q (r, gs)) (meterEqRats_correct values point)
        before after result h
    | refutation cert => simp [meterDisplayMatch, meterBind, charge, meterPure, displayMatch] at h ⊢; exact h.1

def meterAnyDisplay (r : Nat) (gs : List Nat) (point : List Rat) : List Premise → Metered Bool
  | [] => meterPure false
  | x :: xs =>
    meterBind charge fun _ =>
    meterBind (meterDisplayMatch r gs point x) fun matched =>
    if matched then meterPure true else meterAnyDisplay r gs point xs

theorem meterAnyDisplay_correct (r : Nat) (gs : List Nat) (point : List Rat) (xs : List Premise)
    (before after : Nat) (result : Bool)
    (h : meterAnyDisplay r gs point xs before = some (result, after)) :
    result = xs.any (displayMatch r gs point) := by
  induction xs generalizing before after result with
  | nil => simp [meterAnyDisplay, meterPure] at h ⊢; exact h.1
  | cons x xs ih =>
    cases before with
    | zero => simp [meterAnyDisplay, meterBind, charge] at h
    | succ before =>
      simp only [meterAnyDisplay, meterBind, charge] at h
      cases hm : meterDisplayMatch r gs point x before with
      | none => simp [hm] at h
      | some pair =>
        rcases pair with ⟨matched, left⟩
        have hf := meterDisplayMatch_correct r gs point x before left matched hm
        cases matched with
        | false =>
          simp [hm] at h
          have ht := ih left after result h
          simp only [List.any_cons]
          rw [← hf]
          simpa using ht
        | true =>
          simp [hm, meterPure] at h
          simp only [List.any_cons]
          rw [← hf]
          simp [h.1]

def meterCheckDisplay (claim : Claim) (premises : List Premise) : Metered Bool :=
  meterBind charge fun _ =>
  match claim with
  | .feasible r gs point | .possible r gs point => meterAnyDisplay r gs point premises
  | _ => meterPure true

theorem meterCheckDisplay_correct (claim : Claim) (premises : List Premise)
    (before after : Nat) (result : Bool)
    (h : meterCheckDisplay claim premises before = some (result, after)) :
    result = checkDisplay claim premises := by
  cases before with
  | zero => simp [meterCheckDisplay, meterBind, charge] at h
  | succ before =>
    cases claim with
    | feasible r gs point =>
      simp only [meterCheckDisplay, meterBind, charge] at h
      exact meterAnyDisplay_correct r gs point premises before after result h
    | possible r gs point =>
      simp only [meterCheckDisplay, meterBind, charge] at h
      exact meterAnyDisplay_correct r gs point premises before after result h
    | infeasible | pairwise | minimal | impossibleAll =>
      simp [meterCheckDisplay, meterBind, charge, meterPure, checkDisplay] at h ⊢
      exact h.1

def meterCheckConclusion (p : Plan) (claim : Claim) (premises : List Premise) : Metered Bool :=
  meterAnd (meterCheckPlan p)
    (meterAnd (meterUnits p p.constraints)
      (meterAnd (meterScope p claim)
        (meterAnd (meterCheckRoster claim premises)
          (meterAnd (meterPremises p premises) (meterCheckDisplay claim premises)))))

theorem meterCheckConclusion_correct (p : Plan) (claim : Claim) (premises : List Premise)
    (before after : Nat) (result : Bool)
    (h : meterCheckConclusion p claim premises before = some (result, after)) :
    result = checkConclusion p claim premises := by
  have units : ∀ n m r, meterUnits p p.constraints n = some (r, m) → r = checkUnits p := by
    intro n m r hr
    exact meterUnits_correct p p.constraints n m r hr
  have hc := meterAnd_correct _ _ _ _ (meterCheckPlan_correct p)
    (meterAnd_correct _ _ _ _ units
      (meterAnd_correct _ _ _ _ (meterScope_correct p claim)
        (meterAnd_correct _ _ _ _ (meterCheckRoster_correct claim premises)
          (meterAnd_correct _ _ _ _ (meterPremises_correct p premises)
            (meterCheckDisplay_correct claim premises))))) before after result h
  simpa only [checkConclusion, checkPremises, Bool.and_assoc] using hc

/-- A completed true result inherits the typed conclusion theorem. -/
theorem meterCheckConclusion_sound (p : Plan) (claim : Claim) (premises : List Premise)
    (before after : Nat)
    (h : meterCheckConclusion p claim premises before = some (true, after)) :
    planValid p ∧ unitsValid p ∧ scopeMeaning p claim ∧ claimFacts p claim ∧
    (∀ r gs pt, (claim = .feasible r gs pt ∨ claim = .possible r gs pt) →
      valuation p r gs (fun i => pt[i]?.getD 0)) := by
  exact checkConclusion_sound p claim premises
    (meterCheckConclusion_correct p claim premises before after true h).symm

/-! Synthetic budget and identity controls. -/
private def examplePlan : Plan := ⟨[0], [0], [⟨0, 0, 1, true⟩], []⟩
private def exampleClaim : Claim := .feasible 0 [0] [0]
private def examplePremise : Premise := ⟨(0, [0]), .point [0]⟩
#guard meterAtLeastThree [0, 1, 2] 3 == some (true, 0)
#guard meterAtLeastThree [0, 1, 2] 2 == none
#guard meterAtLeastThree [0, 1] 3 == some (false, 0)
#guard meterAtLeastThree [0, 1] 2 == none
#guard meterEqNats [1] [1] 5 == some (true, 0)
#guard meterEqNats [1] [1] 4 == none
#guard meterEqNats [] [1] 2 == some (false, 0)
#guard meterEqNats [] [1] 1 == none
#guard meterEqRats [1] [1] 5 == some (true, 0)
#guard meterEqRats [1] [1] 4 == none
#guard meterCheckConclusion examplePlan exampleClaim [examplePremise] 55 == some (true, 0)
#guard meterCheckConclusion examplePlan exampleClaim [examplePremise] 54 == none
#guard meterCheckConclusion ⟨[], [], [], []⟩ exampleClaim [] 0 == none
#guard (meterCheckConclusion examplePlan exampleClaim [] 1000).map Prod.fst == some false
#guard (meterCheckConclusion examplePlan exampleClaim [examplePremise, examplePremise] 1000).map Prod.fst == some false
#guard (meterCheckConclusion examplePlan exampleClaim [⟨(0, [0]), .point [1]⟩] 1000).map Prod.fst == some false

end BettongJoint
