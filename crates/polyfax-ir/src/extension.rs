//! Closed-world Serde mirror of `polyfax_agent/schemas/extension.py`, with the design entries a delta carries.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

use crate::blueprint::{SynthesisLane, TargetLang, UnitChange};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum Provenance {
    #[serde(rename = "USER_EXPLICIT")]
    UserExplicit,
    #[serde(rename = "PLANNER_INFERRED_APPROVED")]
    PlannerInferredApproved,
    #[serde(rename = "REPO_EXTRACTED")]
    RepoExtracted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum ComparisonOp {
    #[serde(rename = "<=")]
    AtMost,
    #[serde(rename = "<")]
    Below,
    #[serde(rename = ">=")]
    AtLeast,
    #[serde(rename = ">")]
    Above,
    #[serde(rename = "==")]
    Equal,
    #[serde(rename = "!=")]
    NotEqual,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct UnitDesign {
    pub name: String,
    pub language: TargetLang,
    pub signature: String,
    pub spec: String,
    pub path: String,
    pub emitter_kind: String,
    pub emitter_spec_jcs: String,
    pub preconditions: Vec<String>,
    pub postconditions: Vec<String>,
    pub invariants: Vec<String>,
    pub callees: Vec<String>,
    pub security_boundary: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct WireContract {
    pub contract_id: String,
    pub producer_lang: TargetLang,
    pub consumer_lang: TargetLang,
    pub producer_schema_jcs: String,
    pub consumer_schema_jcs: String,
    pub source: Provenance,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct LinearTerm {
    pub var: String,
    pub coeff: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct LinearConstraint {
    pub id: String,
    pub lhs: Vec<LinearTerm>,
    pub op: ComparisonOp,
    pub rhs: String,
    pub source: Provenance,
    pub statement: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct AssumptionDesign {
    pub category: String,
    pub statement: String,
    pub value_jcs: String,
    pub provenance: Provenance,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct ExtensionDelta {
    pub schema_version: String,
    pub title: String,
    pub summary: String,
    pub add_types: BTreeMap<String, BTreeMap<String, String>>,
    pub modify_types: BTreeMap<String, BTreeMap<String, String>>,
    pub add_units: Vec<UnitDesign>,
    pub modify_units: Vec<UnitDesign>,
    pub remove_units: Vec<String>,
    pub add_wire_contracts: Vec<WireContract>,
    pub add_constraints: Vec<LinearConstraint>,
    pub assumptions: Vec<AssumptionDesign>,
    pub open_questions: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct AddedUnit {
    pub name: String,
    pub language: TargetLang,
    pub lane: SynthesisLane,
    pub callees: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize, Eq)]
#[serde(deny_unknown_fields)]
pub struct ExtensionSummary {
    pub schema_version: String,
    pub parent_run_id: String,
    pub parent_certificate_digest_0x0c: String,
    pub revision_number: u32,
    pub pinned: Vec<String>,
    pub rechecked: Vec<String>,
    pub modified: Vec<UnitChange>,
    pub added: Vec<AddedUnit>,
    pub removed: Vec<String>,
    pub new_types: Vec<String>,
    pub changed_types: Vec<String>,
    pub new_contracts: Vec<String>,
}
