use crate::tree::{self, Tree};
use anyhow::{Context, Result, ensure};
use arrow_array::{Array, RecordBatch, StringArray};
use parquet::arrow::arrow_reader::{ParquetRecordBatchReader, ParquetRecordBatchReaderBuilder};
use rayon::prelude::*;
use serde_json::Value;
use std::{fs::File, path::Path};

pub struct Rows {
    reader: Box<dyn Iterator<Item = std::result::Result<RecordBatch, arrow_schema::ArrowError>>>,
    at: usize,
    columns: Vec<StringArray>,
    remaining: usize,
}

fn checked(batch: &RecordBatch) -> Result<Vec<StringArray>> {
    batch
        .columns()
        .iter()
        .map(|col| {
            let a = col
                .as_any()
                .downcast_ref::<StringArray>()
                .context("type_mismatch")?;
            ensure!(a.null_count() == 0, "null_cell");
            Ok(a.clone())
        })
        .collect()
}

fn reader(
    dir: &Path,
    table: &str,
    fields: &[&str],
    size: usize,
) -> Result<ParquetRecordBatchReader> {
    let file = File::open(dir.join(format!("{table}.parquet")))?;
    let build = ParquetRecordBatchReaderBuilder::try_new(file)?;
    let schema = build.schema();
    ensure!(
        schema
            .fields()
            .iter()
            .map(|f| f.name().as_str())
            .eq(fields.iter().copied()),
        "column_mismatch: {table}"
    );
    ensure!(
        schema
            .fields()
            .iter()
            .all(|f| matches!(f.data_type(), arrow_schema::DataType::Utf8)),
        "type_mismatch"
    );
    Ok(build.with_batch_size(size).build()?)
}

impl Rows {
    pub fn open(dir: &Path, table: &str, fields: &[&str]) -> Result<Self> {
        let mut result = Self {
            reader: Box::new(reader(dir, table, fields, 65536)?),
            at: 0,
            columns: vec![],
            remaining: 0,
        };
        result.load()?;
        Ok(result)
    }
    fn load(&mut self) -> Result<()> {
        for batch in self.reader.by_ref() {
            let batch = batch?;
            if batch.num_rows() > 0 {
                self.columns = checked(&batch)?;
                self.at = 0;
                self.remaining = batch.num_rows();
                break;
            }
        }
        Ok(())
    }
    pub fn more(&self) -> bool {
        self.remaining > 0
    }
    pub fn get(&self, col: usize) -> &str {
        self.columns[col].value(self.at)
    }
    pub fn advance(&mut self) -> Result<()> {
        self.at += 1;
        self.remaining -= 1;
        if !self.more() {
            self.load()?;
        }
        Ok(())
    }
}

pub const DAILY: &[&str] = &["unit", "mean", "max"];
pub const FRAME: &[&str] = &["unit", "claim"];
pub const HOURLY: &[&str] = &["unit", "hour", "value", "flag"];

