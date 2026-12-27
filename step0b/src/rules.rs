//! One predeclared continuous, one-decimal profile. Both intervals include their endpoints.
use anyhow::{Result, ensure};

pub fn number(raw: &str) -> Result<Option<i128>> {
    if raw.is_empty() || raw == "-999" {
        return Ok(None);
    }
    let text = raw.strip_prefix('-').unwrap_or(raw).as_bytes();
    let n = text.len();
    ensure!(
        (3..=18).contains(&n) && text[n - 2] == b'.' && text[n - 1].is_ascii_digit(),
        "outside_numeric_profile"
    );
    let mut v = 0_i128;
    for &b in &text[..n - 2] {
        ensure!(b.is_ascii_digit(), "outside_numeric_profile");
        v = v * 10 + i128::from(b - b'0');
    }
    v = v * 10 + i128::from(text[n - 1] - b'0');
    Ok(Some(if raw.starts_with('-') { -v } else { v }))
}

#[derive(Default)]
pub struct Hours {
    pub rows: u64,
    pub gaps: bool,
    last: String,
    missing_key: bool,
    repeated: bool,
    wrong: bool,
    present: bool,
    missing_flag: bool,
    unknown: bool,
    count: i128,
    sum: i128,
    maximum: Option<i128>,
}

pub type Fields = [&'static str; 8];

impl Hours {
    pub fn add(&mut self, hour: &str, text: &str, flag: &str) -> Result<()> {
        ensure!(
            self.rows == 0 || self.last.as_str() <= hour,
            "rows_unordered"
        );
        self.repeated |= self.rows > 0 && hour == self.last;
        self.last.clear();
        self.last.push_str(hour);
        self.missing_key |= hour.is_empty();
        let key = hour.as_bytes();
        self.wrong |= key.len() != 2
            || self.rows >= 24
            || key[0] != b'0' + (self.rows / 10) as u8
            || key[1] != b'0' + (self.rows % 10) as u8;
        self.rows += 1;
        let value = number(text)?;
        self.present |= value.is_some();
        self.gaps |= value.is_none() || flag.is_empty();
        match flag {
            "I" | "C" | "M" => (),
            "" => self.missing_flag = true,
            "V" | "E" => {
                if let Some(v) = value {
                    self.count += 1;
                    self.sum += v;
                    self.maximum = Some(self.maximum.map_or(v, |old| old.max(v)));
                }
            }
            _ => self.unknown = true,
        }
        Ok(())
    }

    pub fn decide(&self, published: &str, mean: bool) -> Result<Fields> {
        let p = number(published)?;
        let reason = if self.rows == 0 {
            "no_records"
        } else if self.missing_key {
            "missing_key"
        } else if self.repeated {
            "repeated_key"
        } else if self.wrong || self.rows != 24 {
            "unexpected_records"
        } else if p.is_none() || self.missing_flag {
            "missing_value"
        } else if self.unknown {
            "unlisted_code"
        } else if self.count == 0 {
            "nothing_selected"
        } else {
            ""
        };
        if !reason.is_empty() {
            let verdict = if p.is_none() || !self.present {
                "UNAVAILABLE"
            } else {
                "UNKNOWN"
            };
            return Ok([verdict, reason, "undecided", reason, "", "", "", ""]);
        }
        let p = p.unwrap();
        let (distance, radius) = if mean {
            ((p * self.count - self.sum).abs(), self.count)
        } else {
            ((p - self.maximum.unwrap()).abs(), 1)
        };
        Ok(if distance <= radius {
            ["SAT", "", "fits", "", "", "", "", ""]
        } else if distance <= 2 * radius {
            ["UNSAT", "", "fails", "", "fits", "", "fits_wider", ""]
        } else {
            ["UNSAT", "", "fails", "", "fails", "", "", ""]
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn series(value: &str, flag: &str) -> Hours {
        let mut h = Hours::default();
        for i in 0..24 {
            h.add(&format!("{i:02}"), value, flag).unwrap();
        }
        h
    }
    #[test]
    fn closed_and_wider() {
        for mean in [true, false] {
            let h = series("-1.0", "E");
            assert_eq!(h.decide("-0.9", mean).unwrap()[0], "SAT");
            assert_eq!(h.decide("-1.2", mean).unwrap()[6], "fits_wider");
            assert_eq!(h.decide("-1.3", mean).unwrap()[4], "fails");
            assert_eq!(h.decide("-999", mean).unwrap()[0], "UNAVAILABLE");
        }
    }
    #[test]
    fn bad_cells_and_shape() {
        assert_eq!(
            Hours::default().decide("0.0", true).unwrap()[1],
            "no_records"
        );
        assert_eq!(
            series("1.0", "X").decide("0.0", true).unwrap()[1],
            "unlisted_code"
        );
        assert_eq!(
            series("1.0", "C").decide("0.0", true).unwrap()[1],
            "nothing_selected"
        );
        assert_eq!(
            series("", "M").decide("0.0", true).unwrap()[0],
            "UNAVAILABLE"
        );
        let mut h = series("0.0", "V");
        assert!(h.add("01", "0.0", "V").is_err());
        h.add("23", "0.0", "V").unwrap();
        assert_eq!(h.decide("1.0", false).unwrap()[1], "repeated_key");
        for bad in [
            "1",
            " 1.0",
            "1.00",
            "-",
            "nan",
            "1e4",
            "99999999999999999.0",
        ] {
            assert!(number(bad).is_err());
        }
    }
}
