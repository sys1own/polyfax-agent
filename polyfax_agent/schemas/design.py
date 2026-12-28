"""`polyfax.design.v1`: the structured build design the planner projects and both planes audit."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from polyfax_agent.schemas.blueprint import BuildMode, Frozen, OracleAuthority, TargetLang

Provenance = Literal["USER_EXPLICIT", "PLANNER_INFERRED_APPROVED", "REPO_EXTRACTED"]


class UnitDesign(Frozen):
    name: str
    language: TargetLang
    signature: str
    spec: str = ""
    path: str = ""
    emitter_kind: str = ""
    emitter_spec_jcs: str = ""
    preconditions: tuple[str, ...] = ()
    postconditions: tuple[str, ...] = ()
    invariants: tuple[str, ...] = ()
    callees: tuple[str, ...] = ()
    security_boundary: bool = False


class OracleCase(Frozen):
    case_id: str
    unit: str
    kind: Literal["ok", "nok"]
    input_jcs: str
    expect_jcs: str
    authority: OracleAuthority = "SPEC_DERIVED_PRE_IMPL"


class TestFile(Frozen):
    """Brownfield acceptance or regression test, run with the native runner."""

    __test__: ClassVar[bool] = False  # a schema, not a pytest class

    path: str
    content: str
    authority: OracleAuthority = "HUMAN_SUPPLIED"


class WireContract(Frozen):
    contract_id: str
    producer_lang: TargetLang
    consumer_lang: TargetLang
    producer_schema_jcs: str
    consumer_schema_jcs: str
    source: Provenance = "USER_EXPLICIT"


class LinearTerm(Frozen):
    var: str
    coeff: str = "1"


class LinearConstraint(Frozen):
    id: str
    lhs: tuple[LinearTerm, ...] = Field(min_length=1)
    op: Literal["<=", "<", ">=", ">", "==", "!="]
    rhs: str
    source: Provenance = "USER_EXPLICIT"
    statement: str = ""


class DependencyDesign(Frozen):
    clause_id: str
    ecosystem: Literal["cargo", "pypi", "npm", "go", "cmake_vcpkg", "system_abi"]
    package: str
    constraint: str
    source: Provenance = "USER_EXPLICIT"


class AssumptionDesign(Frozen):
    category: Literal[
        "ERROR_SEMANTICS", "CONCURRENCY", "SCHEMA_VERSION", "PERFORMANCE_BOUND",
        "TOOLCHAIN_PIN", "ENV_CONTRACT", "SECURITY_POSTURE",
    ]
    statement: str
    value_jcs: str = "null"
    provenance: Provenance = "PLANNER_INFERRED_APPROVED"


class BuildSpec(Frozen):
    schema_version: Literal["polyfax.design.v1"] = "polyfax.design.v1"
    title: str
    mode: BuildMode = "GREENFIELD"
    summary: str = ""
    types: dict[str, dict[str, str]] = Field(default_factory=dict)
    units: tuple[UnitDesign, ...] = ()
    cases: tuple[OracleCase, ...] = ()
    test_files: tuple[TestFile, ...] = ()
    wire_contracts: tuple[WireContract, ...] = ()
    constraints: tuple[LinearConstraint, ...] = ()
    dependencies: tuple[DependencyDesign, ...] = ()
    assumptions: tuple[AssumptionDesign, ...] = ()
    open_questions: tuple[str, ...] = ()