fn table_root(
    batches: impl Iterator<Item = std::result::Result<RecordBatch, arrow_schema::ArrowError>>,
    part: &str,
    name: &str,
    fields: &[&str],
    size: usize,
    expected: u64,
) -> Result<String> {
    let mut tree = Tree::default();
    let mut rows = 0_u64;
    let mut ordinal = 0;
    let mut buffers = vec![Vec::new(); fields.len()];
    let mut filled = 0;
    let mut flush = |buffers: &mut Vec<Vec<u8>>, count| {
        let leaves: Vec<_> = buffers
            .par_iter_mut()
            .zip(fields)
            .map(|(buf, col)| {
                let result = tree::leaf(part, name, col, ordinal, count, buf);
                buf.clear();
                result
            })
            .collect();
        for leaf in leaves {
            tree.push(leaf);
        }
        ordinal += 1;
    };
    for batch in batches {
        let batch = batch?;
        let columns = checked(&batch)?;
        let mut start = 0;
        while start < batch.num_rows() {
            let n = (size - filled).min(batch.num_rows() - start);
            buffers
                .par_iter_mut()
                .zip(&columns)
                .try_for_each(|(buf, col)| -> Result<()> {
                    let offsets = &col.value_offsets()[start..=start + n];
                    let data = &col.value_data()[offsets[0] as usize..offsets[n] as usize];
                    ensure!(
                        !data.iter().any(|x| matches!(x, b'\n' | b'\t' | b'\r' | 0)),
                        "unsupported_cell"
                    );
                    buf.reserve(data.len() + 4 * n);
                    for i in start..start + n {
                        let s = col.value(i);
                        ensure!(s.len() <= 128, "unsupported_cell");
                        tree::cell(buf, s);
                    }
                    Ok(())
                })?;
            rows += n as u64;
            filled += n;
            start += n;
            if filled == size {
                flush(&mut buffers, filled);
                filled = 0;
            }
        }
    }
    ensure!(rows == expected, "row_count_mismatch: {name}");
    if filled > 0 || rows == 0 {
        flush(&mut buffers, filled);
    }
    Ok(tree::hex(tree.root()))
}

pub fn roots(dir: &Path, plan: &Value) -> Result<Vec<String>> {
    let sources = std::fs::read(dir.join("source.json"))?;
    ensure!(
        serde_json::to_vec(&plan["sources"])? == sources,
        "source_mismatch"
    );
    let part = plan["part"].as_str().context("bad_part")?;
    let n = plan["units"].as_u64().context("bad_units")?;
    let rows = plan["hourly"].as_u64().context("bad_rows")?;
    ensure!(
        (1..=300_000).contains(&n) && rows <= 100_000_000,
        "outside_part_profile"
    );
    [
        ("frame", FRAME, 8192, n * 2),
        ("daily", DAILY, 4096, n),
        ("hourly", HOURLY, 65536, rows),
    ]
    .par_iter()
    .map(|(name, fields, size, count)| {
        table_root(
            reader(dir, name, fields, *size)?,
            part,
            name,
            fields,
            *size,
            *count,
        )
    })
    .collect()
}

// A bounded fast path for the fixed scale profile. Oversized or irregular units
// retain the streaming reader above. Only a single part is resident per worker.
use arrow_ipc::reader::StreamReader;
use sha2::{Digest, Sha256};
use std::io::{self, BufReader, Read};

pub type Tables = [Rows; 3];

impl Rows {
    fn loaded(batches: Vec<RecordBatch>) -> Result<Self> {
        let mut r = Self {
            reader: Box::new(batches.into_iter().map(Ok)),
            at: 0,
            columns: vec![],
            remaining: 0,
        };
        r.load()?;
        Ok(r)
    }
}

struct Framed<R>(R);
impl<R: Read> Read for Framed<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        // Arrow accepts EOF in place of EOS. Require the producer's explicit terminator.
        match self.0.read(buf)? {
            0 if !buf.is_empty() => Err(io::Error::other("incomplete_ipc")),
            n => Ok(n),
        }
    }
}

fn match_stream<R: Read>(input: &mut R, fields: &[&str], batches: &[RecordBatch]) -> Result<()> {
    let stream = StreamReader::try_new(Framed(input), None)?;
    compare_batches(stream, fields, batches)
}

