"""Bounded native execution for complete, undated fast frames.

The small-frame path keeps the agreed input and all certificates. It is
deliberately unavailable for frames beyond the declared integration bounds.
"""

import re
import secrets
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes as encode
from bettong.canonical import digest_of, file_sha256, loads_strict
from bettong.documents import compile_contract
from bettong.engine import PROTOCOL, Engine, _wire, evaluate, installed_engine, installed_proof
from bettong.errors import ValidationError
from bettong.evidence import check_evidence, declared_verdict, read_rows, replay_declared, replayer
from bettong.leanbridge import check_lines
from bettong.linear import Problem
from bettong.plan import check_frame, compile_plan
from bettong.rules import (
    _headline,
    _problem,
    _review,
    _sorted_rows,
    check_decision,
    checker_questions,
    decide,
    solver_work,
)
from bettong.trees import root

Doc = Mapping[str, Any]
MAX_PAIRS = 1024
MAX_BYTES = 8 << 20


def require(test: object, code: str = "native_mismatch") -> None:
    if not test:
        raise ValidationError(
            "Native execution failed a binding or agreement check.",
            code=code,
            next_action="Inspect the frozen inputs and the installed engine.",
        )


def active(contract: Doc) -> bool:
    return "x_native" in contract.get("extensions", {})


def binding(contract: Doc, *, offline: bool = False) -> Engine:
    pin = contract["extensions"]["x_native"]
    require(
        type(pin) is dict
        and pin.keys() == {"protocol", "binary", "version", "configuration", "proof", "checker"}
        and pin["protocol"] == PROTOCOL
        and type(pin["version"]) is str
        and all(
            type(pin[k]) is str and re.fullmatch("[0-9a-f]{64}", pin[k])
            for k in ("binary", "configuration", "proof", "checker")
        ),
        "native_binding_invalid",
    )
    engine = installed_engine()
    require(
        engine.version == pin["version"] and (offline or engine.sha256 == pin["binary"]), "engine_mismatch"
    )
    installed_proof(engine)
    return engine


def plan_for(contract: Doc) -> dict[str, Any]:
    plan = compile_plan(contract)
    require(
        contract["mode"] == "frozen"
        and not plan["dates"]
        and "none_because" not in contract["second_reader"]
        and "file" in contract["example"],
        "native_unsupported",
    )
    return plan


def validate_columns(contract: Doc, columns: Doc) -> None:
    _validate_columns(contract, columns, regression=False)


def _validate_columns(contract: Doc, columns: Doc, *, regression: bool) -> None:
    frame = columns["frame"]
    rows = columns["rows"]
    require(
        0 < len(frame) <= MAX_PAIRS and len(rows) <= 65536 and len(encode(columns)) <= MAX_BYTES,
        "native_limit",
    )
    require(frame == sorted(frame) and len({tuple(pair) for pair in frame}) == len(frame), "frame_mismatch")
    plan = plan_for(contract)
    counts = Counter(c for c, _ in frame)
    if regression:
        # A control can deliberately exercise just one of the contract's claims.
        for claim in plan["claims"]:
            counts.setdefault(claim["id"], 0)
    check_frame(plan, counts)
    units = {unit for _, unit in frame}
    fields = {t["id"]: {f["id"] for f in t["fields"]} for t in contract["tables"]}
    require(
        all(
            unit in units and table in fields and values.keys() == fields[table]
            for unit, table, _, _, values in rows
        ),
        "frame_mismatch",
    )
    require(
        columns["frame_root"] == root("synthetic-frame/1", map(encode, frame), units=True)
        and columns["row_root"] == root("synthetic-rows/1", map(encode, rows))
    )


