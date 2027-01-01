import Bettong.Sound

/-!
# Sums and counts over rows

A constant of an equation can be worked out here from rows of exact cells, so that the proofs cover which rows were
selected and what was added, and not only the linear step after it.
-/

namespace Bettong
open Lean.Grind

/-- A cell of a number column: nothing, a text that is no number, or an exact number. -/
inductive Cell where
  | missing
  | notNumber
  | num (value : Rat)

/-- One row: its numbers and its codes, each by position. A position past the end is missing. -/
structure Record where
  numbers : List Cell
  codes : List (Option String)

def Record.cell (r : Record) (i : Nat) : Cell := r.numbers[i]?.getD .missing

/-- The number of a cell; a missing cell and a text that is no number both have none. -/
def Record.number (r : Record) (i : Nat) : Option Rat :=
  match r.cell i with
  | .num v => some v
  | _ => none

def Record.code (r : Record) (i : Nat) : Option String := r.codes[i]?.getD none

/-- `number field`, less `number minus` when that is given; `none` when one of them has no number. -/
def Record.difference (r : Record) (field : Nat) : Option Nat → Option Rat
  | none => r.number field
  | some other => do return (← r.number field) - (← r.number other)

/-- A filter on a code, or on whether a number is there. -/
inductive CodeFilter where
  | code (field : Nat) (keep drop : List String)
  | present (field : Nat)

/-- A filter on the value of a number, or of one number less another. -/
structure Range where
  field : Nat
  minus : Option Nat
  atLeast : Option Rat
  atMost : Option Rat

/-- A count of the rows that pass every filter, or with `sum := some i` the sum of their number `i`. The filters have
no order: every code filter comes first, and a range is read only in a row that passes all of them. -/
structure Term where
  sum : Option Nat
  codes : List CodeFilter
  ranges : List Range

/-! ## What is meant -/

/-- `d` lies inside the bounds, both inclusive, where they are given. -/
def Within (atLeast atMost : Option Rat) (d : Rat) : Prop :=
  (∀ a, atLeast = some a → a ≤ d) ∧ (∀ b, atMost = some b → d ≤ b)

/-- A dropped code is there: nothing else about the row is then asked. -/
def CodeFilter.Drops (r : Record) : CodeFilter → Prop
  | .code i _ drop => ∃ c, r.code i = some c ∧ c ∈ drop
  | .present _ => False

/-- What has to be read can be: the code is there, kept and not dropped; the number to be present is not a text
that is no number. -/
def CodeFilter.Reads (r : Record) : CodeFilter → Prop
  | .code i keep drop => ∃ c, r.code i = some c ∧ c ∈ keep ∧ c ∉ drop
  | .present i => r.cell i ≠ .notNumber

def CodeFilter.Admits (r : Record) : CodeFilter → Prop
  | .code i keep drop => (CodeFilter.code i keep drop).Reads r
  | .present i => ∃ v, r.number i = some v

/-- The numbers of the range are there, and the value lies inside it. -/
def Range.Admits (r : Record) (g : Range) : Prop :=
  ∃ d, r.difference g.field g.minus = some d ∧ Within g.atLeast g.atMost d

def Selected (t : Term) (r : Record) : Prop := (∀ f ∈ t.codes, f.Admits r) ∧ (∀ g ∈ t.ranges, g.Admits r)

/-- The three ways a row goes: a dropped code; a number that is to be present is missing; or, after every code filter
admits the row, all numbers of the ranges are there and one lies outside. -/
def Dropped (t : Term) (r : Record) : Prop :=
  (∃ f ∈ t.codes, f.Drops r) ∨
  ((∀ f ∈ t.codes, f.Reads r) ∧ ∃ i, CodeFilter.present i ∈ t.codes ∧ r.number i = none) ∨
  ((∀ f ∈ t.codes, f.Admits r) ∧ (∀ g ∈ t.ranges, ∃ d, r.difference g.field g.minus = some d) ∧
    ∃ g ∈ t.ranges, ¬ g.Admits r)

