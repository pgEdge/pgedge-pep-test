"""Coldfront release certification through the REAL chain, extension package only.

Coverage: the 42 extension cells pgedge-detect-build-matrix plans for pgEdge/coldfront (PG 16-18 x
el-9, el-10, jammy, noble, resolute, bookworm, trixie x amd64, arm64; the detector's own cell shape,
two cells pinned verbatim from its output) go through the REAL cert-plan reducer with the REAL
coldfront policy entry and the REAL invocation planner with the REAL pipeline/pep_exec_catalog.json
and configuration/containers_list.json: every cell gets a leg on its own build PG major and nothing
is a gap; a cell without a receipt and a PG19 build are visible gaps.

Leg outcomes: the REAL coldfront install and identity tests (loaded as test_pep_coldfront_wiring
loads them) write the install marker and identity evidence, the REAL summarizer reads them with the
leg's JUnit through a current-run.json manifest, and the REAL cert-result reducer and gate decide,
in both enforcement modes. A wrong receipt digest, a wrong pinned version and a missing companion
each block; a failing product test is reported (observe) or blocks (gate). Versions are synthetic
(9.8.7).

Limits: the summarizer is called with the arguments pep-integration.yml's full-mode Summarize step
passes after a clean framework exit (manifest and identity evidence present, so no infra flag).
The step's earlier branches (setup, repository auth, timeout, a nonzero framework exit, a missing
manifest or identity file) are not exercised here. The JUnit is synthetic: that a failing
Coldfront pytest reaches the manifest as a failure is left to a real leg.
"""
import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, str(_HERE.parent / (name + ".py")))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


RS = _load("pep_result_summary")
CR = _load("pep_cert_result")
G = _load("pep_cert_gate")
import pep_cert_plan as CP                       # noqa: E402
import pep_invocation_plan as P                  # noqa: E402
import pep_request as PR                         # noqa: E402
import test_pep_coverage_gaps as CG              # noqa: E402

sys.path.insert(0, str(_REPO / "aspects" / "pipeline" / "tests"))
import test_pep_coldfront_wiring as W            # noqa: E402  the real component test, Docker neutralized

SHA, PEP = "a" * 40, "b" * 40
BLOCK = ("incomplete", "block", "failure")
CLEAN = {"observe": ("pass", "allow", "success", "clean_pass"), "gate": ("pass", "allow", "success", "clean_pass")}

# --------------------------------------------------------------------------- coverage
_OS = {"rpm": [("el-9", "almalinux:9"), ("el-10", "almalinux:10")],
       "deb": [("jammy", "ubuntu:jammy"), ("noble", "ubuntu:noble"), ("resolute", "ubuntu:resolute"),
               ("bookworm", "debian:bookworm"), ("trixie", "debian:trixie")]}
# Verbatim from the detector (pgedge-detect-build-matrix 6cc3fd79, run against coldfront 302f6909).
_DETECTED = [
    {"component": "packaging/coldfront", "pg_version": "16", "pg_major": "16", "image": "almalinux:9",
     "arch": "amd64", "per_pg": "true", "pg_in_name": "true",
     "cell_id": "pepcell.v1.rpm.el-9.amd64.packaging_2fcoldfront.pg16", "family": "rpm", "os": "el-9",
     "normalized_arch": "amd64", "pg_coupled": True, "build_pg_major": "16", "build_pg_version": "16"},
    {"component": "packaging/coldfront", "pg_version": "16", "pg_major": "16", "image": "ubuntu:jammy",
     "arch": "amd64", "per_pg": "true", "pg_in_name": "true",
     "cell_id": "pepcell.v1.deb.jammy.amd64.packaging_2fcoldfront.pg16", "family": "deb", "os": "jammy",
     "normalized_arch": "amd64", "pg_coupled": True, "build_pg_major": "16", "build_pg_version": "16"},
]


def _cells(pgs=("16", "17", "18")):
    out = []
    for family, oses in _OS.items():
        for pg in pgs:
            for os_token, image in oses:
                for arch in ("amd64", "arm64"):
                    out.append({"component": "packaging/coldfront", "pg_version": pg, "pg_major": pg, "image": image,
                                "arch": arch, "per_pg": "true", "pg_in_name": "true",
                                "cell_id": "pepcell.v1.%s.%s.%s.packaging_2fcoldfront.pg%s" % (family, os_token, arch, pg),
                                "family": family, "os": os_token, "normalized_arch": arch, "pg_coupled": True,
                                "build_pg_major": pg, "build_pg_version": pg})
    return out