pub(crate) fn compare_batches(
    stream: impl arrow_array::RecordBatchReader,
    fields: &[&str],
    batches: &[RecordBatch],
) -> Result<()> {
    ensure!(
        stream
            .schema()
            .fields()
            .iter()
            .map(|f| f.name().as_str())
            .eq(fields.iter().copied())
            && stream
                .schema()
                .fields()
                .iter()
                .all(|f| f.data_type() == &arrow_schema::DataType::Utf8),
        "ipc_schema_mismatch"
    );
    let (mut i, mut offset) = (0, 0);
    for next in stream {
        let next = next?;
        ensure!(next.num_rows() <= 262144, "ipc_batch_limit");
        let columns = checked(&next)?;
        let mut j = 0;
        while j < next.num_rows() {
            let batch = batches.get(i).context("extra_reader_rows")?;
            let n = (batch.num_rows() - offset).min(next.num_rows() - j);
            for (a, b) in checked(batch)?.iter().zip(&columns) {
                // Compare spelling as well as lengths, including empty strings.
                let aa = &a.value_offsets()[offset..=offset + n];
                let bb = &b.value_offsets()[j..=j + n];
                let delta = aa[0] - bb[0];
                ensure!(
                    (if delta == 0 {
                        aa == bb
                    } else {
                        aa.iter().zip(bb).all(|(x, y)| x - y == delta)
                    }) && a.value_data()[aa[0] as usize..aa[n] as usize]
                        == b.value_data()[bb[0] as usize..bb[n] as usize],
                    "reader_disagreement"
                );
            }
            j += n;
            offset += n;
            if offset == batch.num_rows() {
                i += 1;
                offset = 0;
            }
        }
    }
    ensure!(i == batches.len() && offset == 0, "missing_reader_rows");
    Ok(())
}

pub fn snapshot(dir: &Path, plan: &Value, pipe: Option<&Path>) -> Result<(Vec<String>, Tables)> {
    let mut stream = pipe.map(File::open).transpose()?.map(BufReader::new);
    let result = snapshot_with(dir, plan, |_, fields, batches| {
        if let Some(s) = stream.as_mut() {
            match_stream(s, fields, batches)?;
        }
        Ok(())
    })?;
    if let Some(mut stream) = stream {
        ensure!(stream.read(&mut [0])? == 0, "extra_ipc");
    }
    Ok(result)
}

pub(crate) fn snapshot_with(
    dir: &Path,
    plan: &Value,
    mut compare: impl FnMut(&str, &[&str], &[RecordBatch]) -> Result<()>,
) -> Result<(Vec<String>, Tables)> {
    let n = plan["units"].as_u64().context("bad population")?;
    let count = plan["hourly"].as_u64().context("bad rows")?;
    ensure!(
        (1..=100000).contains(&n) && count <= 2400000,
        "outside_snapshot_profile"
    );
    ensure!(
        serde_json::to_vec(&plan["sources"])? == std::fs::read(dir.join("source.json"))?
            && plan["sources"].as_object().is_some_and(|m| m.len() == 2),
        "source_mismatch"
    );
    let part = plan["part"].as_str().context("bad part")?;
    let mut roots = Vec::new();
    let mut tables = Vec::new();
    let mut memory = 0;
    for (name, fields, size, expected) in [
        ("frame", FRAME, 8192, n * 2),
        ("daily", DAILY, 4096, n),
        ("hourly", HOURLY, 65536, count),
    ] {
        if name != "frame" {
            let key = format!("{name}.parquet");
            let mut digest = Sha256::new();
            let mut file = File::open(dir.join(&key))?;
            let mut buf = vec![0u8; 262144];
            loop {
                let n = file.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                digest.update(&buf[..n]);
            }
            ensure!(
                tree::hex(digest.finalize().into()) == plan["sources"][&key],
                "source_mismatch"
            );
        }
        let mut batches = Vec::new();
        let mut seen = 0;
        for next in reader(dir, name, fields, 65536)? {
            let batch = next?;
            if batch.num_rows() == 0 {
                continue;
            }
            seen += batch.num_rows() as u64;
            memory += batch.get_array_memory_size();
            ensure!(
                seen <= expected && memory <= 384 * 1024 * 1024,
                "snapshot_bound"
            );
            batches.push(batch);
        }
        ensure!(seen == expected, "row_count_mismatch");
        compare(name, fields, &batches)?;
        roots.push(table_root(
            batches.iter().cloned().map(Ok),
            part,
            name,
            fields,
            size,
            expected,
        )?);
        tables.push(Rows::loaded(batches)?);
    }
    Ok((
        roots,
        tables
            .try_into()
            .map_err(|_| anyhow::anyhow!("table_count"))?,
    ))
}