/-- What a selected row adds: 1 to a count, its number to a sum. -/
def Term.Adds (t : Term) (r : Record) (v : Rat) : Prop :=
  match t.sum with
  | none => v = 1
  | some i => r.number i = some v

/-- `v` is the count or the sum: every row is either selected, and adds its amount, or dropped. -/
inductive Term.Totals (t : Term) : List Record → Rat → Prop
  | nil : Totals t [] 0
  | selected {r rows v s} : Selected t r → t.Adds r v → Totals t rows s → Totals t (r :: rows) (v + s)
  | dropped {r rows s} : Dropped t r → Totals t rows s → Totals t (r :: rows) s

/-! ## What is computed -/

def CodeFilter.drops (r : Record) : CodeFilter → Bool
  | .code i _ drop => (r.code i).any (· ∈ drop)
  | .present _ => false

/-- `false` for a missing code, one in neither list, or a text where a number is to be present; asked only when
nothing drops the row. -/
def CodeFilter.reads (r : Record) : CodeFilter → Bool
  | .code i keep _ => (r.code i).any (· ∈ keep)
  | .present i => match r.cell i with
    | .notNumber => false
    | _ => true

def CodeFilter.there (r : Record) : CodeFilter → Bool
  | .code .. => true
  | .present i => (r.number i).isSome

def Range.test (r : Record) (g : Range) : Option Bool := do
  let d ← r.difference g.field g.minus
  return g.atLeast.all (· ≤ d) && g.atMost.all (d ≤ ·)

/-- Every range is read, so that their order cannot matter. -/
def testRanges (r : Record) : List Range → Option Bool
  | [] => some true
  | g :: rest => do
    let a ← g.test r
    let b ← testRanges r rest
    return a && b

/-- Whether the row stays; `none` when that cannot be told. -/
def selects (t : Term) (r : Record) : Option Bool :=
  if t.codes.any (·.drops r) then some false
  else if !t.codes.all (·.reads r) then none
  else if !t.codes.all (·.there r) then some false
  else testRanges r t.ranges

def Term.amount (t : Term) (r : Record) : Option Rat :=
  match t.sum with
  | none => some 1
  | some i => r.number i

def Term.step (t : Term) (r : Record) (rest : Option Rat) : Option Rat := do
  let s ← rest
  if ← selects t r then return (← t.amount r) + s else return s

def evalTerm (t : Term) (rows : List Record) : Option Rat := rows.foldr t.step (some 0)

/-! ## The computation is right -/

theorem drops_iff (f : CodeFilter) (r : Record) : f.drops r = true ↔ f.Drops r := by
  cases f <;> simp [CodeFilter.drops, CodeFilter.Drops, Option.any_eq_true]

theorem reads_iff (f : CodeFilter) (r : Record) (h : f.drops r = false) : f.reads r = true ↔ f.Reads r := by
  cases f with
  | present i => cases hc : r.cell i <;> simp [CodeFilter.reads, CodeFilter.Reads, hc]
  | code i keep drop =>
    cases hc : r.code i with
    | none => simp [CodeFilter.reads, CodeFilter.Reads, hc]
    | some c =>
      have : c ∉ drop := by simpa [CodeFilter.drops, hc] using h
      simp [CodeFilter.reads, CodeFilter.Reads, hc, this]

theorem range_iff (g : Range) (r : Record) : g.test r = some true ↔ g.Admits r := by
  unfold Range.test Range.Admits Within
  cases r.difference g.field g.minus <;> cases g.atLeast <;> cases g.atMost <;> simp

theorem range_known (g : Range) (r : Record) :
    (∃ b, g.test r = some b) ↔ ∃ d, r.difference g.field g.minus = some d := by
  unfold Range.test
  cases r.difference g.field g.minus <;> simp

