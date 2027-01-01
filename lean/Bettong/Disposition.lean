import Bettong.MeterRoster

/-! Retain the first failed validation stage without repeating metered work. -/
namespace BettongJoint

inductive Refusal where
  | invalid | roster | evidence
  deriving BEq, Repr

/-- An exhausted check returns none. A completed check carries either the
first refusal or an acceptance, plus the unspent request budget. -/
def stage (test : Metered Bool) (failure : Refusal)
    (next : Metered (Option Refusal)) : Metered (Option Refusal) :=
  meterBind test fun pass => if pass then next else meterPure (some failure)

def disposition (p : Plan) (claim : Claim) (premises : List Premise) :
    Metered (Option Refusal) :=
  stage (meterCheckPlan p) .invalid
    (stage (meterUnits p p.constraints) .invalid
      (stage (meterScope p claim) .invalid
        (stage (meterCheckRoster claim premises) .roster
          (stage (meterPremises p premises) .evidence
            (stage (meterCheckDisplay claim premises) .evidence (meterPure none))))))

def verdict (m : Metered (Option Refusal)) : Metered Bool :=
  meterBind m fun refusal => meterPure refusal.isNone

private theorem stage_verdict (test : Metered Bool) (failure : Refusal)
    (next : Metered (Option Refusal)) :
    verdict (stage test failure next) = meterAnd test (verdict next) := by
  funext n
  cases ht : test n with
  | none => simp [verdict, stage, meterAnd, meterBind, ht]
  | some pair =>
    obtain ⟨b, m⟩ := pair
    cases b <;> simp [verdict, stage, meterAnd, meterBind, meterPure, ht]

private theorem meterAnd_true (test : Metered Bool) :
    meterAnd test (verdict (meterPure none)) = test := by
  funext n
  cases ht : test n with
  | none => simp [verdict, meterAnd, meterBind, ht]
  | some pair =>
    obtain ⟨b, m⟩ := pair
    cases b <;> simp [verdict, meterAnd, meterBind, meterPure, ht]

/-- Including exhaustion and exact remaining work, classification is the
same computation as the checked conclusion theorem's antecedent. -/
theorem disposition_correct (p : Plan) (claim : Claim) (premises : List Premise) :
    verdict (disposition p claim premises) = meterCheckConclusion p claim premises := by
  simp only [disposition, stage_verdict, meterAnd_true, meterCheckConclusion]

theorem disposition_accepts (p : Plan) (claim : Claim) (premises : List Premise)
    (before after : Nat)
    (h : disposition p claim premises before = some (none, after)) :
    meterCheckConclusion p claim premises before = some (true, after) := by
  rw [← disposition_correct]
  simp [verdict, meterBind, meterPure, h]

end BettongJoint
