import Bettong.Joint
import Bettong.Read
import Bettong.Digest
import Bettong.MeterRoster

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

/-! The executable uses the work-aware decoder. The original component
readers remain available for differential tests only. -/
inductive DecodeFailure where
  | limit | invalid | unsupported | binding | roster
  deriving BEq, Repr

private abbrev Decoder := StateT Nat (Except (DecodeFailure × Nat))

private instance : Inhabited (Decoder α) := ⟨fun n => .error (.invalid, n)⟩

private def reject (reason : DecodeFailure) : Decoder α := fun n => .error (reason, n)

private def visit : Decoder Unit := do
  let n ← get
  if n == 0 then reject .limit else pure ()
  set (n - 1)

private def requireSome (value : Option α) : Decoder α := fun n =>
  match value with
  | some value => .ok (value, n)
  | none => .error (.invalid, n)

private def ensureAs (reason : DecodeFailure) (condition : Unit → Bool) : Decoder Unit := do
  visit
  if condition () then pure () else reject reason

private def ensure := ensureAs .invalid

private def ensureLimit := ensureAs .limit

private def ensureBinding := ensureAs .binding

private def findName (needle : String) : List String → Nat → Decoder Nat
  | [], _ => reject .invalid
  | name :: rest, index => do
    visit
    visit
    if name == needle then return index
    else findName needle rest (index + 1)

private def getAt (index : Nat) : List α → Decoder α
  | [] => reject .invalid
  | value :: rest => do
    visit
    match index with
    | 0 => return value
    | n + 1 => getAt n rest

private def strictlyOrdered : List String → Decoder Unit
  | [] => pure ()
  | [_] => visit
  | a :: b :: rest => do
    visit
    visit
    if a < b then pure () else reject .invalid
    strictlyOrdered (b :: rest)

private def decodeId (j : Json) : Decoder String := do
  visit
  requireSome (readId j)

private def decodeIds (j : Json) : Decoder (List String) := do
  visit
  let .arr entries := j | reject .invalid
  let names ← entries.toList.mapM decodeId
  strictlyOrdered names
  return names

private def decodeSelection (names : List String) (j : Json) : Decoder (List Nat) := do
  let ids ← decodeIds j
  ids.mapM fun id => findName id names 0

private def decodeRat (maxChars : Nat) (j : Json) : Decoder Rat := do
  visit
  let .str value := j | reject .invalid
  ensureLimit (fun _ => value.length ≤ maxChars)
  requireSome (limitedRat maxChars j)

private def decodeVariable (maxChars : Nat) (j : Json) : Decoder (String × String × Variable) := do
  visit
  let [("high", high), ("high_origin", ho), ("id", id), ("low", low),
       ("low_origin", lo), ("unit", unit), ("whole", .bool whole), ("whole_origin", wo)] := fields j | reject .invalid
  ensure (fun _ => domainOrigin ho)
  ensure (fun _ => domainOrigin lo)
  ensure (fun _ => domainOrigin wo)
  let name ← decodeId id
  let unitName ← decodeId unit
  let lowValue ← decodeRat maxChars low
  let highValue ← decodeRat maxChars high
  ensure (fun _ => lowValue ≤ highValue)
  return (name, unitName, ⟨0, lowValue, highValue, whole⟩)

private def decodeReading (j : Json) : Decoder (String × Bool) := do
  visit
  let [("admissible", .bool admissible), ("id", id)] := fields j | reject .invalid
  return (← decodeId id, admissible)

private def decodeTerm (maxChars : Nat) (variables : List String) (j : Json) :
    Decoder (String × (Nat × Rat)) := do
  visit
  let [("coefficient", coefficient), ("variable", varJson)] := fields j | reject .invalid
  let name ← decodeId varJson
  let index ← findName name variables 0
  let value ← decodeRat maxChars coefficient
  ensure (fun _ => value != 0)
  return (name, (index, value))