theorem testRanges_known (r : Record) (gs : List Range) :
    (∃ b, testRanges r gs = some b) ↔ ∀ g ∈ gs, ∃ d, r.difference g.field g.minus = some d := by
  induction gs with
  | nil => simp [testRanges]
  | cons g gs ih =>
    rw [List.forall_mem_cons, ← ih, ← range_known]
    cases hg : g.test r <;> cases hs : testRanges r gs <;> simp [testRanges, hg, hs]

theorem testRanges_true (r : Record) (gs : List Range) : testRanges r gs = some true ↔ ∀ g ∈ gs, g.Admits r := by
  induction gs with
  | nil => simp [testRanges]
  | cons g gs ih =>
    rw [List.forall_mem_cons, ← ih, ← range_iff]
    cases hg : g.test r <;> cases hs : testRanges r gs <;> simp [testRanges, hg, hs]

theorem testRanges_false (r : Record) (gs : List Range) :
    testRanges r gs = some false ↔
      (∀ g ∈ gs, ∃ d, r.difference g.field g.minus = some d) ∧ ∃ g ∈ gs, ¬ g.Admits r := by
  rw [← testRanges_known]
  have all := testRanges_true r gs
  constructor
  · intro h
    refine ⟨⟨_, h⟩, Classical.byContradiction fun none => ?_⟩
    have := all.2 fun g hg => Classical.byContradiction fun bad => none ⟨g, hg, bad⟩
    rw [h] at this
    cases this
  · rintro ⟨⟨b, hb⟩, g, hg, bad⟩
    cases b
    · exact hb
    · exact absurd (all.1 hb g hg) bad

/-- The codes of a row: no dropped one, and every one that is asked for is kept. -/
theorem codes_read (t : Term) (r : Record) (nodrop : t.codes.any (·.drops r) = false) :
    t.codes.all (·.reads r) = true ↔ ∀ f ∈ t.codes, f.Reads r := by
  rw [List.all_eq_true]
  have h : ∀ f ∈ t.codes, f.drops r = false := by simpa using nodrop
  exact ⟨fun a f hf => (reads_iff f r (h f hf)).1 (a f hf), fun a f hf => (reads_iff f r (h f hf)).2 (a f hf)⟩

theorem admits_iff (f : CodeFilter) (r : Record) : f.Admits r ↔ f.Reads r ∧ f.there r = true := by
  cases f with
  | code => simp [CodeFilter.Admits, CodeFilter.there]
  | present i => cases h : r.cell i <;> simp [CodeFilter.Admits, CodeFilter.Reads, CodeFilter.there, Record.number, h]

theorem admits_not_drops (f : CodeFilter) (r : Record) (h : f.Admits r) : ¬ f.Drops r := by
  cases f with
  | present => exact id
  | code i keep drop =>
    rintro ⟨d, hd, hmem⟩
    obtain ⟨c, hc, -, hn⟩ := h
    rw [hc] at hd
    cases hd
    exact hn hmem

/-- The computation says a row stays exactly when it is selected. -/
theorem passes_iff (t : Term) (r : Record) : selects t r = some true ↔ Selected t r := by
  unfold selects Selected
  split
  · next h =>
    obtain ⟨f, hf, hd⟩ := List.any_eq_true.1 h
    simp only [Option.some.injEq, Bool.false_eq_true, false_iff]
    exact fun s => admits_not_drops f r (s.1 f hf) ((drops_iff f r).1 hd)
  · next h =>
    have read := codes_read t r (Bool.eq_false_iff.2 h)
    split
    · next hr =>
      simp only [reduceCtorEq, false_iff]
      intro s
      have := read.2 fun f hf => ((admits_iff f r).1 (s.1 f hf)).1
      simp [this] at hr
    · next hr =>
      have reads := read.1 (by simpa using hr)
      split
      · next ht =>
        simp only [Option.some.injEq, Bool.false_eq_true, false_iff]
        intro s
        have : t.codes.all (·.there r) = true :=
          List.all_eq_true.2 fun f hf => ((admits_iff f r).1 (s.1 f hf)).2
        simp [this] at ht
      · next ht =>
        have there : t.codes.all (·.there r) = true := by simpa using ht
        rw [testRanges_true]
        exact ⟨fun g => ⟨fun f hf => (admits_iff f r).2 ⟨reads f hf, List.all_eq_true.1 there f hf⟩, g⟩, (·.2)⟩

