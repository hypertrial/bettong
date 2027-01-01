import Bettong.Joint
import Bettong.Read
import Bettong.Digest

/-! Typed input reconstruction. The host authenticates origins and the freeze. -/
namespace BettongConclusion
open Lean Bettong BettongJoint

private def validId (s : String) : Bool :=
  match s.toList with
  | [] => false
  | c :: cs => s.length ≤ 64 && ('a' ≤ c && c ≤ 'z') && cs.all (fun x =>
      ('a' ≤ x && x ≤ 'z') || ('0' ≤ x && x ≤ '9') || x == '_' || x == '-')

private def readId : Json → Option String
  | .str s => if validId s then some s else none
  | _ => none

private def digest : Json → Bool
  | .str s => s.length == 64 && s.toList.all (fun c =>
      ('0' ≤ c && c ≤ '9') || ('a' ≤ c && c ≤ 'f'))
  | _ => false

private def ordered (xs : List String) : Bool :=
  (xs.zip xs.tail).all (fun (a, b) => a < b)

private def ids (j : Json) : Option (List String) := do
  let xs ← readList readId j
  guard (ordered xs)
  return xs

private def resolve (names : List String) (s : String) : Option Nat := names.idxOf? s

private def selected (names : List String) (j : Json) : Option (List Nat) := do
  let xs ← ids j
  xs.mapM (resolve names)

