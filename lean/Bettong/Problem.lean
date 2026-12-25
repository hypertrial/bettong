/-!
# What a problem is, and what it means for it to fit

This file is what the theorems in `Bettong/Sound.lean` are about. It uses nothing from the checker, so it can be
read, and judged, on its own.
-/

namespace Bettong
open Lean.Grind

/-- One unknown true value: its limits, when it has them, and whether it must be a whole number. -/
structure Value where
  low : Option Rat
  high : Option Rat
  whole : Bool

/-- The largest (`isMax`) or the smallest of some values, which are given by number, counting from 0. -/
structure Extreme where
  isMax : Bool
  members : List Nat

inductive Relation where
  | eq | le | ge

/-- `sum of a * value i + sum of b * extreme j + constant`, compared with 0. The pairs are `(i, a)` and `(j, b)`. -/
structure Equation where
  relation : Relation
  values : List (Nat × Rat)
  extremes : List (Nat × Rat)
  constant : Rat

structure Problem where
  values : List Value
  extremes : List Extreme
  equations : List Equation

section Meaning
variable {K : Type u} [Field K]

-- Lean's core has no general conversion from whole numbers into a field; these are the field's own.
attribute [local instance] Semiring.natCast Ring.intCast

/-- The rational `q` as a number of the field `K`: its numerator divided by its denominator. -/
def cast (q : Rat) : K := (q.num : K) / (q.den : K)

/-- The sum of `a * x i` over the pairs `(i, a)`. -/
def total (x : Nat → K) : List (Nat × Rat) → K
  | [] => 0
  | (i, a) :: rest => cast a * x i + total x rest

variable [LE K]

/-- `t` lies inside the limits of `v`, and is a whole number if `v` must be one. -/
def Value.Allows (v : Value) (t : K) : Prop :=
  (∀ low, v.low = some low → cast low ≤ t) ∧
  (∀ high, v.high = some high → t ≤ cast high) ∧
  (v.whole = true → ∃ n : Int, t = (n : K))

/-- `t` is the actual maximum (or minimum) of the members: it is one of them, and none is above (or below) it. -/
def Extreme.IsAttained (m : Extreme) (x : Nat → K) (t : K) : Prop :=
  (∃ i ∈ m.members, t = x i) ∧
  (∀ i ∈ m.members, if m.isMax then x i ≤ t else t ≤ x i)

/-- The equation is true when value `i` is `x i` and extreme `j` is `e j`. -/
def Equation.Holds (q : Equation) (x e : Nat → K) : Prop :=
  let left := total x q.values + total e q.extremes + cast q.constant
  match q.relation with
  | .eq => left = 0
  | .le => left ≤ 0
  | .ge => left ≥ 0

/-- There are true values `x`, each allowed by its limits, such that every equation holds when each extreme is the
actual maximum or minimum `e j` of its members. -/
def Fits (K : Type u) [Field K] [LE K] (p : Problem) : Prop :=
  ∃ x e : Nat → K,
    (∀ (i : Nat) (v : Value), p.values[i]? = some v → v.Allows (x i)) ∧
    (∀ (j : Nat) (m : Extreme), p.extremes[j]? = some m → m.IsAttained x (e j)) ∧
    (∀ q ∈ p.equations, q.Holds x e)

end Meaning
end Bettong
