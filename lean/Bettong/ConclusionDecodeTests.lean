import Bettong.Conclusion

open Lean Bettong BettongJoint BettongConclusion

private def authority : Json := .str (String.ofList (List.replicate 64 'a'))
private def testOrigin : Json := Json.mkObj [("authority", authority), ("kind", .str "independent_domain"),
  ("requires", .arr #[])]
private def testVariable : Json := Json.mkObj [("id", .str "x"), ("unit", .str "u"),
  ("low", .str "0"), ("high", .str "1"), ("whole", .bool true),
  ("low_origin", testOrigin), ("high_origin", testOrigin), ("whole_origin", testOrigin)]
private def reading : Json := Json.mkObj [("id", .str "r"), ("admissible", .bool true)]
private def groups : Json := .arr #[.str "g"]
private def term : Json := Json.mkObj [("variable", .str "x"), ("coefficient", .str "1")]
private def constraint : Json := Json.mkObj [("id", .str "c"),
  ("origin", Json.mkObj [("authority", authority), ("requires", groups)]),
  ("reading", .str "r"), ("requires", groups), ("relation", .str "="),
  ("terms", .arr #[term]), ("constant", .str "0")]
private def plan : Json := Json.mkObj [("schema", .str "bettong.joint-plan/1"),
  ("digest", authority), ("groups", groups), ("variables", .arr #[testVariable]),
  ("readings", .arr #[reading]), ("constraints", .arr #[constraint])]
private def claim : Json := Json.mkObj [("kind", .str "feasible"), ("groups", groups),
  ("reading", .str "r"), ("display", Json.mkObj [("witness", .arr #[.str "0"])])]
private def key : String := BettongDigest.sha256 (Json.mkObj [("groups", groups), ("reading", .str "r")]).compress
private def premise : Json := Json.mkObj [("key", .str key), ("groups", groups),
  ("reading", .str "r"), ("verdict", .str "SAT"),
  ("max_cases", toJson (1 : Nat)), ("max_splits", toJson (1 : Nat)),
  ("certificate", Json.mkObj [("point", .arr #[.str "0"])])]

-- Compare the typed reconstruction with the existing reader and exercise the
-- exact work boundary for each stage, including the final lookup in a roster.
#guard match readPlan 100 plan, readPlanBounded 100 plan 10000 with
  | some (a, ar, ag), some ((b, br, bg), left) =>
    ar == br && ag == bg && a.groups == b.groups && a.admissible == b.admissible &&
    a.variables.length == b.variables.length && a.constraints.length == b.constraints.length &&
    (readPlanBounded 100 plan (10000 - left)).isSome &&
    (readPlanBounded 100 plan (10000 - left - 1)).isNone
  | _, _ => false

#guard match readPlan 100 plan with
  | some (p, rs, gs) => match readClaimBounded 100 p rs gs claim 10000 with
    | some (.feasible r selected point, left) =>
      r == 0 && selected == [0] && point == [0] &&
      (readClaimBounded 100 p rs gs claim (10000 - left)).isSome &&
      (readClaimBounded 100 p rs gs claim (10000 - left - 1)).isNone
    | _ => false
  | _ => false

private def changedClaim (selection : Json) (name : String) : Json := Json.mkObj [
  ("kind", .str "infeasible"), ("groups", selection), ("reading", .str name),
  ("display", Json.mkObj [])]

#guard match readPlan 100 plan with
  | some (p, _, _) =>
    let first := readClaimBounded 100 p ["r", "s"] ["g", "h"]
      (changedClaim (.arr #[.str "g"]) "r") 10000
    let last := readClaimBounded 100 p ["r", "s"] ["g", "h"]
      (changedClaim (.arr #[.str "h"]) "s") 10000
    match first, last with
    | some (.infeasible 0 [0], a), some (.infeasible 1 [1], b) => a > b
    | _, _ => false
  | _ => false

#guard match readPlan 100 plan with
  | some (p, rs, gs) =>
    (readClaimBounded 100 p rs gs (changedClaim (.arr #[.str "g", .str "g"]) "r") 10000).isNone &&
    (readClaimBounded 100 p rs gs (changedClaim (.arr #[.str "g"]) "missing") 10000).isNone &&
    (readClaimBounded 100 p rs gs (changedClaim (.arr #[.str "g"]) "Invalid") 10000).isNone
  | _ => false

#guard match readPremiseBounded ["r"] ["g"] 100 1 1 premise 10000 with
  | some ((k, p), left) =>
    k == key && p.query == (0, [0]) &&
    (readPremiseBounded ["r"] ["g"] 100 1 1 premise (10000 - left)).isSome &&
    (readPremiseBounded ["r"] ["g"] 100 1 1 premise (10000 - left - 1)).isNone &&
    (readPremiseBounded ["other"] ["g"] 100 1 1 premise 10000).isNone
  | _ => false

private def sealed (items : List (String × Json)) : Json :=
  let body := Json.mkObj items
  Json.mkObj (("digest", .str (BettongDigest.sha256 body.compress)) :: items)

private def sealedPlan : Json := sealed ((fields plan).filter fun item => item.1 != "digest")
private def limits : Json := Json.mkObj [
  ("max_variables", toJson (1 : Nat)), ("max_groups", toJson (1 : Nat)),
  ("max_readings", toJson (1 : Nat)), ("max_constraints", toJson (1 : Nat)),
  ("max_terms", toJson (1 : Nat)), ("max_queries", toJson (1 : Nat)),
  ("max_certificate_bytes", toJson (1000 : Nat)), ("max_request_bytes", toJson (10000 : Nat)),
  ("max_response_bytes", toJson (1000 : Nat)), ("max_rational_chars", toJson (100 : Nat)),
  ("max_cases", toJson (1 : Nat)), ("max_splits", toJson (1 : Nat)),
  ("max_check_work", toJson (10000 : Nat)), ("timeout_ms", toJson (1000 : Nat))]
private def request : Json := sealed [("schema", .str "bettong.conclusion-request/1"),
  ("semantics", .str "joint-linear/1"), ("execution_freeze", authority),
  ("plan", sealedPlan), ("claim", claim), ("premises", .arr #[premise]), ("limits", limits)]

#guard match readRequest (request.compress ++ "\n") with
  | some r => r.plan.variables.length == 1 && r.plan.constraints.length == 1 &&
    r.premises.length == 1 && r.remainingWork < r.limits.work
  | none => false

private def replace (j : Json) (key : String) (value : Json) : Json :=
  Json.mkObj ((key, value) :: (fields j).filter (fun item => item.1 != key))
private def makeRequest (p c ps ls : Json) : Json := sealed [
  ("schema", .str "bettong.conclusion-request/1"), ("semantics", .str "joint-linear/1"),
  ("execution_freeze", authority), ("plan", p), ("claim", c), ("premises", ps), ("limits", ls)]
private def reason (j : Json) : String :=
  match readRequestBounded (j.compress ++ "\n") with
  | .ok _ => "accepted_for_checking"
  | .refused _ _ why _ _ => why
  | .invalidFrame => "invalid_frame"

#guard reason request == "accepted_for_checking"
#guard reason (makeRequest plan claim (.arr #[premise]) limits) == "conclusion_binding"
#guard reason (makeRequest sealedPlan claim (.arr #[replace premise "key" (.str (String.ofList (List.replicate 64 'b')))]) limits) == "conclusion_binding"
#guard reason (makeRequest sealedPlan (replace claim "kind" (.str "future_kind")) (.arr #[premise]) limits) == "conclusion_unsupported"
#guard reason (makeRequest sealedPlan (replace claim "reading" (.str "Invalid")) (.arr #[premise]) limits) == "conclusion_invalid"
#guard reason (makeRequest (replace sealedPlan "schema" (.str "future")) claim (.arr #[premise]) limits) == "conclusion_unsupported"
#guard reason (makeRequest (replace sealedPlan "schema" (.str "future"))
  (replace claim "reading" (.str "Invalid")) (.arr #[premise]) limits) == "conclusion_invalid"
#guard reason (makeRequest sealedPlan claim (.arr #[premise]) (replace limits "max_check_work" (toJson (1 : Nat)))) == "conclusion_limit"
#guard reason (makeRequest sealedPlan claim (.arr #[premise, premise]) (replace limits "max_queries" (toJson (2 : Nat)))) == "conclusion_roster"
#guard match readRequestBounded "not-json\n" with | .invalidFrame => true | _ => false

private def invalidPlan : Json := replace sealedPlan "variables" (.arr #[replace testVariable "id" (.str "Invalid")])
private def longClaim : Json := replace claim "display" (Json.mkObj [("witness", .arr #[.str "12345"])])
private def tinyRationals : Json := replace limits "max_rational_chars" (toJson (2 : Nat))
private def overLimitUnknown : Json := replace
  (makeRequest sealedPlan claim (.arr #[premise, premise]) limits) "semantics" (.str "future")

-- Resource limits precede malformed records and unknown protocol versions.
#guard reason (makeRequest invalidPlan longClaim (.arr #[premise]) tinyRationals) == "conclusion_limit"
#guard reason overLimitUnknown == "conclusion_limit"
-- Invalid typed records take precedence over a bad premise binding.
#guard reason (makeRequest sealedPlan (replace claim "reading" (.str "Invalid"))
    (.arr #[replace premise "key" (.str (String.ofList (List.replicate 64 'b')))]) limits) == "conclusion_invalid"
-- A bad request seal takes precedence over a duplicate roster.
#guard reason (replace (makeRequest sealedPlan claim (.arr #[premise, premise])
    (replace limits "max_queries" (toJson (2 : Nat)))) "digest" authority) == "conclusion_binding"

private def noWitness : Json := replace claim "display" (Json.mkObj [("witness", .arr #[])])
#guard reason (makeRequest sealedPlan noWitness (.arr #[premise]) limits) == "conclusion_invalid"

private def excludedPlan : Json := sealed ((fields (replace plan "readings"
    (.arr #[replace reading "admissible" (.bool false)]))).filter fun item => item.1 != "digest")
#guard reason (replace request "plan" excludedPlan) == "conclusion_invalid"

private def changedOrigin : Json := replace constraint "origin" (Json.mkObj [
  ("authority", authority), ("requires", .arr #[])])
private def changedPlan : Json := sealed ((fields (replace plan "constraints" (.arr #[changedOrigin]))).filter
  fun item => item.1 != "digest")
#guard reason (makeRequest changedPlan claim (.arr #[premise]) limits) == "conclusion_binding"

private def threeGroups : Json := .arr #[.str "g", .str "h", .str "i"]
private def largerPlan : Json := sealed ((fields (replace plan "groups" threeGroups)).filter
  fun item => item.1 != "digest")
private def pairwiseClaim : Json := Json.mkObj [("kind", .str "pairwise_conflict"),
  ("groups", threeGroups), ("reading", .str "r"), ("display", Json.mkObj [])]
private def sevenQueries : Json := replace (replace limits "max_groups" (toJson (3 : Nat)))
  "max_queries" (toJson (7 : Nat))
#guard reason (makeRequest largerPlan pairwiseClaim (.arr #[]) sevenQueries) == "conclusion_limit"
#guard reason (makeRequest largerPlan pairwiseClaim (.arr #[.str "malformed"]) sevenQueries) == "conclusion_limit"

private def impossibleClaim : Json := Json.mkObj [("kind", .str "impossible_all"),
  ("groups", groups), ("reading", .null), ("display", Json.mkObj [])]
#guard reason (replace (makeRequest sealedPlan impossibleClaim (.arr #[]) limits)
  "execution_freeze" (.str "bad")) == "conclusion_limit"

private def twoTerms : Json := replace constraint "terms" (.arr #[term, term])
private def tooManyTermsPlan : Json := replace sealedPlan "constraints" (.arr #[twoTerms])
#guard reason (replace (makeRequest tooManyTermsPlan claim (.arr #[premise]) limits)
  "execution_freeze" (.str "bad")) == "conclusion_limit"

#guard match preflightValues request.compress 10000 with
  | some left =>
    let count := 10000 - left
    let exhausted := makeRequest sealedPlan claim (.arr #[premise])
      (replace limits "max_check_work" (toJson count))
    match readRequestBounded (exhausted.compress ++ "\n") with
    | .refused _ _ why work _ => why == "conclusion_limit" && work == count
    | _ => false
  | none => false
