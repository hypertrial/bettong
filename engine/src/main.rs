mod batch;
mod stream;
mod stream_rules;
use num_bigint::BigInt;
use num_integer::Integer;
use num_traits::{One, Signed, ToPrimitive, Zero};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::path::Path;

const MAX_FILE: u64 = 8 * 1024 * 1024;
const MAX_ITEMS: usize = 4096;
const MAX_BITS: u64 = 16384;

#[derive(Debug, Clone, Copy)]
struct Error(&'static str);
type R<T> = Result<T, Error>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    schema: String,
    operation: String,
    plan: String,
    problems: Vec<InputProblem>,
}
type InputEquation = (String, Vec<(usize, String)>, Vec<(usize, String)>, String);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct InputProblem {
    values: Vec<(String, String, bool)>,
    extremes: Vec<(String, Vec<usize>)>,
    equations: Vec<InputEquation>,
}
#[derive(Serialize)]
struct Reply {
    schema: &'static str,
    plan: String,
    request_sha256: String,
    results: Vec<IndexedResult>,
}
#[derive(Serialize)]
struct IndexedResult {
    ordinal: usize,
    #[serde(flatten)]
    result: ResultItem,
}
#[derive(Debug, Serialize, PartialEq, Eq)]
struct ResultItem {
    low: String,
    high: String,
    fits: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct Rat {
    n: BigInt,
    d: BigInt,
}
impl Rat {
    fn new(n: BigInt, d: BigInt) -> R<Self> {
        if d.is_zero() {
            return Err(Error("invalid_number"));
        }
        if n.bits() > MAX_BITS || d.bits() > MAX_BITS {
            return Err(Error("work_limit"));
        }
        let (n, d) = if d.is_negative() { (-n, -d) } else { (n, d) };
        let gcd = n.gcd(&d);
        Ok(Self {
            n: n / &gcd,
            d: d / gcd,
        })
    }
    fn parse(s: &str) -> R<Self> {
        if s.len() > 1000 {
            return Err(Error("number_too_long"));
        }
        fn integer(s: &str) -> Option<BigInt> {
            let digits = s.strip_prefix('-').unwrap_or(s);
            if digits.is_empty()
                || !digits.bytes().all(|c| c.is_ascii_digit())
                || (digits.len() > 1 && digits.starts_with('0'))
                || s == "-0"
            {
                return None;
            }
            s.parse().ok()
        }
        let (n, d) = match s.split_once('/') {
            Some((a, b)) => (
                integer(a).ok_or(Error("invalid_number"))?,
                integer(b).ok_or(Error("invalid_number"))?,
            ),
            None => (integer(s).ok_or(Error("invalid_number"))?, BigInt::one()),
        };
        if d <= BigInt::zero() {
            return Err(Error("invalid_number"));
        }
        let r = Self::new(n, d)?;
        if r.text() != s {
            return Err(Error("invalid_number"));
        }
        Ok(r)
    }
    fn text(&self) -> String {
        if self.d.is_one() {
            self.n.to_string()
        } else {
            format!("{}/{}", self.n, self.d)
        }
    }
    fn add(&self, b: &Self) -> R<Self> {
        if self.n.bits().saturating_add(b.d.bits()) > MAX_BITS
            || b.n.bits().saturating_add(self.d.bits()) > MAX_BITS
            || self.d.bits().saturating_add(b.d.bits()) > MAX_BITS
        {
            return Err(Error("work_limit"));
        }
        Self::new(&self.n * &b.d + &b.n * &self.d, &self.d * &b.d)
    }
    fn mul(&self, b: &Self) -> R<Self> {
        if self.n.bits().saturating_add(b.n.bits()) > MAX_BITS
            || self.d.bits().saturating_add(b.d.bits()) > MAX_BITS
        {
            return Err(Error("work_limit"));
        }
        Self::new(&self.n * &b.n, &self.d * &b.d)
    }
    fn cmp_value(&self, b: &Self) -> R<std::cmp::Ordering> {
        if self.n.bits().saturating_add(b.d.bits()) > MAX_BITS
            || b.n.bits().saturating_add(self.d.bits()) > MAX_BITS
        {
            return Err(Error("work_limit"));
        }
        Ok((&self.n * &b.d).cmp(&(&b.n * &self.d)))
    }
}
#[derive(Clone)]
struct Problem {
    values: Vec<(Rat, Rat)>,
    extremes: Vec<(bool, Vec<usize>)>,
    relation: String,
    direct: BTreeMap<usize, Rat>,
    ext: BTreeMap<usize, Rat>,
    constant: Rat,
}
fn grouped(terms: Vec<(usize, String)>, size: usize) -> R<BTreeMap<usize, Rat>> {
    if terms.len() > MAX_ITEMS {
        return Err(Error("work_limit"));
    }
    let mut out: BTreeMap<usize, Rat> = BTreeMap::new();
    for (i, s) in terms {
        if i >= size {
            return Err(Error("invalid_problem"));
        }
        let r = Rat::parse(&s)?;
        let next = match out.get(&i) {
            Some(old) => old.add(&r)?,
            None => r,
        };
        out.insert(i, next);
    }
    // The normalized Lean domain includes zero coefficients in its disjointness check.
    Ok(out)
}
fn prepare(p: InputProblem) -> R<Problem> {
    if p.values.len() > MAX_ITEMS || p.extremes.len() > MAX_ITEMS || p.equations.len() != 1 {
        return Err(Error("invalid_problem"));
    }
    let mut values = Vec::new();
    for (l, h, whole) in p.values {
        let l = Rat::parse(&l)?;
        let h = Rat::parse(&h)?;
        if l.cmp_value(&h)?.is_gt() || (whole && (l != h || !l.d.is_one())) {
            return Err(Error("unsupported_problem"));
        }
        values.push((l, h));
    }
    let mut used = HashSet::new();
    let mut extremes = Vec::new();
    let mut total = 0usize;
    for (kind, members) in p.extremes {
        total = total
            .checked_add(members.len())
            .ok_or(Error("work_limit"))?;
        if total > MAX_ITEMS {
            return Err(Error("work_limit"));
        }
        if members.is_empty() || (kind != "max" && kind != "min") {
            return Err(Error("invalid_problem"));
        }
        for i in &members {
            if *i >= values.len() || !used.insert(*i) {
                return Err(Error("unsupported_problem"));
            }
        }
        extremes.push((kind == "max", members));
    }
    let (relation, direct, ext, constant) = p
        .equations
        .into_iter()
        .next()
        .ok_or(Error("invalid_problem"))?;
    if !["=", "<=", ">="].contains(&relation.as_str()) {
        return Err(Error("invalid_problem"));
    }
    let direct = grouped(direct, values.len())?;
    let ext = grouped(ext, extremes.len())?;
    if direct.keys().any(|i| used.contains(i)) {
        return Err(Error("unsupported_problem"));
    }
    Ok(Problem {
        values,
        extremes,
        relation,
        direct,
        ext,
        constant: Rat::parse(&constant)?,
    })
}
fn reference(p: &Problem) -> R<ResultItem> {
    let mut low = p.constant.clone();
    let mut high = p.constant.clone();
    let mut accumulate = |a: &Rat, l: &Rat, h: &Rat| -> R<()> {
        let (l, h) = if a.n.is_negative() { (h, l) } else { (l, h) };
        low = low.add(&a.mul(l)?)?;
        high = high.add(&a.mul(h)?)?;
        Ok(())
    };
    for (i, a) in &p.direct {
        let (l, h) = &p.values[*i];
        accumulate(a, l, h)?;
    }
    for (i, a) in &p.ext {
        let (is_max, members) = &p.extremes[*i];
        let (mut l, mut h) = p.values[members[0]].clone();
        for j in &members[1..] {
            let (nl, nh) = &p.values[*j];
            if (nl.cmp_value(&l)?.is_gt() && *is_max) || (nl.cmp_value(&l)?.is_lt() && !*is_max) {
                l = nl.clone();
            }
            if (nh.cmp_value(&h)?.is_gt() && *is_max) || (nh.cmp_value(&h)?.is_lt() && !*is_max) {
                h = nh.clone();
            }
        }
        accumulate(a, &l, &h)?;
    }
    let fits = match p.relation.as_str() {
        "=" => !low.n.is_positive() && !high.n.is_negative(),
        "<=" => !low.n.is_positive(),
        _ => !high.n.is_negative(),
    };
    Ok(ResultItem {
        low: low.text(),
        high: high.text(),
        fits,
    })
}

// This path uses only checked machine integers. Any conversion or arithmetic
// overflow escalates the whole problem to the independent bigint evaluator.
#[derive(Clone, Copy)]
struct Small {
    n: i128,
    d: i128,
}
impl Small {
    fn new(n: i128, d: i128) -> Option<Self> {
        if d <= 0 {
            return None;
        }
        let g = n.unsigned_abs().gcd(&(d as u128));
        let g = i128::try_from(g).ok()?;
        Some(Self {
            n: n.checked_div(g)?,
            d: d.checked_div(g)?,
        })
    }
    fn from(r: &Rat) -> Option<Self> {
        Self::new(r.n.to_i128()?, r.d.to_i128()?)
    }
    fn add(self, b: Self) -> Option<Self> {
        Self::new(
            self.n
                .checked_mul(b.d)?
                .checked_add(b.n.checked_mul(self.d)?)?,
            self.d.checked_mul(b.d)?,
        )
    }
    fn mul(self, b: Self) -> Option<Self> {
        Self::new(self.n.checked_mul(b.n)?, self.d.checked_mul(b.d)?)
    }
    fn cmp(self, b: Self) -> Option<std::cmp::Ordering> {
        Some(self.n.checked_mul(b.d)?.cmp(&b.n.checked_mul(self.d)?))
    }
    fn text(self) -> String {
        if self.d == 1 {
            self.n.to_string()
        } else {
            format!("{}/{}", self.n, self.d)
        }
    }
}
fn optimized(p: &Problem) -> Option<ResultItem> {
    let mut lo = Small::from(&p.constant)?;
    let mut hi = lo;
    let values = p
        .values
        .iter()
        .map(|(l, h)| Some((Small::from(l)?, Small::from(h)?)))
        .collect::<Option<Vec<_>>>()?;
    for (i, a) in &p.direct {
        let a = Small::from(a)?;
        let (l, h) = values[*i];
        let (l, h) = if a.n < 0 { (h, l) } else { (l, h) };
        lo = lo.add(a.mul(l)?)?;
        hi = hi.add(a.mul(h)?)?;
    }
    for (i, a) in &p.ext {
        let (is_max, members) = &p.extremes[*i];
        let (mut l, mut h) = values[members[0]];
        for member in &members[1..] {
            let (a, b) = values[*member];
            let cmp_l = a.cmp(l)?;
            let cmp_h = b.cmp(h)?;
            if (*is_max && cmp_l.is_gt()) || (!*is_max && cmp_l.is_lt()) {
                l = a;
            }
            if (*is_max && cmp_h.is_gt()) || (!*is_max && cmp_h.is_lt()) {
                h = b;
            }
        }
        let a = Small::from(a)?;
        let (l, h) = if a.n < 0 { (h, l) } else { (l, h) };
        lo = lo.add(a.mul(l)?)?;
        hi = hi.add(a.mul(h)?)?;
    }
    let fits = match p.relation.as_str() {
        "=" => lo.n <= 0 && hi.n >= 0,
        "<=" => lo.n <= 0,
        _ => hi.n >= 0,
    };
    Some(ResultItem {
        low: lo.text(),
        high: hi.text(),
        fits,
    })
}
fn execute(request: Request) -> R<Reply> {
    if request.schema != "bettong.engine/1"
        || request.operation != "evaluate"
        || request.plan.len() != 64
        || !request
            .plan
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
    {
        return Err(Error("invalid_request"));
    }
    if request.problems.len() > 1024 {
        return Err(Error("work_limit"));
    }
    let mut results = Vec::with_capacity(request.problems.len());
    for p in request.problems {
        let p = prepare(p)?;
        let exact = reference(&p)?;
        if let Some(fast) = optimized(&p)
            && fast != exact
        {
            return Err(Error("arithmetic_disagreement"));
        }
        results.push(IndexedResult {
            ordinal: results.len(),
            result: exact,
        });
    }
    Ok(Reply {
        schema: "bettong.reply/2",
        request_sha256: String::new(),
        plan: request.plan,
        results,
    })
}
fn run(input: &Path, output: &Path) -> R<()> {
    let f = File::open(input).map_err(|_| Error("input_error"))?;
    let mut bytes = Vec::new();
    f.take(MAX_FILE + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| Error("input_error"))?;
    if bytes.len() as u64 > MAX_FILE {
        return Err(Error("input_too_large"));
    }
    let schema: serde_json::Value =
        serde_json::from_slice(&bytes).map_err(|_| Error("invalid_request"))?;
    if matches!(
        schema.get("schema").and_then(|v| v.as_str()),
        Some("bettong.stream-batch/1" | "bettong.stream-batch/2")
    ) {
        return batch::execute(input, output, &bytes).map_err(|_| Error("batch_error"));
    }
    if schema.get("schema").and_then(|v| v.as_str()) == Some("bettong.stream/1") {
        let data = stream::execute(&bytes, output).map_err(|_| Error("stream_error"))?;
        let opened = OpenOptions::new().write(true).create_new(true).open(output);
        let written = match opened {
            Ok(mut file) => {
                let result = file.write_all(&data).and_then(|_| file.sync_all());
                if result.is_err() {
                    drop(file);
                    let _ = std::fs::remove_file(output);
                }
                result
            }
            Err(error) => Err(error),
        };
        if written.is_err() {
            if schema.get("operation").and_then(|v| v.as_str()) == Some("decide") {
                let _ = std::fs::remove_file(output.parent().unwrap_or(Path::new("/")).join(
                    if schema.get("compression").is_some() {
                        "decisions.tsv.zst"
                    } else {
                        "decisions.tsv"
                    },
                ));
            }
            return Err(Error("output_error"));
        }
        return Ok(());
    }
    let request: Request = serde_json::from_slice(&bytes).map_err(|_| Error("invalid_request"))?;
    let mut result = execute(request)?;
    result.request_sha256 = Sha256::digest(&bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let data = serde_json::to_vec(&result).map_err(|_| Error("output_error"))?;
    if data.len() as u64 > MAX_FILE {
        return Err(Error("work_limit"));
    }
    let mut f = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output)
        .map_err(|_| Error("output_error"))?;
    if f.write_all(&data).and_then(|_| f.sync_all()).is_err() {
        drop(f);
        let _ = std::fs::remove_file(output);
        return Err(Error("output_error"));
    }
    Ok(())
}
fn main() {
    let args: Vec<_> = std::env::args_os().collect();
    let result = if args.len() != 3 {
        Err(Error("invalid_arguments"))
    } else {
        run(Path::new(&args[1]), Path::new(&args[2]))
    };
    if let Err(e) = result {
        eprintln!("{{\"code\":\"{}\"}}", e.0);
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn req(problem: &str) -> Request {
        serde_json::from_str(&format!(
            r#"{{"schema":"bettong.engine/1","operation":"evaluate","plan":"{}","problems":[{}]}}"#,
            "a".repeat(64),
            problem
        ))
        .unwrap()
    }
    fn result(problem: &str) -> ResultItem {
        execute(req(problem)).unwrap().results.remove(0).result
    }
    #[test]
    fn extreme_and_constant() {
        assert_eq!(
            result(
                r#"{"values":[["1/2","1",false]],"extremes":[["max",[0]]],"equations":[["=",[],[[0,"-1"]],"1"]]}"#
            ),
            ResultItem {
                low: "0".into(),
                high: "1/2".into(),
                fits: true
            }
        );
    }
    #[test]
    fn signed_cancellation_and_relations() {
        for (rel, fit) in [("=", false), ("<=", false), (">=", true)] {
            let p = format!(
                r#"{{"values":[["-3","2",false]],"extremes":[],"equations":[["{}",[[0,"1"],[0,"-1"]],[],"2"]]}}"#,
                rel
            );
            assert_eq!(
                result(&p),
                ResultItem {
                    low: "2".into(),
                    high: "2".into(),
                    fits: fit
                }
            );
        }
    }
    #[test]
    fn min_max_negative_and_endpoints() {
        let p = r#"{"values":[["-3","-1",false],["2","3",false],["1","4",false]],"extremes":[["min",[0,1]],["max",[2]]],"equations":[["=",[],[[0,"-2"],[1,"1"]],"-3"]]}"#;
        assert_eq!(
            result(p),
            ResultItem {
                low: "0".into(),
                high: "7".into(),
                fits: true
            }
        );
    }
    #[test]
    fn rational_canonical() {
        for s in ["01", "-0", "2/4", "1/1", "1/-2", "+1", "0/2", "1/0", "1.0"] {
            assert!(Rat::parse(s).is_err(), "{s}");
        }
        for s in ["0", "-1", "1/2", "-9/10"] {
            assert_eq!(Rat::parse(s).unwrap().text(), s);
        }
    }
    #[test]
    fn rejects_overlap_and_integers() {
        for p in [
            r#"{"values":[["0","1",false]],"extremes":[["max",[0]]],"equations":[["=",[[0,"1"]],[],"0"]]}"#,
            r#"{"values":[["0","1",true]],"extremes":[],"equations":[["=",[],[],"0"]]}"#,
            r#"{"values":[["0","1",false]],"extremes":[["max",[0,0]]],"equations":[["=",[],[],"0"]]}"#,
        ] {
            assert!(execute(req(p)).is_err());
        }
    }
    #[test]
    fn overflow_escalates() {
        let p = r#"{"values":[["170141183460469231731687303715884105727","170141183460469231731687303715884105727",true]],"extremes":[],"equations":[["=",[[0,"2"]],[],"0"]]}"#;
        let p = prepare(req(p).problems.remove(0)).unwrap();
        assert!(optimized(&p).is_none());
        assert_eq!(
            reference(&p).unwrap().high,
            "340282366920938463463374607431768211454"
        );
    }
    #[test]
    fn unknown_fields_rejected() {
        let bad = format!(
            r#"{{"schema":"bettong.engine/1","operation":"evaluate","plan":"{}","problems":[],"extra":1}}"#,
            "a".repeat(64)
        );
        assert!(serde_json::from_str::<Request>(&bad).is_err());
    }
    #[test]
    fn numeric_boundaries_and_empty_equation() {
        assert!(Rat::parse(&"9".repeat(1000)).is_ok());
        assert!(matches!(
            Rat::parse(&"9".repeat(1001)),
            Err(Error("number_too_long"))
        ));
        let p = r#"{"values":[],"extremes":[],"equations":[["=",[],[],"0"]]}"#;
        assert_eq!(
            result(p),
            ResultItem {
                low: "0".into(),
                high: "0".into(),
                fits: true
            }
        );
        let p = r#"{"values":[["-170141183460469231731687303715884105728","-170141183460469231731687303715884105728",true]],"extremes":[],"equations":[[">=",[[0,"-1"]],[],"0"]]}"#;
        let p = prepare(req(p).problems.remove(0)).unwrap();
        assert!(optimized(&p).is_none());
        assert_eq!(
            reference(&p).unwrap().low,
            "170141183460469231731687303715884105728"
        );
    }
    #[test]
    fn file_output_is_fresh_and_rejections_write_nothing() {
        let dir = std::env::temp_dir().join(format!("bettong-engine-test-{}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        let input = dir.join("request");
        let output = dir.join("response");
        std::fs::write(&input, b"{}").unwrap();
        assert!(run(&input, &output).is_err());
        assert!(!output.exists());
        let request = format!(
            r#"{{"schema":"bettong.engine/1","operation":"evaluate","plan":"{}","problems":[]}}"#,
            "a".repeat(64)
        );
        std::fs::write(&input, request).unwrap();
        run(&input, &output).unwrap();
        let reply = std::fs::read(&output).unwrap();
        assert!(run(&input, &output).is_err());
        assert_eq!(std::fs::read(&output).unwrap(), reply);
        std::fs::remove_dir_all(dir).unwrap();
    }
}