def _batch(engine: Engine, plan: str, pending: Iterable[tuple[Problem | str, bool, dict[str, Any]]]) -> None:
    """Fill result slots in request order. The engine checks every reply ordinal and request hash."""
    problems: list[Problem] = []
    slots: list[tuple[bool, dict[str, Any]]] = []
    size = 0

    def flush() -> None:
        if not problems:
            return
        results = evaluate(engine, plan, problems, timeout=10)
        require(len(slots) == len(results), "native_mismatch")
        for (tested, slot), answer in zip(slots, results, strict=True):
            if answer["fits"] and not tested:
                slot.update(result="undecided", reason="value_not_tested")
            else:
                slot.update(result="fits" if answer["fits"] else "fails", reason="")
        problems.clear()
        slots.clear()

    for problem, tested, slot in pending:
        if isinstance(problem, str):
            require(problem != "problem_too_large", "native_limit")
            slot.update(result="undecided", reason=problem)
            continue
        cost = len(encode(_wire(problem))) + 1
        # Reserve the envelope including plan and protocol, and enforce the exact bound in evaluate.
        if len(problems) >= MAX_PAIRS or size + cost > MAX_BYTES - 512:
            flush()
            size = 0
        problems.append(problem)
        slots.append((tested, slot))
        size += cost
    flush()


def _without_proof(decision: Doc) -> dict[str, Any]:
    clean: dict[str, Any] = loads_strict(encode(decision))
    for entry in clean["readings"]:
        del entry["certificate"]
        if entry["wider"] is not None:
            del entry["wider"]["certificate"]
    return clean


def grouped(columns: Doc) -> dict[str, dict[str, list[dict[str, Any]]]]:
    groups: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(dict)
    for unit, table, source, ref, values in columns["rows"]:
        groups[unit].setdefault(table, []).append({"ref": ref, "source_sha256": source, "values": values})
    return groups


def compute(
    contract: Doc, columns: Doc, records: Iterable[Doc] | None = None, *, offline: bool = False
) -> list[dict[str, Any]]:
    """Recompute fast pairs and validate certified slow evidence against agreed columns."""
    return _compute(contract, columns, records, offline=offline, regression=False)


def _compute(
    contract: Doc, columns: Doc, records: Iterable[Doc] | None, *, offline: bool, regression: bool
) -> list[dict[str, Any]]:
    _validate_columns(contract, columns, regression=regression)
    engine = binding(contract, offline=offline)
    plan = plan_for(contract)
    rules = compile_contract(contract)
    routes = {claim["id"]: claim["route"] for claim in plan["claims"]}
    evidence: list[Doc] | None = None
    if "slow" in routes.values():
        require(records is not None, "native_unsupported")
        assert records is not None
        iterator = iter(records)
        evidence = []
        for _ in columns["frame"]:
            record = next(iterator, None)
            require(record is not None)
            assert record is not None
            evidence.append(record)
        require(next(iterator, None) is None)
    groups = grouped(columns)
    decisions: list[dict[str, Any]] = []
    inputs = []
    for index, (name, unit) in enumerate(columns["frame"]):
        rows = {t: groups[unit].get(t, []) for t in rules.claim_tables(name)}
        data = read_rows(rules, name, rows, entries=False)
        values = {k: [r["values"] for r in v] for k, v in rows.items()}
        seen: dict[str, str] = {}
        inputs.append((data, _sorted_rows(rules, values), seen))
        if routes[name] == "slow":
            assert evidence is not None
            record = evidence[index]
            check_evidence(record)
            stored = loads_strict(record["derivation"]["payload"])
            decisions.append(
                {
                    "unit": unit,
                    "claim": name,
                    "late": [],
                    "dropped": [],
                    "assurance": "direct",
                    "verdict": record["verdict"],
                    "decision": _without_proof(stored),
                    "slow_proof": digest_of(stored),
                }
            )
            continue
        decisions.append(
            {
                "unit": unit,
                "claim": name,
                "late": [],
                "dropped": [],
                "assurance": "direct",
                "decision": {
                    "readings": [{"id": r.id, "wider": None} for r in rules.claims[name].readings],
                    "review": [],
                },
            }
        )

    def pending(radius: int) -> Iterable[tuple[Problem | str, bool, dict[str, Any]]]:
        for result, (_, ordered, cache) in zip(decisions, inputs, strict=True):
            if routes[result["claim"]] == "slow":
                continue
            claim = rules.claims[result["claim"]]
            decision = result["decision"]
            if radius == 2 and decision["verdict"] != "UNSAT":
                continue
            for reading, slot in zip(claim.readings, decision["readings"], strict=True):
                if radius == 2:
                    slot["wider"] = {}
                    slot = slot["wider"]
                yield (*_problem(rules, claim, reading, ordered, radius, cache), slot)

    _batch(engine, plan["digest"], pending(1))
    for result, (data, _, _) in zip(decisions, inputs, strict=True):
        if routes[result["claim"]] == "slow":
            continue
        decision = result["decision"]
        decision["verdict"], decision["reason"] = _headline(decision["readings"], ())
        result["verdict"] = declared_verdict(data, decision).value
    _batch(engine, plan["digest"], pending(2))
    for result in decisions:
        if routes[result["claim"]] == "slow":
            continue
        decision = result["decision"]
        if decision["verdict"] == "UNSAT":
            decision["review"] = _review(
                rules.claims[result["claim"]], [r["wider"]["result"] for r in decision["readings"]]
            )
    if evidence is not None:
        verify_records(contract, columns, decisions, evidence, _evidence_only=True)
    require(binding(contract, offline=offline) == engine)
    return decisions


