import Bettong.Sound

/-!
Auxiliary ordered-field facts for the fast range proof.  These facts do not yet connect the range calculation to
`Fits`; they are deliberately separate from the checker and do not establish the fast-path guarantee on their own.
-/

namespace Bettong.Fast
open Lean.Grind
set_option linter.unusedSectionVars false
attribute [local instance] Semiring.natCast Ring.intCast

variable {K : Type u} [Field K] [LE K] [LT K] [Std.IsLinearOrder K] [Std.LawfulOrderLT K] [OrderedRing K]

/-- Every point in an interval is an affine combination of its ends.  This does not require a complete field. -/
theorem interval_parameter (lo hi t : K) (hlt : lo ≤ t) (hth : t ≤ hi) :
    ∃ a : K, 0 ≤ a ∧ a ≤ 1 ∧ t = lo + a * (hi - lo) := by
  by_cases h : lo = hi
  · subst hi
    have : t = lo := by grind
    subst t
    exact ⟨0, by grind, by grind, by grind⟩
  · have hd : 0 < hi - lo := by grind
    have hdne : hi - lo ≠ 0 := by grind
    refine ⟨(t - lo) / (hi - lo), ?_, ?_, ?_⟩
    · have h1 : 0 ≤ t - lo := by grind
      have h2 : 0 ≤ (hi - lo)⁻¹ := Std.le_of_lt (Field.IsOrdered.inv_pos_iff.2 hd)
      have := OrderedRing.mul_nonneg h1 h2
      grind
    · have h1 : t - lo ≤ hi - lo := by grind
      have h2 : 0 ≤ (hi - lo)⁻¹ := Std.le_of_lt (Field.IsOrdered.inv_pos_iff.2 hd)
      have := OrderedRing.mul_le_mul_of_nonneg_right h1 h2
      grind
    · grind

/-- A bounded independent component of the normalized expression. -/
structure Component (K : Type u) where
  key : Bool × Nat
  coefficient : K
  low : K
  high : K

noncomputable def Component.lower (c : Component K) : K := by
  classical
  exact if 0 ≤ c.coefficient then c.coefficient * c.low else c.coefficient * c.high

noncomputable def Component.upper (c : Component K) : K := by
  classical
  exact if 0 ≤ c.coefficient then c.coefficient * c.high else c.coefficient * c.low

noncomputable def Component.point (c : Component K) (a : K) : K := by
  classical
  exact if 0 ≤ c.coefficient then c.low + a * (c.high - c.low)
    else c.high + a * (c.low - c.high)

theorem Component.point_bounds (c : Component K) (a : K) (h : c.low ≤ c.high)
    (ha : 0 ≤ a) (ha1 : a ≤ 1) : c.low ≤ c.point a ∧ c.point a ≤ c.high := by
  classical
  unfold point
  split
  · have hd : 0 ≤ c.high - c.low := by grind
    have hm := OrderedRing.mul_nonneg ha hd
    have hm1 := OrderedRing.mul_le_mul_of_nonneg_right ha1 hd
    constructor <;> grind
  · have hd : 0 ≤ c.high - c.low := by grind
    have hm := OrderedRing.mul_nonneg ha hd
    have hm1 := OrderedRing.mul_le_mul_of_nonneg_right ha1 hd
    constructor <;> grind

theorem Component.point_contribution (c : Component K) (a : K) :
    c.coefficient * c.point a = c.lower + a * (c.upper - c.lower) := by
  classical
  simp only [point, lower, upper]
  split <;> grind

theorem Component.contribution_bounds (c : Component K) (x : K) (hx : c.low ≤ x ∧ x ≤ c.high) :
    c.lower ≤ c.coefficient * x ∧ c.coefficient * x ≤ c.upper := by
  classical
  simp only [lower, upper]
  split
  · next h =>
    have h1 := OrderedRing.mul_le_mul_of_nonneg_left hx.1 h
    have h2 := OrderedRing.mul_le_mul_of_nonneg_left hx.2 h
    exact ⟨h1, h2⟩
  · next h =>
    have hn : 0 ≤ -c.coefficient := by grind
    have h1 := OrderedRing.mul_le_mul_of_nonneg_left hx.1 hn
    have h2 := OrderedRing.mul_le_mul_of_nonneg_left hx.2 hn
    constructor <;> grind

noncomputable def lowerSum : List (Component K) → K
  | [] => 0
  | c :: rest => c.lower + lowerSum rest

noncomputable def upperSum : List (Component K) → K
  | [] => 0
  | c :: rest => c.upper + upperSum rest

noncomputable def pointSum (a : K) : List (Component K) → K
  | [] => 0
  | c :: rest => c.coefficient * c.point a + pointSum a rest

theorem pointSum_affine (cs : List (Component K)) (a : K) :
    pointSum a cs = lowerSum cs + a * (upperSum cs - lowerSum cs) := by
  induction cs with
  | nil => simp [pointSum, lowerSum, upperSum]; grind
  | cons c cs ih =>
    simp only [pointSum, lowerSum, upperSum, c.point_contribution, ih]
    grind

theorem lowerSum_le_upperSum (cs : List (Component K))
    (h : ∀ c ∈ cs, c.low ≤ c.high) : lowerSum cs ≤ upperSum cs := by
  induction cs with
  | nil => simp [lowerSum, upperSum]
  | cons c cs ih =>
    have hc := c.contribution_bounds c.low ⟨Std.le_refl _, h c (List.mem_cons_self ..)⟩
    have ht := ih (fun d hd => h d (List.mem_cons_of_mem _ hd))
    simp only [lowerSum, upperSum]
    grind

/-- Every point in the weighted sum's closed range is realized by the same interpolation parameter. -/
theorem sum_range_complete (cs : List (Component K)) (t : K)
    (hlt : lowerSum cs ≤ t) (hth : t ≤ upperSum cs) :
    ∃ a : K, 0 ≤ a ∧ a ≤ 1 ∧ pointSum a cs = t := by
  obtain ⟨a, ha, ha1, ht⟩ := interval_parameter (lowerSum cs) (upperSum cs) t hlt hth
  exact ⟨a, ha, ha1, (pointSum_affine cs a).trans ht.symm⟩

noncomputable def max2 (a b : K) : K := by
  classical
  exact if a ≤ b then b else a

noncomputable def clamp (lo hi t : K) : K := by
  classical
  exact if t ≤ lo then lo else if hi ≤ t then hi else t

theorem max2_bounds (a b : K) : a ≤ max2 a b ∧ b ≤ max2 a b ∧
    (max2 a b = a ∨ max2 a b = b) := by
  classical
  unfold max2
  split <;> grind

theorem clamp_bounds (lo hi t : K) (h : lo ≤ hi) :
    lo ≤ clamp lo hi t ∧ clamp lo hi t ≤ hi := by
  classical
  unfold clamp
  split <;> (try split) <;> grind

theorem clamp_below (lo hi t : K) (h : lo ≤ t) : clamp lo hi t ≤ t := by
  classical
  unfold clamp
  split <;> (try split) <;> grind

theorem clamp_above (lo hi t : K) (h : t ≤ hi) : t ≤ clamp lo hi t := by
  classical
  unfold clamp
  split <;> (try split) <;> grind

