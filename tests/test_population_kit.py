"""A transported projection must replay the independently committed population search."""

import os
import time

import pytest
from test_population_check import candidate as candidate
from test_population_check import invoke

from bettong.errors import BettongError
from bettong.population_replay import replay_projection
from bettong.population_transfer import export_projection, projection_digest


@pytest.fixture
def kit_case(request, tmp_path):
    candidate = request.getfixturevalue("candidate")
    spec, root, targets, candidates, head, verification = candidate
    event = invoke(candidate)
    files = {name: root / name for name in ("contract.json", "history.jsonl", "result.json", "results.jsonl")}
    files.update(
        dict(
            zip(
                ("target-a.tsv", "target-b.tsv", "candidate-a.tsv", "candidate-b.tsv"),
                (*targets, *candidates),
                strict=True,
            )
        )
    )
    files["verification.jsonl"] = verification
    for path in files.values():
        path.chmod(0o600)
        path.parent.chmod(0o700)
    scratch = tmp_path / "scratch"
    scratch.mkdir(mode=0o700)
    return spec, files, head, event["hash"], tmp_path / "kit", scratch


def export(case, *, trusted=None, reserve=lambda _: None):
    _, files, _, _, dest, _ = case
    deadline = time.monotonic() + 30
    digest = trusted if trusted is not None else projection_digest(files, deadline=deadline)
    export_projection(files, dest, trusted=digest, deadline=deadline, reserve=reserve)
    return digest


def replay(case, *, head=None, verifier_head=None):
    spec, _, candidate_head, verified, dest, scratch = case
    return replay_projection(
        spec, dest, "widget-study", head or candidate_head, verifier_head or verified, scratch
    )


def test_export_and_fresh_offline_replay(kit_case):
    reservations = []
    digest = export(kit_case, reserve=reservations.append)
    assert reservations and reservations[0] > 0
    assert replay(kit_case)["hash"] == kit_case[3]
    export(
        kit_case, trusted=digest, reserve=lambda _: pytest.fail("identical delivery must not reserve again")
    )
    assert replay(kit_case)["hash"] == kit_case[3]


@pytest.mark.parametrize(
    "name",
    [
        "contract.json",
        "history.jsonl",
        "result.json",
        "results.jsonl",
        "target-a.tsv",
        "target-b.tsv",
        "candidate-a.tsv",
        "candidate-b.tsv",
        "verification.jsonl",
    ],
)
@pytest.mark.parametrize("fault", ["missing", "damaged"])
def test_replay_rejects_missing_or_damaged_evidence(kit_case, name, fault):
    export(kit_case)
    path = kit_case[4] / name
    if fault == "missing":
        path.unlink()
    else:
        path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises((BettongError, OSError, ValueError)):
        replay(kit_case)


def test_extra_file_and_aliased_evidence_refused(kit_case):
    export(kit_case)
    dest = kit_case[4]
    extra = dest / "extra"
    extra.write_bytes(b"extra")
    with pytest.raises((BettongError, OSError)):
        replay(kit_case)
    extra.unlink()
    (dest / "target-b.tsv").unlink()
    os.link(dest / "target-a.tsv", dest / "target-b.tsv")
    with pytest.raises((BettongError, OSError)):
        replay(kit_case)


@pytest.mark.parametrize("which", ["candidate", "verifier"])
def test_replay_rejects_stale_trusted_heads(kit_case, which):
    export(kit_case)
    with pytest.raises((BettongError, OSError)):
        replay(kit_case, **{("head" if which == "candidate" else "verifier_head"): "0" * 64})


def test_transport_rejects_wrong_binding_and_conflicting_destination(kit_case):
    with pytest.raises(BettongError):
        export(kit_case, trusted="0" * 64)
    assert not kit_case[4].exists()
    export(kit_case)
    target = kit_case[4] / "result.json"
    target.write_bytes(b"conflict")
    with pytest.raises((BettongError, OSError)):
        export(kit_case)
    assert target.read_bytes() == b"conflict"


def test_interruption_before_publish_cleans_stage_and_retry_succeeds(kit_case, monkeypatch):
    import bettong.population_transfer as transfer

    real = transfer._publish

    def interrupted(*args):
        raise OSError("interrupted before publish")

    monkeypatch.setattr(transfer, "_publish", interrupted)
    with pytest.raises(OSError):
        export(kit_case)
    assert not kit_case[4].exists()
    assert not list(kit_case[4].parent.glob(".bettong-projection-*"))
    monkeypatch.setattr(transfer, "_publish", real)
    export(kit_case)
    replay(kit_case)


def test_interruption_after_publish_allows_verified_retry(kit_case, monkeypatch):
    import bettong.population_transfer as transfer

    real = transfer._publish

    def interrupted(*args):
        real(*args)
        raise OSError("interrupted after publish")

    monkeypatch.setattr(transfer, "_publish", interrupted)
    with pytest.raises(OSError):
        export(kit_case)
    monkeypatch.setattr(transfer, "_publish", real)
    export(kit_case)
    replay(kit_case)


def test_expired_deadline_and_reservation_failure_do_not_publish(kit_case):
    _, files, _, _, dest, _ = kit_case
    with pytest.raises(BettongError):
        projection_digest(files, deadline=time.monotonic() - 1)

    def refuse(_):
        raise OSError("reservation refused")

    with pytest.raises(OSError):
        export(kit_case, reserve=refuse)
    assert not dest.exists()


