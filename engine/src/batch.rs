use crate::stream;
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File, OpenOptions},
    io::{Read, Write},
    path::{Path, PathBuf},
};

const LIMIT: u64 = 65_536;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Batch {
    schema: String,
    requests: Vec<String>,
}

#[derive(Serialize)]
struct Reply {
    schema: &'static str,
    request_sha256: String,
    responses: Vec<String>,
}

fn hash(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

fn regular(path: &Path) -> Result<()> {
    ensure!(
        fs::symlink_metadata(path)?.file_type().is_file(),
        "expected regular file"
    );
    Ok(())
}

fn read_request(path: &Path) -> Result<Vec<u8>> {
    regular(path)?;
    let mut bytes = Vec::new();
    File::open(path)?.take(LIMIT + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= LIMIT, "request too large");
    Ok(bytes)
}

fn write_new(path: &Path, bytes: &[u8]) -> Result<()> {
    let mut file = OpenOptions::new().write(true).create_new(true).open(path)?;
    if let Err(err) = file.write_all(bytes).and_then(|()| file.sync_all()) {
        drop(file);
        let _ = fs::remove_file(path);
        return Err(err.into());
    }
    Ok(())
}

pub fn execute(input: &Path, output: &Path, bytes: &[u8]) -> Result<()> {
    ensure!(bytes.len() as u64 <= LIMIT, "batch too large");
    let batch: Batch = serde_json::from_slice(bytes)?;
    ensure!(
        batch.schema == "bettong.stream-batch/1" && (1..=100).contains(&batch.requests.len()),
        "invalid batch"
    );
    ensure!(
        input.is_absolute() && output.is_absolute(),
        "paths must be absolute"
    );
    let dir = input.parent().context("missing parent")?;
    ensure!(
        output.parent() == Some(dir) && dir.canonicalize()? == dir,
        "invalid batch directory"
    );
    let metadata = fs::symlink_metadata(dir)?;
    ensure!(metadata.file_type().is_dir(), "invalid batch directory");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        ensure!(
            metadata.permissions().mode() & 0o077 == 0,
            "batch directory is not private"
        );
    }
    regular(input)?;
    ensure!(
        fs::symlink_metadata(output).is_err() && input != output,
        "output exists"
    );
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name.starts_with("job-") {
            ensure!(
                (0..batch.requests.len()).any(|i| name == format!("job-{i:03}")),
                "extra job"
            );
        }
    }
    let mut jobs: Vec<(PathBuf, Vec<u8>)> = Vec::with_capacity(batch.requests.len());
    let mut binding: Option<(String, String, String, Option<i32>)> = None;
    let mut previous: Option<(String, String)> = None;
    for (i, expected) in batch.requests.iter().enumerate() {
        ensure!(
            expected.len() == 64
                && expected
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
            "invalid digest"
        );
        let job = dir.join(format!("job-{i:03}"));
        ensure!(
            fs::symlink_metadata(&job)?.file_type().is_dir(),
            "invalid job directory"
        );
        let request = read_request(&job.join("request.json"))?;
        ensure!(hash(&request) == *expected, "request digest mismatch");
        let q: stream::Request = serde_json::from_slice(&request)?;
        let current = (
            q.operation.clone(),
            q.plan.clone(),
            q.profile.clone(),
            q.compression,
        );
        if let Some(b) = &binding {
            ensure!(*b == current, "inconsistent batch bindings");
        } else {
            binding = Some(current);
        }
        if let Some((part, last)) = &previous {
            ensure!(
                part < &q.part && last < &q.first,
                "unordered or overlapping parts"
            );
        }
        previous = Some((q.part.clone(), q.last.clone()));
        let expected_decisions = if q.compression.is_some() {
            "decisions.tsv.zst"
        } else {
            "decisions.tsv"
        };
        let mut has_decisions = false;
        for entry in fs::read_dir(&job)? {
            let entry = entry?;
            let name = entry.file_name();
            if name == "request.json" {
                regular(&entry.path())?;
            } else if q.operation == "replay" && name == expected_decisions {
                regular(&entry.path())?;
                has_decisions = true;
            } else {
                anyhow::bail!("unexpected job entry");
            }
        }
        ensure!(
            q.operation != "replay" || has_decisions,
            "missing decisions"
        );
        jobs.push((job, request));
    }
    let mut responses = Vec::with_capacity(jobs.len());
    for (job, request) in jobs {
        let path = job.join("response.json");
        let response = stream::execute(&request, &path)?;
        write_new(&path, &response)?;
        responses.push(hash(&response));
    }
    let reply = Reply {
        schema: "bettong.stream-batch-reply/1",
        request_sha256: hash(bytes),
        responses,
    };
    write_new(output, &serde_json::to_vec(&reply)?)
}