def roots(contract: Doc, columns: Doc, decisions: Sequence[Doc]) -> dict[str, str]:
    return {
        "schema": "bettong.native/1",
        "plan": plan_for(contract)["digest"],
        "frame": columns["frame_root"],
        "rows": columns["row_root"],
        "sources": digest_of(sorted({r[2] for r in columns["rows"]})),
        "results": root("bettong.native/1.results", map(encode, decisions), units=True),
    }


def verify_records(
    contract: Doc,
    columns: Doc,
    decisions: Sequence[Doc],
    records: Iterable[Doc],
    *,
    checker: Path | None = None,
    remaining: Callable[[], float] | None = None,
    spent: list[int] | None = None,
    _evidence_only: bool = False,
) -> int:
    """Check complete evidence, including every source and nondecisive reading."""
    under = replayer(contract)
    rules = under.rules
    groups = grouped(columns)
    routes = {claim["id"]: claim["route"] for claim in plan_for(contract)["claims"]}
    require(_evidence_only or checker is not None or "slow" not in routes.values(), "native_unsupported")
    require(len(decisions) == len(columns["frame"]))
    questions: list[bytes] = []
    size, asked = 0, 0
    if checker:
        expected = contract["extensions"]["x_native"]["checker"]

    def ask() -> None:
        nonlocal size, asked
        assert checker is not None
        require(file_sha256(checker) == expected)
        limit = min(60, remaining()) if remaining else 60
        require(all(check_lines([str(checker.resolve())], limit, questions)))
        if spent is not None:
            spent.append(len(questions))
        asked += len(questions)
        questions.clear()
        size = 0

    iterator = iter(records)
    for pair, result in zip(columns["frame"], decisions, strict=True):
        record = next(iterator, None)
        if record is None:
            raise ValidationError(
                "Native evidence is incomplete.",
                code="native_mismatch",
                next_action="Restore the complete set of evidence packs.",
            )
        name, unit = pair
        check_evidence(record)
        require(not replay_declared(record, under, timeout_seconds=None).unproven)
        subject = record["subject"]
        require(result.get("assurance") == "direct" and subject == {"ref": unit, "grain": {"claim_id": name}})
        require([subject["grain"]["claim_id"], subject["ref"]] == [result["claim"], result["unit"]] == pair)
        require(record["verdict"] == record["with_late"] == result["verdict"])
        require(
            record["late"] == result["late"]
            and record["dropped"] == result["dropped"]
            and not record.get("left_out")
        )
        for table in rules.claim_tables(name):
            require(
                Counter(map(encode, groups[unit].get(table, [])))
                == Counter(map(encode, record["rows"][table]))
            )
        stored = loads_strict(record["derivation"]["payload"])
        require(result["decision"] == _without_proof(stored))
        if routes[name] == "slow":
            require(result.get("slow_proof") == digest_of(stored))
        else:
            require("slow_proof" not in result)
        if checker:
            values = {k: [r["values"] for r in v] for k, v in record["rows"].items()}
            timeout = contract["solver"]["timeout_seconds"]
            fresh = decide(
                rules, name, values, timeout_seconds=min(timeout, remaining()) if remaining else timeout
            )
            if spent is not None:
                spent.append(solver_work(fresh)[0])
            require(
                check_decision(rules, name, values, fresh) and _without_proof(fresh) == result["decision"]
            )
            checked_decision = stored if routes[name] == "slow" else fresh
            lines = list(checker_questions(rules, name, values, checked_decision))
            expected_questions = sum(
                part["result"] in ("fits", "fails") or part["reason"] == "value_not_tested"
                for entry in result["decision"]["readings"]
                for part in (entry, entry["wider"])
                if part is not None
            )
            require(len(lines) == expected_questions, "native_sample_invalid")
            require(bool(lines) or result["verdict"] not in ("SAT", "UNSAT"))
            for line in lines:
                questions.append(line)
                size += len(line)
                if len(questions) == 128 or size >= 1 << 24:
                    ask()
    require(next(iterator, None) is None)
    if checker:
        if questions:
            ask()
        require(file_sha256(checker) == expected)
    return asked


