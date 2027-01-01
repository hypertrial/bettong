import Bettong.Frames
import Bettong.Read
import Bettong.Correspondence

namespace Reports

/-- Parse only the canonical decimal spelling produced by Lean's integer printer. -/
def integer (s : String) : Option Int := do
  let n ← s.toInt?
  if toString n == s then some n else none

def answer (line : String) : Bool := Id.run do
  let fields := line.splitOn " "
  let some values := fields.mapM integer | return false
  let n :: width :: hit :: rest := values | return false
  let some count := n.toNat? | return false
  let some w := width.toNat? | return false
  if count < 1 || count > 64 || w < 1 || w > count || (hit != 0 && hit != 1) || rest.length != 3 * count then
    return false
  let target := rest.take count
  let candidate := (rest.drop count).take count
  let differences := (rest.drop (2 * count)).take count
  return BettongCorrespondence.reportCheck w (hit == 1) target candidate differences

end Reports

partial def loop (reports batch : Bool) : IO Unit := do
  let line ← (← IO.getStdin).getLine
  unless line.isEmpty do
    let output ← IO.getStdout
    let reportLine := if line.endsWith "\n" then (line.dropEnd 1).toString else line
    if batch then
      match reportLine.splitOn "\t" with
      | [_, question] =>
        output.putStrLn (reportLine ++ "\t" ++ toString (Bettong.answer (question ++ "\n")))
      | _ => throw (IO.userError "invalid batch frame")
    else
      output.putStrLn (toString (if reports then Reports.answer reportLine else Bettong.answer line))
    output.flush
    loop reports batch

def main (args : List String) : IO UInt32 := do
  if args == ["--conclusions-v1"] then return ← BettongConclusion.run
  if args == [] then loop false false
  else if args == ["--batch-v1"] then loop false true
  else if args == ["--reports-v1"] then loop true false
  else throw (IO.userError "unknown arguments")
  return 0