#[cfg(test)]
mod tests {
    use super::*;
    use arrow_array::{ArrayRef, RecordBatch, StringArray};
    use arrow_schema::{DataType, Field, Schema};
    use parquet::arrow::ArrowWriter;
    use std::os::unix::fs::{PermissionsExt, symlink};
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };
    static NEXT: AtomicUsize = AtomicUsize::new(0);

    struct Fixture {
        dir: PathBuf,
        requests: Vec<Vec<u8>>,
    }
    impl Fixture {
        fn new() -> Self {
            let dir = std::env::temp_dir().canonicalize().unwrap().join(format!(
                "bettong-batch-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::Relaxed)
            ));
            fs::create_dir(&dir).unwrap();
            fs::set_permissions(&dir, fs::Permissions::from_mode(0o700)).unwrap();
            let mut requests = Vec::new();
            for (i, unit) in ["a", "b"].iter().enumerate() {
                let job = dir.join(format!("job-{i:03}"));
                fs::create_dir(&job).unwrap();
                for name in ["left", "right"] {
                    let data = dir.join(format!("{name}-{i}"));
                    fs::create_dir(&data).unwrap();
                    parquet(
                        &data.join("frame.parquet"),
                        &["unit", "claim"],
                        &[vec![unit, unit], vec!["daily-max", "daily-mean"]],
                    );
                    parquet(
                        &data.join("daily.parquet"),
                        &["unit", "mean", "max"],
                        &[vec![unit], vec!["1.0"], vec!["1.0"]],
                    );
                    parquet(
                        &data.join("hourly.parquet"),
                        &["unit", "hour", "value", "flag"],
                        &[vec![], vec![], vec![], vec![]],
                    );
                }
                let value = serde_json::json!({"schema":"bettong.stream/1","operation":"compare","plan":"a".repeat(64),"part":format!("p{i}"),"profile":"hourly","sources":{"daily":"b".repeat(64),"hourly":"c".repeat(64)},"units":1,"rows":0,"first":unit,"last":unit,"primary":dir.join(format!("left-{i}")),"second":dir.join(format!("right-{i}")),"roots":null});
                let bytes = serde_json::to_vec(&value).unwrap();
                fs::write(job.join("request.json"), &bytes).unwrap();
                requests.push(bytes);
            }
            Self { dir, requests }
        }
        fn run(&self, requests: &[Vec<u8>]) -> Result<()> {
            let envelope = serde_json::to_vec(&serde_json::json!({"schema":"bettong.stream-batch/1", "requests":requests.iter().map(|request| hash(request)).collect::<Vec<_>>() })).unwrap();
            let input = self.dir.join("batch.json");
            fs::write(&input, &envelope).unwrap();
            execute(&input, &self.dir.join("reply.json"), &envelope)
        }
        fn replace(&mut self, i: usize, key: &str, value: serde_json::Value) {
            let mut request: serde_json::Value = serde_json::from_slice(&self.requests[i]).unwrap();
            request[key] = value;
            self.requests[i] = serde_json::to_vec(&request).unwrap();
            fs::write(
                self.dir.join(format!("job-{i:03}/request.json")),
                &self.requests[i],
            )
            .unwrap();
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.dir).unwrap();
        }
    }
    fn parquet(path: &Path, names: &[&str], columns: &[Vec<&str>]) {
        let schema = Arc::new(Schema::new(
            names
                .iter()
                .map(|name| Field::new(*name, DataType::Utf8, false))
                .collect::<Vec<_>>(),
        ));
        let arrays: Vec<ArrayRef> = columns
            .iter()
            .map(|v| Arc::new(StringArray::from(v.clone())) as ArrayRef)
            .collect();
        let batch = RecordBatch::try_new(schema.clone(), arrays).unwrap();
        let mut writer = ArrowWriter::try_new(File::create(path).unwrap(), schema, None).unwrap();
        writer.write(&batch).unwrap();
        writer.close().unwrap();
    }
    #[test]
    fn successful_batch_matches_scalar() {
        let fixture = Fixture::new();
        fixture.run(&fixture.requests).unwrap();
        let reply: serde_json::Value =
            serde_json::from_slice(&fs::read(fixture.dir.join("reply.json")).unwrap()).unwrap();
        assert_eq!(reply["schema"], "bettong.stream-batch-reply/1");
        for i in 0..2 {
            let path = fixture.dir.join(format!("job-{i:03}/response.json"));
            let actual = fs::read(&path).unwrap();
            assert_eq!(
                actual,
                stream::execute(&fixture.requests[i], &path).unwrap()
            );
            assert_eq!(reply["responses"][i], hash(&actual));
        }
        assert_eq!(
            reply["request_sha256"],
            hash(&fs::read(fixture.dir.join("batch.json")).unwrap())
        );
    }
    #[test]
    fn rejects_mismatch_and_overlap_before_execution() {
        for (key, value) in [
            ("plan", serde_json::json!("d".repeat(64))),
            ("part", serde_json::json!("p0")),
            ("first", serde_json::json!("a")),
            ("profile", serde_json::json!("series")),
            ("operation", serde_json::json!("decide")),
            ("compression", serde_json::json!(3)),
        ] {
            let mut f = Fixture::new();
            f.replace(1, key, value);
            assert!(f.run(&f.requests).is_err(), "{key}");
            assert!(!f.dir.join("reply.json").exists());
            assert!(!f.dir.join("job-000/response.json").exists());
        }
    }
    #[test]
    fn rejects_extra_jobs_symlinks_and_bad_digest() {
        let f = Fixture::new();
        fs::create_dir(f.dir.join("job-002")).unwrap();
        assert!(f.run(&f.requests).is_err());
        fs::remove_dir(f.dir.join("job-002")).unwrap();
        let path = f.dir.join("job-001/request.json");
        fs::remove_file(&path).unwrap();
        symlink(f.dir.join("job-000/request.json"), &path).unwrap();
        assert!(f.run(&f.requests).is_err());
        fs::remove_file(&path).unwrap();
        fs::write(&path, b"{}").unwrap();
        assert!(f.run(&f.requests).is_err());
        assert!(!f.dir.join("reply.json").exists());
    }
    #[test]
    fn scalar_failure_has_no_batch_success_marker() {
        let mut f = Fixture::new();
        f.replace(1, "rows", serde_json::json!(42));
        assert!(f.run(&f.requests).is_err());
        assert!(f.dir.join("job-000/response.json").exists());
        assert!(!f.dir.join("reply.json").exists());
    }
}
