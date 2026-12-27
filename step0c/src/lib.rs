//! Local feasibility executable. No public command or production evidence format.
mod input;
mod pool;
mod rules;
mod tree;
use anyhow::{Context, Result, ensure};
use input::{DAILY, FRAME, HOURLY, Rows};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    env,
    fs::{self, File},
    io::{BufWriter, Read, Write},
    path::Path,
};
use tree::{Tree, cell, hash, hex, leaf};

const CLAIMS: [&str; 2] = ["daily-max", "daily-mean"];
const ANSWERS: [&str; 10] = [
    "unit",
    "claim",
    "verdict",
    "reason",
    "reading",
    "reading_reason",
    "wider",
    "wider_reason",
    "review",
    "exclusions",
];

fn flush(tree: &mut Tree, part: &str, buffers: &mut [Vec<u8>], units: u64) {
    let n = ((units - 1) % 4096 + 1) * 2;
    for (&name, buf) in ANSWERS.iter().zip(buffers) {
        tree.push(leaf(
            part,
            "decisions",
            name,
            (units - 1) / 4096,
            n as usize,
            buf,
        ));
        buf.clear();
    }
}

fn compute(dir: &Path, plan: &Value, mut out: impl Write) -> Result<Value> {
    analyze(
        [
            Rows::open(dir, "frame", FRAME)?,
            Rows::open(dir, "daily", DAILY)?,
            Rows::open(dir, "hourly", HOURLY)?,
        ],
        plan,
        &mut out,
    )
}

fn analyze(
    [mut f, mut d, mut h]: input::Tables,
    plan: &Value,
    mut out: impl Write,
) -> Result<Value> {
    let part = plan["part"].as_str().context("bad_part")?;
    let mut last = String::new();
    let mut population = Sha256::new();
    let mut units = 0_u64;
    let mut rows = 0_u64;
    let mut largest = 0;
    let mut counts = BTreeMap::<String, u64>::new();
    let mut tree = Tree::default();
    let mut buffers = vec![Vec::new(); 10];
    let mut lines = Vec::with_capacity(512);
    while d.more() {
        let unit = d.get(0);
        ensure!(unit > last.as_str(), "rows_unordered: daily");
        if units == 0 {
            ensure!(unit == plan["first"], "bad_first");
        }
        population.update(unit);
        population.update(b"\n");
        let mut hours = rules::Hours::default();
        while h.more() && h.get(0) == unit {
            hours.add(h.get(1), h.get(2), h.get(3))?;
            h.advance()?;
        }
        ensure!(!h.more() || h.get(0) > unit, "orphan_or_unordered");
        largest = largest.max(hours.rows);
        rows += hours.rows;
        lines.clear();
        for (index, claim) in CLAIMS.iter().enumerate() {
            ensure!(
                f.more() && f.get(0) == unit && f.get(1) == *claim,
                "frame_pair_mismatch"
            );
            f.advance()?;
            let fields = hours.decide(d.get(2 - index), index == 1)?;
            let key = format!("{claim}/{}/{}", fields[0], fields[1]);
            *counts.entry(key).or_default() += 1;
            if fields[0] == "UNSAT" {
                let kind = if fields[6].is_empty() {
                    "firm"
                } else {
                    fields[6]
                };
                *counts.entry(format!("{claim}/{kind}")).or_default() += 1;
            }
            if hours.gaps && matches!(fields[0], "SAT" | "UNSAT") {
                *counts
                    .entry(format!("{claim}/decided_with_gaps"))
                    .or_default() += 1;
            }
            let values = [unit, *claim].into_iter().chain(fields);
            for (i, v) in values.enumerate() {
                cell(&mut buffers[i], v);
                if i > 0 {
                    lines.push(b'\t');
                }
                lines.extend_from_slice(v.as_bytes());
            }
            lines.push(b'\n');
        }
        out.write_all(&lines)?;
        units += 1;
        if units.is_multiple_of(4096) {
            flush(&mut tree, part, &mut buffers, units);
        }
        last.clear();
        last.push_str(unit);
        d.advance()?;
    }
    ensure!(!f.more() && !h.more(), "extra_frame_or_row");
    ensure!(
        units == plan["units"] && rows == plan["hourly"] && last == plan["last"],
        "population_count_mismatch"
    );
    ensure!(
        hex(population.finalize().into()) == plan["population"],
        "population_mismatch"
    );
    if !units.is_multiple_of(4096) {
        flush(&mut tree, part, &mut buffers, units);
    }
    Ok(
        json!({"units":units,"rows":rows,"pairs":2*units,"largest":largest,"counts":counts,"decisions":hex(tree.root())}),
    )
}