/-- Two independent bounded values can attain every value in their maximum's endpoint range. -/
theorem max2_range_complete (l₁ h₁ l₂ h₂ t : K) (h₁b : l₁ ≤ h₁) (h₂b : l₂ ≤ h₂)
    (hl : max2 l₁ l₂ ≤ t) (hh : t ≤ max2 h₁ h₂) :
    ∃ x y : K, l₁ ≤ x ∧ x ≤ h₁ ∧ l₂ ≤ y ∧ y ≤ h₂ ∧ max2 x y = t := by
  have lows := max2_bounds l₁ l₂
  have highs := max2_bounds h₁ h₂
  have hx := clamp_bounds l₁ h₁ t h₁b
  have hy := clamp_bounds l₂ h₂ t h₂b
  have hxle := clamp_below l₁ h₁ t (by grind)
  have hyle := clamp_below l₂ h₂ t (by grind)
  have hmax := max2_bounds (clamp l₁ h₁ t) (clamp l₂ h₂ t)
  refine ⟨clamp l₁ h₁ t, clamp l₂ h₂ t, hx.1, hx.2, hy.1, hy.2, ?_⟩
  rcases highs.2.2 with h | h
  · have hxa := clamp_above l₁ h₁ t (by grind)
    grind
  · have hya := clamp_above l₂ h₂ t (by grind)
    grind

/-- A nonempty group of independent intervals. -/
inductive Group (K : Type u) where
  | single (lo hi : K)
  | cons (lo hi : K) (rest : Group K)

noncomputable def Group.lower : Group K → K
  | .single lo _ => lo
  | .cons lo _ rest => max2 lo rest.lower

noncomputable def Group.upper : Group K → K
  | .single _ hi => hi
  | .cons _ hi rest => max2 hi rest.upper

def Group.bounded : Group K → Prop
  | .single lo hi => lo ≤ hi
  | .cons lo hi rest => lo ≤ hi ∧ rest.bounded

/-- The choices of a nonempty group really attain the named maximum. -/
inductive Group.Attains : Group K → K → Prop where
  | single {lo hi x} : lo ≤ x → x ≤ hi → Group.Attains (.single lo hi) x
  | cons {lo hi x y rest} : lo ≤ x → x ≤ hi → Group.Attains rest y →
      Group.Attains (.cons lo hi rest) (max2 x y)

theorem Group.lower_le_upper (g : Group K) (h : g.bounded) : g.lower ≤ g.upper := by
  induction g with
  | single lo hi => exact h
  | cons lo hi rest ih =>
    change lo ≤ hi ∧ rest.bounded at h
    have hr := ih h.2
    have ha := max2_bounds lo rest.lower
    have hb := max2_bounds hi rest.upper
    rcases ha.2.2 with ha | ha <;> simp only [lower, upper] at * <;> grind

theorem Group.attains_range (g : Group K) (t : K) (h : g.bounded)
    (hl : g.lower ≤ t) (hh : t ≤ g.upper) : g.Attains t := by
  induction g generalizing t with
  | single lo hi => exact .single hl hh
  | cons lo hi rest ih =>
    simp only [lower, upper] at hl hh
    obtain ⟨x, y, hxl, hxh, hyl, hyh, hxy⟩ :=
      max2_range_complete lo hi rest.lower rest.upper t h.1 (rest.lower_le_upper h.2) hl hh
    rw [← hxy]
    exact .cons hxl hxh (ih y h.2 hyl hyh)

noncomputable def min2 (a b : K) : K := -max2 (-a) (-b)

theorem min2_bounds (a b : K) : min2 a b ≤ a ∧ min2 a b ≤ b ∧
    (min2 a b = a ∨ min2 a b = b) := by
  have h := max2_bounds (-a) (-b)
  unfold min2
  rcases h.2.2 with ha | hb <;> grind

theorem min2_range_complete (l₁ h₁ l₂ h₂ t : K) (h₁b : l₁ ≤ h₁) (h₂b : l₂ ≤ h₂)
    (hl : min2 l₁ l₂ ≤ t) (hh : t ≤ min2 h₁ h₂) :
    ∃ x y : K, l₁ ≤ x ∧ x ≤ h₁ ∧ l₂ ≤ y ∧ y ≤ h₂ ∧ min2 x y = t := by
  have hl' : max2 (-h₁) (-h₂) ≤ -t := by unfold min2 at hh; grind
  have hh' : -t ≤ max2 (-l₁) (-l₂) := by unfold min2 at hl; grind
  obtain ⟨x, y, hxl, hxh, hyl, hyh, hxy⟩ :=
    max2_range_complete (-h₁) (-l₁) (-h₂) (-l₂) (-t) (by grind) (by grind) hl' hh'
  refine ⟨-x, -y, by grind, by grind, by grind, by grind, ?_⟩
  unfold min2
  grind

noncomputable def Group.minLower : Group K → K
  | .single lo _ => lo
  | .cons lo _ rest => min2 lo rest.minLower

noncomputable def Group.minUpper : Group K → K
  | .single _ hi => hi
  | .cons _ hi rest => min2 hi rest.minUpper

/-- The choices of a nonempty group really attain the named minimum. -/
inductive Group.MinAttains : Group K → K → Prop where
  | single {lo hi x} : lo ≤ x → x ≤ hi → Group.MinAttains (.single lo hi) x
  | cons {lo hi x y rest} : lo ≤ x → x ≤ hi → Group.MinAttains rest y →
      Group.MinAttains (.cons lo hi rest) (min2 x y)

theorem Group.minLower_le_minUpper (g : Group K) (h : g.bounded) : g.minLower ≤ g.minUpper := by
  induction g with
  | single lo hi => exact h
  | cons lo hi rest ih =>
    change lo ≤ hi ∧ rest.bounded at h
    have hr := ih h.2
    have ha := min2_bounds lo rest.minLower
    have hb := min2_bounds hi rest.minUpper
    rcases hb.2.2 with hb | hb <;> simp only [minLower, minUpper] at * <;> grind

theorem Group.attains_min_range (g : Group K) (t : K) (h : g.bounded)
    (hl : g.minLower ≤ t) (hh : t ≤ g.minUpper) : g.MinAttains t := by
  induction g generalizing t with
  | single lo hi => exact .single hl hh
  | cons lo hi rest ih =>
    simp only [minLower, minUpper] at hl hh
    obtain ⟨x, y, hxl, hxh, hyl, hyh, hxy⟩ :=
      min2_range_complete lo hi rest.minLower rest.minUpper t h.1 (rest.minLower_le_minUpper h.2) hl hh
    rw [← hxy]
    exact .cons hxl hxh (ih y h.2 hyl hyh)

theorem Group.attains_bounds {g : Group K} {t : K} (h : g.Attains t) :
    g.lower ≤ t ∧ t ≤ g.upper := by
  induction h with
  | single hl hh => exact ⟨hl, hh⟩
  | @cons lo hi x y rest hl hh ht ih =>
    have ha := max2_bounds lo rest.lower
    have hb := max2_bounds hi rest.upper
    have hc := max2_bounds x y
    simp only [lower, upper]
    constructor
    · rcases ha.2.2 with h | h <;> grind
    · rcases hc.2.2 with h | h <;> grind

theorem Group.attains_min_bounds {g : Group K} {t : K} (h : g.MinAttains t) :
    g.minLower ≤ t ∧ t ≤ g.minUpper := by
  induction h with
  | single hl hh => exact ⟨hl, hh⟩
  | @cons lo hi x y rest hl hh ht ih =>
    have ha := min2_bounds lo rest.minLower
    have hb := min2_bounds hi rest.minUpper
    have hc := min2_bounds x y
    simp only [minLower, minUpper]
    constructor
    · rcases hc.2.2 with h | h <;> grind
    · rcases hb.2.2 with h | h <;> grind

