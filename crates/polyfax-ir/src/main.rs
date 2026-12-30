//! `polyfax-ir`: line-delimited JSON service over stdin/stdout.
//!
//! Request: `{"op": "canon"|"seal"|"seal_hex"|"seal_file"|"bridge"|"roundtrip"|"tags", ...}`.
//! Response: `{"ok": <string|array>}` or `{"err": <message>}`, one line per request.

use std::io::{BufRead, Write};

use polyfax_ir::{blueprint, certificates, extension, jcs, sealing};
use serde::de::DeserializeOwned;
use serde::Serialize;
use serde_json::{json, Value};

fn text<'a>(req: &'a Value, key: &str) -> Result<&'a str, String> {
    req.get(key)
        .and_then(Value::as_str)
        .ok_or_else(|| format!("missing string field {key}"))
}

fn tag(req: &Value) -> Result<u8, String> {
    req.get("tag")
        .and_then(Value::as_u64)
        .and_then(|t| u8::try_from(t).ok())
        .ok_or_else(|| "missing or invalid tag".to_string())
}

fn mirror<T: DeserializeOwned + Serialize>(payload: &str) -> Result<String, String> {
    jcs::admit(payload)?;
    let typed: T = serde_json::from_str(payload).map_err(|e| format!("serde parity error: {e}"))?;
    let again = serde_json::to_string(&typed).map_err(|e| e.to_string())?;
    jcs::canonicalize(&again)
}

fn roundtrip(kind: &str, payload: &str) -> Result<String, String> {
    use blueprint as b;
    use certificates as c;
    use extension as x;
    match kind {
        "ExtensionLineage" => mirror::<b::ExtensionLineage>(payload),
        "ExtensionDelta" => mirror::<x::ExtensionDelta>(payload),
        "ExtensionSummary" => mirror::<x::ExtensionSummary>(payload),
        "ExtensionRecord" => mirror::<c::ExtensionRecord>(payload),
        "AssumptionLedger" => mirror::<b::AssumptionLedger>(payload),
        "BoundaryContractSpec" => mirror::<b::BoundaryContractSpec>(payload),
        "SubComponentSpec" => mirror::<b::SubComponentSpec>(payload),
        "LockedOraclePack" => mirror::<b::LockedOraclePack>(payload),
        "TaskBlueprint" => mirror::<b::TaskBlueprint>(payload),
        "ToolchainFaultCertificate" => mirror::<c::ToolchainFaultCertificate>(payload),
        "LocalUnitImplBugCertificate" => mirror::<c::LocalUnitImplBugCertificate>(payload),
        "BoundaryArchMismatchCertificate" => mirror::<c::BoundaryArchMismatchCertificate>(payload),
        "SpecContradictionMusCertificate" => mirror::<c::SpecContradictionMusCertificate>(payload),
        "OracleInadequacyCertificate" => mirror::<c::OracleInadequacyCertificate>(payload),
        "SecurityOrTamperCertificate" => mirror::<c::SecurityOrTamperCertificate>(payload),
        "EscalationWitnessCertificate" => mirror::<c::EscalationWitnessCertificate>(payload),
        "MinimalExclusionPredicate" => mirror::<c::MinimalExclusionPredicate>(payload),
        "BuildCertificate" => mirror::<c::BuildCertificate>(payload),
        other => Err(format!("unknown mirror type {other}")),
    }
}

fn handle(line: &str) -> Result<Value, String> {
    let req: Value = serde_json::from_str(line).map_err(|e| format!("bad request: {e}"))?;
    match text(&req, "op")? {
        "canon" => Ok(json!(jcs::canonicalize(text(&req, "json")?)?)),
        "seal" => Ok(json!(sealing::seal_json(tag(&req)?, text(&req, "json")?)?)),
        "seal_hex" => Ok(json!(sealing::seal_bytes(
            tag(&req)?,
            &sealing::decode_hex(text(&req, "hex")?)?
        )?)),
        "seal_file" => {
            let data = std::fs::read(text(&req, "path")?).map_err(|e| e.to_string())?;
            Ok(json!(sealing::seal_bytes(tag(&req)?, &data)?))
        }
        "bridge" => Ok(json!(sealing::cbir_bridge(text(&req, "digest")?)?)),
        "roundtrip" => Ok(json!(roundtrip(text(&req, "type")?, text(&req, "json")?)?)),
        "tags" => Ok(json!(sealing::TAGS)),
        other => Err(format!("unknown op {other}")),
    }
}

fn main() {
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let reply = match handle(&line) {
            Ok(value) => json!({ "ok": value }),
            Err(message) => json!({ "err": message }),
        };
        if writeln!(stdout, "{reply}").and_then(|_| stdout.flush()).is_err() {
            break;
        }
    }
}
