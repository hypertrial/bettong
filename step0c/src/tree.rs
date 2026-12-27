//! The digest never sees Parquet metadata, physical pages or worker scheduling.
use sha2::{Digest, Sha256};

pub type Hash = [u8; 32];

pub fn hash(bytes: &[u8]) -> Hash {
    Sha256::digest(bytes).into()
}

pub fn hex(bytes: Hash) -> String {
    bytes.iter().map(|x| format!("{x:02x}")).collect()
}

#[inline]
pub fn cell(buffer: &mut Vec<u8>, value: &str) {
    buffer.extend_from_slice(
        &u32::try_from(value.len())
            .expect("bounded cell")
            .to_le_bytes(),
    );
    buffer.extend_from_slice(value.as_bytes());
}

pub fn leaf(part: &str, table: &str, column: &str, index: u64, rows: usize, bytes: &[u8]) -> Hash {
    let mut tag = b"bettong.step0/1/leaf".to_vec();
    for value in [part, table, column, "utf8"] {
        cell(&mut tag, value);
    }
    tag.extend_from_slice(&index.to_le_bytes());
    tag.extend_from_slice(&(rows as u64).to_le_bytes());
    let mut state = Sha256::new();
    state.update(tag);
    state.update(bytes);
    state.finalize().into()
}

fn node(a: Hash, b: Hash) -> Hash {
    let mut state = Sha256::new();
    state.update(b"bettong.step0/1/node");
    state.update(a);
    state.update(b);
    state.finalize().into()
}

#[derive(Default)]
pub struct Tree {
    peaks: Vec<Option<Hash>>,
}

impl Tree {
    pub fn push(&mut self, mut child: Hash) {
        for place in &mut self.peaks {
            match place.take() {
                Some(left) => child = node(left, child),
                None => {
                    *place = Some(child);
                    return;
                }
            }
        }
        self.peaks.push(Some(child));
    }

    pub fn root(self) -> Hash {
        self.peaks
            .into_iter()
            .flatten()
            .reduce(|right, left| node(left, right))
            .unwrap_or_else(|| hash(b"bettong.step0/1/empty"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn odd_child_carried() {
        let mut tree = Tree::default();
        for i in 0..7 {
            tree.push([i; 32]);
        }
        assert_eq!(
            tree.root(),
            node(
                node(node([0; 32], [1; 32]), node([2; 32], [3; 32])),
                node(node([4; 32], [5; 32]), [6; 32])
            )
        );
    }
    #[test]
    fn vector() {
        let mut bytes = vec![];
        for text in ["", "-0.0", " V"] {
            cell(&mut bytes, text);
        }
        assert_eq!(
            hex(leaf("0", "hourly", "value", 1, 3, &bytes)),
            "0afd195c0a9f161e46224082a2eb1469b003ec1a0b74c420169391531a426d46"
        );
    }
}
