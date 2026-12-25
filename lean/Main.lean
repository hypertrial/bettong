import Bettong.Read

/-- Answer every line of the input with one line, `true` or `false`, in the same order. -/
partial def main : IO Unit := do
  let line ← (← IO.getStdin).getLine
  unless line.isEmpty do
    let output ← IO.getStdout
    output.putStrLn (toString (Bettong.answer line))
    output.flush
    main
