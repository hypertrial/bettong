import Bettong.Conclusion
import Bettong.Disposition

/-! Framing for the offline joint checker. Authorization, installation identity,
deadline enforcement and durable receipts belong to the caller. -/
namespace BettongConclusion
open Lean BettongJoint

private abbrev Result := Except UInt32

private def response (request claim : String) (reason : Option String)
    (work maxBytes : Nat) : Result String := do
  let body := [("accepted", Json.bool reason.isNone), ("claim_digest", Json.str claim),
    ("reason", toJson reason), ("request_digest", Json.str request),
    ("schema", Json.str "bettong.conclusion-response/1"), ("semantics", Json.str "joint-linear/1"),
    ("work", toJson work)]
  let hash := BettongDigest.sha256 (Json.mkObj body).compress
  let line := (Json.mkObj (("digest", Json.str hash) :: body)).compress ++ "\n"
  if line.utf8ByteSize > maxBytes then throw 65
  return line

private def code : Refusal → String
  | .invalid => "conclusion_invalid"
  | .roster => "conclusion_roster"
  | .evidence => "conclusion_evidence_invalid"

-- Used only to classify a failed roster check. Erase verdicts and compare
-- both directions, preserving duplicate detection and all charges.
private def sameQueries (r : Request) : Metered Bool :=
  meterBind (meterRoster r.claim) fun expected =>
  meterBind (meterMap (fun req : Requirement => (req.1, true)) expected) fun keys =>
  meterBind (meterQueries r.premises) fun queries =>
  meterBind (meterMap (fun query => (query, true)) queries) fun supplied =>
  meterRosterLists keys supplied queries

private def typedResponse (r : Request) : Result String := do
  let reply := fun reason work =>
    response r.requestDigest r.claimDigest reason work r.limits.responseBytes
  match disposition r.plan r.claim r.premises r.remainingWork with
  | none => reply (some "conclusion_limit") r.limits.work
  | some (some .roster, remaining) =>
    match sameQueries r remaining with
    | none => reply (some "conclusion_limit") r.limits.work
    | some (present, left) =>
      reply (some (code (if present then .evidence else .roster))) (r.limits.work - left)
  | some (reason, remaining) =>
    if remaining > r.remainingWork || r.remainingWork > r.limits.work then throw 64
    reply (reason.map code) (r.limits.work - remaining)

private def decode (line : String) : Result (String × String) := do
  match readRequestBounded line with
  | .invalidFrame => throw 64
  | .refused digest claim reason work limit =>
    return (digest, ← response digest claim (some reason) work limit)
  | .ok r => return (r.requestDigest, ← typedResponse r)

/-- Buffer the bounded invocation until every frame has a sealed answer.
An input with no usable binding invalidates the invocation as a whole. -/
private def batch (bytes : ByteArray) : Result String := do
  if bytes.isEmpty then throw 64
  let mut count := 0
  for byte in bytes do
    if byte == 10 then
      count := count + 1
      if count > 64 then throw 65
  let some text := String.fromUTF8? bytes | throw 64
  unless text.endsWith "\n" do throw 64
  let mut seen := []
  let mut out := ""
  for line in (text.dropEnd 1).toString.splitOn "\n" do
    if line.isEmpty then throw 64
    let (digest, reply) ← decode (line ++ "\n")
    if seen.contains digest then throw 64
    seen := digest :: seen
    out := out ++ reply
    if out.utf8ByteSize > 1048576 then throw 65
  return out

def run : IO UInt32 := do
  let input ← IO.getStdin
  let mut data := ByteArray.empty
  repeat
    let chunk ← input.read 65536
    if chunk.isEmpty then break
    if data.size + chunk.size > 2097152 then
      return 65
    data := data ++ chunk
  match batch data with
  | .error status => return status
  | .ok replies =>
    let output ← IO.getStdout
    output.write replies.toUTF8
    output.flush
    return 0

end BettongConclusion
