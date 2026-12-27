//! One predeclared continuous, one-decimal profile. Both intervals include their endpoints.
use anyhow::{Result, anyhow, ensure};

pub fn number(raw: &str) -> Result<Option<i128>> {
    if raw.is_empty() || raw == "-999" {
        return Ok(None);
    }
    let text = raw.strip_prefix('-').unwrap_or(raw).as_bytes();
    // Most cells have one or two integer digits. Parse these without a loop,
    // while retaining the same spelling checks as the general path.
    let short = match text {
        [a, b'.', c] if a.is_ascii_digit() && c.is_ascii_digit() => {
            Some(i128::from(a - b'0') * 10 + i128::from(c - b'0'))
        }
        [a, b, b'.', c] if a.is_ascii_digit() && b.is_ascii_digit() && c.is_ascii_digit() => {
            Some(i128::from(a - b'0') * 100 + i128::from(b - b'0') * 10 + i128::from(c - b'0'))
        }
        _ => None,
    };
    if let Some(v) = short {
        return Ok(Some(if raw.starts_with('-') { -v } else { v }));
    }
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
        let key = hour.as_bytes();
        let expected = key.len() == 2
            && self.rows < 24
            && key[0] == b'0' + (self.rows / 10) as u8
            && key[1] == b'0' + (self.rows % 10) as u8;
        if self.wrong || !expected {
            // Until the first irregular key, the preceding key is implied by
            // rows. Materialize it only for this comparison, then retain the
            // actual key for all subsequent irregular rows.
            let previous_bytes = if self.rows > 0 && !self.wrong {
                let previous = self.rows - 1;
                [b'0' + (previous / 10) as u8, b'0' + (previous % 10) as u8]
            } else {
                [0; 2]
            };
            let previous = if self.rows > 0 && !self.wrong {
                std::str::from_utf8(&previous_bytes).expect("ASCII hour")
            } else {
                self.last.as_str()
            };
            ensure!(self.rows == 0 || previous <= hour, "rows_unordered");
            self.repeated |= self.rows > 0 && hour == previous;
            self.last.clear();
            self.last.push_str(hour);
            self.missing_key |= hour.is_empty();
            self.wrong = true;
        }
        self.rows = self
            .rows
            .checked_add(1)
            .ok_or_else(|| anyhow!("too_many_rows"))?;
        let value = number(text)?;
        self.present |= value.is_some();
        self.gaps |= value.is_none() || flag.is_empty();
        match flag {
            "I" | "C" | "M" => (),
            "" => self.missing_flag = true,
            "V" | "E" => {
                if let Some(v) = value {
                    self.count = self
                        .count
                        .checked_add(1)
                        .ok_or_else(|| anyhow!("count_overflow"))?;
                    self.sum = self
                        .sum
                        .checked_add(v)
                        .ok_or_else(|| anyhow!("sum_overflow"))?;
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
