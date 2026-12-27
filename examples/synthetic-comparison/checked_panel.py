"""Private, synthetic rehearsal. Each participant uses a separate invocation."""

import argparse
import hashlib
from pathlib import Path

from bettong import reports
from bettong.canonical import canonical_json_bytes
from bettong.ledger import Actor, Ledger
from bettong.store import Store

SOURCE = b"target,10,20,30\nfirst,10,20,40\nsecond,10,20,30\n"
READERS = (
    b"""import json
from pathlib import Path
out=[]
for i, line in enumerate(Path('0.raw').read_bytes().decode('ascii').splitlines(),1):
    name,*values=line.split(',')
    out.append([name,name,'panel/'+str(i),values,list(map(int,values))])
print(json.dumps(out))
""",
    b"""import csv,json
rows=[]
with open('0.raw',encoding='ascii',newline='') as stream:
    for number,(key,x,y,z) in enumerate(csv.reader(stream, strict=True),1):
        rows.append([key,key,f'panel/{number}',[x,y,z],[int(x),int(y),int(z)]])
print(json.dumps(rows))
""",
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def declaration() -> bytes:
    return canonical_json_bytes(
        dict(
            schema="bettong.reports.lean/1",
            investigation="panel",
            edition="one",
            names=["length", "width", "control"],
            units=["mm"] * 3,
            fields=2,
            sources=[["panel", sha(SOURCE), len(SOURCE)]],
            readers=list(map(sha, READERS)),
            frame=[
                [name, name, f"panel/{i}", [[1, 0, 1]] * 3]
                for i, name in enumerate(("target", "first", "second"), 1)
            ],
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["declare", "operator", "verifier", "export", "replay"])
    parser.add_argument("path", type=Path)
    parser.add_argument("--pin", help="contract hash for operator or bundle hash for replay")
    parser.add_argument("--head", help="trusted ledger head supplied independently")
    parser.add_argument("--agent")
    parser.add_argument("--session")
    args = parser.parse_args()
    path = args.path.resolve()
    if args.phase == "declare":
        print(sha(declaration()))
        return
    if args.phase == "replay":
        result = reports.replay_bundle(path.read_bytes(), args.pin, args.head, READERS)
        if result["matches"] != ["first", "second"] or result["differences"] != [
            [0, 0, -10],
            [0, 0, 0],
        ]:
            raise ValueError("unexpected panel comparison")
        print(canonical_json_bytes(result).decode())
        return
    if args.phase == "operator":
        path.mkdir(mode=0o700)
    elif not path.is_dir():
        parser.error("expected a previous operator run")
    ledger = Ledger(path / "ledger.jsonl")
    with Store(path / "store", max_total_bytes=1 << 20) as store:
        if args.phase == "export":
            bundle = reports.export(store, ledger, args.head, READERS)
            with (path / "bundle").open("xb") as file:
                file.write(bundle)
            print(sha(bundle))
            return
        if not args.agent or not args.session:
            parser.error("supply the acting agent and session")
        actor = Actor(args.phase, args.agent, args.session)
        if args.phase == "operator":
            head = reports.freeze(store, ledger, actor, declaration(), args.pin, (SOURCE,))
            print(reports.commit(store, ledger, actor, head, READERS))
        else:
            print(reports.recheck(store, ledger, actor, args.head, READERS))


if __name__ == "__main__":
    main()
