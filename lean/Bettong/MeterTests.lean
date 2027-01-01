import Bettong.Meter

/-! An exhausted certificate check must not be mistaken for an invalid proof. -/
namespace BettongJoint.MeterTests
open Bettong

private def emptyPlan : Plan := ⟨[0], [0], [], []⟩
private def variables : List Variable := List.replicate 3 ⟨0, 0, 1, false⟩
private def active : Constraint := ⟨0, [], 0, .ge, [(0, 1)], 0⟩

#guard meterPointAt [4, 8, 12] 2 7 == none
#guard meterPointAt [4, 8, 12] 2 8 == some (12, 0)
#guard (meterVariableAt variables 2 7).isNone
#guard ((meterVariableAt variables 2 8).map Prod.snd) == some 0
#guard meterCheckPoint emptyPlan 0 [0] [200] 0 == none
#guard meterCheckPoint emptyPlan 0 [0] [200] 1 == some (false, 0)
#guard meterCheckRefuted emptyPlan 0 [0] [] 0 == none
#guard meterCheckRefuted emptyPlan 0 [0] [] 1 == some (false, 0)
#guard meterTree [] [] (.combine [(0, 1)]) 1 == none
#guard meterTree [] [] (.combine [(0, 1)]) 2 == some (false, 0)
#guard (meterConstraintRows 0 [] [active] 5).isNone
#guard ((meterConstraintRows 0 [] [active] 6).map Prod.snd) == some 0
#guard meterContains 3 [1, 3] 3 == none
#guard meterContains 3 [1, 3] 4 == some (true, 0)

end BettongJoint.MeterTests