private def decodeConstraint (maxChars : Nat) (variables units readings groups : List String)
    (j : Json) : Decoder (String × Constraint) := do
  visit
  let [("constant", constant), ("id", id), ("origin", origin), ("reading", reading),
       ("relation", relation), ("requires", requires), ("terms", terms)] := fields j | reject .invalid
  visit
  let [("authority", _), ("requires", ownership)] := fields origin | reject .invalid
  let _ ← decodeIds ownership
  let name ← decodeId id
  let rname ← decodeId reading
  let r ← findName rname readings 0
  let gs ← decodeSelection groups requires
  visit
  let rel ← requireSome (readRelation relation)
  let .arr termArray := terms | reject .invalid
  let ts ← termArray.toList.mapM (decodeTerm maxChars variables)
  ensure (fun _ => !ts.isEmpty)
  let termNames ← ts.mapM fun t => do
    visit
    return t.1
  strictlyOrdered termNames
  let first ← requireSome ts.head?
  let unit ← getAt first.2.1 units
  for t in ts do
    visit
    let candidate ← getAt t.2.1 units
    ensure (fun _ => candidate == unit)
  let unitIndex ← findName unit units 0
  let constantValue ← decodeRat maxChars constant
  let values ← ts.mapM fun t => do
    visit
    return t.2
  return (name, ⟨r, gs, unitIndex, rel, values, constantValue⟩)

/-- Typed plan reconstruction with a budget shared across all identity lookups.
The initial and remaining work are explicit so the caller can continue metering. -/
private def listLength : List α → Decoder Nat
  | [] => pure 0
  | _ :: rest => do
    visit
    let n ← listLength rest
    visit
    return n + 1

private def decodePlan (maxChars : Nat) (j : Json) : Decoder (Plan × List String × List String) := do
  visit
  let [("constraints", constraints), ("digest", planSeal), ("groups", groups), ("readings", readings),
       ("schema", .str _), ("variables", variables)] := fields j | reject .invalid
  ensure (fun _ => digest planSeal)
  let gs ← decodeIds groups
  ensure (fun _ => !gs.isEmpty)
  let .arr variableArray := variables | reject .invalid
  let vs ← variableArray.toList.mapM (decodeVariable maxChars)
  let vnames ← vs.mapM fun v => do
    visit
    return v.1
  strictlyOrdered vnames
  let units ← vs.mapM fun v => do
    visit
    return v.2.1
  let vars ← vs.mapM fun v => do
    visit
    let index ← findName v.2.1 units 0
    return { v.2.2 with unit := index }
  let .arr readingArray := readings | reject .invalid
  let rs ← readingArray.toList.mapM decodeReading
  let rnames ← rs.mapM fun r => do
    visit
    return r.1
  ensure (fun _ => !rs.isEmpty)
  strictlyOrdered rnames
  let .arr constraintArray := constraints | reject .invalid
  let cs ← constraintArray.toList.mapM (decodeConstraint maxChars vnames units rnames gs)
  let cnames ← cs.mapM fun c => do
    visit
    return c.1
  strictlyOrdered cnames
  let admissible ← rs.zipIdx.filterMapM fun (r, index) => do
    visit
    return if r.2 then some index else none
  let typedConstraints ← cs.mapM fun c => do
    visit
    return c.2
  let groupCount ← listLength gs
  return (⟨List.range groupCount, admissible, vars, typedConstraints⟩, rnames, gs)

private def matchOwnership : List String → List String → Decoder Unit
  | [], [] => pure ()
  | x :: xs, y :: ys => do
    visit
    visit
    ensureBinding (fun _ => x == y)
    matchOwnership xs ys
  | _, _ => reject .binding

