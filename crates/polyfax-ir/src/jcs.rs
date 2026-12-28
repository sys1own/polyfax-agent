//! RFC 8785 JSON Canonicalization Scheme with a strict admission validator.
//!
//! Key ordering is by UTF-16 code unit (so U+10000 sorts before U+E000). Admission rejects duplicate
//! keys, NaN, Infinity, negative zero, integers outside the IEEE-754 safe range and excessive nesting.

use std::collections::HashSet;
use std::fmt;

use serde::de::{self, DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::Value;

/// Maximum JSON nesting depth accepted at admission.
pub const MAX_DEPTH: usize = 128;
const MAX_SAFE: i64 = 9_007_199_254_740_991;

struct Admit {
    depth: usize,
}

impl<'de> DeserializeSeed<'de> for Admit {
    type Value = Value;

    fn deserialize<D: Deserializer<'de>>(self, deserializer: D) -> Result<Value, D::Error> {
        if self.depth > MAX_DEPTH {
            return Err(de::Error::custom("JSON nesting depth exceeds limit"));
        }
        deserializer.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Admit {
    type Value = Value;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("an I-JSON value")
    }

    fn visit_unit<E: de::Error>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }

    fn visit_bool<E: de::Error>(self, v: bool) -> Result<Value, E> {
        Ok(Value::Bool(v))
    }

    fn visit_i64<E: de::Error>(self, v: i64) -> Result<Value, E> {
        if !(-MAX_SAFE..=MAX_SAFE).contains(&v) {
            return Err(E::custom(format!("integer {v} outside IEEE-754 safe range")));
        }
        Ok(Value::Number(v.into()))
    }

    fn visit_u64<E: de::Error>(self, v: u64) -> Result<Value, E> {
        if v > MAX_SAFE as u64 {
            return Err(E::custom(format!("integer {v} outside IEEE-754 safe range")));
        }
        Ok(Value::Number(v.into()))
    }

    fn visit_f64<E: de::Error>(self, v: f64) -> Result<Value, E> {
        if !v.is_finite() {
            return Err(E::custom("NaN and Infinity are forbidden"));
        }
        if v == 0.0 && v.is_sign_negative() {
            return Err(E::custom("negative zero is forbidden"));
        }
        // An integral float beyond the safe range is how serde_json reports huge integer literals.
        if v.fract() == 0.0 && v.abs() > MAX_SAFE as f64 && v.abs() < 1e21 {
            return Err(E::custom("integer outside IEEE-754 safe range"));
        }
        serde_json::Number::from_f64(v)
            .map(Value::Number)
            .ok_or_else(|| E::custom("non-representable float"))
    }

    fn visit_str<E: de::Error>(self, v: &str) -> Result<Value, E> {
        Ok(Value::String(v.to_owned()))
    }

    fn visit_string<E: de::Error>(self, v: String) -> Result<Value, E> {
        Ok(Value::String(v))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Value, A::Error> {
        let mut items = Vec::new();
        while let Some(item) = seq.next_element_seed(Admit { depth: self.depth + 1 })? {
            items.push(item);
        }
        Ok(Value::Array(items))
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
        let mut seen = HashSet::new();
        let mut object = serde_json::Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if !seen.insert(key.clone()) {
                return Err(de::Error::custom(format!("duplicate object key: {key}")));
            }
            let value = map.next_value_seed(Admit { depth: self.depth + 1 })?;
            object.insert(key, value);
        }
        Ok(Value::Object(object))
    }
}

/// Parse `text` under the admission rules.
pub fn admit(text: &str) -> Result<Value, String> {
    let mut de = serde_json::Deserializer::from_str(text);
    let value = Admit { depth: 0 }
        .deserialize(&mut de)
        .map_err(|e| format!("JCS admission error: {e}"))?;
    de.end().map_err(|e| format!("JCS admission error: {e}"))?;
    Ok(value)
}

/// Canonicalize JSON text per RFC 8785.
pub fn canonicalize(text: &str) -> Result<String, String> {
    let value = admit(text)?;
    serde_json_canonicalizer::to_string(&value).map_err(|e| format!("JCS error: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utf16_surrogates_sort_before_private_use() {
        let canon = canonicalize("{\"\u{E000}\":2,\"\u{10000}\":1}").unwrap();
        assert_eq!(canon, "{\"\u{10000}\":1,\"\u{E000}\":2}");
    }

    #[test]
    fn number_formatting() {
        assert_eq!(canonicalize("1.0").unwrap(), "1");
        assert_eq!(canonicalize("4.50").unwrap(), "4.5");
        assert_eq!(canonicalize("1e-7").unwrap(), "1e-7");
        assert_eq!(canonicalize("9007199254740991").unwrap(), "9007199254740991");
    }

    #[test]
    fn rejects_inadmissible_input() {
        for bad in [
            "NaN",
            "Infinity",
            "-Infinity",
            "-0.0",
            "-0.0e0",
            "9007199254740992",
            "-9007199254740992",
            "18446744073709551616",
            r#"{"a":1,"a":2}"#,
            r#"{"n":{"x":1,"x":2}}"#,
            "{} {}",
        ] {
            assert!(canonicalize(bad).is_err(), "accepted {bad}");
        }
        let deep = "[".repeat(200) + &"]".repeat(200);
        assert!(canonicalize(&deep).is_err());
    }
}