noncomputable def evaluate (x : Component K → K) : List (Component K) → K
  | [] => 0
  | c :: rest => c.coefficient * x c + evaluate x rest

def permitted (cs : List (Component K)) (x : Component K → K) : Prop :=
  ∀ c ∈ cs, c.low ≤ x c ∧ x c ≤ c.high

theorem evaluate_bounds (cs : List (Component K)) (x : Component K → K) (h : permitted cs x) :
    lowerSum cs ≤ evaluate x cs ∧ evaluate x cs ≤ upperSum cs := by
  induction cs with
  | nil => simp [lowerSum, upperSum, evaluate]
  | cons c cs ih =>
    have hc := c.contribution_bounds (x c) (h c (List.mem_cons_self ..))
    have ht := ih (fun d hd => h d (List.mem_cons_of_mem _ hd))
    simp only [lowerSum, upperSum, evaluate]
    constructor <;> grind

theorem evaluate_point (cs : List (Component K)) (a : K) :
    evaluate (fun c => c.point a) cs = pointSum a cs := by
  induction cs with
  | nil => rfl
  | cons c cs ih => simp only [evaluate, pointSum, ih]

theorem point_permitted (cs : List (Component K)) (a : K)
    (h : ∀ c ∈ cs, c.low ≤ c.high) (ha : 0 ≤ a) (ha1 : a ≤ 1) :
    permitted cs (fun c => c.point a) := by
  intro c hc
  exact c.point_bounds a (h c hc) ha ha1

def rangeAccepts (r : Relation) (lo hi constant : K) : Prop :=
  match r with
  | .eq => lo + constant ≤ 0 ∧ 0 ≤ hi + constant
  | .le => lo + constant ≤ 0
  | .ge => 0 ≤ hi + constant

def relationHolds (r : Relation) (value : K) : Prop :=
  match r with
  | .eq => value = 0
  | .le => value ≤ 0
  | .ge => 0 ≤ value

/-- Correctness of the closed-range decision for a finite list of independent components. -/
theorem range_decision_iff (cs : List (Component K)) (constant : K) (r : Relation)
    (h : ∀ c ∈ cs, c.low ≤ c.high) :
    rangeAccepts r (lowerSum cs) (upperSum cs) constant ↔
      ∃ x : Component K → K, permitted cs x ∧ relationHolds r (evaluate x cs + constant) := by
  constructor
  · intro ha
    have hr := lowerSum_le_upperSum cs h
    cases r with
    | eq =>
      simp only [rangeAccepts] at ha
      obtain ⟨a, h0, h1, hp⟩ := sum_range_complete cs (-constant) (by grind) (by grind)
      refine ⟨fun c => c.point a, point_permitted cs a h h0 h1, ?_⟩
      simp only [relationHolds, evaluate_point]
      grind
    | le =>
      refine ⟨fun c => c.point 0, point_permitted cs 0 h (by grind) (by grind), ?_⟩
      simp only [rangeAccepts] at ha
      simp only [relationHolds, evaluate_point, pointSum_affine]
      grind
    | ge =>
      refine ⟨fun c => c.point 1, point_permitted cs 1 h (by grind) (by grind), ?_⟩
      simp only [rangeAccepts] at ha
      simp only [relationHolds, evaluate_point, pointSum_affine]
      grind
  · rintro ⟨x, hx, hr⟩
    have hb := evaluate_bounds cs x hx
    cases r <;> simp only [rangeAccepts, relationHolds] at * <;> grind

/-- Interpolation preserves a singleton exactly, including when it represents an integer. -/
theorem Component.point_singleton (c : Component K) (a : K) (h : c.low = c.high) :
    c.point a = c.low := by
  classical
  unfold point
  split <;> grind

theorem Group.attains_iff (g : Group K) (t : K) (h : g.bounded) :
    g.Attains t ↔ g.lower ≤ t ∧ t ≤ g.upper :=
  ⟨Group.attains_bounds, fun ht => g.attains_range t h ht.1 ht.2⟩

theorem Group.attains_min_iff (g : Group K) (t : K) (h : g.bounded) :
    g.MinAttains t ↔ g.minLower ≤ t ∧ t ≤ g.minUpper :=
  ⟨Group.attains_min_bounds, fun ht => g.attains_min_range t h ht.1 ht.2⟩

/-- Combining repeated indices with `addTerm` preserves the equation's value. -/
def normalizeTerms (terms : List (Nat × Rat)) : List (Nat × Rat) :=
  terms.foldr (fun (i, a) rest => addTerm i a rest) []

theorem total_normalizeTerms (x : Nat → K) (terms : List (Nat × Rat)) :
    total x (normalizeTerms terms) = total x terms := by
  unfold normalizeTerms
  induction terms with
  | nil => rfl
  | cons term terms ih =>
    obtain ⟨i, a⟩ := term
    simp only [List.foldr_cons, total_addTerm, total, ih]

/-- Maximum of a nonempty list, parameterized by its first value. -/
noncomputable def maxList (first : K) (rest : List K) : K :=
  rest.foldr max2 first

theorem maxList_spec (first : K) (rest : List K) :
    maxList first rest ∈ first :: rest ∧ ∀ a ∈ first :: rest, a ≤ maxList first rest := by
  induction rest with
  | nil => simp [maxList]
  | cons a rest ih =>
    simp only [maxList, List.foldr_cons] at *
    have hm := max2_bounds a (List.foldr max2 first rest)
    simp only [List.mem_cons] at *
    constructor
    · rcases hm.2.2 with he | he
      · exact Or.inr (Or.inl he)
      · rw [he]
        rcases ih.1 with hf | hr
        · exact Or.inl hf
        · exact Or.inr (Or.inr hr)
    · intro b hb
      rcases hb with hb | hb | hb
      · have := ih.2 b (Or.inl hb); grind
      · subst b; exact hm.1
      · have := ih.2 b (Or.inr hb); grind

/-- Clamping each member realizes any target in the maximum's endpoint interval. -/
theorem max_clamp_attained (l u : Nat → K) (i : Nat) (rest : List Nat) (t : K)
    (bounds : ∀ j ∈ i :: rest, l j ≤ u j)
    (hl : maxList (l i) (rest.map l) ≤ t)
    (hu : t ≤ maxList (u i) (rest.map u)) :
    (∀ j ∈ i :: rest, l j ≤ clamp (l j) (u j) t ∧ clamp (l j) (u j) t ≤ u j) ∧
    (Extreme.mk true (i :: rest)).IsAttained (fun j => clamp (l j) (u j) t) t := by
  have lows := maxList_spec (l i) (rest.map l)
  have highs := maxList_spec (u i) (rest.map u)
  have low_each : ∀ j ∈ i :: rest, l j ≤ t := by
    intro j hj
    have hj' : l j ∈ l i :: rest.map l := by
      rw [← List.map_cons]
      exact List.mem_map_of_mem hj
    have := lows.2 (l j) hj'
    grind
  have high_witness : ∃ j ∈ i :: rest, t ≤ u j := by
    have hmem : maxList (u i) (rest.map u) ∈ (i :: rest).map u := by
      simpa only [List.map_cons] using highs.1
    obtain ⟨j, hj, he⟩ := List.mem_map.1 hmem
    exact ⟨j, hj, he ▸ hu⟩
  refine ⟨fun j hj => clamp_bounds (l j) (u j) t (bounds j hj), ?_⟩
  obtain ⟨j, hj, ht⟩ := high_witness
  refine ⟨⟨j, hj, ?_⟩, ?_⟩
  · have ha := clamp_above (l j) (u j) t ht
    have hb := clamp_below (l j) (u j) t (low_each j hj)
    grind
  · intro j hj
    exact clamp_below (l j) (u j) t (low_each j hj)

