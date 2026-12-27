use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::{collections::HashSet, path::Path};

pub(crate) fn replay(parts: &Path, entries: &Path) -> Result<()> {
    let encoded = entries.to_str().context("invalid_batch_encoding")?;
    ensure!(encoded.len() <= 65536, "oversize_batch");
    let value: Value = serde_json::from_str(encoded)?;
    let entries = value.as_array().context("invalid_batch")?;
    ensure!(
        !entries.is_empty() && entries.len() <= 512,
        "invalid_batch_size"
    );
    let mut seen = HashSet::new();
    for entry in entries {
        let id = entry["id"].as_str().context("invalid_part_id")?;
        let root = entry["root"].as_str().context("invalid_root")?;
        ensure!(
            id.len() == 6 && id.bytes().all(|b| b.is_ascii_digit()),
            "invalid_part_id"
        );
        ensure!(seen.insert(id), "duplicate_part_id");
        ensure!(
            root.len() == 64
                && root
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
            "invalid_root"
        );
        let part = parts.join(id);
        crate::streamed(
            &part.join("columns"),
            &part.join("plan.json"),
            &part.join("result"),
            None,
            Some(root),
        )?;
    }
    Ok(())
}
