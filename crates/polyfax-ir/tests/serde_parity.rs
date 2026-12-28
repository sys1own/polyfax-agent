use polyfax_ir::blueprint::{AssumptionEntry, TcbTier, TransportKind};

#[test]
fn digit_containing_variants_use_explicit_names() {
    let pairs = [
        (serde_json::to_string(&TcbTier::Tier1FormalChecked).unwrap(), "\"TIER_1_FORMAL_CHECKED\""),
        (serde_json::to_string(&TcbTier::Tier2EmpiricalHardened).unwrap(), "\"TIER_2_EMPIRICAL_HARDENED\""),
        (serde_json::to_string(&TcbTier::Tier3IntegrationBasic).unwrap(), "\"TIER_3_INTEGRATION_BASIC\""),
        (serde_json::to_string(&TransportKind::Pyo3Bridge).unwrap(), "\"PYO3_BRIDGE\""),
    ];
    for (got, want) in pairs {
        assert_eq!(got, want);
    }
}

#[test]
fn unknown_fields_are_refused() {
    let text = r#"{"assumption_id":"asm_00000000","category":"SECURITY_POSTURE","statement":"abcd",
        "default_value_jcs":"1","provenance":"USER_EXPLICIT","affected_uids":[],"approved_by_human":true,"extra":1}"#;
    assert!(serde_json::from_str::<AssumptionEntry>(text).is_err());
}