/-- The computation says a row goes exactly when it is dropped. -/
theorem rejects_iff (t : Term) (r : Record) : selects t r = some false ↔ Dropped t r := by
  unfold selects Dropped
  split
  · next h =>
    obtain ⟨f, hf, hd⟩ := List.any_eq_true.1 h
    exact ⟨fun _ => .inl ⟨f, hf, (drops_iff f r).1 hd⟩, fun _ => rfl⟩
  · next h =>
    have nodrop : ¬ ∃ f ∈ t.codes, f.Drops r := fun ⟨f, hf, hd⟩ =>
      h (List.any_eq_true.2 ⟨f, hf, (drops_iff f r).2 hd⟩)
    have read := codes_read t r (Bool.eq_false_iff.2 h)
    split
    · next hr =>
      simp only [reduceCtorEq, false_iff]
      rintro (d | ⟨reads, -⟩ | ⟨admits, -⟩)
      · exact nodrop d
      · simp [read.2 reads] at hr
      · simp [read.2 fun f hf => ((admits_iff f r).1 (admits f hf)).1] at hr
    · next hr =>
      have reads := read.1 (by simpa using hr)
      split
      · next ht =>
        refine ⟨fun _ => .inr (.inl ⟨reads, ?_⟩), fun _ => rfl⟩
        obtain ⟨f, hf, bad⟩ : ∃ f ∈ t.codes, f.there r = false := by simpa using ht
        cases f with
        | code => cases bad
        | present i => exact ⟨i, hf, by simpa [CodeFilter.there] using bad⟩
      · next ht =>
        have there : t.codes.all (·.there r) = true := by simpa using ht
        have admits : ∀ f ∈ t.codes, f.Admits r := fun f hf =>
          (admits_iff f r).2 ⟨reads f hf, List.all_eq_true.1 there f hf⟩
        rw [testRanges_false]
        constructor
        · exact fun g => .inr (.inr ⟨admits, g⟩)
        · rintro (d | ⟨-, i, hi, missing⟩ | ⟨-, g⟩)
          · exact absurd d nodrop
          · obtain ⟨v, hv⟩ := admits _ hi
            rw [missing] at hv
            cases hv
          · exact g

theorem eval_sound (t : Term) (rows : List Record) (v : Rat) (h : evalTerm t rows = some v) : t.Totals rows v := by
  induction rows generalizing v with
  | nil => cases h; exact .nil
  | cons r rows ih =>
    simp only [evalTerm, List.foldr_cons, Term.step, Option.bind_eq_bind, Option.bind_eq_some_iff] at h
    obtain ⟨s, hs, b, hb, h⟩ := h
    cases b
    · cases h
      exact .dropped ((rejects_iff _ _).1 hb) (ih _ hs)
    · simp only [ite_true, Option.bind_eq_some_iff] at h
      obtain ⟨a, ha, h⟩ := h
      cases h
      refine .selected ((passes_iff _ _).1 hb) ?_ (ih _ hs)
      unfold Term.amount at ha
      unfold Term.Adds
      split at ha
      · cases ha; rfl
      · exact ha

theorem Selected.not_dropped {t r} (h : Selected t r) : ¬ Dropped t r := fun d => by
  have := ((passes_iff t r).2 h).symm.trans ((rejects_iff t r).2 d)
  cases this