struct Compare<R>(R, Vec<u8>);
impl<R: Read> Write for Compare<R> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.1.resize(buf.len(), 0);
        self.0.read_exact(&mut self.1)?;
        if self.1 != buf {
            return Err(std::io::Error::other("decision_mismatch"));
        }
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn plan(path: &Path) -> Result<Value> {
    ensure!(fs::metadata(path)?.len() <= 65536, "oversize_plan");
    let bytes = fs::read(path)?;
    let plan: Value = serde_json::from_slice(&bytes)?;
    ensure!(
        serde_json::to_vec(&plan)? == bytes && plan["schema"] == "bettong.step0/1",
        "plan_mismatch"
    );
    ensure!(
        plan["sources"].is_object() && plan["contract"].as_str().is_some_and(|s| s.len() == 64),
        "incomplete_plan"
    );
    Ok(plan)
}

fn compare(a: &Path, b: &Path, plan: &Value) -> Result<Vec<String>> {
    ensure!(a.canonicalize()? != b.canonicalize()?, "same_reader");
    let (left, right) = rayon::join(|| input::roots(a, plan), || input::roots(b, plan));
    let left = left?;
    ensure!(left == right?, "reader_disagreement");
    Ok(left)
}

fn proof(plan: &Value, roots: Vec<String>, stats: Value) -> Result<Vec<u8>> {
    Ok(serde_json::to_vec(
        &json!({"schema":"bettong.step0-proof/1","plan":plan,"inputs":roots,"results":stats}),
    )?)
}

fn decide(a: &Path, b: &Path, plan_path: &Path, out: &Path) -> Result<()> {
    let plan = plan(plan_path)?;
    let roots = compare(a, b, &plan)?;
    fs::create_dir(out)?;
    let file = File::create_new(out.join("answers.zst"))?;
    let mut writer = zstd::Encoder::new(BufWriter::new(file), 3)?;
    let stats = compute(a, &plan, &mut writer)?;
    let mut file = writer.finish()?;
    file.flush()?;
    file.get_ref().sync_all()?;
    ensure!(input::roots(a, &plan)? == roots, "input_changed");
    let bytes = proof(&plan, roots, stats)?;
    let mut seal = File::create_new(out.join("proof.json"))?;
    seal.write_all(&bytes)?;
    seal.sync_all()?;
    println!("{}", hex(hash(&bytes)));
    Ok(())
}

fn replay(
    a: &Path,
    out: &Path,
    plan_path: &Path,
    trusted: &str,
    second: Option<&Path>,
) -> Result<()> {
    let plan = plan(plan_path)?;
    let seal = out.join("proof.json");
    ensure!(fs::metadata(&seal)?.len() <= 131072, "oversize_proof");
    let stored = fs::read(seal)?;
    ensure!(hex(hash(&stored)) == trusted, "untrusted_proof");
    let roots = match second {
        Some(b) => compare(a, b, &plan)?,
        None => input::roots(a, &plan)?,
    };
    let original: Value = serde_json::from_slice(&stored)?;
    ensure!(original["plan"] == plan, "plan_mismatch");
    ensure!(original["inputs"] == json!(roots), "input_mismatch");
    let decoder = zstd::Decoder::new(File::open(out.join("answers.zst"))?)?;
    let mut checker = Compare(decoder, vec![]);
    let stats = compute(second.unwrap_or(a), &plan, &mut checker)?;
    ensure!(checker.0.read(&mut [0])? == 0, "extra_decisions");
    ensure!(
        proof(&plan, roots, stats)? == stored,
        "recomputed_proof_mismatch"
    );
    println!("{trusted}");
    Ok(())
}