def _package(family, pg):
    return "pgedge-coldfront_%s" % pg if family == "rpm" else "pgedge-postgresql-%s-coldfront" % pg


def _member(c):
    fam, os_token, arch = c["family"], c["os"], c["normalized_arch"]
    native = {"amd64": "x86_64", "arm64": "aarch64"}[arch] if fam == "rpm" else arch
    release = "1." + (os_token.replace("-", "") if fam == "rpm" else os_token)
    name = _package(fam, c["build_pg_major"])
    return {"package_name": name, "epoch": None, "version": "9.8.7", "release": release, "native_arch": native,
            "package_class": "runtime", "sha256": (name + os_token + arch).encode().hex()[:64].ljust(64, "0"),
            "artifact_member_path": "%s-9.8.7-%s.%s.%s" % (name, release, native, fam)}


def _plan_cells(cells, *, without_receipt=()):
    jobs, arts = [], []
    for i, c in enumerate(cells):
        jobs.append({"cell_id": c["cell_id"], "job_id": i + 1, "run_attempt": 1, "status": "completed",
                     "conclusion": "success"})
        if c["cell_id"] not in without_receipt:
            arts.append({"name": c["cell_id"], "id": 100 + i, "members": [_member(c)]})
    cert_plan = CP.reduce({
        "provenance": dict(CG.PROVENANCE, repository="pgEdge/coldfront"),
        "release_intent": {"logical_component": "coldfront", "intended_version": "9.8.7", "intended_buildnum": "1",
                           "effective_tag": "v9.8.7", "channel": "staging", "simulated": False},
        "component_policy": copy.deepcopy(PR.COMPONENT_POLICY["coldfront"]),
        "planned_cells": [dict(c, artifact_name=c["cell_id"]) for c in cells], "job_records": jobs,
        "artifacts": arts, "publication_results": {"rpm": "success", "deb": "success"}, "execution_mode": "full"})
    assert cert_plan["plan_resolved"] is True, cert_plan["errors"]
    plan = P.plan_from_sources(cert_plan, str(_REPO / "pipeline" / "pep_exec_catalog.json"),
                               str(_REPO / "configuration" / "containers_list.json"))
    assert plan["plan_resolved"] is True, plan["errors"]
    return cert_plan, plan


def _decide(plan, outcome="pass"):
    out = {}
    for mode in ("observe", "gate"):
        summaries = [CG._summary(inv, outcome, mode, preview=False) for inv in plan["matrix"]["include"]]
        for s in summaries:
            s["provenance"]["caller_repo"] = "pgEdge/coldfront"
        out[mode] = (None, G.decide(CR.build_cert_result(plan, summaries, "1"), mode))
    return CG.outcomes(out)


def test_the_cell_builder_reproduces_the_detector_cells():
    built = {c["cell_id"]: c for c in _cells()}
    assert len(built) == 42
    for cell in _DETECTED:
        assert built[cell["cell_id"]] == cell


def test_every_extension_cell_gets_one_leg_on_its_own_build_pg_major():
    cells = _cells()
    cert_plan, plan = _plan_cells(cells)
    legs = plan["matrix"]["include"]
    assert len(legs) == 42 and plan["coverage_gaps"] == [] and plan["uncertified_runtime_packages"] == []
    assert sorted(i["source_cell_id"] for i in legs) == sorted(c["cell_id"] for c in cells)
    assert {pg: sum(1 for i in legs if i["pg_major"] == pg) for pg in ("16", "17", "18")} == {
        "16": 14, "17": 14, "18": 14}
    for i in legs:
        cell = next(c for c in cells if c["cell_id"] == i["source_cell_id"])
        assert (i["component"], i["package_name"], i["pg_major"], i["family"], i["arch"]) == (
            "coldfront", _package(cell["family"], cell["build_pg_major"]), cell["build_pg_major"],
            cell["family"], cell["normalized_arch"])
        assert i["container_alias"].endswith("-" + cell["normalized_arch"])
    CG.assert_reconciles(cert_plan, plan)
    assert _decide(plan) == CLEAN


