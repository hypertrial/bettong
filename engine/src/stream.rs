use crate::stream_rules::{Hours, number};
use anyhow::{Context, Result, ensure};
use arrow_array::{Array, RecordBatch, StringArray};
use arrow_schema::DataType;
use parquet::arrow::arrow_reader::{ParquetRecordBatchReader, ParquetRecordBatchReaderBuilder};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    collections::BTreeMap,
    fs::{File, OpenOptions},
    io::{BufReader, BufWriter, Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    schema: String,
    pub(crate) operation: String,
    pub(crate) plan: String,
    pub(crate) part: String,
    pub(crate) profile: String,
    #[serde(default, deserialize_with = "compression_value")]
    pub(crate) compression: Option<i32>,
    sources: Sources,
    units: u64,
    rows: u64,
    pub(crate) first: String,
    pub(crate) last: String,
    primary: PathBuf,
    #[serde(deserialize_with = "required_option")]
    second: Option<PathBuf>,
    #[serde(deserialize_with = "required_option")]
    roots: Option<Roots>,
}
fn required_option<'de, D: serde::Deserializer<'de>, T: Deserialize<'de>>(
    d: D,
) -> std::result::Result<Option<T>, D::Error> {
    Option::deserialize(d)
}
fn compression_value<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> std::result::Result<Option<i32>, D::Error> {
    i32::deserialize(d).map(Some)
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Sources {
    daily: String,
    hourly: String,
}
#[derive(Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Roots {
    frame: String,
    daily: String,
    hourly: String,
}
#[derive(Serialize)]
struct Reply {
    schema: &'static str,
    request_sha256: String,
    plan: String,
    roots: Roots,
    units: u64,
    rows: u64,
    pairs: u64,
    largest: u64,
    decisions: Option<String>,
    decision_sha256: Option<String>,
    counts: BTreeMap<String, u64>,
}
fn valid_hash(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}
fn valid_name(s: &str) -> bool {
    !s.is_empty()
        && !matches!(s, "." | "..")
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}
fn valid_unit(s: &str) -> bool {
    if s.len() > 128 {
        return false;
    }
    let mut parts = s.split('/');
    let first = parts.next().unwrap_or("");
    let valid = |v: &str| valid_name(v) && v != "." && v != "..";
    valid(first)
        && match parts.next() {
            None => true,
            Some(second) => valid(second) && parts.next().is_none(),
        }
}
fn hex(bytes: impl AsRef<[u8]>) -> String {
    bytes.as_ref().iter().map(|b| format!("{b:02x}")).collect()
}
fn u64bytes(n: u64) -> [u8; 8] {
    n.to_be_bytes()
}
const PREFIX: &[u8] = b"bettong.logical-tree/1\0";
struct Tree {
    context: Vec<u8>,
    size: u64,
    leaf: Option<Sha256>,
    chunk: u64,
    chunks: u64,
    total: u64,
    stack: Vec<Option<[u8; 32]>>,
}
impl Tree {
    fn new(domain: &str, units: bool) -> Self {
        let mut c = Vec::new();
        c.extend(u64bytes(domain.len() as u64));
        c.extend(domain.as_bytes());
        c.push(u8::from(units));
        Self {
            context: c,
            size: if units { 4096 } else { 65536 },
            leaf: None,
            chunk: 0,
            chunks: 0,
            total: 0,
            stack: vec![],
        }
    }
    fn node(&self, level: usize, left: [u8; 32], right: [u8; 32]) -> [u8; 32] {
        let mut h = Sha256::new();
        h.update(PREFIX);
        h.update(b"node\0");
        h.update(&self.context);
        h.update(u64bytes(level as u64));
        h.update(left);
        h.update(right);
        h.finalize().into()
    }
    fn push(&mut self, record: &[u8]) -> Result<()> {
        if self.leaf.is_none() {
            let mut h = Sha256::new();
            h.update(PREFIX);
            h.update(b"leaf\0");
            h.update(&self.context);
            h.update(u64bytes(self.chunks));
            self.leaf = Some(h);
        }
        let h = self.leaf.as_mut().unwrap();
        h.update(u64bytes(record.len() as u64));
        h.update(record);
        self.chunk += 1;
        self.total = self.total.checked_add(1).context("count overflow")?;
        if self.chunk == self.size {
            self.finish()?;
        }
        Ok(())
    }
    fn finish(&mut self) -> Result<()> {
        if let Some(mut h) = self.leaf.take() {
            h.update(u64bytes(self.chunk));
            let mut node: [u8; 32] = h.finalize().into();
            let mut i = 0;
            while i < self.stack.len() {
                if let Some(left) = self.stack[i].take() {
                    node = self.node(i, left, node);
                    i += 1;
                } else {
                    break;
                }
            }
            if i == self.stack.len() {
                self.stack.push(Some(node));
            } else {
                self.stack[i] = Some(node);
            }
            self.chunks = self.chunks.checked_add(1).context("count overflow")?;
            self.chunk = 0;
        }
        Ok(())
    }
    fn root(mut self) -> Result<String> {
        self.finish()?;
        let mut node = None;
        for (i, left) in self.stack.iter().enumerate() {
            if let Some(left) = left {
                node = Some(match node {
                    None => *left,
                    Some(right) => self.node(i, *left, right),
                });
            }
        }
        let node = node.unwrap_or_else(|| {
            let mut h = Sha256::new();
            h.update(PREFIX);
            h.update(b"empty\0");
            h.update(&self.context);
            h.finalize().into()
        });
        let mut h = Sha256::new();
        h.update(PREFIX);
        h.update(b"root\0");
        h.update(&self.context);
        h.update(u64bytes(self.total));
        h.update(u64bytes(self.chunks));
        h.update(node);
        Ok(hex(h.finalize()))
    }
}
fn record(fields: &[&str]) -> Vec<u8> {
    let mut v = Vec::new();
    for s in fields {
        v.extend((s.len() as u32).to_be_bytes());
        v.extend(s.as_bytes());
    }
    v
}
struct Rows {
    reader: ParquetRecordBatchReader,
    columns: Vec<StringArray>,
    at: usize,
    len: usize,
}
impl Rows {
    fn open(dir: &Path, name: &str, fields: &[&str]) -> Result<Self> {
        let path = dir.join(format!("{name}.parquet"));
        let meta = std::fs::symlink_metadata(&path)?;
        ensure!(
            meta.file_type().is_file() && meta.len() >= 12 && meta.len() <= 200_000_000_000,
            "invalid parquet file"
        );
        let mut file = File::open(&path)?;
        let mut footer = [0u8; 8];
        file.seek(SeekFrom::End(-8))?;
        file.read_exact(&mut footer)?;
        let length = u32::from_le_bytes(footer[..4].try_into().unwrap()) as u64;
        ensure!(
            &footer[4..] == b"PAR1" && length <= 16 * 1024 * 1024 && length + 8 <= meta.len(),
            "invalid parquet footer"
        );
        let b = ParquetRecordBatchReaderBuilder::try_new(file)?;
        ensure!(
            b.metadata()
                .row_groups()
                .iter()
                .all(|r| r.total_byte_size() >= 0
                    && r.total_byte_size() <= 268_435_456
                    && r.compressed_size() >= 0
                    && r.compressed_size() <= 268_435_456),
            "row group limit"
        );
        ensure!(
            b.schema().fields().len() == fields.len()
                && b.schema()
                    .fields()
                    .iter()
                    .zip(fields)
                    .all(|(f, n)| f.name() == *n
                        && f.data_type() == &DataType::Utf8
                        && !f.is_nullable()),
            "schema mismatch"
        );
        let mut r = Self {
            reader: b.with_batch_size(4096).build()?,
            columns: vec![],
            at: 0,
            len: 0,
        };
        r.load()?;
        Ok(r)
    }
    fn load(&mut self) -> Result<()> {
        self.len = 0;
        for next in self.reader.by_ref() {
            let batch: RecordBatch = next?;
            if batch.num_rows() == 0 {
                continue;
            }
            self.columns = batch
                .columns()
                .iter()
                .map(|c| {
                    let a = c
                        .as_any()
                        .downcast_ref::<StringArray>()
                        .context("type mismatch")?;
                    ensure!(a.null_count() == 0, "null cell");
                    Ok(a.clone())
                })
                .collect::<Result<_>>()?;
            self.at = 0;
            self.len = batch.num_rows();
            break;
        }
        Ok(())
    }
    fn more(&self) -> bool {
        self.at < self.len
    }
    fn values<const N: usize>(&self) -> Result<[&str; N]> {
        ensure!(self.columns.len() == N, "column mismatch");
        let mut values = [""; N];
        for (value, column) in values.iter_mut().zip(&self.columns) {
            *value = column.value(self.at);
            ensure!(
                value.len() <= 128
                    && !value
                        .bytes()
                        .any(|b| matches!(b, b'\t' | b'\n' | b'\r' | 0)),
                "invalid cell"
            );
        }
        Ok(values)
    }
    fn advance(&mut self) -> Result<()> {
        self.at += 1;
        if !self.more() {
            self.load()?
        }
        Ok(())
    }
}
struct Paired {
    a: Rows,
    b: Option<Rows>,
}
impl Paired {
    fn open(a: &Path, b: Option<&Path>, name: &str, fields: &[&str]) -> Result<Self> {
        Ok(Self {
            a: Rows::open(a, name, fields)?,
            b: b.map(|p| Rows::open(p, name, fields)).transpose()?,
        })
    }
    fn more(&self) -> bool {
        self.a.more()
    }
    fn values<const N: usize>(&self) -> Result<[&str; N]> {
        let v = self.a.values::<N>()?;
        if let Some(b) = &self.b {
            ensure!(b.more() && b.values::<N>()? == v, "reader mismatch");
        }
        Ok(v)
    }
    fn advance(&mut self) -> Result<()> {
        self.a.advance()?;
        if let Some(b) = &mut self.b {
            b.advance()?;
        }
        Ok(())
    }
    fn end(&self) -> Result<()> {
        ensure!(
            !self.a.more() && self.b.as_ref().is_none_or(|b| !b.more()),
            "extra rows"
        );
        Ok(())
    }
}

