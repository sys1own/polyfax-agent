//! Domain-separated BLAKE3 sealing: `BLAKE3(tag || payload)`.

use crate::jcs;

/// The collision-free tag registry (mirrored by `polyfax_agent/storage/sealing.py`).
pub const TAGS: &[(u8, &str)] = &[
    (0x01, "POLYFAX_RAW_FILE_BYTES"),
    (0x02, "POLYFAX_CODE_HIN_GRAPH"),
    (0x03, "POLYFAX_VERBATIM_OR_EMITTED_KERNEL"),
    (0x04, "POLYFAX_EVIDENCE_RECORD"),
    (0x05, "POLYFAX_VERDICT_RECEIPT"),
    (0x06, "POLYFAX_ASSUMPTION_LEDGER"),
    (0x07, "POLYFAX_INIT_LOCK_BLUEPRINT"),
    (0x08, "POLYFAX_SUBCOMPONENT_SPEC"),
    (0x09, "POLYFAX_MODULE_MERKLE"),
    (0x0A, "POLYFAX_BOUNDARY_CONTRACT_LEDGER"),
    (0x0B, "POLYFAX_LOCKED_ORACLE_PACK"),
    (0x0C, "POLYFAX_BUILD_CERTIFICATE"),
    (0x0D, "POLYFAX_DIAGNOSTIC_FINGERPRINT"),
    (0x0E, "POLYFAX_WAVE_SNAPSHOT_ROOT"),
    (0x0F, "POLYFAX_CBIR_INTERFACE_BRIDGE"),
    (0x10, "POLYFAX_SYSTEM_TOPOLOGY_IR"),
    (0x11, "POLYFAX_BILLING_CHAIN_ENTRY"),
    (0x12, "POLYFAX_MUTATION_AUDIT_RECEIPT"),
    (0x13, "POLYFAX_DUAL_FALSIFIER_WITNESS"),
    (0x14, "POLYFAX_AUTO_SPEC_AUDIT_RECEIPT"),
    (0x15, "POLYFAX_RUN_MANIFEST"),
    (0x16, "POLYFAX_SEALED_BUILD_DOSSIER"),
    (0x17, "POLYFAX_EXPORT_ARCHIVE"),
    (0x18, "POLYFAX_TOOLCHAIN_FINGERPRINT"),
    (0x19, "POLYFAX_FROZEN_CORE_LOCK"),
    (0x1A, "POLYFAX_OVERLAY_DIFF_PATCH"),
    (0x1B, "POLYFAX_ACTION_CARD"),
    (0x1C, "POLYFAX_RUN_CHECKPOINT"),
    (0x20, "CERT_TOOLCHAIN_FAULT"),
    (0x21, "CERT_LOCAL_IMPL_BUG"),
    (0x22, "CERT_BOUNDARY_MISMATCH"),
    (0x23, "CERT_SPEC_CONTRADICTION_MUS"),
    (0x24, "CERT_ORACLE_INADEQUACY"),
    (0x25, "CERT_SECURITY_OR_TAMPER"),
    (0x26, "CERT_CANONICAL_MEP"),
    (0x27, "CERT_ESCALATION_WITNESS"),
    (0x30, "CONTROL_ARCH_SEARCH_STATE"),
    (0x31, "CONTROL_DUHEM_QUINE_WITNESS"),
    (0x32, "CONTROL_BLOCK_AB_PREFIX_LOCK"),
    (0x33, "CONTROL_PROGRESS_RECEIPT"),
];

pub fn is_registered(tag: u8) -> bool {
    TAGS.iter().any(|(t, _)| *t == tag)
}

/// `BLAKE3(tag || payload)` as lowercase hex.
pub fn seal_bytes(tag: u8, payload: &[u8]) -> Result<String, String> {
    if !is_registered(tag) {
        return Err(format!("unregistered domain tag 0x{tag:02x}"));
    }
    let mut hasher = blake3::Hasher::new();
    hasher.update(&[tag]);
    hasher.update(payload);
    Ok(hasher.finalize().to_hex().to_string())
}

/// `BLAKE3(tag || JCS(text))` as lowercase hex.
pub fn seal_json(tag: u8, text: &str) -> Result<String, String> {
    seal_bytes(tag, jcs::canonicalize(text)?.as_bytes())
}

/// `BLAKE3(0x0F || cbir_0x07_digest_32B)`: wraps an imported context-ir unit interface digest.
pub fn cbir_bridge(cbir_digest_hex: &str) -> Result<String, String> {
    let raw = decode_hex(cbir_digest_hex)?;
    if raw.len() != 32 {
        return Err("cbir interface digest must be 32 bytes".into());
    }
    seal_bytes(0x0F, &raw)
}

pub fn decode_hex(text: &str) -> Result<Vec<u8>, String> {
    if text.len() % 2 != 0 || !text.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("invalid hex".into());
    }
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).map_err(|e| e.to_string()))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn registry_has_40_distinct_tags_and_digests() {
        assert_eq!(TAGS.len(), 40);
        let tags: HashSet<u8> = TAGS.iter().map(|t| t.0).collect();
        let names: HashSet<&str> = TAGS.iter().map(|t| t.1).collect();
        assert_eq!((tags.len(), names.len()), (40, 40));
        let digests: HashSet<String> = TAGS.iter().map(|t| seal_bytes(t.0, b"x").unwrap()).collect();
        assert_eq!(digests.len(), 40);
    }

    #[test]
    fn unregistered_tag_is_refused() {
        assert!(seal_bytes(0x1D, b"x").is_err());
        assert!(seal_bytes(0x34, b"x").is_err());
    }

    #[test]
    fn bridge_wraps_raw_digest_bytes() {
        let digest = "00".repeat(32);
        assert_eq!(cbir_bridge(&digest).unwrap(), seal_bytes(0x0F, &[0u8; 32]).unwrap());
        assert!(cbir_bridge("abcd").is_err());
    }
}