private def planBindings (j : Json) : Decoder Unit := do
  visit
  let [("constraints", .arr constraints), ("digest", _), ("groups", _), ("readings", _),
       ("schema", _), ("variables", _)] := fields j | reject .invalid
  for constraint in constraints do
    visit
    let [("constant", _), ("id", _), ("origin", origin), ("reading", _),
         ("relation", _), ("requires", requires), ("terms", _)] := fields constraint | reject .invalid
    visit
    let [("authority", authority), ("requires", originRequires)] := fields origin | reject .invalid
    ensureBinding (fun _ => digest authority)
    matchOwnership (← decodeIds originRequires) (← decodeIds requires)

private def planVersion (j : Json) : Decoder Unit := do
  visit
  let some (.str schema) := (j.getObjVal? "schema").toOption | reject .invalid
  ensureAs .unsupported (fun _ => schema == "bettong.joint-plan/1")

def readPlanBounded (maxChars : Nat) (j : Json) (work : Nat) :
    Option ((Plan × List String × List String) × Nat) := ((do
  let value ← decodePlan maxChars j
  planVersion j
  planBindings j
  return value : Decoder (Plan × List String × List String)) work).toOption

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

private def decodePoint (maxChars : Nat) (j : Json) : Decoder (List Rat) := do
  visit
  let .arr points := j | reject .invalid
  points.toList.mapM (decodeRat maxChars)

/-- Decode the displayed claim while charging group and reading lookup visits. -/
private def decodeClaim (maxChars : Nat) (p : Plan) (readings groups : List String)
    (j : Json) : Decoder Claim := do
  visit
  let [("display", display), ("groups", gs), ("kind", .str kind), ("reading", reading)] := fields j | reject .invalid
  let selectedGroups ← decodeSelection groups gs
  visit
  if kind == "impossible_all" then
    ensure (fun _ => reading == .null)
    ensure (fun _ => display == Json.mkObj [])
    return .impossibleAll p.admissible selectedGroups
  let name ← decodeId reading
  let r ← findName name readings 0
  visit
  match kind with
  | "feasible" | "possible_some" =>
    let [("witness", w)] := fields display | reject .invalid
    let values ← decodePoint maxChars w
    return if kind == "feasible" then .feasible r selectedGroups values else .possible r selectedGroups values
  | "infeasible" => ensure (fun _ => display == Json.mkObj []); return .infeasible r selectedGroups
  | "pairwise_conflict" => ensure (fun _ => display == Json.mkObj []); return .pairwise r selectedGroups
  | "minimal_conflict" => ensure (fun _ => display == Json.mkObj []); return .minimal r selectedGroups
  | _ => reject .unsupported

def readClaimBounded (maxChars : Nat) (p : Plan) (readings groups : List String)
    (j : Json) (work : Nat) : Option (Claim × Nat) :=
  (decodeClaim maxChars p readings groups j work).toOption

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

private def decodeCertificateTerm (maxChars : Nat) (item : Json) : Decoder (Nat × Rat) := do
  visit
  let .arr #[i, coefficient] := item | reject .invalid
  visit
  let index ← requireSome (readNat i)
  let value ← decodeRat maxChars coefficient
  return (index, value)