fn checked_decoder(
    mut file: File,
) -> Result<zstd::stream::read::Decoder<'static, BufReader<File>>> {
    let mut header = [0u8; 5];
    file.read_exact(&mut header)?;
    ensure!(
        header[..4] == [0x28, 0xb5, 0x2f, 0xfd] && header[4] & 0x04 != 0,
        "invalid compressed frame"
    );
    file.seek(SeekFrom::Start(0))?;
    let mut decoder =
        zstd::stream::read::Decoder::with_buffer(BufReader::new(file))?.single_frame();
    decoder.window_log_max(27)?;
    Ok(decoder)
}

enum Sink {
    None,
    Decide(BufWriter<File>),
    Replay(BufReader<File>),
    CompressedWrite(Option<zstd::stream::write::Encoder<'static, BufWriter<File>>>),
    CompressedRead(zstd::stream::read::Decoder<'static, BufReader<File>>),
}
impl Sink {
    fn write(&mut self, bytes: &[u8]) -> Result<()> {
        match self {
            Self::None => {}
            Self::Decide(w) => w.write_all(bytes)?,
            Self::CompressedWrite(w) => w.as_mut().context("finished encoder")?.write_all(bytes)?,
            Self::CompressedRead(r) => {
                let mut b = vec![0; bytes.len()];
                r.read_exact(&mut b)?;
                ensure!(b == bytes, "decision mismatch");
            }
            Self::Replay(r) => {
                let mut b = vec![0; bytes.len()];
                r.read_exact(&mut b)?;
                ensure!(b == bytes, "decision mismatch");
            }
        }
        Ok(())
    }
    fn finish(&mut self) -> Result<()> {
        match self {
            Self::None => {}
            Self::Decide(w) => {
                w.flush()?;
                w.get_ref().sync_all()?
            }
            Self::Replay(r) => ensure!(r.read(&mut [0])? == 0, "extra decisions"),
            Self::CompressedWrite(w) => {
                let mut writer = w.take().context("finished encoder")?.finish()?;
                writer.flush()?;
                writer.get_ref().sync_all()?;
            }
            Self::CompressedRead(r) => {
                ensure!(r.read(&mut [0])? == 0, "extra decisions");
                ensure!(r.get_mut().read(&mut [0])? == 0, "trailing compressed data");
            }
        };
        Ok(())
    }
}

pub fn execute(bytes: &[u8], output: &Path) -> Result<Vec<u8>> {
    let value: serde_json::Value = serde_json::from_slice(bytes)?;
    ensure!(serde_json::to_vec(&value)? == bytes, "noncanonical request");
    let q: Request = serde_json::from_slice(bytes)?;
    ensure!(
        q.schema == "bettong.stream/1"
            && ["inspect", "compare", "decide", "replay"].contains(&q.operation.as_str())
            && ["hourly", "series"].contains(&q.profile.as_str()),
        "invalid request"
    );
    ensure!(
        valid_hash(&q.plan)
            && valid_hash(&q.sources.daily)
            && valid_hash(&q.sources.hourly)
            && valid_name(&q.part)
            && q.part != "."
            && q.part != ".."
            && valid_unit(&q.first)
            && valid_unit(&q.last)
            && q.first <= q.last
            && q.units > 0
            && q.units.checked_mul(2).is_some(),
        "invalid bindings"
    );
    ensure!(
        q.primary.is_absolute()
            && std::fs::symlink_metadata(&q.primary)?.file_type().is_dir()
            && output.is_absolute(),
        "invalid path"
    );
    ensure!(
        q.compression.is_none_or(|n| [1, 3, 5].contains(&n)),
        "invalid compression"
    );
    let compare = q.operation == "compare";
    let inspect = q.operation == "inspect";
    ensure!(
        (compare && q.second.is_some() && q.roots.is_none())
            || (inspect && q.second.is_none() && q.roots.is_none() && q.compression.is_none())
            || (!inspect && !compare && q.second.is_none() && q.roots.is_some()),
        "invalid operation bindings"
    );
    if let Some(b) = &q.second {
        ensure!(
            b.is_absolute()
                && std::fs::symlink_metadata(b)?.file_type().is_dir()
                && b.canonicalize()? != q.primary.canonicalize()?,
            "invalid second reader"
        );
    }
    if let Some(r) = &q.roots {
        ensure!(
            [&r.frame, &r.daily, &r.hourly]
                .iter()
                .all(|s| valid_hash(s)),
            "invalid root"
        );
    }
    let dest =
        output
            .parent()
            .context("missing output directory")?
            .join(if q.compression.is_some() {
                "decisions.tsv.zst"
            } else {
                "decisions.tsv"
            });
    let make_sink = || -> Result<Sink> {
        Ok(match q.operation.as_str() {
            "inspect" | "compare" => Sink::None,
            "decide" => {
                let file = OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .open(&dest)?;
                if let Some(level) = q.compression {
                    let encoder = (|| -> Result<_> {
                        let mut encoder =
                            zstd::stream::write::Encoder::new(BufWriter::new(file), level)?;
                        encoder.include_checksum(true)?;
                        Ok(encoder)
                    })();
                    match encoder {
                        Ok(w) => Sink::CompressedWrite(Some(w)),
                        Err(e) => {
                            let _ = std::fs::remove_file(&dest);
                            return Err(e);
                        }
                    }
                } else {
                    Sink::Decide(BufWriter::new(file))
                }
            }
            _ => {
                ensure!(
                    std::fs::symlink_metadata(&dest)?.file_type().is_file(),
                    "invalid decisions file"
                );
                let file = File::open(&dest)?;
                if q.compression.is_some() {
                    Sink::CompressedRead(checked_decoder(file)?)
                } else {
                    Sink::Replay(BufReader::new(file))
                }
            }
        })
    };
    let mut sink = make_sink()?;
    let res = process(&q, &mut sink).and_then(|mut r| {
        sink.finish()?;
        r.request_sha256 = hex(Sha256::digest(bytes));
        Ok(serde_json::to_vec(&r)?)
    });
    drop(sink);
    if res.is_err() && q.operation == "decide" {
        let _ = std::fs::remove_file(dest);
    }
    res
}
fn process(q: &Request, sink: &mut Sink) -> Result<Reply> {
    let evaluating = matches!(q.operation.as_str(), "decide" | "replay");
    let b = q.second.as_deref();
    let mut f = Paired::open(&q.primary, b, "frame", &["unit", "claim"])?;
    let mut d = Paired::open(&q.primary, b, "daily", &["unit", "mean", "max"])?;
    let mut h = Paired::open(&q.primary, b, "hourly", &["unit", "hour", "value", "flag"])?;
    let mut ft = Tree::new(&format!("stream/1/{}/frame", q.part), true);
    let mut dt = Tree::new(&format!("stream/1/{}/daily", q.part), true);
    let mut ht = Tree::new(&format!("stream/1/{}/hourly", q.part), false);
    let mut ot = Tree::new(&format!("stream/1/{}/decisions", q.part), true);
    let mut physical = Sha256::new();
    let mut counts = BTreeMap::new();
    let (mut units, mut rows, mut largest) = (0u64, 0u64, 0u64);
    let mut last = String::new();
    while d.more() {
        let vals = d.values::<3>()?;
        let unit = vals[0].to_owned();
        let mean = vals[1].to_owned();
        let max = vals[2].to_owned();
        number(&mean)?;
        number(&max)?;
        ensure!(
            valid_unit(&unit) && unit > last && (units > 0 || unit == q.first),
            "daily order"
        );
        dt.push(&record(&vals))?;
        d.advance()?;
        let mut hours = Hours::default();
        while h.more() {
            let vals = h.values::<4>()?;
            if vals[0] != unit {
                ensure!(vals[0] > unit.as_str(), "orphan hourly row");
                break;
            }
            let mut encoded = [0u8; 4 * (4 + 128)];
            let mut offset = 0;
            for value in vals {
                encoded[offset..offset + 4].copy_from_slice(&(value.len() as u32).to_be_bytes());
                offset += 4;
                encoded[offset..offset + value.len()].copy_from_slice(value.as_bytes());
                offset += value.len();
            }
            ht.push(&encoded[..offset])?;
            hours.add(vals[1], vals[2], vals[3], q.profile == "series")?;
            h.advance()?;
        }
        rows = rows.checked_add(hours.rows).context("row overflow")?;
        largest = largest.max(hours.rows);
        let mut fr = Vec::new();
        let mut dr = Vec::new();
        for (claim, pubval, is_mean) in [
            ("daily-max", max.as_str(), false),
            ("daily-mean", mean.as_str(), true),
        ] {
            ensure!(f.more(), "missing frame");
            let vals = f.values::<2>()?;
            ensure!(vals == [unit.as_str(), claim], "frame mismatch");
            fr.extend(record(&vals));
            f.advance()?;
            if evaluating {
                let mut fields = hours.decide(pubval, is_mean, q.profile == "series")?;
                if hours.gaps && matches!(fields[0], "SAT" | "UNSAT") {
                    fields[6] = if fields[6] == "fits_wider" {
                        "fits_wider,with_gaps"
                    } else {
                        "with_gaps"
                    };
                    let count = counts
                        .entry(format!("{claim}/decided_with_gaps"))
                        .or_insert(0u64);
                    *count = count.checked_add(1).context("count overflow")?;
                }
                let values: Vec<_> = [unit.as_str(), claim].into_iter().chain(fields).collect();
                dr.extend(record(&values));
                let line = format!("{}\n", values.join("\t"));
                sink.write(line.as_bytes())?;
                physical.update(line.as_bytes());
                let key = format!("{claim}/{}/{}", fields[0], fields[1]);
                let count = counts.entry(key).or_insert(0u64);
                *count = count.checked_add(1).context("count overflow")?;
            }
        }
        ft.push(&fr)?;
        if evaluating {
            ot.push(&dr)?;
        }
        units = units.checked_add(1).context("unit overflow")?;
        last = unit;
    }
    f.end()?;
    d.end()?;
    h.end()?;
    ensure!(
        units == q.units && rows == q.rows && last == q.last,
        "count mismatch"
    );
    let roots = Roots {
        frame: ft.root()?,
        daily: dt.root()?,
        hourly: ht.root()?,
    };
    if let Some(expected) = &q.roots {
        ensure!(&roots == expected, "root mismatch");
    }
    let decisions = if !evaluating { None } else { Some(ot.root()?) };
    let decision_sha256 = if !evaluating {
        None
    } else {
        Some(hex(physical.finalize()))
    };
    Ok(Reply {
        schema: "bettong.stream-reply/1",
        request_sha256: String::new(),
        plan: q.plan.clone(),
        roots,
        units,
        rows,
        pairs: units.checked_mul(2).context("pair overflow")?,
        largest,
        decisions,
        decision_sha256,
        counts,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn logical_tree_matches_python_across_leaf_boundaries() {
        for (n, expected) in [
            (
                0,
                "e474bf9d0521e03f7c04f74244a393752511644cc02083c72046d6bd4d9b3248",
            ),
            (
                1,
                "402dd4f31ca386aaaec0ef5dbe0fe19383c1c822ec2f172ddfb866c6d1f30465",
            ),
            (
                4096,
                "1d07a2f0045655d3fe485f68f77bc73e8a831cb6beab5d12f5c97d2283285f1b",
            ),
            (
                4097,
                "7d26a2edfd46a693cc28bd0557aaac5829edec0b6c36a92a685b0a31e6a2ff30",
            ),
            (
                12289,
                "20adc4c55e0e43d2ae18e47d41b6e39eb2f5ef919d502105ffe910f0734214f7",
            ),
        ] {
            let mut tree = Tree::new("stream/1/p/frame", true);
            for _ in 0..n {
                tree.push(b"abc").unwrap();
            }
            assert_eq!(tree.root().unwrap(), expected);
        }
    }
    #[test]
    fn compressed_replay_refuses_truncation_and_trailing_bytes() {
        let path = std::env::temp_dir().join(format!("bettong-zstd-{}", std::process::id()));
        let file = File::create(&path).unwrap();
        let mut enc = zstd::stream::write::Encoder::new(BufWriter::new(file), 3).unwrap();
        enc.include_checksum(true).unwrap();
        let mut sink = Sink::CompressedWrite(Some(enc));
        sink.write(b"row\n").unwrap();
        sink.finish().unwrap();
        let good = std::fs::read(&path).unwrap();
        let mut no_checksum = good[..good.len() - 4].to_vec();
        no_checksum[4] &= !0x04;
        let mut wrong_magic = good.clone();
        wrong_magic[0] ^= 1;
        for (data, success) in [
            (good.clone(), true),
            (good[..good.len() - 1].to_vec(), false),
            ([good.as_slice(), b"extra"].concat(), false),
            ([good.as_slice(), good.as_slice()].concat(), false),
            (no_checksum, false),
            (wrong_magic, false),
        ] {
            std::fs::write(&path, data).unwrap();
            let result = checked_decoder(File::open(&path).unwrap()).and_then(|decoder| {
                let mut sink = Sink::CompressedRead(decoder);
                sink.write(b"row\n").and_then(|_| sink.finish())
            });
            assert_eq!(result.is_ok(), success);
        }
        std::fs::remove_file(path).unwrap();
    }
    #[test]
    fn unit_components_and_part_grammar() {
        for unit in ["a", "S/2023-01-19", "a.b/c-d"] {
            assert!(valid_unit(unit));
        }
        for unit in ["a/", "/a", "a/b/c", "a/..", "./x", "..", "a//b"] {
            assert!(!valid_unit(unit));
        }
    }
    #[test]
    fn required_null_fields_are_not_omissible() {
        let body = format!(
            r#"{{"schema":"bettong.stream/1","operation":"compare","plan":"{}","part":"p","profile":"hourly","sources":{{"daily":"{}","hourly":"{}"}},"units":1,"rows":0,"first":"a","last":"a","primary":"/x"}}"#,
            "a".repeat(64),
            "b".repeat(64),
            "c".repeat(64)
        );
        assert!(serde_json::from_str::<Request>(&body).is_err());
    }
}
