import Lean.Data.Json
import Bettong.Total

/-!
# Reading a question

Nothing here is proven. It only has to be strict: whatever is not exactly in the expected form is `none`, and the
answer is then `false`.
-/

namespace Bettong
open Lean (Json)

/-- The only accepted text of a rational is the one Lean itself writes for it: lowest terms, no `+`, no `-0`, no
`a/1`. So the text is read loosely, written again and compared. -/
def readRat : Json → Option Rat
  | .str s => do
    guard (s.length ≤ 1000)
    let q ← match s.splitOn "/" with
      | [a] => Rat.ofInt <$> a.toInt?
      | [a, b] => mkRat <$> a.toInt? <*> b.toNat?
      | _ => none
    guard (toString q == s)
    return q
  | _ => none

def readInt : Json → Option Int
  | .num ⟨n, 0⟩ => some n
  | _ => none

def readNat (j : Json) : Option Nat := do (← readInt j).toNat?

def readList (item : Json → Option α) : Json → Option (List α)
  | .arr items => items.toList.mapM item
  | _ => none

/-- An object as its keys, in alphabetical order, and their values. -/
def fields : Json → List (String × Json)
  | .obj entries => entries.toList
  | _ => []

def readTerm : Json → Option (Nat × Rat)
  | .arr #[i, a] => return (← readNat i, ← readRat a)
  | _ => none

def readValue : Json → Option Value
  | .arr #[low, high, .bool whole] => return ⟨← limit low, ← limit high, whole⟩
  | _ => none
where
  limit : Json → Option (Option Rat)
    | .null => some none
    | j => some <$> readRat j

def readExtreme : Json → Option Extreme
  | .arr #[.str "max", members] => Extreme.mk true <$> readList readNat members
  | .arr #[.str "min", members] => Extreme.mk false <$> readList readNat members
  | _ => none

def readRelation : Json → Option Relation
  | .str "=" => some .eq
  | .str "<=" => some .le
  | .str ">=" => some .ge
  | _ => none

def readEquation : Json → Option Equation
  | .arr #[relation, values, extremes, constant] =>
    return ⟨← readRelation relation, ← readList readTerm values, ← readList readTerm extremes,
      ← readRat constant⟩
  | _ => none

def readProblem (j : Json) : Option Problem :=
  match fields j with
  | [("equations", equations), ("extremes", extremes), ("values", values)] =>
    return ⟨← readList readValue values, ← readList readExtreme extremes, ← readList readEquation equations⟩
  | _ => none

partial def readTree (j : Json) : Option Tree :=
  match fields j with
  | [("combine", terms)] => .combine <$> readList readTerm terms
  | [("high", high), ("low", low), ("split", .arr #[v, c])] => do
    let cut ← readRat c
    guard (cut.den == 1)
    return .split (← readNat v) cut.num (← readTree low) (← readTree high)
  | _ => none

def readOptional (item : Json → Option α) : Json → Option (Option α)
  | .null => some none
  | j => some <$> item j

def readText : Json → Option String
  | .str s => some s
  | _ => none

def readCell : Json → Option Cell
  | .null => some .missing
  | .bool false => some .notNumber
  | j => .num <$> readRat j

def readRecord : Json → Option Record
  | .arr #[numbers, codes] =>
    return ⟨← readList readCell numbers, ← readList (readOptional readText) codes⟩
  | _ => none

def readCodeFilter : Json → Option CodeFilter
  | .arr #[.str "code", field, keep, drop] =>
    return .code (← readNat field) (← readList readText keep) (← readList readText drop)
  | .arr #[.str "present", field] => .present <$> readNat field
  | _ => none

def readRange : Json → Option Range
  | .arr #[field, minus, atLeast, atMost] =>
    return ⟨← readNat field, ← readOptional readNat minus, ← readOptional readRat atLeast,
      ← readOptional readRat atMost⟩
  | _ => none

def readPart : Json → Option Part
  | .arr #[factor, table, field, codes, ranges] =>
    return ⟨← readRat factor, ← readNat table,
      ⟨← readOptional readNat field, ← readList readCodeFilter codes, ← readList readRange ranges⟩⟩
  | _ => none

/-- Refuse, before the JSON reader sees them, two things it cannot be trusted with. Nesting deeper than 10,000 could
exhaust the stack and lose the answers to the other lines. A number with an exponent, such as `1e9`, is written out
in full whatever its size, and `1e0` then looks like the whole number 1; no such number is ever valid here. -/
def readable (line : String) : Bool := Id.run do
  let mut depth := 0
  let mut inText := false
  let mut escaped := false
  let mut previous := ' '
  for c in line.toList do
    if inText then
      if escaped then escaped := false
      else if c == '\\' then escaped := true
      else if c == '"' then inText := false
    else if c == '"' then inText := true
    else if c == '[' || c == '{' then
      depth := depth + 1
      if depth > 10000 then return false
    else if c == ']' || c == '}' then depth := depth - 1
    else if (c == 'e' || c == 'E') && previous.isDigit then return false
    previous := c
  return true

/-- Whether the certificate shows the verdict for the problem. -/
def judge (p : Problem) (verdict : String) (certificate : Json) (maxCases maxSplits : Nat) : Option Bool := do
  match verdict, fields certificate with
  | "SAT", [("point", point)] => return checkPoint p (← readList readRat point)
  | "UNSAT", [("cases", cases)] =>
    let c ← readList readTree cases
    return withinLimits maxCases maxSplits p c && checkRefuted p c
  | _, _ => none

/-- The answer to one line. A limit below 0 allows as little as 0 does. -/
def answer (line : String) : Bool := Option.getD (dflt := false) do
  guard (readable line)
  let j ← (Json.parse line).toOption
  match fields j with
  | [("certificate", certificate), ("max_cases", maxCases), ("max_splits", maxSplits), ("problem", problem),
      ("verdict", .str verdict)] =>
    judge (← readProblem problem) verdict certificate (← readInt maxCases).toNat (← readInt maxSplits).toNat
  | [("certificate", certificate), ("max_cases", maxCases), ("max_splits", maxSplits), ("problem", problem),
      ("sums", sums), ("tables", tables), ("verdict", .str verdict)] =>
    let tables ← readList (readList readRecord) tables
    let p ← (← readProblem problem).fill tables (← readList (readList readPart) sums)
    judge p verdict certificate (← readInt maxCases).toNat (← readInt maxSplits).toNat
  | _ => none

end Bettong