def test_a_cell_without_a_receipt_is_a_visible_coverage_gap():
    cells = _cells()
    missing = "pepcell.v1.deb.noble.arm64.packaging_2fcoldfront.pg17"
    cert_plan, plan = _plan_cells(cells, without_receipt=[missing])
    assert len(plan["matrix"]["include"]) == 41
    assert [(g["cell_id"], g["reason"]) for g in plan["coverage_gaps"]] == [(missing, "package_evidence_missing")]
    CG.assert_reconciles(cert_plan, plan)
    assert _decide(plan) == CG.PARTIAL


def test_a_pg19_build_is_an_explicit_pg_not_supported_gap():
    cells = _cells() + [c for c in _cells(("19",)) if c["os"] == "el-9" and c["arch"] == "amd64"]
    cert_plan, plan = _plan_cells(cells)
    assert len(plan["matrix"]["include"]) == 42
    assert [(g["cell_id"].rsplit(".", 1)[-1], g["reason"], g["detail"]) for g in plan["coverage_gaps"]] == [
        ("pg19", P.GAP_PG_NOT_SUPPORTED, "19")]
    assert _decide(plan) == CG.PARTIAL


# --------------------------------------------------------------------------- leg outcomes
IID = "coldfront-debian13-amd64-pg17-0123456789abcdef"
PKG, PIN = "pgedge-postgresql-17-coldfront", "9.8.7-1.trixie"
RUN_TOKEN = "100-1"  # nosec B105 - synthetic GITHUB_RUN_ID-GITHUB_RUN_ATTEMPT value, not a credential
PLANNED, OTHER = "c" * 64, "e" * 64
PASS_XML = ('<testsuite name="s" tests="3" failures="0" errors="0" skipped="0">'  # nosec B105 - synthetic JUnit fixture, not a credential
            '<testcase name="a"/><testcase name="b"/><testcase name="c"/></testsuite>')
FAIL_XML = ('<testsuite name="s" tests="3" failures="1" errors="0" skipped="0">'
            '<testcase name="a"/><testcase name="b"><failure/></testcase><testcase name="c"/></testsuite>')


def _plan():
    inv = {"invocation_id": IID, "component": "coldfront", "package_name": PKG, "channel": "staging",
           "expected_version": "9.8.7", "container_alias": "debian13-amd64", "pg_major": "17", "family": "deb",
           "arch": "amd64", "expected_buildnum": "1", "effective_tag": "v9.8.7", "expected_rpm": "",
           "expected_deb": PIN, "expected_binary": "",
           "package": {"name": PKG, "version": "9.8.7", "release": "1.trixie", "sha256": PLANNED,
                       "native_arch": "amd64"},
           "source_cell_id": "pepcell.v1.deb.trixie.amd64.packaging_2fcoldfront.pg17", "source_target_id": "t1",
           "producer_repo": "pgEdge/coldfront"}
    return {"schema": "pep-invocation-plan/1", "plan_resolved": True, "errors": [], "execution_mode": "full",
            "provenance": {"repository": "pgEdge/coldfront", "run_id": "100", "run_attempt": "1", "sha": SHA,
                           "ref": "refs/tags/v9.8.7"},
            "release": {"logical_component": "coldfront", "channel": "staging", "intended_version": "9.8.7",
                        "intended_buildnum": "1", "effective_tag": "v9.8.7"},
            "matrix": {"include": [inv]}, "coverage_gaps": []}


def _run_leg(monkeypatch, d, *, digest, observed, missing_companion, product_fail):
    """Drive the real install and identity steps for the planned invocation; return the JUnit the
    leg would report (a step failure fails the run's report, as pytest would)."""
    m = W.load(monkeypatch, W._DEB)
    W._wire(monkeypatch, d, m, W._Container(W._pkgs(W._DEB_INSTALLED)))
    monkeypatch.setenv("PEP_RUN_TOKEN", RUN_TOKEN)

    def install(container, package_name, **k):
        if missing_companion and package_name == ["pgedge-postgresql-17-pg-duckdb"]:
            raise Exception("Failed to install pgedge-postgresql-17-pg-duckdb: Unable to locate package")
        return True, "debian", "installed"
    monkeypatch.setattr(m.package_management, "install_package", install)
    monkeypatch.setattr(m.package_management, "install_pinned", W._Spy((True, "ok", digest)))
    monkeypatch.setattr(m.package_management, "query_installed_version",
                        lambda c, n: observed if n == PKG else "1.5.4-1.trixie")
    failed = []
    for step in (lambda: m.test_component_install("debian13-amd64", "deb", W._ext(m)),
                 lambda: m.test_coldfront_identity("debian13-amd64", "deb")):
        outcome, msg = W._outcome(step)
        if outcome != "passed":
            failed.append(msg)
    return (FAIL_XML if failed or product_fail else PASS_XML), failed