fn streamed(
    dir: &Path,
    plan_file: &Path,
    out: &Path,
    pipe: Option<&Path>,
    expected: Option<&str>,
) -> Result<()> {
    let plan = plan(plan_file)?;
    let (roots, tables) = input::snapshot(dir, &plan, pipe)?;
    println!("{}", evaluate(plan, roots, tables, out, expected)?);
    Ok(())
}

fn evaluate(
    plan: Value,
    roots: Vec<String>,
    tables: input::Tables,
    out: &Path,
    expected: Option<&str>,
) -> Result<String> {
    let path = out.join("answers.zst");
    let summary = out.join("proof.json");
    if let Some(root) = expected {
        ensure!(fs::metadata(&summary)?.len() <= 131072, "oversize_proof");
        let stored = fs::read(summary)?;
        ensure!(hex(hash(&stored)) == root, "untrusted_proof");
        let original: Value = serde_json::from_slice(&stored)?;
        ensure!(
            original["plan"] == plan && original["inputs"] == json!(roots),
            "binding_mismatch"
        );
        let mut check = Compare(zstd::Decoder::new(File::open(path)?)?, vec![]);
        let stats = analyze(tables, &plan, &mut check)?;
        ensure!(check.0.read(&mut [0])? == 0, "extra_decisions");
        ensure!(proof(&plan, roots, stats)? == stored, "proof_mismatch");
        Ok(root.to_owned())
    } else {
        fs::create_dir(out)?;
        let mut writer = zstd::Encoder::new(BufWriter::new(File::create_new(path)?), 3)?;
        let stats = analyze(tables, &plan, &mut writer)?;
        let mut file = writer.finish()?;
        file.flush()?;
        file.get_ref().sync_all()?;
        let bytes = proof(&plan, roots, stats)?;
        let mut seal = File::create_new(summary)?;
        seal.write_all(&bytes)?;
        seal.sync_all()?;
        Ok(hex(hash(&bytes)))
    }
}

pub fn cli() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    let p = |i: usize| Path::new(&args[i]);
    match (args.first().map(String::as_str), args.len()) {
        (Some("batch-replay"), 3) => pool::replay(p(1), p(2)),
        (Some("stream-decide"), 5) => streamed(p(1), p(2), p(3), Some(p(4)), None),
        (Some("stream-attest"), 6) => streamed(p(1), p(2), p(3), Some(p(4)), Some(&args[5])),
        (Some("stream-replay"), 5) => streamed(p(1), p(2), p(3), None, Some(&args[4])),
        (Some("decide"), 5) => decide(p(1), p(2), p(3), p(4)),
        (Some("replay"), 5) => replay(p(1), p(2), p(3), &args[4], None),
        (Some("attest"), 6) => replay(p(1), p(2), p(3), &args[4], Some(p(5))),
        _ => anyhow::bail!(
            "usage: decide FIRST SECOND PLAN OUT | replay FIRST OUT PLAN ROOT | attest FIRST OUT PLAN ROOT REREAD | stream-decide FIRST PLAN OUT PIPE | stream-attest FIRST PLAN OUT PIPE ROOT | stream-replay FIRST PLAN OUT ROOT"
        ),
    }
}

#[cfg(feature = "native")]
#[pyo3::pymodule]
mod bettong_native {
    use super::*;
    use arrow_array::ffi_stream::RecordBatchStreamReader;
    use arrow_pyarrow::FromPyArrow;
    use pyo3::prelude::*;
    use std::path::PathBuf;

    /// The provider returns one bounded Arrow stream at a time. It is consumed
    /// before the next query on that connection. No Python buffers escape.
    #[pyfunction]
    fn process(
        columns: PathBuf,
        plan_path: PathBuf,
        output: PathBuf,
        provider: &Bound<'_, PyAny>,
        expected: Option<&str>,
    ) -> PyResult<String> {
        let run = || -> Result<String> {
            let plan = plan(&plan_path)?;
            let (roots, tables) =
                input::snapshot_with(&columns, &plan, |name, fields, batches| {
                    let obj = provider.call1((name,))?;
                    let second = RecordBatchStreamReader::from_pyarrow_bound(&obj)?;
                    input::compare_batches(second, fields, batches)
                })?;
            evaluate(plan, roots, tables, &output, expected)
        };
        run().map_err(|err| pyo3::exceptions::PyValueError::new_err(format!("{err:#}")))
    }
}