/-- The specification leaves no choice: there is only one count or sum. -/
theorem Term.Totals.unique {t : Term} {rows a b} (ha : t.Totals rows a) (hb : t.Totals rows b) : a = b := by
  induction ha generalizing b with
  | nil => cases hb; rfl
  | selected hs hv _ ih =>
    cases hb with
    | selected _ hw hr =>
      rw [ih hr]
      unfold Term.Adds at hv hw
      split at hv <;> simp_all
    | dropped hd _ => exact absurd hd hs.not_dropped
  | dropped hd _ ih =>
    cases hb with
    | selected hs _ _ => exact absurd hd hs.not_dropped
    | dropped _ hr => exact ih hr

theorem sum_append (t : Term) (xs ys : List Record) :
    evalTerm t (xs ++ ys) = (evalTerm t xs).bind fun a => (evalTerm t ys).map (a + ·) := by
  induction xs with
  | nil =>
    have nil : evalTerm t [] = some 0 := rfl
    cases h : evalTerm t ys <;> simp [nil, h, Rat.zero_add]
  | cons r xs ih =>
    have cons : ∀ zs, evalTerm t (r :: zs) = t.step r (evalTerm t zs) := fun _ => rfl
    rw [List.cons_append, cons, cons, ih]
    cases evalTerm t xs <;> cases evalTerm t ys <;> cases h : selects t r <;>
      simp [Term.step, h] <;> split <;> cases t.amount r <;> simp [Rat.add_assoc]

theorem sum_perm (t : Term) {xs ys : List Record} (h : xs.Perm ys) : evalTerm t xs = evalTerm t ys := by
  induction h with
  | nil => rfl
  | cons r _ ih => exact congrArg (t.step r) ih
  | swap a b l =>
    have two : ∀ x y : Record, evalTerm t (x :: y :: l) = evalTerm t ([x, y] ++ l) := fun _ _ => rfl
    have swap : evalTerm t [b, a] = evalTerm t [a, b] := by
      have one : ∀ x y : Record, evalTerm t [x, y] =
          (evalTerm t [x]).bind fun v => (evalTerm t [y]).map (v + ·) := fun x y => sum_append t [x] [y]
      rw [one, one]
      cases evalTerm t [a] <;> cases evalTerm t [b] <;> simp [Rat.add_comm]
    rw [two, two, sum_append, sum_append t [a, b], swap]
  | trans _ _ ih₁ ih₂ => exact ih₁.trans ih₂

/-- Over rows whose number `i` is `ds`: the sum of those at least 0, less the sum of those at most 0, is the sum of
the absolute values. -/
theorem abs_split (i : Nat) (rows : List Record) (ds : List Rat) (h : rows.map (·.number i) = ds.map some) :
    ∃ above below : Rat,
      evalTerm ⟨some i, [], [⟨i, none, some 0, none⟩]⟩ rows = some above ∧
      evalTerm ⟨some i, [], [⟨i, none, none, some 0⟩]⟩ rows = some below ∧
      above - below = (ds.map fun d => if 0 ≤ d then d else -d).sum := by
  induction rows generalizing ds with
  | nil =>
    cases ds with
    | nil => exact ⟨0, 0, rfl, rfl, by simp [Rat.sub_eq_add_neg, Rat.add_zero]⟩
    | cons => cases h
  | cons r rows ih =>
    cases ds with
    | nil => cases h
    | cons d ds =>
      simp only [List.map_cons, List.cons.injEq] at h
      obtain ⟨a, b, ha, hb, hab⟩ := ih ds h.2
      refine ⟨if 0 ≤ d then d + a else a, if d ≤ 0 then d + b else b, ?_, ?_, ?_⟩
      · simp only [evalTerm, List.foldr_cons] at *
        rw [ha]
        by_cases hd : 0 ≤ d <;>
          simp [Term.step, selects, testRanges, Range.test, Record.difference, Term.amount, h.1, hd]
      · simp only [evalTerm, List.foldr_cons] at *
        rw [hb]
        by_cases hd : d ≤ 0 <;>
          simp [Term.step, selects, testRanges, Range.test, Record.difference, Term.amount, h.1, hd]
      · simp only [List.map_cons, List.sum_cons, ← hab]
        grind

