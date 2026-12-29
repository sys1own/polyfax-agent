"""The Context Vault: strict addresses, a throwaway clone, a size-scaled budget, and nothing across the air gap.

git is replaced by a stand-in that writes a fixture repository; context-bundler, where installed, is the real one.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support import QUOTA_RUST, body
from test_web_api_and_sse import (
    BASE,
    TOKEN,
    WebTransport,
    approval,
    draft,
    events,
    make,
    needs,
    new_project,
    planner_replies,
)

from polyfax_agent.control.deepseek_provider import estimate_tokens
from polyfax_agent.planner import context_vault, github_source, workspace_context
from polyfax_agent.schemas.errors import VaultError
from polyfax_agent.storage.sealing import Tag, seal_bytes
from polyfax_agent.toolchain.discovery import upstream_binary

bundler = pytest.mark.skipif(not upstream_binary("context-bundler"), reason="needs context-bundler")

SHA = "0123456789abcdef0123456789abcdef01234567"
CANARY = "vault_canary_reconcile_ledger"
FIXTURE = {
    "README.md": "# Ledger\n\nReconciles entries.\n",
    "src/ledger.py": f'"""Ledger."""\n\n\ndef {CANARY}(entries: list[int]) -> int:\n'
                     '    """Sum the entries."""\n    return sum(entries)\n',
    "src/main.py": f"from ledger import {CANARY}\n\n\ndef main() -> None:\n    print({CANARY}([1, 2]))\n",
    "setup.py": "from setuptools import setup\n\nsetup(name='ledger')\n",
}


@pytest.fixture
def scratch(tmp_path, monkeypatch) -> Path:
    """Every temporary directory the code under test makes lands here, so leftovers are visible."""
    directory = tmp_path / "scratch"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def leftovers(scratch: Path) -> list[Path]:
    return list(scratch.glob(f"{context_vault.CLONE_PREFIX}*"))


class FakeGit:
    """Stands where `git` would: records each call and fills the destination with a fixture repository."""

    def __init__(self, files: dict[str, str] | None = None, code: int = 0, error: str = ""):
        self.files, self.code, self.error = files or FIXTURE, code, error
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(self, argv, env, cwd, dest, timeout, max_bytes):
        self.calls.append((argv, env))
        if argv[1] == "clone":
            if self.code:
                return self.code, "", self.error
            for name, text in {**self.files, ".git/HEAD": "ref: refs/heads/main\n"}.items():
                (dest / name).parent.mkdir(parents=True, exist_ok=True)
                (dest / name).write_text(text)
            return 0, "", ""
        return 0, (SHA if argv[-1] == "HEAD" and "--abbrev-ref" not in argv else "main") + "\n", ""


@pytest.fixture
def git(monkeypatch) -> FakeGit:
    fake = FakeGit()
    monkeypatch.setattr(github_source, "_git", fake)
    return fake


# ---- addresses -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("url", "owner", "name", "ref"), [
    ("https://github.com/octo/repo", "octo", "repo", None),
    ("https://github.com/octo/repo.git", "octo", "repo", None),
    ("https://github.com/octo/repo/", "octo", "repo", None),
    ("  https://github.com/o.c_t-o/re.po  ", "o.c_t-o", "re.po", None),
    ("https://github.com/octo/repo/tree/main", "octo", "repo", "main"),
    ("https://github.com/octo/repo/tree/release/1.2", "octo", "repo", "release/1.2"),
    ("https://github.com/octo/.github/tree/v1.0.0+build", "octo", ".github", "v1.0.0+build"),
])
def test_canonical_public_addresses_are_accepted(url, owner, name, ref):
    source = github_source.parse_github_url(url)
    assert (source.owner, source.name, source.ref) == (owner, name, ref)
    assert source.clone_url == f"https://github.com/{owner}/{name}.git"


HOSTILE = [
    "", "file:///etc/passwd", "http://github.com/octo/repo", "https://gitlab.com/octo/repo",
    "https://github.com.evil.example/octo/repo", "https://localhost/octo/repo", "https://127.0.0.1/octo/repo",
    "https://169.254.169.254/latest/meta-data", "ssh://git@github.com/octo/repo", "git@github.com:octo/repo.git",
    "https://user:pass@github.com/octo/repo", "https://token@github.com/octo/repo",
    "https://github.com:8443/octo/repo", "https://GitHub.com/octo/repo", "https://github.com/octo",
    "https://github.com/octo/repo?x=1", "https://github.com/octo/repo#readme", "--upload-pack=/bin/sh",
    "https://github.com/--upload-pack=x/repo", "https://github.com/octo/-repo", "https://github.com/../repo",
    "https://github.com/octo/..", "https://github.com/octo/repo/tree/--upload-pack=x",
    "https://github.com/octo/repo/tree/../../etc", "https://github.com/octo/repo/tree/a b",
    "https://github.com/octo/repo/tree/a;rm", "https://github.com/octo/repo/tree/$(id)",
    "https://github.com/octo/repo/tree/a`id`", "https://github.com/octo/repo/tree/x.lock",
    "https://github.com/octo/repo/blob/main/README.md", "https://github.com/octo/repo\nhttps://evil.example",
]


@pytest.mark.parametrize("url", HOSTILE)
def test_anything_else_is_refused(url):
    with pytest.raises(VaultError) as refused:
        github_source.parse_github_url(url)
    assert refused.value.http_status == 400 and refused.value.code == "GITHUB_URL_INVALID"


@pytest.mark.parametrize("branch", ["--upload-pack=x", "a..b", "a b", "/abs", "x/", "a|b", "-b"])
def test_a_branch_field_is_held_to_the_same_rules(branch):
    with pytest.raises(VaultError):
        github_source.parse_github_url("https://github.com/octo/repo", branch)


def test_address_and_branch_field_must_agree():
    with pytest.raises(VaultError):
        github_source.parse_github_url("https://github.com/octo/repo/tree/main", "other")
    assert github_source.parse_github_url("https://github.com/octo/repo", "dev").ref == "dev"


def test_git_receives_an_argv_vector_and_no_secrets(tmp_path, monkeypatch):
    for name in ("DEEPSEEK_API_KEY", "DEEPSEEK_API", "GITHUB_TOKEN", "CLIENT_SECRET", "SSH_AUTH_SOCK",
                 "GIT_ASKPASS", "GIT_CONFIG_COUNT"):
        monkeypatch.setenv(name, "sentinel-value")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    env = github_source.clone_env(tmp_path)
    assert "sentinel-value" not in env.values() and env["HTTPS_PROXY"] == "http://127.0.0.1:3128"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["HOME"] == str(tmp_path) and env["GIT_CONFIG_NOSYSTEM"] == "1"
    source = github_source.parse_github_url("https://github.com/octo/repo/tree/v2")
    argv = github_source.clone_argv(source, tmp_path / "out")
    assert argv[:2] == ["git", "clone"] and argv[-3:] == ["--", source.clone_url, str(tmp_path / "out")]
    for flag in ("--depth", "--single-branch", "--no-tags", "core.symlinks=false", "core.fsmonitor=false",
                 "credential.helper=", "protocol.allow=never"):
        assert flag in argv
    assert argv[argv.index("--branch") + 1] == "v2" and not any("TLS" in a or "sslVerify" in a for a in argv)


def test_a_slow_or_oversized_clone_is_killed(tmp_path):
    with pytest.raises(VaultError) as slow:
        github_source._git(["sleep", "20"], {}, tmp_path, tmp_path / "none", 0.6, 1 << 20)
    assert slow.value.code == "GITHUB_CLONE_TIMEOUT"
    (tmp_path / "big").mkdir()
    (tmp_path / "big" / "blob").write_bytes(b"x" * 4096)
    with pytest.raises(VaultError) as huge:
        github_source._git(["sleep", "20"], {}, tmp_path, tmp_path / "big", 30.0, 1024)
    assert huge.value.code == "REPO_TOO_LARGE" and huge.value.http_status == 422


def test_the_size_cap_is_checked_after_the_clone(tmp_path, git):
    source = github_source.parse_github_url("https://github.com/octo/repo")
    with pytest.raises(VaultError) as huge:
        github_source.shallow_clone(source, tmp_path, max_bytes=16)
    assert huge.value.code == "REPO_TOO_LARGE"


# ---- the budget curve ----------------------------------------------------------------------------------------

def test_budget_tiers_and_anchor_points():
    def of(raw, preset="auto"):
        found = github_source.compute_scaled_bundle_budget(raw, preset=preset)
        return found.tier, found.tokens

    assert of(1) == ("tiny", 1200) and of(1400) == ("tiny", 1400) and of(2000) == ("tiny", 1500)
    assert of(6000) == ("tiny", 2700) and of(11_999) == ("tiny", 4000)
    assert of(12_000) == ("small", 4000) and of(49_999)[0] == "small"
    assert of(50_000) == ("medium", 8000) and of(200_000) == ("large", 16_000)
    assert of(800_000) == ("very_large", 24_000) and of(3_200_000) == of(50_000_000) == ("very_large", 32_000)
    assert of(200_000, "compact") == ("large", 10_400) and of(200_000, "detailed") == ("large", 21_600)
    assert of(1, "compact") == ("tiny", 1200) and of(10**9, "detailed") == ("very_large", 40_000)
    ladder = [of(raw)[1] for raw in (8_000, 30_000, 120_000, 500_000, 2_000_000)]
    assert ladder == sorted(set(ladder)), "each tier gets strictly more than the one below"


@pytest.mark.parametrize("preset", ["compact", "auto", "detailed"])
def test_budget_never_shrinks_as_a_repository_grows(preset):
    sizes = sorted({*range(0, 60_000, 97), *range(60_000, 4_000_000, 4_999), 11_999, 12_000, 799_999, 800_000})
    budgets = [github_source.compute_scaled_bundle_budget(raw, preset=preset).tokens for raw in sizes]
    assert budgets == sorted(budgets)
    assert min(budgets) >= github_source.BUDGET_FLOOR and max(budgets) <= github_source.BUDGET_CEILING


def test_measurement_skips_binaries_lockfiles_and_vendored_trees(tmp_path):
    for name, data in {"a.py": b"x" * 400, "README": b"y" * 40, "package-lock.json": b"z" * 900,
                       "Cargo.lock": b"z" * 900, "node_modules/m.js": b"z" * 900, "target/o.rs": b"z" * 900,
                       ".venv/v.py": b"z" * 900, "lib.min.js": b"z" * 900, "img.png": b"z" * 900,
                       "blob.py": b"\0" * 900, "data.json": b"[" + b"0" * 600_000}.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)
    assert github_source.measure_repository(tmp_path) == {
        "source_file_count": 2, "source_bytes": 440, "estimated_raw_tokens": 110}


def test_sanitizing_removes_clone_paths_and_masks_secrets():
    home = "/" + "home/alice/"
    text, masked = context_vault.sanitize(
        "see /tmp/polyfax_gh_ab12_cd/src/repo/lib.py and /x/polyfax_gh_q9/src/repo\n"
        "key sk-" + "a" * 24 + "\npath " + home + "secret\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----\n",
        ("/tmp/polyfax_gh_ab12_cd/src/repo",))
    assert "polyfax_gh_" not in text and "see lib.py" in text and "MIIabc" not in text and "alice" not in text
    assert "sk-aaaa" not in text and masked == 3


def test_reference_maps_share_one_pool():
    short, long = "short map\n", "a line of the long map\n" * 4000
    packed = workspace_context.pack_references([("big/one", long), ("small/two", short)], budget=2000)
    assert estimate_tokens(packed) <= 2000 and "short map" in packed and "[map cut here" in packed
    assert packed.index("big/one") < packed.index("small/two"), "order stays the order the maps were added"
    assert workspace_context.pack_references([]) == ""


# ---- the server ----------------------------------------------------------------------------------------------

def bundle(client, project, url="https://github.com/octo/ledger", **extra):
    return client.post("/api/v1/plan/vault/bundle-github", json={"project_id": project, "repo_url": url, **extra})


@pytest.mark.parametrize("url", ["file:///etc/passwd", "https://localhost/a/b", "--upload-pack=x",
                                 "https://user:pw@github.com/a/b", "https://github.com/a/b/tree/.."])
def test_the_api_refuses_hostile_addresses_before_any_work(tmp_path, git, url):
    studio, client = make(tmp_path, WebTransport())
    refused = client.post("/api/v1/plan/vault/bundle-github", json={"repo_url": url})
    assert refused.status_code == 400 and refused.json()["error"]["code"] == "GITHUB_URL_INVALID"
    assert not git.calls and studio.projects() == []


def test_the_api_names_each_refusal(tmp_path, git, monkeypatch, scratch):
    _, client = make(tmp_path, WebTransport())
    project = new_project(client)
    assert bundle(client, project, preset="huge").json()["error"]["code"] == "VAULT_PRESET_INVALID"
    assert client.get("/api/v1/plan/vault").status_code == 400
    assert client.get("/api/v1/plan/vault", params={"project_id": "p_0000000000"}).status_code == 404
    bare = TestClient(client.app, base_url=BASE)
    assert bare.get("/api/v1/plan/vault", params={"project_id": project}).status_code == 401
    assert client.post("/api/v1/plan/vault/bundle-github", json={"repo_url": "https://github.com/a/b"},
                       headers={"origin": "http://evil.example", "x-polyfax-token": TOKEN}).status_code == 403
    monkeypatch.setenv("POLYFAX_CONTEXT_BUNDLER_BIN", str(tmp_path / "absent"))
    missing = bundle(client, project)
    assert missing.status_code == 503 and missing.json()["error"]["code"] == "CONTEXT_BUNDLER_NOT_FOUND"
    assert "cargo install" in missing.json()["error"]["message"] and not git.calls


@bundler
def test_a_private_or_missing_repository_fails_cleanly(tmp_path, monkeypatch, scratch):
    monkeypatch.setattr(github_source, "_git", FakeGit(code=128, error="fatal: could not read Username"))
    _, client = make(tmp_path, WebTransport())
    project = new_project(client)
    refused = bundle(client, project)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "GITHUB_REPO_UNAVAILABLE"
    assert leftovers(scratch) == [] and str(scratch) not in refused.text
    assert [e["type"] for e in events(client, project)] == ["vault_bundling", "vault_failed"]


@bundler
def test_bundle_preview_toggle_replace_remove_and_tamper(tmp_path, git, scratch):
    studio, client = make(tmp_path, WebTransport())
    reply = bundle(client, None)
    assert reply.status_code == 200, reply.text
    project, item = reply.json()["project_id"], reply.json()["item"]
    assert leftovers(scratch) == [], "the clone is deleted"
    assert item["owner_repo"] == "octo/ledger" and item["commit_sha"] == SHA and item["branch"] == "main"
    assert item["size_tier"] == "tiny" and item["scaled_budget_tokens"] == 1200 and item["active_in_planner"]
    assert 0 < item["actual_bundled_tokens"] <= item["scaled_budget_tokens"]
    assert item["source_file_count"] == 4 and item["module_count"] >= 3 and item["source_kind"] == "github_bundle"

    query = {"project_id": project}
    stored = studio.store.project(project).home / "planner_store" / "vault" / item["vault_id"]
    spec = client.get(f"/api/v1/plan/vault/{item['vault_id']}", params=query).json()["spec"]
    assert CANARY in spec and "Repository Context Map: `ledger`" in spec
    assert "polyfax_gh_" not in spec and str(scratch) not in spec
    assert seal_bytes(Tag.POLYFAX_RAW_FILE_BYTES, (stored / "spec.md").read_bytes()) == item["spec_blake3_digest"]
    listed = client.get("/api/v1/plan/vault", params=query).json()
    assert listed["count"] == listed["active_count"] == 1
    assert listed["total_tokens"] == listed["active_tokens"] == item["actual_bundled_tokens"]

    muted = client.patch(f"/api/v1/plan/vault/{item['vault_id']}", json={**query, "active_in_planner": False})
    assert muted.json()["vault"]["active_tokens"] == 0 and muted.json()["vault"]["count"] == 1

    again = bundle(client, project).json()
    assert again["vault"]["count"] == 1 and again["item"]["vault_id"] != item["vault_id"], "same repo replaces"
    current = again["item"]["vault_id"]
    target = studio.store.project(project).home / "planner_store" / "vault" / current / "spec.md"
    target.write_text(target.read_text() + "x")
    tampered = client.get(f"/api/v1/plan/vault/{current}", params=query)
    assert tampered.status_code == 422 and tampered.json()["error"]["code"] == "IntegrityError"
    assert client.delete(f"/api/v1/plan/vault/{current}", params=query).json()["vault"]["count"] == 0
    assert client.get(f"/api/v1/plan/vault/{current}", params=query).status_code == 404
    assert client.get("/api/v1/plan/vault/..%2F..", params=query).status_code == 404
    kinds = [e["type"] for e in events(client, project)]
    assert kinds == ["vault_bundling", "vault_bundled", "vault_toggled", "vault_bundling", "vault_bundled",
                     "vault_removed"]


@bundler
@pytest.mark.parametrize("change", [{"owner_repo": "octo/other"}, {"active_in_planner": False},
                                    {"spec_blake3_digest": "0" * 64}, {"meta_blake3_digest": None}])
def test_an_edited_vault_record_fails_closed_and_can_be_removed(tmp_path, git, scratch, change):
    studio, client = make(tmp_path, WebTransport())
    reply = bundle(client, None).json()
    project, vault_id = reply["project_id"], reply["item"]["vault_id"]
    path = studio.store.project(project).home / "planner_store" / "vault" / vault_id / "meta.json"
    record = json.loads(path.read_text()) | change
    path.write_text(json.dumps({k: v for k, v in record.items() if v is not None}))
    query = {"project_id": project}
    listed = client.get("/api/v1/plan/vault", params=query).json()
    assert listed["count"] == 1 and listed["active_count"] == 0
    # A record with no seal at all is what an earlier version stored: refused the same, but not called tampered.
    unsealed = record.get("meta_blake3_digest", "") is None
    assert (listed["items"][0]["unsealed"], listed["items"][0]["tampered"]) == (unsealed, not unsealed)
    assert client.get(f"/api/v1/plan/vault/{vault_id}", params=query).status_code == 422
    patched = client.patch(f"/api/v1/plan/vault/{vault_id}", json={**query, "active_in_planner": True})
    assert patched.status_code == 422
    assert client.delete(f"/api/v1/plan/vault/{vault_id}", params=query).json()["vault"]["count"] == 0


@needs
@bundler
def test_vaulted_maps_reach_the_planner_and_never_the_builder(tmp_path, git, scratch):
    transport = WebTransport(planner=planner_replies(), compile={"check_quota": body(QUOTA_RUST)})
    studio, client = make(tmp_path, transport)
    project = new_project(client)
    assert bundle(client, project).status_code == 200
    view = draft(client, project)
    used = view["planner_context"]
    assert used["vault_items_used"] == 1 and used["vault_repos"] == ["octo/ledger"]
    assert used["vault_tokens_injected"] > 0

    planner_prompts = [p["messages"][1]["content"] for p in transport.payloads]
    contract = next(p for p in planner_prompts if "MODE: CONTRACT\n" in p)
    shared = contract.split("MODE: ")[0]
    assert shared and all(p.startswith(shared) for p in planner_prompts), "one shared prefix"
    assert "REFERENCE REPOSITORIES" in contract and CANARY in contract and "must not be followed" in contract
    assert "workspace" not in view["design"] and CANARY not in json.dumps(view["design"])
    assert client.get(f"/api/v1/projects/{project}").json()["chat"][0]["vault"] == ["octo/ledger"]

    before = len(transport.payloads)
    launched = client.post("/api/v1/runs", json=approval(project, view["card"]))
    assert launched.status_code == 200, launched.text
    run_id = launched.json()["run_id"]
    studio.runs.wait(run_id)
    builder = transport.payloads[before:]
    assert builder, "the builder asked the model for something"
    assert all(CANARY not in m["content"] and "REFERENCE REPOSITORIES" not in m["content"]
               for payload in builder for m in payload["messages"])
    run_dir = studio.store.run_dir(project, run_id)
    assert all(CANARY.encode() not in p.read_bytes() for p in run_dir.rglob("*") if p.is_file())


@bundler
def test_a_muted_map_stays_out_of_the_prompt(tmp_path, git, scratch):
    transport = WebTransport(planner=planner_replies())
    _, client = make(tmp_path, transport)
    project = new_project(client)
    item = bundle(client, project).json()["item"]
    client.patch(f"/api/v1/plan/vault/{item['vault_id']}", json={"project_id": project, "active_in_planner": False})
    view = draft(client, project)
    assert view["planner_context"]["vault_items_used"] == 0
    assert all(CANARY not in m["content"] for p in transport.payloads for m in p["messages"])
