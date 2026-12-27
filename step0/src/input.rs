use crate::tree::{self, Tree};
use anyhow::{Context, Result, ensure};
use arrow_array::{Array, RecordBatch, StringArray};
use parquet::arrow::arrow_reader::{ParquetRecordBatchReader, ParquetRecordBatchReaderBuilder};
use rayon::prelude::*;
use serde_json::Value;
use std::{fs::File, path::Path};

pub struct Rows {
    reader: ParquetRecordBatchReader,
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
            reader: reader(dir, table, fields, 65536)?,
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
    dir: &Path,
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
    for batch in reader(dir, name, fields, size)? {
        let batch = batch?;
        let columns = checked(&batch)?;
        let mut start = 0;
        while start < batch.num_rows() {
            let n = (size - filled).min(batch.num_rows() - start);
            buffers
                .par_iter_mut()
                .zip(&columns)
                .try_for_each(|(buf, col)| -> Result<()> {
                    for i in start..start + n {
                        let s = col.value(i);
                        ensure!(
                            s.len() <= 128 && !s.contains(['\n', '\t', '\r', '\0']),
                            "unsupported_cell"
                        );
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
    .map(|(name, fields, size, count)| table_root(dir, part, name, fields, *size, *count))
    .collect()
}