/-! ## Constants of a problem -/

/-- `factor` times a term over the rows of table number `table`. -/
structure Part where
  factor : Rat
  table : Nat
  term : Term

/-- `c` is the sum of the parts. -/
inductive Combines (tables : List (List Record)) : List Part → Rat → Prop
  | nil : Combines tables [] 0
  | cons {p : Part} {parts rows v s} : tables[p.table]? = some rows → p.term.Totals rows v →
      Combines tables parts s → Combines tables (p :: parts) (p.factor * v + s)

/-- The equations with each one's own parts added to its constant. -/
inductive Filled (tables : List (List Record)) : List (List Part) → List Equation → List Equation → Prop
  | nil : Filled tables [] [] []
  | cons {parts c rest before after} {q : Equation} : Combines tables parts c → Filled tables rest before after →
      Filled tables (parts :: rest) (q :: before) ({ q with constant := q.constant + c } :: after)

def combineParts (tables : List (List Record)) : List Part → Option Rat
  | [] => some 0
  | p :: rest => do
    let v ← evalTerm p.term (← tables[p.table]?)
    return p.factor * v + (← combineParts tables rest)

def fillEquations (tables : List (List Record)) : List (List Part) → List Equation → Option (List Equation)
  | [], [] => some []
  | parts :: rest, q :: equations => do
    let c ← combineParts tables parts
    return { q with constant := q.constant + c } :: (← fillEquations tables rest equations)
  | _, _ => none

/-! ## The shape of the rows

A position past the end of a row is missing, which a `present` filter drops; so a wrong position must be refused. -/

/-- The number columns that a term names. -/
def Term.numberColumns (t : Term) : List Nat :=
  t.sum.toList ++ (t.codes.filterMap fun | .present i => some i | _ => none) ++
    t.ranges.flatMap fun g => g.field :: g.minus.toList

/-- The code columns that a term names. -/
def Term.codeColumns (t : Term) : List Nat := t.codes.filterMap fun | .code i _ _ => some i | _ => none

def sameWidth (rows : List Record) : Bool :=
  rows.all fun r => rows.head?.all fun first =>
    r.numbers.length == first.numbers.length && r.codes.length == first.codes.length

def Part.inRange (tables : List (List Record)) (p : Part) : Bool :=
  tables[p.table]?.any fun rows => rows.all fun r =>
    p.term.numberColumns.all (· < r.numbers.length) && p.term.codeColumns.all (· < r.codes.length)

def wellShaped (tables : List (List Record)) (sums : List (List Part)) : Bool :=
  tables.all sameWidth && sums.all (·.all (·.inRange tables))

/-- The problem with its constants filled in. `sums` has one list of parts, possibly empty, for each equation.
`none` unless the rows are well shaped. -/
def Problem.fill (p : Problem) (tables : List (List Record)) (sums : List (List Part)) : Option Problem := do
  guard (wellShaped tables sums)
  return { p with equations := ← fillEquations tables sums p.equations }

theorem combineParts_sound (tables : List (List Record)) (parts : List Part) (c : Rat)
    (h : combineParts tables parts = some c) : Combines tables parts c := by
  induction parts generalizing c with
  | nil => cases h; exact .nil
  | cons p parts ih =>
    simp only [combineParts, Option.bind_eq_bind, Option.bind_eq_some_iff] at h
    obtain ⟨rows, hr, v, hv, s, hs, h⟩ := h
    cases h
    exact .cons hr (eval_sound _ _ _ hv) (ih _ hs)

theorem fillEquations_sound (tables : List (List Record)) (sums : List (List Part)) (before after : List Equation)
    (h : fillEquations tables sums before = some after) : Filled tables sums before after := by
  induction sums generalizing before after with
  | nil =>
    cases before with
    | nil => cases h; exact .nil
    | cons => cases h
  | cons parts sums ih =>
    cases before with
    | nil => cases h
    | cons q before =>
      simp only [fillEquations, Option.bind_eq_bind, Option.bind_eq_some_iff] at h
      obtain ⟨c, hc, rest, hr, h⟩ := h
      cases h
      exact .cons (combineParts_sound _ _ _ hc) (ih _ _ hr)

