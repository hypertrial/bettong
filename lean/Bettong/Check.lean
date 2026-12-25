import Bettong.Problem

/-!
# The checker

Plain functions that compute `true` or `false`. `Bettong/Sound.lean` proves what `true` means.
-/

namespace Bettong

/-- Every number refers to something, and every extreme has members, each once. Both checks below start here, so
the default 0 of a list lookup is never the reason for an answer. -/
def Problem.valid (p : Problem) : Bool :=
  p.extremes.all (fun m =>
    !m.members.isEmpty && m.members.all (· < p.values.length) && decide m.members.Nodup) &&
  p.equations.all fun q =>
    q.values.all (·.1 < p.values.length) && q.extremes.all (·.1 < p.extremes.length)

/-! ## A point: compute everything and compare -/

def sumAt (x : Nat → Rat) (terms : List (Nat × Rat)) : Rat :=
  terms.foldr (fun (i, a) sum => a * x i + sum) 0

/-- The largest or smallest of `first` and `rest`. -/
def best (isMax : Bool) (first : Rat) (rest : List Rat) : Rat :=
  rest.foldr (fun a b => if isMax then (if a ≤ b then b else a) else if a ≤ b then a else b) first

def Extreme.at (x : Nat → Rat) (m : Extreme) : Rat :=
  match m.members with
  | [] => 0
  | i :: rest => best m.isMax (x i) (rest.map x)

def Value.admits (v : Value) (t : Rat) : Bool :=
  v.low.all (· ≤ t) && v.high.all (t ≤ ·) && (!v.whole || t.den == 1)

def Relation.test (r : Relation) (left : Rat) : Bool :=
  match r with
  | .eq => left == 0
  | .le => left ≤ 0
  | .ge => 0 ≤ left

/-- `point` gives one number for every value, and with these numbers the problem fits. -/
def checkPoint (p : Problem) (point : List Rat) : Bool :=
  let x (i : Nat) : Rat := point[i]?.getD 0
  let extremes := p.extremes.map (Extreme.at x)
  let e (j : Nat) : Rat := extremes[j]?.getD 0
  p.valid && point.length == p.values.length &&
  (p.values.zip point).all (fun (v, t) => v.admits t) &&
  p.equations.all fun q => q.relation.test (sumAt x q.values + sumAt e q.extremes + q.constant)

/-! ## A refutation: every way to choose which member attains each extreme is impossible -/

/-- `sum of a * x i ≤ bound`. A value may occur in several terms. -/
structure Row where
  terms : List (Nat × Rat)
  bound : Rat

/-- Why some rows cannot all hold.
* `combine`: positive multiples of the rows with these numbers add up to `0 ≤ a negative number`.
* `split v c`: value `v` is whole, so it is at most `c` or at least `c + 1`, and neither is possible. -/
inductive Tree where
  | combine (terms : List (Nat × Rat))
  | split (value : Nat) (cut : Int) (low high : Tree)

/-- One tree for every case, in the order of `choices`. -/
abbrev Certificate := List Tree

/-- Add `a * x i` to a sum that is kept sorted, with one term for each value. -/
def addTerm (i : Nat) (a : Rat) : List (Nat × Rat) → List (Nat × Rat)
  | [] => [(i, a)]
  | (j, b) :: rest =>
    if i < j then (i, a) :: (j, b) :: rest
    else if i = j then (j, a + b) :: rest
    else (j, b) :: addTerm i a rest

/-- The sum of `m` times row `n` over the pairs `(n, m)`, where the first of `rows` has number `next`.
`none` unless the numbers increase and exist, and every `m` is positive. -/
def combination : List Row → Nat → List (Nat × Rat) → Option Row
  | _, _, [] => some ⟨[], 0⟩
  | [], _, _ :: _ => none
  | row :: rows, next, (n, m) :: rest =>
    if n = next then
      if 0 < m then
        (combination rows (next + 1) rest).map fun sum =>
          ⟨row.terms.foldr (fun (i, a) terms => addTerm i (m * a) terms) sum.terms, m * row.bound + sum.bound⟩
      else none
    else combination rows (next + 1) ((n, m) :: rest)

/-- `tree` shows that `rows` cannot all hold when the values that `whole` names are whole numbers. -/
def Tree.refutes (whole : Nat → Bool) (rows : List Row) : Tree → Bool
  | combine terms =>
    match combination rows 0 terms with
    | none => false
    | some sum => sum.terms.all (·.2 == 0) && decide (sum.bound < 0)
  | split v c low high =>
    whole v &&
    low.refutes whole (rows ++ [⟨[(v, 1)], c⟩]) &&
    high.refutes whole (rows ++ [⟨[(v, -1)], -c - 1⟩])

/-- Every way to choose one member of each extreme. The choice for the last extreme changes fastest. -/
def choices : List Extreme → List (List Nat)
  | [] => [[]]
  | m :: rest => m.members.flatMap fun i => (choices rest).map (i :: ·)

/-- The limits of the values, of which the first has number `next`. -/
def limitRows (next : Nat) : List Value → List Row
  | [] => []
  | v :: rest =>
    (v.low.map fun low => ⟨[(next, -1)], -low⟩).toList ++ (v.high.map fun high => ⟨[(next, 1)], high⟩).toList ++
      limitRows (next + 1) rest

/-- No other member is above (or below) the chosen one. -/
def choiceRows : List Extreme → List Nat → List Row
  | m :: extremes, chosen :: rest =>
    (m.members.filter (· != chosen)).map (fun i =>
      if m.isMax then ⟨[(i, 1), (chosen, -1)], 0⟩ else ⟨[(chosen, 1), (i, -1)], 0⟩) ++
      choiceRows extremes rest
  | _, _ => []

/-- The equation, with the chosen member in place of each extreme. -/
def equationRows (choice : List Nat) (q : Equation) : List Row :=
  let terms := q.values ++ q.extremes.map fun (j, a) => (choice[j]?.getD 0, a)
  let below : Row := ⟨terms, -q.constant⟩
  let above : Row := ⟨terms.map fun (i, a) => (i, -a), q.constant⟩
  match q.relation with
  | .eq => [below, above]
  | .le => [below]
  | .ge => [above]

def caseRows (p : Problem) (choice : List Nat) : List Row :=
  limitRows 0 p.values ++ choiceRows p.extremes choice ++ p.equations.flatMap (equationRows choice)

/-- Every case has its own tree, and the tree refutes it. -/
def checkCases (p : Problem) : List (List Nat) → Certificate → Bool
  | [], [] => true
  | choice :: choices, tree :: trees =>
    tree.refutes (fun v => p.values[v]?.any (·.whole)) (caseRows p choice) && checkCases p choices trees
  | _, _ => false

def checkRefuted (p : Problem) (c : Certificate) : Bool :=
  p.valid && checkCases p (choices p.extremes) c

/-! ## Limits on the work. They only make the checker refuse more, so the theorems do not mention them. -/

def Tree.splits : Tree → Nat
  | combine _ => 0
  | split _ _ low high => low.splits + high.splits + 1

/-- The number of cases, found without listing them. `checkRefuted` does list them, so `withinLimits` first compares
this number with the number of trees: the work then never exceeds what the certificate's own size explains. -/
def caseCount (p : Problem) : Nat :=
  p.extremes.foldl (fun n m => n * m.members.length) 1

def withinLimits (maxCases maxSplits : Nat) (p : Problem) (c : Certificate) : Bool :=
  caseCount p ≤ maxCases && caseCount p == c.length && (c.map Tree.splits).sum ≤ maxSplits

end Bettong