noncomputable def minList (first : K) (rest : List K) : K :=
  rest.foldr min2 first

theorem minList_spec (first : K) (rest : List K) :
    minList first rest ∈ first :: rest ∧ ∀ a ∈ first :: rest, minList first rest ≤ a := by
  induction rest with
  | nil => simp [minList]
  | cons a rest ih =>
    simp only [minList, List.foldr_cons] at *
    have hm := min2_bounds a (List.foldr min2 first rest)
    simp only [List.mem_cons] at *
    constructor
    · rcases hm.2.2 with he | he
      · exact Or.inr (Or.inl he)
      · rw [he]
        rcases ih.1 with hf | hr
        · exact Or.inl hf
        · exact Or.inr (Or.inr hr)
    · intro b hb
      rcases hb with hb | hb | hb
      · have := ih.2 b (Or.inl hb); grind
      · subst b; exact hm.1
      · have := ih.2 b (Or.inr hb); grind

theorem min_clamp_attained (l u : Nat → K) (i : Nat) (rest : List Nat) (t : K)
    (bounds : ∀ j ∈ i :: rest, l j ≤ u j)
    (hl : minList (l i) (rest.map l) ≤ t)
    (hu : t ≤ minList (u i) (rest.map u)) :
    (∀ j ∈ i :: rest, l j ≤ clamp (l j) (u j) t ∧ clamp (l j) (u j) t ≤ u j) ∧
    (Extreme.mk false (i :: rest)).IsAttained (fun j => clamp (l j) (u j) t) t := by
  have lows := minList_spec (l i) (rest.map l)
  have highs := minList_spec (u i) (rest.map u)
  have high_each : ∀ j ∈ i :: rest, t ≤ u j := by
    intro j hj
    have hj' : u j ∈ u i :: rest.map u := by
      rw [← List.map_cons]
      exact List.mem_map_of_mem hj
    have := highs.2 (u j) hj'
    grind
  have low_witness : ∃ j ∈ i :: rest, l j ≤ t := by
    have hmem : minList (l i) (rest.map l) ∈ (i :: rest).map l := by
      simpa only [List.map_cons] using lows.1
    obtain ⟨j, hj, he⟩ := List.mem_map.1 hmem
    exact ⟨j, hj, he ▸ hl⟩
  refine ⟨fun j hj => clamp_bounds (l j) (u j) t (bounds j hj), ?_⟩
  obtain ⟨j, hj, ht⟩ := low_witness
  refine ⟨⟨j, hj, ?_⟩, ?_⟩
  · have ha := clamp_below (l j) (u j) t ht
    have hb := clamp_above (l j) (u j) t (high_each j hj)
    grind
  · intro j hj
    exact clamp_above (l j) (u j) t (high_each j hj)

theorem max_attained_bounds (l u x : Nat → K) (i : Nat) (rest : List Nat) (t : K)
    (bounds : ∀ j ∈ i :: rest, l j ≤ x j ∧ x j ≤ u j)
    (ht : (Extreme.mk true (i :: rest)).IsAttained x t) :
    maxList (l i) (rest.map l) ≤ t ∧ t ≤ maxList (u i) (rest.map u) := by
  have lows := maxList_spec (l i) (rest.map l)
  have highs := maxList_spec (u i) (rest.map u)
  have hmem : maxList (l i) (rest.map l) ∈ (i :: rest).map l := by
    simpa only [List.map_cons] using lows.1
  obtain ⟨j, hj, he⟩ := List.mem_map.1 hmem
  obtain ⟨⟨k, hk, htk⟩, htmax⟩ := ht
  have hku : u k ≤ maxList (u i) (rest.map u) := highs.2 _ (by
    rw [← List.map_cons]; exact List.mem_map_of_mem hk)
  have hjx := (bounds j hj).1
  have hxt := htmax j hj
  have hkx := (bounds k hk).2
  constructor <;> grind

theorem min_attained_bounds (l u x : Nat → K) (i : Nat) (rest : List Nat) (t : K)
    (bounds : ∀ j ∈ i :: rest, l j ≤ x j ∧ x j ≤ u j)
    (ht : (Extreme.mk false (i :: rest)).IsAttained x t) :
    minList (l i) (rest.map l) ≤ t ∧ t ≤ minList (u i) (rest.map u) := by
  have lows := minList_spec (l i) (rest.map l)
  have highs := minList_spec (u i) (rest.map u)
  have hmem : minList (u i) (rest.map u) ∈ (i :: rest).map u := by
    simpa only [List.map_cons] using highs.1
  obtain ⟨j, hj, he⟩ := List.mem_map.1 hmem
  obtain ⟨⟨k, hk, htk⟩, htmin⟩ := ht
  have hkl : minList (l i) (rest.map l) ≤ l k := lows.2 _ (by
    rw [← List.map_cons]; exact List.mem_map_of_mem hk)
  have hjx := (bounds j hj).2
  have hxt := htmin j hj
  have hkx := (bounds k hk).1
  constructor <;> grind

/-- Replace the values in each disjoint group by their clamp at that group's target. -/
noncomputable def assignGroups (groups : List Nat) (members : Nat → List Nat)
    (l u : Nat → K) (target base : Nat → K) (i : Nat) : K := by
  classical
  exact if h : ∃ j ∈ groups, i ∈ members j then
    clamp (l i) (u i) (target (Classical.choose h))
  else base i

def groupsDisjoint (groups : List Nat) (members : Nat → List Nat) : Prop :=
  ∀ j ∈ groups, ∀ k ∈ groups, ∀ i, i ∈ members j → i ∈ members k → j = k

theorem assignGroups_member (groups : List Nat) (members : Nat → List Nat)
    (l u target base : Nat → K) (hd : groupsDisjoint groups members)
    (j : Nat) (hj : j ∈ groups) (i : Nat) (hi : i ∈ members j) :
    assignGroups groups members l u target base i = clamp (l i) (u i) (target j) := by
  classical
  have hex : ∃ k ∈ groups, i ∈ members k := ⟨j, hj, hi⟩
  unfold assignGroups
  rw [dite_eq_left hex]
  have hs := Classical.choose_spec hex
  have heq : Classical.choose hex = j := hd _ hs.1 j hj i hs.2 hi
  rw [heq]

theorem assignGroups_outside (groups : List Nat) (members : Nat → List Nat)
    (l u target base : Nat → K) (i : Nat)
    (h : ∀ j ∈ groups, i ∉ members j) : assignGroups groups members l u target base i = base i := by
  classical
  unfold assignGroups
  rw [dite_eq_right (by simpa using h)]

noncomputable def extremeEndpoint (m : Extreme) (v : Nat → K) : K :=
  match m.members with
  | [] => 0
  | i :: rest => if m.isMax then maxList (v i) (rest.map v) else minList (v i) (rest.map v)

theorem extreme_clamp_attained (m : Extreme) (l u : Nat → K) (t : K)
    (hne : m.members ≠ []) (bounds : ∀ i ∈ m.members, l i ≤ u i)
    (hl : extremeEndpoint m l ≤ t) (hu : t ≤ extremeEndpoint m u) :
    (∀ i ∈ m.members, l i ≤ clamp (l i) (u i) t ∧ clamp (l i) (u i) t ≤ u i) ∧
      m.IsAttained (fun i => clamp (l i) (u i) t) t := by
  cases m with
  | mk isMax members =>
    cases members with
    | nil => contradiction
    | cons i rest =>
      cases isMax with
      | false => exact min_clamp_attained l u i rest t bounds hl hu
      | true => exact max_clamp_attained l u i rest t bounds hl hu

