import Bettong.Fast
open Bettong Bettong.Fast
open Lean.Grind

#guard normalizeTerms [(0, 2), (0, -2), (1, -3), (1, 0)] == [(0, 0), (1, -3)]

example : rangeAccepts Relation.eq (0 : Rat) 2 (-1) := by
  simp [rangeAccepts]
  grind
example : ¬ rangeAccepts Relation.eq (0 : Rat) 2 (-3) := by
  simp [rangeAccepts]
  grind
example : rangeAccepts Relation.le (-2 : Rat) 1 2 := by
  simp [rangeAccepts]
  grind
example : rangeAccepts Relation.ge (-2 : Rat) 1 (-1) := by
  simp [rangeAccepts]
  grind

example : rangeAccepts .eq (lowerSum [⟨(false, 0), (-2 : Rat), 1, 3⟩])
    (upperSum [⟨(false, 0), (-2 : Rat), 1, 3⟩]) 6 := by
  simp [rangeAccepts, lowerSum, upperSum, Component.lower, Component.upper]
  grind

example : rangeAccepts .eq (lowerSum [⟨(false, 0), (0 : Rat), 1, 3⟩])
    (upperSum [⟨(false, 0), (0 : Rat), 1, 3⟩]) 0 := by
  simp [rangeAccepts, lowerSum, upperSum, Component.lower, Component.upper]
  grind

example : maxList (1 : Rat) [4, 2] = 4 := by
  simp [maxList, max2]
  grind
example : minList (1 : Rat) [4, -2] = -2 := by
  simp [minList, min2, max2]
  grind

#guard normalizeTerms ([] : List (Nat × Rat)) == []
#guard normalizeTerms [(3, 4), (1, 2), (3, -4), (2, 0)] == [(1, 2), (2, 0), (3, 0)]

example : ¬ groupsDisjoint [0, 1] (fun _ => [0]) := by
  intro h
  have he := h 0 (by simp) 1 (by simp) 0 (by simp) (by simp)
  omega

example : ¬ rangeAccepts .le (1 : Rat) 2 0 := by
  simp [rangeAccepts]
  grind

example : ¬ rangeAccepts .ge (-2 : Rat) (-1) 0 := by
  simp [rangeAccepts]
  grind

example : rangeAccepts .eq (lowerSum ([] : List (Component Rat)))
    (upperSum ([] : List (Component Rat))) 0 := by
  simp [rangeAccepts, lowerSum, upperSum]
  grind

example : ¬ rangeAccepts .eq (lowerSum ([] : List (Component Rat)))
    (upperSum ([] : List (Component Rat))) 1 := by
  simp [rangeAccepts, lowerSum, upperSum]
  grind