def verifier_salt() -> str:
    return secrets.token_hex(32)


def sample(columns: Doc, checks: int, truth: str, *, salt: str) -> dict[str, Any]:
    """All units are selected for the bounded route, including every claim on them."""
    require(re.fullmatch("[0-9a-f]{64}", salt), "native_sample_invalid")
    counts = Counter(name for name, _ in columns["frame"])
    units = sorted({u for _, u in columns["frame"]}, key=lambda u: digest_of([salt, u]))
    return {
        "algorithm": "all-units-sha256/1",
        "salt": salt,
        "population": columns["frame_root"],
        "selected": digest_of(units),
        "units": len(units),
        "pairs": len(columns["frame"]),
        "lean": checks,
        "truth": truth,
        "by_claim": {
            name: {"attempted": count, "completed": count, "excluded": 0}
            for name, count in sorted(counts.items())
        },
        "exclusions": [],
    }


def _pinned(folder: Path, name: str, expected: str) -> bytes:
    from bettong.second import open_listed, path_problem

    require(type(name) is str and not path_problem(name, set()), "native_binding_invalid")
    try:
        with open_listed(folder, name) as f:
            data = f.read(MAX_BYTES + 1)
    except OSError:
        require(False, "native_binding_invalid")
        raise
    from bettong.canonical import sha256_hex

    require(len(data) <= MAX_BYTES and sha256_hex(data) == expected, "native_binding_invalid")
    return data


def configuration(contract: Doc, folder: Path) -> dict[str, Any]:
    """Check the private file inventory pinned before acquisition."""
    pin = contract["extensions"]["x_native"]
    spec = loads_strict(_pinned(folder, "native.json", pin["configuration"]))
    proof = loads_strict(_pinned(folder, "proof.json", pin["proof"]))
    receipt = installed_proof(installed_engine())
    require(
        type(proof) is dict
        and all(
            proof.get(k) == receipt[k] for k in ("theorem", "checker", "engine", "lean", "axioms", "checked")
        ),
        "native_binding_invalid",
    )
    require(
        type(spec) is dict
        and spec.keys() == {"schema", "programs", "editions", "checker", "frame"}
        and spec["schema"] == "bettong.readers/1"
        and len(spec["programs"]) == 2
        and proof["theorem"] == "Bettong.Fast.normalized_range_iff_fits"
        and proof["checker"] == pin["checker"]
        and proof["engine"] == pin["binary"]
        and proof["checked"] is True
        and proof["axioms"] == ["propext", "Classical.choice", "Quot.sound"]
        and Path(spec["checker"]).is_absolute()
        and file_sha256(Path(spec["checker"])) == pin["checker"],
        "native_binding_invalid",
    )
    return dict(spec)


def input_set(contract: Doc, folder: Path, sources: Sequence[Doc]) -> tuple[dict[str, Any], dict[str, Any]]:
    spec = configuration(contract, folder)
    actual = sorted((s["id"], s["sha256"]) for s in sources)
    matches = [e for e in spec["editions"] if sorted((v["id"], v["sha256"]) for v in e["sources"]) == actual]
    require(len(matches) == 1, "native_binding_invalid")
    return spec, matches[0]