def test_existing_delivery_rejects_self_and_partial_source_overlap(kit_case):
    export(kit_case)
    _, files, _, _, dest, _ = kit_case
    deadline = time.monotonic() + 30
    trusted = projection_digest(files, deadline=deadline)
    independent = dict(files)
    export_projection(independent, dest, trusted=trusted, deadline=deadline, reserve=lambda _: None)
    for sources in (
        {name: dest / name for name in files},
        {**files, "target-a.tsv": dest / "target-a.tsv"},
    ):
        with pytest.raises((BettongError, OSError)):
            export_projection(sources, dest, trusted=trusted, deadline=deadline, reserve=lambda _: None)
    assert replay(kit_case)["hash"] == kit_case[3]


def test_budget_reserves_large_file_overallocation():
    from bettong.population_transfer import _budget

    mib = 1024 * 1024
    sizes = [64 * mib, 64 * mib + 1, 100 * mib, 1]
    baseline = 1048576 + sum(65536 + ((size + 4095) // 4096) * 4096 for size in sizes)
    assert _budget(sizes) >= baseline + 2 * 16 * mib
    assert _budget([64 * mib + 1, 64 * mib + 1]) >= _budget([64 * mib + 1]) + 64 * mib + 16 * mib


def test_allocation_at_reservation_is_refused_before_publish(kit_case, monkeypatch):
    import bettong.population_transfer as transfer

    reserved = []
    monkeypatch.setattr(transfer, "_blocks", lambda _: reserved[0])
    with pytest.raises(BettongError):
        export(kit_case, reserve=reserved.append)
    assert reserved
    assert not kit_case[4].exists()
    assert not list(kit_case[4].parent.glob(".bettong-projection-*"))


def test_population_command_requires_the_external_pins_and_redacts_paths(kit_case, capsys):
    import hashlib
    import json

    from bettong.cli import main

    _, files, head, verifier, dest, scratch = kit_case
    export(kit_case)
    args = [
        "population",
        str(dest),
        "--json",
        "--debug",
        "--contract-digest",
        hashlib.sha256(files["contract.json"].read_bytes()).hexdigest(),
        "--investigation",
        "widget-study",
        "--candidate-head",
        head,
        "--verifier-head",
        verifier,
        "--scratch",
        str(scratch),
    ]
    assert main(args) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["data"] == {"scope": "projected_population_only", "recounted": True}
    assert "widget-study" not in captured.out + captured.err
    for option in ("--contract-digest", "--investigation", "--candidate-head", "--verifier-head"):
        altered = args.copy()
        altered[args.index(option) + 1] = "0" * 64
        assert main(altered) != 0
        captured = capsys.readouterr()
        assert "widget-study" not in captured.out + captured.err
        assert str(dest) not in captured.out + captured.err
        assert not json.loads(captured.out)["data"]
    (dest / "results.jsonl").unlink()
    assert main(args) != 0
    captured = capsys.readouterr()
    assert str(dest) not in captured.out + captured.err


def test_reviewed_projection_replay_checks_actual_session_identities(kit_case):
    import hashlib
    from dataclasses import asdict

    from test_population_check import OPERATOR, VERIFIER

    from bettong.canonical import canonical_json_bytes, digest_of
    from bettong.ledger import Actor
    from bettong.population_replay import replay_reviewed

    export(kit_case)
    spec, _, head, verified, dest, scratch = kit_case
    reviewer = Actor("falsifier", "independent-reviewer", "review-session")

    def counts(pin):
        return dict(
            projection_rows=pin.rows,
            raw_total=pin.rows + 1,
            retained=pin.rows,
            excluded=1,
            unexplained=0,
            exclusion_reasons={"missing identifier": 1},
        )

    evidence = {k: k.encode() for k in ("inventory", "decoding", "coordinates", "controls", "findings")}
    evidence["coverage"] = canonical_json_bytes(
        dict(
            schema="bettong.population.coverage/2",
            targets=counts(spec.targets),
            candidates=counts(spec.candidates),
            documented_gaps=["unavailable slot"],
        )
    )
    review = canonical_json_bytes(
        dict(
            schema="bettong.population.review/1",
            investigation="widget-study",
            candidate_head=head,
            contract=digest_of({"schema": "bettong.population/1", **asdict(spec)}),
            provenance=spec.provenance,
            targets=asdict(spec.targets),
            candidates=asdict(spec.candidates),
            reviewer=reviewer.to_dict(),
            decision="PASS",
            evidence={k: hashlib.sha256(v).hexdigest() for k, v in evidence.items()},
        )
    )

    def run(operator=OPERATOR, verifier=VERIFIER):
        return replay_reviewed(
            spec,
            dest,
            "widget-study",
            head,
            verified,
            scratch,
            operator=operator,
            verifier=verifier,
            reviewer=reviewer,
            review=review,
            review_digest=hashlib.sha256(review).hexdigest(),
            evidence=evidence,
        )

    result = run()
    assert result["raw_recomputed"] is False
    assert (result["candidate_head"], result["verifier_head"]) == (head, verified)
    for wrong in (
        dict(operator=Actor("operator", "other", "a")),
        dict(verifier=Actor("verifier", "other", "b")),
    ):
        with pytest.raises(BettongError) as error:
            run(**wrong)
        assert error.value.code == "population_invalid"
    evidence["controls"] = b"changed"
    with pytest.raises(BettongError) as error:
        run()
    assert error.value.code == "population_invalid"