def _summarize(d, mode, xml):
    """The real summarizer CLI with the arguments the full-mode Summarize step passes after a clean
    framework exit: this run's reports through the current-run.json manifest run_pep_tf.sh writes,
    and each side file only if the leg wrote it. The step adds an infra flag instead when the
    identity evidence is missing, so every case here must have written it."""
    (d / "report.xml").write_text(xml)
    (d / "current-run.json").write_text(json.dumps({"report_dir": str(d), "reports": [str(d / "report.xml")]}))
    assert (d / "identity-evidence.json").exists(), "the identity step wrote no evidence"
    (d / "provenance.json").write_text(json.dumps({
        "caller_repo": "pgEdge/coldfront", "caller_sha": SHA, "caller_ref": "refs/tags/v9.8.7",
        "caller_run_id": "100", "caller_run_attempt": "1", "pep_requested_ref": PEP, "pep_resolved_sha": PEP}))
    args = ["--out", str(d / "summary.json"), "--mode", mode, "--invocation-id", IID,
            "--provenance-json", str(d / "provenance.json"), "--reports-manifest", str(d / "current-run.json")]
    for flag, name in (("--identity-json", "identity-evidence.json"), ("--install-json", "install-evidence.json")):
        if (d / name).exists():
            args += [flag, str(d / name)]
    RS.main(args)
    return json.loads((d / "summary.json").read_text())


def _certify(monkeypatch, tmp_path, *, digest=PLANNED, observed=PIN, missing_companion=False, product_fail=False):
    out = {}
    for mode in ("observe", "gate"):
        d = tmp_path / mode
        d.mkdir()
        xml, failed = _run_leg(monkeypatch, d, digest=digest, observed=observed,
                               missing_companion=missing_companion, product_fail=product_fail)
        summary = _summarize(d, mode, xml)
        dec = G.decide(CR.build_cert_result(_plan(), [summary], "1"), mode)
        out[mode] = (dec["certification_state"], dec["policy_decision"], dec["workflow_conclusion"],
                     dec["reason_code"])
        out[mode + "_failed"] = failed
        out[mode + "_summary"] = summary
    return out


@pytest.mark.parametrize("case,leg,observe,gate,step_needle", [
    ("receipt digest installed, tests pass", {},
     ("pass", "allow", "success", "clean_pass"), ("pass", "allow", "success", "clean_pass"), None),
    ("installed bytes differ from the receipt", {"digest": OTHER},
     BLOCK + ("package_digest_mismatch",), BLOCK + ("package_digest_mismatch",), None),
    ("installed version is not the pinned one", {"observed": "9.8.6-1.trixie"},
     BLOCK + ("identity_unproven",), BLOCK + ("identity_unproven",), "not proven"),
    ("a companion is missing from the channel", {"missing_companion": True},
     BLOCK + ("package_digest_missing",), BLOCK + ("package_digest_missing",),
     "pg_duckdb prerequisite unavailable from the 'staging' channel (pgedge-postgresql-17-pg-duckdb); "
     "pgedge-postgresql-17-coldfront was not installed"),
    ("a product test fails", {"product_fail": True},
     ("fail", "report", "success", "product_fail"), ("fail", "block", "failure", "product_fail"), None),
], ids=["clean", "wrong-digest", "wrong-version", "missing-companion", "product-fail"])
def test_leg_outcomes_reach_the_certify_decision(monkeypatch, tmp_path, case, leg, observe, gate, step_needle):
    got = _certify(monkeypatch, tmp_path, **leg)
    assert (got["observe"], got["gate"]) == (observe, gate), case
    if step_needle is None:
        assert got["gate_failed"] == []
    else:
        assert any(step_needle in msg for msg in got["gate_failed"]), got["gate_failed"]
    if leg.get("product_fail"):
        # observe keeps the workflow green, but the failure is in the result, not hidden (issue #68)
        assert got["observe_summary"]["test_verdict"] == "fail"
        assert got["observe_summary"]["counts"]["failures"] == 1