theorem Extreme.attained_congr (m : Extreme) (x y : Nat → K) (t : K)
    (heq : ∀ i ∈ m.members, x i = y i) (h : m.IsAttained x t) : m.IsAttained y t := by
  obtain ⟨⟨i, hi, ht⟩, hs⟩ := h
  refine ⟨⟨i, hi, ?_⟩, ?_⟩
  · rw [← heq i hi]; exact ht
  · intro i hi
    rw [← heq i hi]
    exact hs i hi

theorem assignGroups_attains (groups : List Nat) (members : Nat → List Nat)
    (l u target base : Nat → K) (hd : groupsDisjoint groups members)
    (j : Nat) (hj : j ∈ groups) (m : Extreme) (hm : members j = m.members)
    (hne : m.members ≠ []) (bounds : ∀ i ∈ m.members, l i ≤ u i)
    (hl : extremeEndpoint m l ≤ target j) (hu : target j ≤ extremeEndpoint m u) :
    m.IsAttained (assignGroups groups members l u target base) (target j) := by
  have ht := (extreme_clamp_attained m l u (target j) hne bounds hl hu).2
  apply Extreme.attained_congr m _ _ _ ?_ ht
  intro i hi
  symm
  exact assignGroups_member groups members l u target base hd j hj i (hm ▸ hi)

theorem clamp_singleton (a t : K) : clamp a a t = a := by
  have h := clamp_bounds a a t (Std.le_refl _)
  grind

/-- Concrete normalized equation terms become independent components identified by kind and index. -/
def valueComponent (l u : Nat → K) (term : Nat × Rat) : Component K :=
  ⟨(false, term.1), cast term.2, l term.1, u term.1⟩

noncomputable def extremeComponent (l u : Nat → K) (ms : Nat → Extreme) (term : Nat × Rat) : Component K :=
  ⟨(true, term.1), cast term.2, extremeEndpoint (ms term.1) l, extremeEndpoint (ms term.1) u⟩

noncomputable def equationComponents (q : Equation) (ms : Nat → Extreme) (l u : Nat → K) : List (Component K) :=
  q.values.map (valueComponent l u) ++ q.extremes.map (extremeComponent l u ms)

def componentReading (x e : Nat → K) (c : Component K) : K :=
  if c.key.1 then e c.key.2 else x c.key.2

theorem evaluate_valueTerms (terms : List (Nat × Rat)) (l u x e : Nat → K) :
    evaluate (componentReading x e) (terms.map (valueComponent l u)) = total x terms := by
  induction terms with
  | nil => rfl
  | cons term rest ih =>
    obtain ⟨i, a⟩ := term
    simp only [List.map_cons, evaluate, valueComponent, componentReading, Bool.false_eq_true, ↓reduceIte, total, ih]

theorem evaluate_extremeTerms (terms : List (Nat × Rat)) (l u x e : Nat → K) (ms : Nat → Extreme) :
    evaluate (componentReading x e) (terms.map (extremeComponent l u ms)) = total e terms := by
  induction terms with
  | nil => rfl
  | cons term rest ih =>
    obtain ⟨i, a⟩ := term
    simp only [List.map_cons, evaluate, extremeComponent, componentReading, ↓reduceIte, total, ih]

theorem evaluate_append (x : Component K → K) (a b : List (Component K)) :
    evaluate x (a ++ b) = evaluate x a + evaluate x b := by
  induction a with
  | nil => simp [evaluate]; grind
  | cons c a ih => simp only [List.cons_append, evaluate, ih]; grind

theorem equationComponents_evaluate (q : Equation) (ms : Nat → Extreme) (l u x e : Nat → K) :
    evaluate (componentReading x e) (equationComponents q ms l u) = total x q.values + total e q.extremes := by
  simp only [equationComponents, evaluate_append, evaluate_valueTerms, evaluate_extremeTerms]

theorem extreme_attained_bounds (m : Extreme) (l u x : Nat → K) (t : K)
    (hne : m.members ≠ []) (bounds : ∀ i ∈ m.members, l i ≤ x i ∧ x i ≤ u i)
    (ht : m.IsAttained x t) : extremeEndpoint m l ≤ t ∧ t ≤ extremeEndpoint m u := by
  cases m with
  | mk isMax members =>
    cases members with
    | nil => contradiction
    | cons i rest =>
      cases isMax with
      | false => exact min_attained_bounds l u x i rest t bounds ht
      | true => exact max_attained_bounds l u x i rest t bounds ht

/-- Structural hypotheses on the concrete problem; they never assume a solution or a complete range. -/
structure Conditions (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K) : Prop where
  oneEquation : p.equations = [q]
  valueLimits : ∀ i v, p.values[i]? = some v →
    ∃ lo hi : Rat, v.low = some lo ∧ v.high = some hi ∧ l i = cast lo ∧ u i = cast hi ∧
      l i ≤ u i ∧ (v.whole = true → ∃ n : Int, l i = (n : K) ∧ l i = u i)
  extremeLookup : ∀ j, j < p.extremes.length → p.extremes[j]? = some (ms j)
  extremeNonempty : ∀ j, j < p.extremes.length → (ms j).members ≠ []
  extremeValid : ∀ j, j < p.extremes.length → ∀ i ∈ (ms j).members, i < p.values.length
  valuesValid : ∀ term ∈ q.values, term.1 < p.values.length
  extremesValid : ∀ term ∈ q.extremes, term.1 < p.extremes.length
  valuesUnique : (q.values.map Prod.fst).Nodup
  extremesUnique : (q.extremes.map Prod.fst).Nodup
  disjoint : groupsDisjoint (List.range p.extremes.length) (fun j => (ms j).members)
  directDisjoint : ∀ term ∈ q.values, ∀ j, j < p.extremes.length → term.1 ∉ (ms j).members

theorem allowed_bounds (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u x : Nat → K)
    (hc : Conditions p q ms l u) (hv : ∀ (i : Nat) (v : Value), p.values[i]? = some v → v.Allows (x i))
    (i : Nat) (hi : i < p.values.length) : l i ≤ x i ∧ x i ≤ u i := by
  have hs : p.values[i]? = some p.values[i] := List.getElem?_eq_getElem hi
  obtain ⟨lo, hi', hlo, hhi, hl, hu, _, _⟩ := hc.valueLimits i p.values[i] hs
  have ha := hv i p.values[i] hs
  rw [hl, hu]
  exact ⟨ha.1 lo hlo, ha.2.1 hi' hhi⟩

theorem fits_component_permitted (p : Problem) (q : Equation) (ms : Nat → Extreme)
    (l u x e : Nat → K) (hc : Conditions p q ms l u)
    (hv : ∀ (i : Nat) (v : Value), p.values[i]? = some v → v.Allows (x i))
    (he : ∀ (j : Nat) (m : Extreme), p.extremes[j]? = some m → m.IsAttained x (e j)) :
    permitted (equationComponents q ms l u) (componentReading x e) := by
  intro c hmem
  simp only [equationComponents, List.mem_append, List.mem_map] at hmem
  rcases hmem with ⟨term, ht, rfl⟩ | ⟨term, ht, rfl⟩
  · obtain ⟨i, a⟩ := term
    simpa [valueComponent, componentReading] using allowed_bounds p q ms l u x hc hv i (hc.valuesValid _ ht)
  · obtain ⟨j, a⟩ := term
    have hj := hc.extremesValid _ ht
    have hb : ∀ i ∈ (ms j).members, l i ≤ x i ∧ x i ≤ u i :=
      fun i hi => allowed_bounds p q ms l u x hc hv i (hc.extremeValid j hj i hi)
    have ha := extreme_attained_bounds (ms j) l u x (e j) (hc.extremeNonempty j hj) hb
      (he j (ms j) (hc.extremeLookup j hj))
    simpa [extremeComponent, componentReading] using ha