def reference_rows(decisions: Sequence[Doc]) -> list[list[Any]]:
    actual = []
    for result in decisions:
        d = result["decision"]
        if len(d["readings"]) != 1:
            require(len(d["readings"]) > 1, "native_unsupported")
            actual.append(
                [
                    result["unit"],
                    result["claim"],
                    result["verdict"],
                    d["reason"],
                    "bettong.native.reference/2",
                    [
                        [
                            r["id"],
                            r["result"],
                            r["reason"],
                            None if r["wider"] is None else [r["wider"]["result"], r["wider"]["reason"]],
                        ]
                        for r in d["readings"]
                    ],
                    sorted(d["review"]),
                ]
            )
            continue
        r = d["readings"][0]
        wider = r["wider"] or {}
        actual.append(
            [
                result["unit"],
                result["claim"],
                result["verdict"],
                d["reason"],
                r["result"],
                r["reason"],
                wider.get("result", ""),
                wider.get("reason", ""),
                ",".join(sorted(d["review"])),
                "",
            ]
        )
    return actual


def check_truth(decisions: Sequence[Doc], folder: Path, edition: Doc, *, salt: str) -> str:
    """Visit every claim on each unit in the verifier's fresh sample order."""
    expected = edition["truth"]
    truth = loads_strict(_pinned(folder, expected["file"], expected["sha256"]))
    actual = reference_rows(decisions)
    require(len(truth) == len(actual), "reference_mismatch")
    for i in sorted(range(len(actual)), key=lambda i: (digest_of([salt, actual[i][0]]), actual[i][1])):
        require(truth[i] == actual[i], "reference_mismatch")
    return digest_of(truth)


def sample_valid(columns: Doc, receipt: Doc, results: Sequence[Doc]) -> None:
    require(
        type(receipt.get("salt")) is str and re.fullmatch("[0-9a-f]{64}", receipt["salt"]),
        "native_sample_invalid",
    )
    units = sorted({u for _, u in columns["frame"]}, key=lambda u: digest_of([receipt["salt"], u]))
    checks = sum(
        item["result"] in ("fits", "fails") or item["reason"] == "value_not_tested"
        for result in results
        for entry in result["decision"]["readings"]
        for item in (entry, entry["wider"])
        if item is not None
    )
    require(
        encode(receipt) == encode(sample(columns, checks, receipt["truth"], salt=receipt["salt"]))
        and receipt["algorithm"] == "all-units-sha256/1"
        and receipt["population"] == columns["frame_root"]
        and receipt["selected"] == digest_of(units)
        and receipt["units"] == len(units)
        and receipt["pairs"] == len(results) == len(columns["frame"])
        and receipt["lean"] == checks
        and receipt["exclusions"] == [],
        "native_sample_invalid",
    )


def validate_attestation(contract: Doc, columns: Doc, decisions: Sequence[Doc], attestation: Doc) -> None:
    pin = contract["extensions"]["x_native"]
    receipt = attestation.get("native")
    require(isinstance(receipt, dict), "native_sample_invalid")
    assert isinstance(receipt, dict)
    require(
        receipt["engine"] == pin["binary"]
        and receipt["proof"] == pin["proof"]
        and receipt["checker"] == pin["checker"]
        and receipt["roots"] == digest_of(roots(contract, columns, decisions))
    )
    sample_valid(columns, receipt["sample"], decisions)
    require(digest_of(reference_rows(decisions)) == receipt["sample"]["truth"], "native_sample_invalid")


def check_regression(
    contract: Doc,
    rows: list[list[Any]],
    expected: Mapping[tuple[str, str], str],
    records: Iterable[Doc] | None = None,
) -> str:
    """Run a frozen set of golden cases or controls through the installed evaluator."""
    frame = [list(key) for key in sorted(expected)]
    columns = {
        "frame": frame,
        "rows": rows,
        "frame_root": root("synthetic-frame/1", map(encode, frame), units=True),
        "row_root": root("synthetic-rows/1", map(encode, rows)),
    }
    results = _compute(contract, columns, records, offline=False, regression=True)
    require(
        {(r["claim"], r["unit"]): r["verdict"] for r in results} == expected, "native_regression_mismatch"
    )
    return digest_of(results)