/-- Thread split and work limits through the entire certificate tree. -/
private partial def decodeTree (maxChars : Nat) (j : Json) (splits : Nat) : Decoder (Tree × Nat) := do
  visit
  match fields j with
  | [("combine", .arr terms)] =>
    let values ← terms.toList.mapM (decodeCertificateTerm maxChars)
    return (.combine values, splits)
  | [("high", high), ("low", low), ("split", .arr #[varJson, cut])] =>
    ensureLimit (fun _ => splits > 0)
    visit
    let variableIndex ← requireSome (readNat varJson)
    let value ← decodeRat maxChars cut
    ensure (fun _ => value.den == 1)
    let (l, splits) ← decodeTree maxChars low (splits - 1)
    let (h, splits) ← decodeTree maxChars high splits
    return (.split variableIndex value.num l h, splits)
  | _ => reject .invalid

/-- Reference premise reader for differential tests. -/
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

/-- Decode one premise with the same work pool used for plan and claim lookups. -/
private def decodePremise (readings groups : List String) (maxChars maxCases maxSplits : Nat)
    (j : Json) : Decoder (String × Premise) := do
  visit
  let [("certificate", cert), ("groups", gs), ("key", .str key), ("max_cases", mc),
       ("max_splits", ms), ("reading", reading), ("verdict", .str verdict)] := fields j | reject .invalid
  ensure (fun _ => digest (.str key))
  let rname ← decodeId reading
  let names ← decodeIds gs
  let r ← findName rname readings 0
  let selectedGroups ← names.mapM fun name => findName name groups 0
  visit
  let casesLimit ← requireSome (readNat mc)
  visit
  let splitsLimit ← requireSome (readNat ms)
  ensureLimit (fun _ => casesLimit ≤ maxCases)
  ensureLimit (fun _ => splitsLimit ≤ maxSplits)
  visit
  let evidence ← (match verdict, fields cert with
    | "SAT", [("point", .arr points)] => do
      let values ← points.toList.mapM (decodeRat maxChars)
      return Evidence.point values
    | "UNSAT", [("cases", .arr cases)] => do
      ensure (fun _ => casesLimit ≥ 1)
      ensure (fun _ => cases.size == 1)
      let tree ← requireSome cases[0]?
      let (value, _) ← decodeTree maxChars tree splitsLimit
      return Evidence.refutation [value]
    | _, _ => reject .invalid : Decoder Evidence)
  return (key, ⟨(r, selectedGroups), evidence⟩)

def readPremiseBounded (readings groups : List String) (maxChars maxCases maxSplits : Nat)
    (j : Json) (work : Nat) : Option ((String × Premise) × Nat) :=
  ((do
    let value ← decodePremise readings groups maxChars maxCases maxSplits j
    let [("certificate", _), ("groups", gs), ("key", .str key), ("max_cases", _),
         ("max_splits", _), ("reading", reading), ("verdict", _)] := fields j | reject .invalid
    let expected := Json.mkObj [("groups", gs), ("reading", reading)]
    ensureBinding (fun _ => BettongDigest.sha256 expected.compress == key)
    return value : Decoder (String × Premise)) work).toOption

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

private def optionalField (j : Json) (name : String) : Decoder (Option Json) := do
  visit
  return (j.getObjVal? name).toOption

/-- Charge the nodes revisited by canonical serialization before serializing. -/
private partial def chargeJson (j : Json) : Decoder Unit := do
  visit
  match j with
  | .arr values =>
    for value in values do chargeJson value
  | .obj values =>
    for (_, value) in values.toList do chargeJson value
  | _ => pure ()

private def optionalArray (j : Json) (name : String) : Decoder (Array Json) := do
  match ← optionalField j name with
  | some (.arr values) => return values
  | _ => return #[]

private def scanRational (lim : Limits) (value : Option Json) : Decoder Unit := do
  visit
  if let some (.str s) := value then
    ensureLimit (fun _ => s.length ≤ lim.rationalChars)

/-- Inspect cardinality and rational ceilings even when another field is malformed. -/
private def planLimits (lim : Limits) (j : Json) : Decoder Unit := do
  visit
  let cs ← optionalArray j "constraints"
  let gs ← optionalArray j "groups"
  let rs ← optionalArray j "readings"
  let vs ← optionalArray j "variables"
  ensureLimit (fun _ => vs.size ≤ lim.variables)
  ensureLimit (fun _ => gs.size ≤ lim.groups)
  ensureLimit (fun _ => rs.size ≤ lim.readings)
  ensureLimit (fun _ => cs.size ≤ lim.constraints)
  for v in vs do
    visit
    scanRational lim (← optionalField v "low")
    scanRational lim (← optionalField v "high")
  let mut total := 0
  for c in cs do
    visit
    scanRational lim (← optionalField c "constant")
    let ts ← optionalArray c "terms"
    visit
    total := total + ts.size
    ensureLimit (fun _ => total ≤ lim.terms)
    for term in ts do
      visit
      scanRational lim (← optionalField term "coefficient")

private partial def treeLimits (lim : Limits) (j : Json) (splits limit : Nat) : Decoder Nat := do
  visit
  let mut count := splits
  if let some (.arr values) ← optionalField j "combine" then
    for value in values do
      visit
      if let .arr pair := value then
        if let some coefficient := pair[1]? then scanRational lim (some coefficient)
  if let some (.arr split) ← optionalField j "split" then
    visit
    count := count + 1
    ensureLimit (fun _ => count ≤ limit)
    if let some cut := split[1]? then scanRational lim (some cut)
  if let some low ← optionalField j "low" then
    count ← treeLimits lim low count limit
  if let some high ← optionalField j "high" then
    count ← treeLimits lim high count limit
  return count

private def claimLimits (lim : Limits) (j : Json) : Decoder Unit := do
  if let some display ← optionalField j "display" then
    let values ← optionalArray display "witness"
    for value in values do
      scanRational lim (some value)

/-- Check all certificate byte sizes and the query limit before decoding evidence. -/
private def premiseLimits (lim : Limits) (j : Json) : Decoder Unit := do
  visit
  let entries := match j with | .arr entries => entries | _ => #[]
  ensureLimit (fun _ => entries.size ≤ lim.queries)
  let mut total := 0
  for entry in entries do
    visit
    let caseLimit := ((← optionalField entry "max_cases").bind readNat).getD lim.cases
    let splitLimit := ((← optionalField entry "max_splits").bind readNat).getD lim.splits
    ensureLimit (fun _ => caseLimit ≤ lim.cases)
    ensureLimit (fun _ => splitLimit ≤ lim.splits)
    if let some cert ← optionalField entry "certificate" then
      chargeJson cert
      visit
      total := total + cert.compress.utf8ByteSize
      ensureLimit (fun _ => total ≤ lim.certificateBytes)
      let points ← optionalArray cert "point"
      for value in points do
        scanRational lim (some value)
      let cases ← optionalArray cert "cases"
      ensureLimit (fun _ => cases.size ≤ caseLimit)
      let mut splitCount := 0
      for tree in cases do
        splitCount ← treeLimits lim tree splitCount splitLimit

/-- Count JSON values before allocating a parsed tree. Object keys are
not values. The frozen limit must cover this count before JSON parsing. -/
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

inductive DecodeResult where
  | ok (request : Request)
  | refused (requestDigest claimDigest reason : String) (work responseBytes : Nat)
  | invalidFrame

private def sealMatches (j : Json) : Bool :=
  match (fields j).find? (fun p => p.1 == "digest") with
  | some (_, .str hash) => digest (.str hash) &&
      BettongDigest.sha256 (Json.mkObj ((fields j).filter (fun p => p.1 != "digest"))).compress == hash
  | _ => false

private def failureCode : DecodeFailure → String
  | .limit => "conclusion_limit"
  | .invalid => "conclusion_invalid"
  | .unsupported => "conclusion_unsupported"
  | .binding => "conclusion_binding"
  | .roster => "conclusion_roster"

private def limitsResult (j : Json) : Except DecodeFailure Limits := do
  let [("max_cases", ca), ("max_certificate_bytes", cb), ("max_check_work", wo),
       ("max_constraints", co), ("max_groups", gr), ("max_queries", qu),
       ("max_rational_chars", ra), ("max_readings", re), ("max_request_bytes", rq),
       ("max_response_bytes", rs), ("max_splits", sp), ("max_terms", te),
       ("max_variables", va), ("timeout_ms", ti)] := fields j | throw .invalid
  let some vals := [va, gr, re, co, te, qu, cb, rq, rs, ra, ca, sp, wo, ti].mapM readNat |
    throw .invalid
  let ceilings := [64, 64, 16, 256, 4096, 64, 524288, 2097152, 1048576, 1000, 1024, 4096, 1000000, 60000]
  if !((vals.zip ceilings).all fun (n, ceiling) => 0 < n && n ≤ ceiling) then throw .limit
  let some limits := readLimits j | throw .invalid
  return limits

private def decodePremises (readings groups : List String) (limits : Limits)
    (j : Json) : Decoder (List (String × Premise)) := do
  let .arr entries := j | reject .invalid
  entries.toList.mapM (decodePremise readings groups limits.rationalChars limits.cases limits.splits)

private def premiseRoster (pairs : List (String × Premise)) : Decoder (List Premise) := do
  let names ← pairs.mapM fun pair => do
    visit
    return pair.1
  let rec checkOrder : List String → Decoder Unit
    | [] => pure ()
    | [_] => visit
    | a :: b :: rest => do
      visit
      ensureAs .roster (fun _ => a < b)
      checkOrder (b :: rest)
  checkOrder names
  pairs.mapM fun pair => do
    visit
    return pair.2

private def premiseBindings (j : Json) : Decoder Unit := do
  let .arr entries := j | reject .invalid
  for entry in entries do
    visit
    let [("certificate", _), ("groups", gs), ("key", .str key), ("max_cases", _),
         ("max_splits", _), ("reading", reading), ("verdict", _)] := fields entry | reject .invalid
    let expected := Json.mkObj [("groups", gs), ("reading", reading)]
    chargeJson expected
    ensureBinding (fun _ => BettongDigest.sha256 expected.compress == key)

/-- Count distinct query identities without constructing the quadratic roster. -/
private def requiredQueries (claim : Claim) : Decoder Nat := do
  match claim with
  | .feasible _ _ _ | .possible _ _ _ =>
    visit
    return 1
  | .infeasible _ gs =>
    let n ← listLength gs
    visit
    return if n == 0 then 1 else 2
  | .pairwise _ gs =>
    let n ← listLength gs
    visit
    if n == 0 then return 1
    visit
    if n == 1 then return 2
    visit
    if n == 2 then return 4
    visit
    visit
    visit
    visit
    visit
    return 2 + n + n * (n - 1) / 2
  | .minimal _ gs =>
    let n ← listLength gs
    visit
    if n == 0 then return 1
    visit
    if n == 1 then return 2
    visit
    return 2 + n
  | .impossibleAll rs gs =>
    let r ← listLength rs
    let g ← listLength gs
    visit
    if g == 0 then return r
    visit
    return 2 * r

private def optionalInvalid (action : Decoder α) : Decoder (Option α) := fun n =>
  match action n with
  | .ok (value, left) => .ok (some value, left)
  | .error (.invalid, left) => .ok (none, left)
  | .error failure => .error failure

/-- Count identities for syntactically valid selected groups before typed
validation, so a smaller frozen query limit takes precedence. -/
private def countAdmissible (plan : Json) : Decoder Nat := do
  let some (.arr entries) ← optionalField plan "readings" | reject .invalid
  let readings ← entries.toList.mapM decodeReading
  let names ← readings.mapM fun reading => do
    visit
    return reading.1
  strictlyOrdered names
  let mut count := 0
  for reading in readings do
    visit
    if reading.2 then
      visit
      count := count + 1
  return count

private def precheckQueryLimit (limits : Limits) (plan j : Json) : Decoder Unit := do
  let some (.str kind) ← optionalField j "kind" | return ()
  let some groups ← optionalField j "groups" | return ()
  let some names ← optionalInvalid (decodeIds groups) | return ()
  let n ← listLength names
  let count ← match kind with
    | "feasible" | "possible_some" => pure (some 1)
    | "infeasible" => do
      visit
      pure (some (if n == 0 then 1 else 2))
    | "minimal_conflict" => do
      visit
      if n == 0 then pure (some 1) else do
        visit
        if n == 1 then pure (some 2) else do
          visit
          pure (some (2 + n))
    | "pairwise_conflict" => do
      visit
      if n == 0 then pure (some 1) else do
        visit
        if n == 1 then pure (some 2) else do
          visit
          if n == 2 then pure (some 4) else do
            visit
            visit
            visit
            visit
            visit
            pure (some (2 + n + n * (n - 1) / 2))
    | "impossible_all" => do
      let some readings ← optionalInvalid (countAdmissible plan) | pure none
      visit
      if n == 0 then pure (some readings) else do
        visit
        pure (some (2 * readings))
    | _ => pure none
  if let some count := count then
    ensureLimit (fun _ => count ≤ limits.queries)

private def checked (action : Nat → Option (Bool × Nat)) : Decoder Unit := fun n =>
  match action n with
  | none => .error (.limit, 0)
  | some (false, left) => .error (.invalid, left)
  | some (true, left) => .ok ((), left)

private def typedClaim (plan : Plan) (claim : Claim) : Decoder Unit := do
  match claim with
  | .feasible _ _ point | .possible _ _ point =>
    let expected ← listLength plan.variables
    let actual ← listLength point
    ensure (fun _ => expected == actual)
  | _ => pure ()
  checked (BettongJoint.meterScope plan claim)

private def decodeBody (limits : Limits) (validFrame supported : Unit → Bool) (requestJson planJson claimJson premisesJson : Json) :
    Decoder (Plan × Claim × List Premise) := do
  planLimits limits planJson
  claimLimits limits claimJson
  premiseLimits limits premisesJson
  precheckQueryLimit limits planJson claimJson
  chargeJson requestJson
  ensureAs .invalid validFrame
  let (plan, readings, groups) ← decodePlan limits.rationalChars planJson
  let pairs ← decodePremises readings groups limits premisesJson
  let claim ← decodeClaim limits.rationalChars plan readings groups claimJson
  let required ← requiredQueries claim
  ensureLimit (fun _ => required ≤ limits.queries)
  checked (BettongJoint.meterCheckPlan plan)
  checked (BettongJoint.meterUnits plan plan.constraints)
  typedClaim plan claim
  ensureAs .unsupported supported
  planVersion planJson
  planBindings planJson
  premiseBindings premisesJson
  chargeJson requestJson
  ensureBinding (fun _ => sealMatches requestJson)
  chargeJson planJson
  ensureBinding (fun _ => sealMatches planJson)
  let premises ← premiseRoster pairs
  return (plan, claim, premises)

/- Extract the resource envelope from the canonical frame *before* parsing JSON.
No typed value, verdict or authority is inferred from these slices. Only the
top-level object and the limits object are split. Quoted delimiters, including
escaped quotes, cannot inject another limit. The typed reader checks equality
with the parsed record before it can reach the checker. -/
private def envelopeFields (s : String) : Option (List String) := do
  guard (s.startsWith "{" && s.endsWith "}")
  let mut depth := 0
  let mut quoted := false
  let mut escaped := false
  let mut start := 1
  let mut offset := 0
  let mut segments := []
  let bytes := s.toUTF8
  for byte in bytes do
    if quoted then
      if escaped then escaped := false
      else if byte == 92 then escaped := true
      else if byte == 34 then quoted := false
    else if byte == 34 then quoted := true
    else if byte == 123 || byte == 91 then depth := depth + 1
    else if byte == 125 || byte == 93 || byte == 44 then
      if depth == 1 then
        guard (segments.length < 14 && (byte == 44 || offset + 1 == bytes.size))
        let part ← String.fromUTF8? (bytes.extract start offset)
        segments := part :: segments
        start := offset + 1
      if byte != 44 then
        guard (depth > 0)
        depth := depth - 1
    offset := offset + 1
  guard (depth == 0 && !quoted && start == bytes.size)
  return segments.reverse

private def suffixValue (key part : String) : Option String := do
  let marker := "\"" ++ key ++ "\":"
  guard (part.startsWith marker)
  return (part.drop marker.length).toString

private def rawCounter (key : String) (parts : List String) : Option Nat := do
  let [token] := parts.filterMap (suffixValue key) | none
  guard (token.utf8ByteSize ≤ 10)
  let x ← token.toNat?
  guard (toString x == token)
  return x

private structure Envelope where
  request : String
  claim : String
  work : Nat
  requestBytes : Nat
  responseBytes : Nat

private def envelope (body : String) : Option Envelope := do
  let [claim, request, _, limits, _, _, _, _] ← envelopeFields body | none
  let raw ← suffixValue "digest" request
  guard (raw.utf8ByteSize == 66 && raw.startsWith "\"" && raw.endsWith "\"")
  let hash := ((raw.drop 1).dropEnd 1).toString
  guard (digest (.str hash))
  let parts ← envelopeFields (← suffixValue "limits" limits)
  return ⟨hash, ← suffixValue "claim" claim, ← rawCounter "max_check_work" parts,
    ← rawCounter "max_request_bytes" parts, ← rawCounter "max_response_bytes" parts⟩

/-- Parsing starts only after the lexical value count fits both limits. A
request outside its byte or work reservation receives a bound refusal without
calling the JSON parser, serializing the claim, or examining any evidence. -/
def readRequestBounded (line : String) : DecodeResult := Id.run do
  if line.utf8ByteSize > 2097152 || !line.endsWith "\n" then return .invalidFrame
  let body := (line.dropEnd 1).toString
  if body.contains '\r' || !readable body then return .invalidFrame
  let some header := envelope body | return .invalidFrame
  let ceiling := min header.work 1000000
  let refuse (reason : String) (used : Nat) :=
    DecodeResult.refused header.request (BettongDigest.sha256 header.claim) reason used
      (min header.responseBytes 1048576)
  if line.utf8ByteSize > header.requestBytes then return refuse "conclusion_limit" 0
  let some globalRemaining := preflightValues body body.utf8ByteSize | return .invalidFrame
  let parsed := body.utf8ByteSize - globalRemaining
  if parsed > ceiling then return refuse "conclusion_limit" ceiling
  let some j := (Json.parse body).toOption | return .invalidFrame
  let [("claim", claimJson), ("digest", .str requestHash), ("execution_freeze", freeze),
       ("limits", limitsJson), ("plan", planJson), ("premises", premisesJson),
       ("schema", .str schema), ("semantics", .str semantics)] := fields j | return .invalidFrame
  let limits ← match limitsResult limitsJson with
    | .ok value => pure value
    | .error reason => return refuse (failureCode reason) parsed
  if limits.work != header.work || limits.requestBytes != header.requestBytes ||
     limits.responseBytes != header.responseBytes || requestHash != header.request then
    return .invalidFrame
  let remaining := limits.work - parsed
  let validFrame := fun _ => j.compress == body && digest freeze
  let supported := fun _ => schema == "bettong.conclusion-request/1" && semantics == "joint-linear/1"
  let result := decodeBody limits validFrame supported j planJson claimJson premisesJson remaining
  match result with
  | .error (reason, left) => return refuse (failureCode reason) (limits.work - left)
  | .ok ((plan, claim, premises), left) =>
    return .ok ⟨plan, claim, premises, limits, requestHash, BettongDigest.sha256 header.claim, left⟩

/-- Compatibility reader for callers that only need a successful typed frame. -/
def readRequest (line : String) : Option Request :=
  match readRequestBounded line with
  | .ok request => some request
  | _ => none

/-- Construct a sealed refusal. This does not produce an acceptance. -/
def refusal (request : Request) (reason : String) (work : Nat) : String :=
  let body := [("accepted", Json.bool false), ("claim_digest", Json.str request.claimDigest),
    ("reason", Json.str reason), ("request_digest", Json.str request.requestDigest),
    ("schema", Json.str "bettong.conclusion-response/1"), ("semantics", Json.str "joint-linear/1"),
    ("work", toJson work)]
  let hash := BettongDigest.sha256 (Json.mkObj body).compress
  (Json.mkObj (("digest", Json.str hash) :: body)).compress ++ "\n"

end BettongConclusion