theorem fill_sound (p q : Problem) (tables : List (List Record)) (sums : List (List Part))
    (h : p.fill tables sums = some q) :
    q.values = p.values ∧ q.extremes = p.extremes ∧ Filled tables sums p.equations q.equations := by
  simp only [Problem.fill, Option.bind_eq_bind, Option.bind_eq_some_iff] at h
  obtain ⟨-, -, equations, he, h⟩ := h
  cases h
  exact ⟨rfl, rfl, fillEquations_sound _ _ _ _ he⟩

/-- What a filled problem says about the rows: each table has one width, and every part names a table and, in each of
its rows, only columns that are there. A table without rows has no width, so any column of it passes. -/
theorem fill_shaped (p q : Problem) (tables : List (List Record)) (sums : List (List Part))
    (h : p.fill tables sums = some q) :
    (∀ rows ∈ tables, ∀ a ∈ rows, ∀ b ∈ rows,
      a.numbers.length = b.numbers.length ∧ a.codes.length = b.codes.length) ∧
    ∀ parts ∈ sums, ∀ part ∈ parts, ∃ rows, tables[part.table]? = some rows ∧ ∀ r ∈ rows,
      (∀ i ∈ part.term.numberColumns, i < r.numbers.length) ∧ ∀ i ∈ part.term.codeColumns, i < r.codes.length := by
  simp only [Problem.fill, Option.bind_eq_bind, Option.bind_eq_some_iff] at h
  obtain ⟨_, guarded, -⟩ := h
  have shaped : wellShaped tables sums = true := by
    cases c : wellShaped tables sums
    · rw [c] at guarded; cases guarded
    · rfl
  unfold wellShaped at shaped
  simp only [Bool.and_eq_true, List.all_eq_true] at shaped
  refine ⟨fun rows hrows a ha b hb => ?_, fun parts hparts part hpart => ?_⟩
  · have width := List.all_eq_true.1 (shaped.1 rows hrows)
    cases rows with
    | nil => cases ha
    | cons first rest =>
      have wa := width a ha
      have wb := width b hb
      simp only [List.head?_cons, Option.all_some, Bool.and_eq_true, beq_iff_eq] at wa wb
      exact ⟨wa.1.trans wb.1.symm, wa.2.trans wb.2.symm⟩
  · have := shaped.2 parts hparts part hpart
    simp only [Part.inRange, Option.any_eq_true, List.all_eq_true, Bool.and_eq_true, decide_eq_true_eq] at this
    exact this

/-- An accepted refutation of the filled problem: its constants are the specified sums, and it does not fit. -/
theorem total_refuted_sound (K : Type u) [Field K] [LE K] [LT K] [Std.IsLinearOrder K] [Std.LawfulOrderLT K]
    [OrderedRing K] (p q : Problem) (tables : List (List Record)) (sums : List (List Part)) (c : Certificate)
    (filled : p.fill tables sums = some q) (accepted : checkRefuted q c = true) :
    (q.values = p.values ∧ q.extremes = p.extremes ∧ Filled tables sums p.equations q.equations) ∧ ¬ Fits K q :=
  ⟨fill_sound _ _ _ _ filled, refuted_sound K q c accepted⟩

/-- An accepted point of the filled problem: its constants are the specified sums, and it fits. -/
theorem total_point_sound (p q : Problem) (tables : List (List Record)) (sums : List (List Part)) (pt : List Rat)
    (filled : p.fill tables sums = some q) (accepted : checkPoint q pt = true) :
    (q.values = p.values ∧ q.extremes = p.extremes ∧ Filled tables sums p.equations q.equations) ∧ Fits Rat q :=
  ⟨fill_sound _ _ _ _ filled, point_sound q pt accepted⟩

end Bettong