theorem fits_implies_range (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (hf : Fits K p) :
    rangeAccepts q.relation (lowerSum (equationComponents q ms l u))
      (upperSum (equationComponents q ms l u)) (cast q.constant) := by
  obtain ⟨x, e, hv, he, hq⟩ := hf
  have hp := fits_component_permitted p q ms l u x e hc hv he
  have hb := evaluate_bounds (equationComponents q ms l u) (componentReading x e) hp
  rw [equationComponents_evaluate] at hb
  have holds := hq q (by rw [hc.oneEquation]; simp)
  simp only [Equation.Holds] at holds
  cases hr : q.relation <;> simp only [rangeAccepts, hr] at * <;> grind

theorem extremeEndpoint_order (m : Extreme) (l u : Nat → K)
    (hne : m.members ≠ []) (h : ∀ i ∈ m.members, l i ≤ u i) :
    extremeEndpoint m l ≤ extremeEndpoint m u := by
  cases m with
  | mk isMax members =>
    cases members with
    | nil => contradiction
    | cons i rest =>
      cases isMax with
      | false =>
        simp only [extremeEndpoint, Bool.false_eq_true, ↓reduceIte]
        have lo := minList_spec (l i) (rest.map l)
        have hi := minList_spec (u i) (rest.map u)
        have hm : minList (u i) (rest.map u) ∈ (i :: rest).map u := by
          simpa only [List.map_cons] using hi.1
        obtain ⟨j, hj, he⟩ := List.mem_map.1 hm
        have hl := lo.2 (l j) (by rw [← List.map_cons]; exact List.mem_map_of_mem hj)
        have hjb := h j hj
        grind
      | true =>
        simp only [extremeEndpoint, ↓reduceIte]
        have lo := maxList_spec (l i) (rest.map l)
        have hi := maxList_spec (u i) (rest.map u)
        have hm : maxList (l i) (rest.map l) ∈ (i :: rest).map l := by
          simpa only [List.map_cons] using lo.1
        obtain ⟨j, hj, he⟩ := List.mem_map.1 hm
        have hu := hi.2 (u j) (by rw [← List.map_cons]; exact List.mem_map_of_mem hj)
        have hjb := h j hj
        grind

theorem limits_order (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (i : Nat) (hi : i < p.values.length) : l i ≤ u i := by
  have hs : p.values[i]? = some p.values[i] := List.getElem?_eq_getElem hi
  obtain ⟨_, _, _, _, _, _, h, _⟩ := hc.valueLimits i p.values[i] hs
  exact h

theorem equationComponents_bounded (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) : ∀ c ∈ equationComponents q ms l u, c.low ≤ c.high := by
  intro c hmem
  simp only [equationComponents, List.mem_append, List.mem_map] at hmem
  rcases hmem with ⟨term, ht, rfl⟩ | ⟨term, ht, rfl⟩
  · exact limits_order p q ms l u hc term.1 (hc.valuesValid term ht)
  · have hj := hc.extremesValid term ht
    exact extremeEndpoint_order (ms term.1) l u (hc.extremeNonempty _ hj)
      (fun i hi => limits_order p q ms l u hc i (hc.extremeValid _ hj i hi))

theorem terms_unique (terms : List (Nat × Rat)) (h : (terms.map Prod.fst).Nodup)
    (a b : Nat × Rat) (ha : a ∈ terms) (hb : b ∈ terms) (he : a.1 = b.1) : a = b := by
  induction terms with
  | nil => cases ha
  | cons c terms ih =>
    simp only [List.map_cons, List.nodup_cons] at h
    have ha' := List.mem_cons.1 ha
    have hb' := List.mem_cons.1 hb
    rcases ha' with hae | hat <;> rcases hb' with hbe | hbt
    · exact hae.trans hbe.symm
    · subst a
      have hm : b.1 ∈ terms.map Prod.fst := List.mem_map_of_mem hbt
      rw [← he] at hm
      exact (h.1 hm).elim
    · subst b
      have hm : a.1 ∈ terms.map Prod.fst := List.mem_map_of_mem hat
      rw [he] at hm
      exact (h.1 hm).elim
    · exact ih h.2 hat hbt

theorem components_unique (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) :
    ∀ a ∈ equationComponents q ms l u, ∀ b ∈ equationComponents q ms l u, a.key = b.key → a = b := by
  intro a ha b hb he
  simp only [equationComponents, List.mem_append, List.mem_map] at ha hb
  rcases ha with ⟨ta, hta, rfl⟩ | ⟨ta, hta, rfl⟩ <;>
    rcases hb with ⟨tb, htb, rfl⟩ | ⟨tb, htb, rfl⟩
  · have hk : ta.1 = tb.1 := by simpa [valueComponent] using he
    rw [terms_unique q.values hc.valuesUnique ta tb hta htb hk]
  · simp [valueComponent, extremeComponent] at he
  · simp [valueComponent, extremeComponent] at he
  · have hk : ta.1 = tb.1 := by simpa [extremeComponent] using he
    rw [terms_unique q.extremes hc.extremesUnique ta tb hta htb hk]

noncomputable def lookupComponent (cs : List (Component K)) (w : Component K → K)
    (key : Bool × Nat) (fallback : K) : K := by
  classical
  exact if h : ∃ c ∈ cs, c.key = key then w (Classical.choose h) else fallback

theorem lookupComponent_member (cs : List (Component K)) (w : Component K → K)
    (unique : ∀ a ∈ cs, ∀ b ∈ cs, a.key = b.key → a = b)
    (c : Component K) (hc : c ∈ cs) (fallback : K) :
    lookupComponent cs w c.key fallback = w c := by
  classical
  have h : ∃ d ∈ cs, d.key = c.key := ⟨c, hc, rfl⟩
  unfold lookupComponent
  rw [dite_eq_left h]
  have hs := Classical.choose_spec h
  rw [unique (Classical.choose h) hs.1 c hc hs.2]

theorem valueComponent_bounds (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (c : Component K) (hc : c ∈ equationComponents q ms l u) (i : Nat) (hk : c.key = (false, i)) :
    c.low = l i ∧ c.high = u i := by
  simp only [equationComponents, List.mem_append, List.mem_map] at hc
  rcases hc with ⟨⟨j, a⟩, _, rfl⟩ | ⟨⟨j, a⟩, _, rfl⟩
  · simp only [valueComponent, Prod.mk.injEq, true_and] at hk
    subst j
    exact ⟨rfl, rfl⟩
  · simp [extremeComponent] at hk

theorem extremeComponent_bounds (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (c : Component K) (hc : c ∈ equationComponents q ms l u) (j : Nat) (hk : c.key = (true, j)) :
    c.low = extremeEndpoint (ms j) l ∧ c.high = extremeEndpoint (ms j) u := by
  simp only [equationComponents, List.mem_append, List.mem_map] at hc
  rcases hc with ⟨⟨i, a⟩, _, rfl⟩ | ⟨⟨i, a⟩, _, rfl⟩
  · simp [valueComponent] at hk
  · simp only [extremeComponent, Prod.mk.injEq, true_and] at hk
    subst i
    exact ⟨rfl, rfl⟩

theorem lookup_value_bounds (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (w : Component K → K) (hw : permitted (equationComponents q ms l u) w)
    (i : Nat) (h : l i ≤ u i) :
    l i ≤ lookupComponent (equationComponents q ms l u) w (false, i) (l i) ∧
      lookupComponent (equationComponents q ms l u) w (false, i) (l i) ≤ u i := by
  classical
  unfold lookupComponent
  split
  · next hex =>
    have hs := Classical.choose_spec hex
    have hb := valueComponent_bounds q ms l u (Classical.choose hex) hs.1 i hs.2
    have hp := hw (Classical.choose hex) hs.1
    rw [hb.1, hb.2] at hp
    exact hp
  · exact ⟨Std.le_refl _, h⟩

theorem lookup_extreme_bounds (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (w : Component K → K) (hw : permitted (equationComponents q ms l u) w)
    (j : Nat) (h : extremeEndpoint (ms j) l ≤ extremeEndpoint (ms j) u) :
    extremeEndpoint (ms j) l ≤ lookupComponent (equationComponents q ms l u) w (true, j) (extremeEndpoint (ms j) l) ∧
      lookupComponent (equationComponents q ms l u) w (true, j) (extremeEndpoint (ms j) l) ≤ extremeEndpoint (ms j) u := by
  classical
  unfold lookupComponent
  split
  · next hex =>
    have hs := Classical.choose_spec hex
    have hb := extremeComponent_bounds q ms l u (Classical.choose hex) hs.1 j hs.2
    have hp := hw (Classical.choose hex) hs.1
    rw [hb.1, hb.2] at hp
    exact hp
  · exact ⟨Std.le_refl _, h⟩

noncomputable def witnessBase (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (w : Component K → K) (i : Nat) : K :=
  lookupComponent (equationComponents q ms l u) w (false, i) (l i)

noncomputable def witnessExtreme (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (w : Component K → K) (j : Nat) : K :=
  lookupComponent (equationComponents q ms l u) w (true, j) (extremeEndpoint (ms j) l)

noncomputable def witnessValues (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (w : Component K → K) : Nat → K :=
  assignGroups (List.range p.extremes.length) (fun j => (ms j).members) l u
    (witnessExtreme q ms l u w) (witnessBase q ms l u w)

theorem witnessValue_bounds (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (w : Component K → K)
    (hw : permitted (equationComponents q ms l u) w) (i : Nat) (hi : i < p.values.length) :
    l i ≤ witnessValues p q ms l u w i ∧ witnessValues p q ms l u w i ≤ u i := by
  classical
  have hb := limits_order p q ms l u hc i hi
  unfold witnessValues assignGroups
  split
  · exact clamp_bounds _ _ _ hb
  · exact lookup_value_bounds q ms l u w hw i hb

theorem witnessValues_allow (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (w : Component K → K)
    (hw : permitted (equationComponents q ms l u) w) :
    ∀ (i : Nat) (v : Value), p.values[i]? = some v → v.Allows (witnessValues p q ms l u w i) := by
  intro i v hv
  have hi := (List.getElem?_eq_some_iff.1 hv).1
  have hb := witnessValue_bounds p q ms l u hc w hw i hi
  obtain ⟨lo, hi', hlo, hhi, hl, hu, _, whole⟩ := hc.valueLimits i v hv
  refine ⟨?_, ?_, ?_⟩
  · intro n hn
    have : n = lo := by rw [hlo] at hn; exact Option.some.inj hn.symm
    subst n
    rw [← hl]
    exact hb.1
  · intro n hn
    have : n = hi' := by rw [hhi] at hn; exact Option.some.inj hn.symm
    subst n
    rw [← hu]
    exact hb.2
  · intro hvwhole
    obtain ⟨n, hn, hsingle⟩ := whole hvwhole
    refine ⟨n, ?_⟩
    have hx : witnessValues p q ms l u w i = l i := by grind
    exact hx.trans hn

theorem witnessExtreme_attained (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (w : Component K → K)
    (hw : permitted (equationComponents q ms l u) w) :
    ∀ (j : Nat) (m : Extreme), p.extremes[j]? = some m → m.IsAttained (witnessValues p q ms l u w) (witnessExtreme q ms l u w j) := by
  intro j m hm
  have hj := (List.getElem?_eq_some_iff.1 hm).1
  have hmeq : m = ms j := Option.some.inj (hm.symm.trans (hc.extremeLookup j hj))
  subst m
  have hb : ∀ i ∈ (ms j).members, l i ≤ u i :=
    fun i hi => limits_order p q ms l u hc i (hc.extremeValid j hj i hi)
  have he := extremeEndpoint_order (ms j) l u (hc.extremeNonempty j hj) hb
  have ht := lookup_extreme_bounds q ms l u w hw j he
  apply assignGroups_attains (List.range p.extremes.length) (fun j => (ms j).members) l u
    (witnessExtreme q ms l u w) (witnessBase q ms l u w) hc.disjoint j (List.mem_range.2 hj)
    (ms j) rfl (hc.extremeNonempty j hj) hb ht.1 ht.2

theorem witnessComponent_agrees (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (w : Component K → K) (c : Component K)
    (hm : c ∈ equationComponents q ms l u) :
    componentReading (witnessValues p q ms l u w) (witnessExtreme q ms l u w) c = w c := by
  have hmember := hm
  simp only [equationComponents, List.mem_append, List.mem_map] at hm
  rcases hm with ⟨⟨i, a⟩, hi, rfl⟩ | ⟨⟨j, a⟩, hj, rfl⟩
  · have hout : ∀ j ∈ List.range p.extremes.length, i ∉ (ms j).members := by
      intro j hj
      exact hc.directDisjoint (i, a) hi j (List.mem_range.1 hj)
    have hv := assignGroups_outside (List.range p.extremes.length) (fun j => (ms j).members)
      l u (witnessExtreme q ms l u w) (witnessBase q ms l u w) i hout
    have hl := lookupComponent_member (equationComponents q ms l u) w (components_unique p q ms l u hc)
      (valueComponent l u (i, a)) hmember (l i)
    simp only [valueComponent, componentReading, Bool.false_eq_true, ↓reduceIte] at *
    change witnessValues p q ms l u w i = _
    exact hv.trans hl
  · have hl := lookupComponent_member (equationComponents q ms l u) w (components_unique p q ms l u hc)
      (extremeComponent l u ms (j, a)) hmember (extremeEndpoint (ms j) l)
    simpa [componentReading, extremeComponent, witnessExtreme] using hl

theorem evaluate_congr (cs : List (Component K)) (x y : Component K → K)
    (h : ∀ c ∈ cs, x c = y c) : evaluate x cs = evaluate y cs := by
  induction cs with
  | nil => rfl
  | cons c cs ih =>
    simp only [evaluate, h c (List.mem_cons_self ..), ih (fun d hd => h d (List.mem_cons_of_mem _ hd))]

theorem range_implies_fits (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u)
    (hr : rangeAccepts q.relation (lowerSum (equationComponents q ms l u))
      (upperSum (equationComponents q ms l u)) (cast q.constant)) : Fits K p := by
  obtain ⟨w, hw, heq⟩ := (range_decision_iff (equationComponents q ms l u) (cast q.constant) q.relation
    (equationComponents_bounded p q ms l u hc)).1 hr
  refine ⟨witnessValues p q ms l u w, witnessExtreme q ms l u w,
    witnessValues_allow p q ms l u hc w hw, witnessExtreme_attained p q ms l u hc w hw, ?_⟩
  intro q' hq'
  rw [hc.oneEquation] at hq'
  have hq' : q' = q := by simpa using hq'
  subst q'
  have hsame := evaluate_congr (equationComponents q ms l u)
    (componentReading (witnessValues p q ms l u w) (witnessExtreme q ms l u w)) w
    (witnessComponent_agrees p q ms l u hc w)
  rw [equationComponents_evaluate] at hsame
  simp only [Equation.Holds]
  cases hrel : q.relation <;> simp only [relationHolds, hrel] at heq <;> grind

/-- The normalized closed-form range decision is equivalent to `Fits` under the structural conditions. -/
theorem range_iff_fits (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) :
    rangeAccepts q.relation (lowerSum (equationComponents q ms l u))
      (upperSum (equationComponents q ms l u)) (cast q.constant) ↔ Fits K p :=
  ⟨range_implies_fits p q ms l u hc, fits_implies_range p q ms l u hc⟩

/-- Every point in the concrete normalized expression's range is attained by allowed values and actual extrema. -/
theorem concrete_range_attained (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions p q ms l u) (t : K)
    (hl : lowerSum (equationComponents q ms l u) ≤ t)
    (hu : t ≤ upperSum (equationComponents q ms l u)) :
    ∃ x e : Nat → K,
      (∀ (i : Nat) (v : Value), p.values[i]? = some v → v.Allows (x i)) ∧
      (∀ (j : Nat) (m : Extreme), p.extremes[j]? = some m → m.IsAttained x (e j)) ∧
      total x q.values + total e q.extremes = t := by
  obtain ⟨a, ha, ha1, hat⟩ := sum_range_complete (equationComponents q ms l u) t hl hu
  let w : Component K → K := fun c => c.point a
  have hw : permitted (equationComponents q ms l u) w :=
    point_permitted _ a (equationComponents_bounded p q ms l u hc) ha ha1
  refine ⟨witnessValues p q ms l u w, witnessExtreme q ms l u w,
    witnessValues_allow p q ms l u hc w hw, witnessExtreme_attained p q ms l u hc w hw, ?_⟩
  have hs := evaluate_congr (equationComponents q ms l u)
    (componentReading (witnessValues p q ms l u w) (witnessExtreme q ms l u w)) w
    (witnessComponent_agrees p q ms l u hc w)
  rw [equationComponents_evaluate] at hs
  rw [hs]
  exact (evaluate_point _ a).trans hat

/-- Normalize both kinds of terms by their own identities. -/
def normalizeEquation (q : Equation) : Equation :=
  { q with values := normalizeTerms q.values, extremes := normalizeTerms q.extremes }

def normalizeProblem (p : Problem) : Problem :=
  { p with equations := p.equations.map normalizeEquation }

theorem normalizeEquation_holds (q : Equation) (x e : Nat → K) :
    (normalizeEquation q).Holds x e ↔ q.Holds x e := by
  simp only [Equation.Holds, normalizeEquation, total_normalizeTerms]

theorem normalizeProblem_fits (p : Problem) : Fits K (normalizeProblem p) ↔ Fits K p := by
  constructor
  · rintro ⟨x, e, hv, he, hq⟩
    refine ⟨x, e, hv, he, ?_⟩
    intro q hmem
    apply (normalizeEquation_holds q x e).1
    apply hq (normalizeEquation q)
    exact List.mem_map_of_mem hmem
  · rintro ⟨x, e, hv, he, hq⟩
    refine ⟨x, e, hv, he, ?_⟩
    intro q hmem
    simp only [normalizeProblem, List.mem_map] at hmem
    obtain ⟨original, ho, rfl⟩ := hmem
    exact (normalizeEquation_holds original x e).2 (hq original ho)

/-- Normalizing the original problem preserves the decision and its meaning. -/
theorem normalized_range_iff_fits (p : Problem) (q : Equation) (ms : Nat → Extreme) (l u : Nat → K)
    (hc : Conditions (normalizeProblem p) q ms l u) :
    rangeAccepts q.relation (lowerSum (equationComponents q ms l u))
      (upperSum (equationComponents q ms l u)) (cast q.constant) ↔ Fits K p :=
  (range_iff_fits (normalizeProblem p) q ms l u hc).trans (normalizeProblem_fits p)

theorem addTerm_index (i : Nat) (a : Rat) (s : List (Nat × Rat)) (t : Nat × Rat)
    (h : t ∈ addTerm i a s) : t.1 = i ∨ ∃ old ∈ s, t.1 = old.1 := by
  induction s with
  | nil => simp [addTerm] at h; subst t; exact Or.inl rfl
  | cons head rest ih =>
    obtain ⟨j, b⟩ := head
    simp only [addTerm] at h
    split at h
    · simp only [List.mem_cons] at h
      rcases h with rfl | rfl | h
      · exact Or.inl rfl
      · exact Or.inr ⟨(j, b), List.mem_cons_self, rfl⟩
      · exact Or.inr ⟨t, List.mem_cons_of_mem _ h, rfl⟩
    · split at h
      · next heq =>
        simp only [List.mem_cons] at h
        rcases h with rfl | h
        · exact Or.inl heq.symm
        · exact Or.inr ⟨t, List.mem_cons_of_mem _ h, rfl⟩
      · simp only [List.mem_cons] at h
        rcases h with rfl | h
        · exact Or.inr ⟨(j, b), List.mem_cons_self, rfl⟩
        · rcases ih h with ht | ⟨old, hold, he⟩
          · exact Or.inl ht
          · exact Or.inr ⟨old, List.mem_cons_of_mem _ hold, he⟩

theorem addTerm_sorted (i : Nat) (a : Rat) (s : List (Nat × Rat))
    (h : s.Pairwise (fun x y => x.1 < y.1)) :
    (addTerm i a s).Pairwise (fun x y => x.1 < y.1) := by
  induction s with
  | nil => simp [addTerm]
  | cons head rest ih =>
    obtain ⟨j, b⟩ := head
    have hs := List.pairwise_cons.1 h
    simp only [addTerm]
    split
    · next hij =>
      apply List.pairwise_cons.2
      refine ⟨?_, h⟩
      intro t ht
      rcases List.mem_cons.1 ht with rfl | ht
      · exact hij
      · have hjt := hs.1 t ht
        exact Nat.lt_trans hij hjt
    · next hn =>
      split
      · next heq =>
        apply List.pairwise_cons.2
        exact ⟨hs.1, hs.2⟩
      · next hne =>
        apply List.pairwise_cons.2
        refine ⟨?_, ih hs.2⟩
        intro t ht
        rcases addTerm_index i a rest t ht with ht | ⟨old, hold, he⟩
        · have : j < i := by omega
          simpa [ht] using this
        · have hjold := hs.1 old hold
          simpa [he] using hjold

theorem normalizeTerms_unique (terms : List (Nat × Rat)) : (normalizeTerms terms |>.map Prod.fst).Nodup := by
  have hs : (normalizeTerms terms).Pairwise (fun x y => x.1 < y.1) := by
    unfold normalizeTerms
    induction terms with
    | nil => simp
    | cons term terms ih =>
      obtain ⟨i, a⟩ := term
      simp only [List.foldr_cons]
      exact addTerm_sorted i a _ ih
  rw [List.nodup_iff_pairwise_ne, List.pairwise_map]
  exact hs.imp (fun h => Nat.ne_of_lt h)

end Bettong.Fast