private def domainOrigin (j : Json) : Bool :=
  match fields j with
  | [("authority", a), ("kind", .str "independent_domain"), ("requires", .arr #[])] => digest a
  | _ => false

private def limitedRat (maxChars : Nat) (j : Json) : Option Rat := do
  let .str value := j | none
  guard (value.length ≤ maxChars)
  readRat j

private def readVariable (maxChars : Nat) (j : Json) : Option (String × String × Variable) := do
  let [("high", high), ("high_origin", ho), ("id", id), ("low", low),
       ("low_origin", lo), ("unit", unit), ("whole", .bool whole), ("whole_origin", wo)] := fields j | none
  guard (domainOrigin ho && domainOrigin lo && domainOrigin wo)
  let n ← readId id
  let u ← readId unit
  let l ← limitedRat maxChars low
  let h ← limitedRat maxChars high
  guard (l ≤ h)
  return (n, u, ⟨0, l, h, whole⟩)

private def reading (j : Json) : Option (String × Bool) := do
  let [("admissible", .bool admissible), ("id", id)] := fields j | none
  return (← readId id, admissible)

private def term (maxChars : Nat) (variables : List String) (j : Json) : Option (String × (Nat × Rat)) := do
  let [("coefficient", coefficient), ("variable", varJson)] := fields j | none
  let name ← readId varJson
  let index ← resolve variables name
  let value ← limitedRat maxChars coefficient
  guard (value != 0)
  return (name, (index, value))

private def constraint (maxChars : Nat) (variables units readings groups : List String) (j : Json) : Option (String × Constraint) := do
  let [("constant", constant), ("id", id), ("origin", origin), ("reading", reading),
       ("relation", relation), ("requires", requires), ("terms", terms)] := fields j | none
  let [("authority", authority), ("requires", originRequires)] := fields origin | none
  guard (digest authority && originRequires == requires)
  let name ← readId id
  let r ← resolve readings (← readId reading)
  let gs ← selected groups requires
  let rel ← readRelation relation
  let ts ← readList (term maxChars variables) terms
  guard (!ts.isEmpty && ordered (ts.map Prod.fst))
  let first ← ts.head?
  let unit ← units[first.2.1]?
  guard (ts.all fun t => units[t.2.1]? == some unit)
  let unitIndex ← resolve units unit
  return (name, ⟨r, gs, unitIndex, rel, ts.map Prod.snd, ← limitedRat maxChars constant⟩)

/-- Reconstruct a typed plan. The caller checks its seal and resource limits. -/
def readPlan (maxChars : Nat) (j : Json) : Option (Plan × List String × List String) := do
  let [("constraints", constraints), ("digest", planSeal), ("groups", groups), ("readings", readings),
       ("schema", .str "bettong.joint-plan/1"), ("variables", variables)] := fields j | none
  guard (digest planSeal)
  let gs ← ids groups
  guard (!gs.isEmpty)
  let vs ← readList (readVariable maxChars) variables
  let vnames := vs.map (·.1)
  guard (ordered vnames)
  let units := vs.map (·.2.1)
  let vars ← vs.mapM fun v => do
    let index ← resolve units v.2.1
    return { v.2.2 with unit := index }
  let rs ← readList reading readings
  let rnames := rs.map Prod.fst
  guard (!rs.isEmpty && ordered rnames)
  let cs ← readList (constraint maxChars vnames units rnames gs) constraints
  guard (ordered (cs.map Prod.fst))
  let admissible := (rs.zipIdx.filter fun (r, _) => r.2).map Prod.snd
  return (⟨List.range gs.length, admissible, vars, cs.map Prod.snd⟩, rnames, gs)

private def readPoint (maxChars : Nat) (j : Json) : Option (List Rat) := readList (limitedRat maxChars) j

/-- Interpret only the six defined constructors, retaining the displayed point. -/
def readClaim (maxChars : Nat) (p : Plan) (readings groups : List String) (j : Json) : Option Claim := do
  let [("display", display), ("groups", gs), ("kind", .str kind), ("reading", reading)] := fields j | none
  let selectedGroups ← selected groups gs
  let witness : Option (List Rat) := do
    let [("witness", w)] := fields display | none
    readPoint maxChars w
  if kind == "impossible_all" then
    guard (reading == .null && display == Json.mkObj [])
    return .impossibleAll p.admissible selectedGroups
  let r ← resolve readings (← readId reading)
  match kind with
  | "feasible" => return .feasible r selectedGroups (← witness)
  | "possible_some" => return .possible r selectedGroups (← witness)
  | "infeasible" => guard (display == Json.mkObj []); return .infeasible r selectedGroups
  | "pairwise_conflict" => guard (display == Json.mkObj []); return .pairwise r selectedGroups
  | "minimal_conflict" => guard (display == Json.mkObj []); return .minimal r selectedGroups
  | _ => none

/-- Decode certificate terms while charging each visited term before inspecting it. -/
private def boundedTerms (maxChars : Nat) : List Json → Nat → Option (List (Nat × Rat) × Nat)
  | [], work => some ([], work)
  | item :: rest, work => do
    guard (work > 0)
    let .arr #[i, coefficient] := item | none
    let index ← readNat i
    let value ← limitedRat maxChars coefficient
    let (tail, left) ← boundedTerms maxChars rest (work - 1)
    return ((index, value) :: tail, left)

/-- Tree traversal consumes one work unit per node and per combination term.
The split budget is threaded through both branches, so it bounds the whole tree. -/
private partial def boundedTree (maxChars : Nat) (j : Json) (splits work : Nat) :
    Option (Tree × Nat × Nat) := do
  guard (work > 0)
  let work := work - 1
  match fields j with
  | [("combine", .arr terms)] => do
    let (values, left) ← boundedTerms maxChars terms.toList work
    return (.combine values, splits, left)
  | [("high", high), ("low", low), ("split", .arr #[varJson, cut])] => do
    guard (splits > 0)
    let n ← readNat varJson
    let q ← limitedRat maxChars cut
    guard (q.den == 1)
    let (l, splits, work) ← boundedTree maxChars low (splits - 1) work
    let (h, splits, work) ← boundedTree maxChars high splits work
    return (.split n q.num l h, splits, work)
  | _ => none

private def emptyLeaf : Json := Json.mkObj [("combine", Json.arr #[])]
private def splitOnce : Json :=
  Json.mkObj [("high", emptyLeaf), ("low", emptyLeaf), ("split", Json.arr #[toJson (0 : Nat), .str "1"])]

#guard (boundedTree 1 emptyLeaf 0 0).isNone
#guard (boundedTree 1 emptyLeaf 0 1).isSome
#guard (boundedTree 1 splitOnce 0 3).isNone
#guard (boundedTree 1 splitOnce 1 2).isNone
#guard (boundedTree 1 splitOnce 1 3).isSome
#guard (limitedRat 1 (.str "12")).isNone
#guard (limitedRat 1 (.str "1")).isSome

private def boundedPoint (maxChars : Nat) : List Json → Nat → Option (List Rat × Nat)
  | [], work => some ([], work)
  | item :: rest, work => do
    guard (work > 0)
    let value ← limitedRat maxChars item
    let (tail, left) ← boundedPoint maxChars rest (work - 1)
    return (value :: tail, left)

/-- Decode identity-bound evidence. This does not yet meter all typed validation. -/
def readPremise (readings groups : List String) (maxChars maxCases maxSplits : Nat)
    (j : Json) (work : Nat) : Option ((String × Premise) × Nat) := do
  guard (work > 0)
  let work := work - 1
  let [("certificate", cert), ("groups", gs), ("key", .str key), ("max_cases", mc),
       ("max_splits", ms), ("reading", reading), ("verdict", .str verdict)] := fields j | none
  guard (digest (.str key))
  let rname ← readId reading
  let names ← ids gs
  let expected := Json.mkObj [("groups", gs), ("reading", reading)]
  guard (BettongDigest.sha256 expected.compress == key)
  let r ← resolve readings rname
  let selectedGroups ← names.mapM (resolve groups)
  let casesLimit ← readNat mc
  let splitsLimit ← readNat ms
  guard (casesLimit ≤ maxCases && splitsLimit ≤ maxSplits)
  let (evidence, work) ← (match verdict, fields cert with
    | "SAT", [("point", .arr points)] => do
      let (values, remaining) ← boundedPoint maxChars points.toList work
      return (Evidence.point values, remaining)
    | "UNSAT", [("cases", .arr cases)] => do
      guard (casesLimit ≥ 1 && cases.size == 1)
      let tree ← cases[0]?
      let (value, _, remaining) ← boundedTree maxChars tree splitsLimit work
      return (Evidence.refutation [value], remaining)
    | _, _ => none : Option (Evidence × Nat))
  return ((key, ⟨(r, selectedGroups), evidence⟩), work)

private def boundedPremises (readings groups : List String)
    (maxChars maxCases maxSplits : Nat) : List Json → Nat → Option (List (String × Premise) × Nat)
  | [], work => some ([], work)
  | item :: rest, work => do
    let (result, work) ← readPremise readings groups maxChars maxCases maxSplits item work
    let (tail, work) ← boundedPremises readings groups maxChars maxCases maxSplits rest work
    return (result :: tail, work)

structure Limits where
  variables : Nat
  groups : Nat
  readings : Nat
  constraints : Nat
  terms : Nat
  queries : Nat
  certificateBytes : Nat
  requestBytes : Nat
  responseBytes : Nat
  rationalChars : Nat
  cases : Nat
  splits : Nat
  work : Nat
  timeout : Nat

def readLimits (j : Json) : Option Limits := do
  let [("max_cases", ca), ("max_certificate_bytes", cb), ("max_check_work", wo),
       ("max_constraints", co), ("max_groups", gr), ("max_queries", qu),
       ("max_rational_chars", ra), ("max_readings", re), ("max_request_bytes", rq),
       ("max_response_bytes", rs), ("max_splits", sp), ("max_terms", te),
       ("max_variables", va), ("timeout_ms", ti)] := fields j | none
  let vals ← [va, gr, re, co, te, qu, cb, rq, rs, ra, ca, sp, wo, ti].mapM readNat
  let ceilings := [64, 64, 16, 256, 4096, 64, 524288, 2097152, 1048576, 1000, 1024, 4096, 1000000, 60000]
  guard ((vals.zip ceilings).all fun (n, ceiling) => 0 < n && n ≤ ceiling)
  let [v, g, r, c, t, q, b, request, response, rational, cases, splits, work, timeout] := vals | none
  return ⟨v, g, r, c, t, q, b, request, response, rational, cases, splits, work, timeout⟩

/-- Count the JSON values in a lexical preflight. This is only a preflight;
checking remains disabled until the parser and all later work are metered. -/
def preflightValues (s : String) (budget : Nat) : Option Nat := Id.run do
  let mut depth := 0
  let mut digits := 0
  let mut stack : List Bool := [] -- true denotes an object
  let mut keyExpected := false
  let mut quoted := false
  let mut keyString := false
  let mut escaped := false
  let mut atom := false
  let mut left := budget
  for c in s.toList do
    if quoted then
      if escaped then escaped := false
      else if c == '\\' then escaped := true
      else if c == '"' then
        quoted := false
        if keyString then keyExpected := false
    else if c == '"' then
      quoted := true
      keyString := keyExpected
      if !keyString then
        if left == 0 then return none
        left := left - 1
    else if c == '{' || c == '[' then
      if left == 0 then return none
      left := left - 1
      depth := depth + 1
      if depth > 4104 then return none
      stack := (c == '{') :: stack
      keyExpected := c == '{'
      atom := false
    else if c == '}' || c == ']' then
      if depth == 0 then return none
      depth := depth - 1
      stack := stack.drop 1
      keyExpected := false
      atom := false
    else if c == ',' then
      keyExpected := stack.head?.getD false
      atom := false
    else if c == ':' then
      keyExpected := false
      atom := false
    else if c == ' ' || c == '\n' || c == '\r' || c == '\t' then
      atom := false
    else
      if !atom then
        if left == 0 then return none
        left := left - 1
        atom := true
        digits := 0
      if c.isDigit then
        digits := digits + 1
        if digits > 10 then return none
      else if digits > 0 then return none
  if quoted || depth != 0 then return none
  return some left

#guard preflightValues "{\"a\":[true,1,null,\"34\"]}" 6 == some 0
#guard preflightValues "{\"a\":[true,1,null,\"34\"]}" 5 == none
#guard preflightValues "[1e999999999]" 2 == none
#guard preflightValues "12345678901" 1 == none
#guard preflightValues "[\"1e999999999\"]" 2 == some 0

structure Request where
  plan : Plan
  claim : Claim
  premises : List Premise
  limits : Limits
  requestDigest : String
  claimDigest : String
  remainingWork : Nat

private def sealMatches (j : Json) : Bool :=
  match (fields j).find? (fun p => p.1 == "digest") with
  | some (_, .str hash) => digest (.str hash) &&
      BettongDigest.sha256 (Json.mkObj ((fields j).filter (fun p => p.1 != "digest"))).compress == hash
  | _ => false

/-- Decode a canonical request. Typed plan validation is not fully metered.
The result must not authorize an acceptance. -/
def readRequest (line : String) : Option Request := do
  guard (line.utf8ByteSize ≤ 2097152 && line.endsWith "\n")
  let body := (line.dropEnd 1).toString
  guard (!body.contains '\r' && readable body)
  let _ ← preflightValues body 1000000
  let j ← (Json.parse body).toOption
  guard (j.compress == body)
  let [("claim", claimJson), ("digest", .str requestHash), ("execution_freeze", freeze),
       ("limits", limitsJson), ("plan", planJson), ("premises", premisesJson),
       ("schema", .str "bettong.conclusion-request/1"), ("semantics", .str "joint-linear/1")] := fields j | none
  guard (digest freeze && sealMatches j && sealMatches planJson)
  let lim ← readLimits limitsJson
  guard (line.utf8ByteSize ≤ lim.requestBytes)
  let remaining ← preflightValues body lim.work
  let (p, readings, groups) ← readPlan lim.rationalChars planJson
  guard (p.variables.length ≤ lim.variables && groups.length ≤ lim.groups &&
    readings.length ≤ lim.readings && p.constraints.length ≤ lim.constraints &&
    (p.constraints.map fun c => c.terms.length).sum ≤ lim.terms)
  let claim ← readClaim lim.rationalChars p readings groups claimJson
  let certSizes ← readList (fun entry => do
    let [("certificate", cert), _, _, _, _, _, _] := fields entry | none
    return cert.compress.utf8ByteSize) premisesJson
  guard (certSizes.length ≤ lim.queries && certSizes.sum ≤ lim.certificateBytes)
  let .arr entries := premisesJson | none
  let (premises, remaining) ← boundedPremises readings groups lim.rationalChars lim.cases lim.splits entries.toList remaining
  guard (ordered (premises.map Prod.fst))
  return ⟨p, claim, premises.map Prod.snd, lim, requestHash, BettongDigest.sha256 claimJson.compress, remaining⟩

/-- Construct a sealed refusal. This does not produce an acceptance. -/
def refusal (request : Request) (reason : String) (work : Nat) : String :=
  let body := [("accepted", Json.bool false), ("claim_digest", Json.str request.claimDigest),
    ("reason", Json.str reason), ("request_digest", Json.str request.requestDigest),
    ("schema", Json.str "bettong.conclusion-response/1"), ("semantics", Json.str "joint-linear/1"),
    ("work", toJson work)]
  let hash := BettongDigest.sha256 (Json.mkObj body).compress
  (Json.mkObj (("digest", Json.str hash) :: body)).compress ++ "\n"

end BettongConclusion
