"""Docker-free tests that exercise the REAL functions in component-test/test_pep_coldfront.py.

The module is loaded by path with docker.from_env and load_dotenv neutralized and with exactly the
environment of the case under test (the platform filter, integration request, backstop and package
list are decided at import time), then driven with a fake docker client/container and spied package
helpers -- the approach of test_pep_vectorizer_wiring.py. Versions are synthetic (9.8.7) so nothing
here depends on today's coldfront release.

Covers: standalone behaviour kept (five packages, PLATFORM_FILTER, unpinned installs); integration
mode certifies the extension package only, selected by the request; requests for the wrong package,
PG major, family, a companion or another component rejected before any install; the server, then
pg_duckdb, then the DuckDB extensions (the extension's hard dependencies, unpinned, same channel),
then the pinned package, with the companions' name/version/release/arch reported as not bound by a
receipt; a missing companion or a failed pinned install; only the requested coldfront extension
installed; the identity step; CREATE EXTENSION coldfront, the ownership of its library and
control file (the binding) and the server major, plus the extension-version consistency check;
missing references failing in integration mode and skipping standalone; the strip check rejecting
"not stripped"; the README and LICENSE checks naming the requested package (the configured one
standalone); and the expected file lists against the packaging at the caller's base
(pgEdge/coldfront 302f6909).
"""
import importlib.util
import itertools
import json
import os
import sys

import docker
import dotenv
import pytest

_ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..")
_PATH = os.path.join(_ROOT, "component-test", "test_pep_coldfront.py")
_counter = itertools.count()

# Config-file style values that disagree with the requests below: integration mode must ignore them.
_CONFIG = {"COLDFRONT_PACKAGE": "pgedge-coldfront_16", "DEB_COLDFRONT_PACKAGE": "pgedge-postgresql-16-coldfront",
           "PGEDGE_COLDFRONT_17_VERSION": "1.0.0-beta4", "REPO": "staging",
           "CONTAINERS": "rocky9-amd64", "DEB_CONTAINERS": "debian13-amd64"}
_RPM = dict(_CONFIG, PEP_INTEGRATION_MODE="1", PEP_COMPONENT="coldfront", PEP_PACKAGE_NAME="pgedge-coldfront_17",
            PEP_CHANNEL="staging", PEP_EXPECTED_VERSION="9.8.7", PEP_FAMILY="rpm", PEP_ARCH_FILTER="amd64",
            PEP_CONTAINER_ALIAS="rocky9-amd64", PG_MAJOR_VERSION="17", PEP_EXPECTED_RPM="9.8.7-1.el9",
            PEP_EXPECTED_BUILDNUM="1", PEP_EFFECTIVE_TAG="v9.8.7", PLATFORM_FILTER="deb")
_DEB = dict(_RPM, PEP_PACKAGE_NAME="pgedge-postgresql-17-coldfront", PEP_FAMILY="deb",
            PEP_CONTAINER_ALIAS="debian13-amd64", PEP_EXPECTED_RPM=None, PEP_EXPECTED_DEB="9.8.7-1.trixie",
            PLATFORM_FILTER="rpm")
_STANDALONE = dict(_CONFIG, COLDFRONT_PACKAGE=None, DEB_COLDFRONT_PACKAGE=None, PG_MAJOR_VERSION="17",
                   REPO="release")
_KEYS = sorted(set(_RPM) | set(_DEB) | {
    "PEP_EXPECTED_DEB", "PEP_EXPECTED_BINARY", "PEP_SCENARIO", "PEP_MODE", "PEP_COMPANION_OUT", "UPGRADE",
    "UPGRADE_REPO", "SKIP_CLEANUP", "PG_PORT", "PG_DATA_DIR", "PG_USER", "DEB_PG_USER", "PG_BIN_PATH",
    "DEB_PG_BIN_PATH", "RHEL_PG_PATH", "DEB_PG_PATH", "DEB_PG_SHARE_PATH", "CHECK_EXTENSIONS",
    "PG_DUCKDB_PACKAGE", "DEB_PG_DUCKDB_PACKAGE", "COLDFRONT_SERVER_PACKAGE", "COLDFRONT_DUCKDB_EXTENSIONS_PACKAGE",
    "LAKEKEEPER_PACKAGE", "PGEDGE_PG_DUCKDB_17_VERSION", "PGEDGE_COLDFRONT_SERVER_VERSION",
    "PGEDGE_COLDFRONT_DUCKDB_EXTENSIONS_VERSION", "PGEDGE_LAKEKEEPER_VERSION", "PGEDGE_LAKEKEEPER_DEB_VERSION",
    "COLDFRONT_EXTENSION_VERSION", "PG_DUCKDB_EXTENSION_VERSION", "COLDFRONT_SERVER_BINARIES", "LAKEKEEPER_BINARY"})

# What the channel holds besides the requested package, as (name, epoch, version, release, arch).
_RPM_INSTALLED = [("pgedge-coldfront_17", "0", "9.8.7", "1.el9", "x86_64"),
                  ("pgedge-postgresql17-server", "0", "17.11", "1PGEDGE.el9", "x86_64"),
                  ("pgedge-postgresql17-libs", "0", "17.11", "1PGEDGE.el9", "x86_64"),
                  ("pgedge-pg-duckdb_17", "0", "1.5.4", "1.el9", "x86_64"),
                  ("pgedge-coldfront-duckdb-extensions", "0", "1.5.4", "1.el9", "x86_64")]
_DEB_INSTALLED = [("pgedge-postgresql-17-coldfront", "0", "9.8.7", "1.trixie", "amd64"),
                  ("pgedge-postgresql-17", "0", "17.11", "1.trixie", "amd64"),
                  ("pgedge-postgresql-17-pg-duckdb", "0", "1.5.4", "1.trixie", "amd64"),
                  ("pgedge-coldfront-duckdb-extensions", "1", "1.5.4", "1.trixie", "amd64")]


def load(monkeypatch, env):
    """Load a fresh copy of the coldfront component test under exactly ``env`` (None values unset)."""
    for k in _KEYS:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        if v is not None:
            monkeypatch.setenv(k, v)
    orig_docker, orig_dotenv = docker.from_env, dotenv.load_dotenv
    docker.from_env = lambda *a, **k: None
    dotenv.load_dotenv = lambda *a, **k: False       # never read a local .env: the case's env is exact
    try:
        name = "coldfront_under_test_%d" % next(_counter)
        spec = importlib.util.spec_from_file_location(name, _PATH)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        docker.from_env, dotenv.load_dotenv = orig_docker, orig_dotenv


class _Container:
    """A running container whose exec_run answers from ``respond(cmd) -> (exit_code, text)``."""
    status = "running"

    def __init__(self, respond):
        self.respond, self.cmds = respond, []

    def exec_run(self, cmd, user=None, **kwargs):
        self.cmds.append(cmd)
        ec, text = self.respond(cmd)
        return ec, text.encode()


class _Client:
    def __init__(self, container):
        class _Containers:
            def get(_self, name):
                if container is None:
                    raise docker.errors.NotFound("No such container: %s" % name)
                return container
        self.containers = _Containers()


class _Spy:
    def __init__(self, ret, log=None, label=None):
        self.calls, self._ret, self._log, self._label = [], ret, log, label

    def __call__(self, *a, **k):
        self.calls.append((a, k))
        if self._log is not None:
            self._log.append(self._label)
        ret = self._ret(*a, **k) if callable(self._ret) else self._ret
        if isinstance(ret, Exception):
            raise ret
        return ret


def _pkgs(installed, companion_query=(0, None)):
    """exec_run responder for both package-manager listings: the shared only-package check (names)
    and the companion report (name, version, release, arch). ``companion_query`` overrides the
    latter's answer."""
    def respond(cmd):
        if cmd[:2] == ["rpm", "-qa"]:
            if "%{EPOCHNUM}" in cmd[3]:
                if companion_query[1] is not None:
                    return companion_query
                return 0, "".join("%s|%s|%s|%s|%s\n" % p for p in installed)
            return 0, "".join(p[0] + "\n" for p in installed)
        if cmd[:2] == ["dpkg-query", "-W"]:
            if "|" in cmd[2]:
                if companion_query[1] is not None:
                    return companion_query
                return 0, "".join("%s|%s%s-%s|%s|install ok installed\n"
                                  % (n, "" if e == "0" else e + ":", v, r, a) for n, e, v, r, a in installed)
            return 0, "".join("%s install ok installed\n" % p[0] for p in installed)
        return 0, ""
    return respond


def _wire(monkeypatch, tmp_path, m, container):
    monkeypatch.setattr(m, "client", _Client(container))
    for k, f in (("PEP_INSTALL_OUT", "install-evidence.json"), ("PEP_IDENTITY_OUT", "identity-evidence.json"),
                 ("PEP_OBSERVED_OUT", "observed-identity.json"), ("PEP_PREREQ_OUT", "prerequisite-versions.json"),
                 ("PEP_COMPANION_OUT", "companion-packages.json")):
        monkeypatch.setenv(k, str(tmp_path / f))
    monkeypatch.setenv("PEP_RUN_TOKEN", "run-A")


def _outcome(fn, *args):
    """Run a real test function and report ("passed"|"skipped"|"failed", message)."""
    try:
        fn(*args)
    except pytest.skip.Exception as e:
        return "skipped", str(e)
    except (pytest.fail.Exception, AssertionError) as e:
        return "failed", str(e)
    return "passed", ""


def _install(monkeypatch, tmp_path, env, installed, *, order=None, pinned=None):
    """Load ``env`` and run the real install step against ``installed``; return the module and spies."""
    m = load(monkeypatch, env)
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs(installed)))
    ip = _Spy(lambda *a, **k: (True, "rhel", "installed"), order, "prerequisite")
    pinned = pinned or _Spy((True, "ok", "f" * 64), order, "pinned")
    monkeypatch.setattr(m.package_management, "install_package", ip)
    monkeypatch.setattr(m.package_management, "install_pinned", pinned)
    versions = {p[0]: "%s-%s" % (p[2], p[3]) for p in installed}
    monkeypatch.setattr(m.package_management, "query_installed_version", lambda c, n: versions.get(n))
    return m, ip, pinned


def _ext(m):
    [pkg] = m.COLDFRONT_PACKAGES
    return pkg


# --------------------------------------------------------------------------- selection and backstop
def test_standalone_keeps_the_five_packages_and_platform_filter(monkeypatch):
    m = load(monkeypatch, dict(_STANDALONE, PLATFORM_FILTER="deb"))
    assert m.INTEGRATION_REQUEST is None and m.INTEGRATION_PROBLEM is None
    assert m.all_containers == [("debian13-amd64", "deb")]
    assert [p["key"] for p in m.COLDFRONT_PACKAGES] == [
        "coldfront-ext", "pg-duckdb", "coldfront-server", "coldfront-duckdb-extensions", "lakekeeper"]
    assert m.package_for(m.COLDFRONT_PACKAGES[0], "rhel") == "pgedge-coldfront_17"
    assert sorted({b for _c, _t, b, _v in m.all_binary_combinations}) == [
        "/usr/bin/archiver", "/usr/bin/compactor", "/usr/bin/lakekeeper", "/usr/bin/partitioner"]


@pytest.mark.parametrize("env,containers", [(_RPM, [("rocky9-amd64", "rhel")]),
                                            (_DEB, [("debian13-amd64", "deb")])], ids=["rpm", "deb"])
def test_the_request_selects_the_platform_and_only_the_extension_package(monkeypatch, env, containers):
    m = load(monkeypatch, env)                   # PLATFORM_FILTER and *COLDFRONT_PACKAGE disagree
    assert m.INTEGRATION_PROBLEM is None
    assert m.all_containers == containers
    assert _ext(m)["key"] == "coldfront-ext"
    assert m.package_for(_ext(m), "rhel") == m.package_for(_ext(m), "deb") == env["PEP_PACKAGE_NAME"]
    assert [c[2]["key"] for c in m.all_package_combinations] == ["coldfront-ext"]
    assert [e for _c, _t, e, _v in m.all_extension_combinations] == ["coldfront"]
    assert m.all_binary_combinations == []       # the Go tools and lakekeeper are not under test


@pytest.mark.parametrize("over,reason", [
    ({"PEP_PACKAGE_NAME": "pgedge-coldfront_16"}, "pg_major_mismatch"),
    ({"PEP_PACKAGE_NAME": "pgedge-postgresql-17-coldfront"}, "package_family_mismatch"),
    ({"PEP_PACKAGE_NAME": "pgedge-coldfront_17-llvmjit"}, "package_not_allowed"),
    ({"PEP_PACKAGE_NAME": "pgedge-pg-duckdb_17"}, "package_not_allowed"),
    ({"PEP_PACKAGE_NAME": "pgedge-coldfront-duckdb-extensions"}, "package_not_allowed"),
    ({"PEP_PACKAGE_NAME": "pgedge-coldfront"}, "package_not_allowed"),
    ({"PEP_PACKAGE_NAME": "pgedge-lakekeeper"}, "package_not_allowed"),
    ({"PEP_COMPONENT": "vectorizer"}, "package_not_allowed"),
], ids=["other-pg", "other-family", "llvmjit", "pg-duckdb", "duckdb-extensions", "go-tools", "lakekeeper",
        "other-component"])
def test_a_request_the_policy_rejects_fails_at_load_before_any_install(monkeypatch, over, reason):
    with pytest.raises(Exception, match=reason):
        load(monkeypatch, dict(_RPM, **over))


def test_the_backstop_names_each_problem(monkeypatch):
    m = load(monkeypatch, _RPM)
    req = dict(m.INTEGRATION_REQUEST)
    assert m._integration_problem(req, "17") is None
    assert "PG_MAJOR_VERSION=16" in m._integration_problem(req, "16")
    assert "pg_major_mismatch" in m._integration_problem(dict(req, package_name="pgedge-coldfront_16"), "17")
    assert "package_family_mismatch" in m._integration_problem(dict(req, family="deb"), "17")
    assert "not the PG-coupled coldfront" in m._integration_problem(dict(req, component="vectorizer"), "17")
    assert m._integration_problem(None, "17") is None


def test_another_components_request_is_refused_before_any_install(monkeypatch, tmp_path):
    m = load(monkeypatch, dict(_RPM, PEP_COMPONENT="vectorizer", PEP_PACKAGE_NAME="pgedge-vectorizer_17"))
    assert "not the PG-coupled coldfront component" in m.INTEGRATION_PROBLEM
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs([])))
    ip, pinned = _Spy((True, "rhel", "installed")), _Spy((True, "ok", "f" * 64))
    monkeypatch.setattr(m.package_management, "install_package", ip)
    monkeypatch.setattr(m.package_management, "install_pinned", pinned)
    with pytest.raises(AssertionError, match="cannot be served"):
        m.test_component_install("rocky9-amd64", "rhel", _ext(m))
    assert ip.calls == [] and pinned.calls == []


def test_the_component_test_shares_the_helper_instances(monkeypatch):
    m = load(monkeypatch, _RPM)
    assert m.pep_integration_mode is m.pep_extension_checks.pep_integration_mode
    assert m.pep_request_env is m.pep_integration_mode.pep_request_env
    assert m._pr is m.pep_extension_checks._pr is sys.modules["pep_request"]
    assert m._pp is m.pep_extension_checks._pp is sys.modules["pep_package_policy"]
    assert m.package_management is m.pep_integration_mode.package_management


# --------------------------------------------------------------------------- install + companions
def test_server_then_companions_then_the_pinned_request_and_companions_reported(monkeypatch, tmp_path, capsys):
    order = []
    m, ip, pinned = _install(monkeypatch, tmp_path, _RPM, _RPM_INSTALLED, order=order)
    m.test_component_install("rocky9-amd64", "rhel", _ext(m))

    assert order == ["prerequisite", "prerequisite", "prerequisite", "pinned"]
    assert [c[1]["package_name"] for c in ip.calls] == [
        ["pgedge-postgresql17-server"], ["pgedge-pg-duckdb_17"], ["pgedge-coldfront-duckdb-extensions"]]
    assert all(c[1]["install_pg_server"] is False and c[1]["pg_major_version"] == "17" for c in ip.calls)
    assert pinned.calls[0][0][1:] == ("pgedge-coldfront_17", "9.8.7-1.el9")
    marker = json.loads((tmp_path / "install-evidence.json").read_text())
    assert marker["install_kind"] == "pinned" and marker["installed_sha256"] == "f" * 64
    assert json.loads((tmp_path / "prerequisite-versions.json").read_text())["installed_versions"] == {
        "pgedge-postgresql17-server": "17.11-1PGEDGE.el9", "pgedge-pg-duckdb_17": "1.5.4-1.el9",
        "pgedge-coldfront-duckdb-extensions": "1.5.4-1.el9", "pgedge-coldfront_17": "9.8.7-1.el9"}
    report = json.loads((tmp_path / "companion-packages.json").read_text())
    assert report["requested_package"] == "pgedge-coldfront_17" and report["query_error"] is None
    assert report["note"] == "installed from the channel, unpinned; no receipt binds these bytes"
    assert [(c["nvra"], c["bound_by_receipt"]) for c in report["companions"]] == [
        ("pgedge-coldfront-duckdb-extensions-1.5.4-1.el9.x86_64", False),
        ("pgedge-pg-duckdb_17-1.5.4-1.el9.x86_64", False),
        ("pgedge-postgresql17-libs-17.11-1PGEDGE.el9.x86_64", False),
        ("pgedge-postgresql17-server-17.11-1PGEDGE.el9.x86_64", False)]
    assert "companion (not bound by a receipt): pgedge-pg-duckdb_17-1.5.4-1.el9.x86_64" in capsys.readouterr().out


def test_deb_companions_are_the_server_pg_duckdb_and_duckdb_extensions(monkeypatch, tmp_path):
    m, ip, pinned = _install(monkeypatch, tmp_path, _DEB, _DEB_INSTALLED)
    m.test_component_install("debian13-amd64", "deb", _ext(m))
    assert [c[1]["package_name"] for c in ip.calls] == [
        ["pgedge-postgresql-17"], ["pgedge-postgresql-17-pg-duckdb"], ["pgedge-coldfront-duckdb-extensions"]]
    assert pinned.calls[0][0][1:] == ("pgedge-postgresql-17-coldfront", "9.8.7-1.trixie")
    companions = json.loads((tmp_path / "companion-packages.json").read_text())["companions"]
    assert [(c["name"], c["epoch"], c["version"], c["release"], c["arch"], c["nvra"]) for c in companions] == [
        ("pgedge-coldfront-duckdb-extensions", "1", "1.5.4", "1.trixie", "amd64",
         "pgedge-coldfront-duckdb-extensions_1:1.5.4-1.trixie_amd64"),
        ("pgedge-postgresql-17", "0", "17.11", "1.trixie", "amd64", "pgedge-postgresql-17_17.11-1.trixie_amd64"),
        ("pgedge-postgresql-17-pg-duckdb", "0", "1.5.4", "1.trixie", "amd64",
         "pgedge-postgresql-17-pg-duckdb_1.5.4-1.trixie_amd64")]


def test_a_failed_companion_query_is_reported_and_never_fails_the_install(monkeypatch, tmp_path):
    m = load(monkeypatch, _RPM)
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs(_RPM_INSTALLED, companion_query=(1, "rpmdb: lock"))))
    monkeypatch.setattr(m.package_management, "install_package", _Spy((True, "rhel", "installed")))
    monkeypatch.setattr(m.package_management, "install_pinned", _Spy((True, "ok", "f" * 64)))
    monkeypatch.setattr(m.package_management, "query_installed_version", lambda c, n: "x")
    m.test_component_install("rocky9-amd64", "rhel", _ext(m))
    report = json.loads((tmp_path / "companion-packages.json").read_text())
    assert report["companions"] == [] and "rpm -qa failed (1): rpmdb: lock" in report["query_error"]


@pytest.mark.parametrize("missing,label", [(["pgedge-pg-duckdb_17"], "pg_duckdb"),
                                           (["pgedge-coldfront-duckdb-extensions"], "coldfront-duckdb-extensions")],
                         ids=["pg-duckdb", "duckdb-extensions"])
def test_a_missing_companion_is_a_prerequisite_failure_and_nothing_is_pinned(monkeypatch, tmp_path, missing, label):
    m = load(monkeypatch, _RPM)
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs([])))

    def install(container, package_name, **k):
        if package_name == missing:
            raise Exception("Failed to install %s: No match for argument" % missing[0])
        return True, "rhel", "installed"
    pinned = _Spy((True, "ok", "f" * 64))
    monkeypatch.setattr(m.package_management, "install_package", install)
    monkeypatch.setattr(m.package_management, "install_pinned", pinned)
    with pytest.raises(pytest.fail.Exception,
                       match=r"%s prerequisite unavailable from the 'staging' channel \(%s\); "
                             r"pgedge-coldfront_17 was not installed" % (label, missing[0])):
        m.test_component_install("rocky9-amd64", "rhel", _ext(m))
    assert pinned.calls == [] and not (tmp_path / "install-evidence.json").exists()


def test_failed_pinned_install_fails_without_install_evidence(monkeypatch, tmp_path):
    m, _ip, _p = _install(monkeypatch, tmp_path, _RPM, _RPM_INSTALLED,
                          pinned=_Spy((False, "checksum mismatch", None)))
    with pytest.raises(AssertionError, match="pinned install of pgedge-coldfront_17=9.8.7-1.el9 failed: checksum mismatch"):
        m.test_component_install("rocky9-amd64", "rhel", _ext(m))
    assert not (tmp_path / "install-evidence.json").exists()


@pytest.mark.parametrize("extra", [
    ("pgedge-coldfront_16", "0", "9.8.7", "1.el9", "x86_64"),               # another PG major beside the request
    ("pgedge-postgresql-17-coldfront", "0", "9.8.7", "1", "x86_64"),        # the other family's package
], ids=["other-pg", "other-family"])
def test_any_coldfront_extension_but_exactly_the_request_fails_the_install(monkeypatch, tmp_path, extra):
    m, _ip, _p = _install(monkeypatch, tmp_path, _RPM, _RPM_INSTALLED + [extra])
    with pytest.raises(AssertionError, match="expected exactly the requested coldfront package"):
        m.test_component_install("rocky9-amd64", "rhel", _ext(m))


def test_the_go_tools_and_lakekeeper_beside_the_extension_do_not_fail_the_install(monkeypatch, tmp_path):
    # Not coldfront extension packages under the policy: reported as companions, never "another
    # package of the component".
    extra = [("pgedge-coldfront", "0", "9.8.7", "1.el9", "x86_64"), ("pgedge-lakekeeper", "0", "0.15.1", "1.el9", "x86_64")]
    m, _ip, _p = _install(monkeypatch, tmp_path, _RPM, _RPM_INSTALLED + extra)
    m.test_component_install("rocky9-amd64", "rhel", _ext(m))
    names = [c["name"] for c in json.loads((tmp_path / "companion-packages.json").read_text())["companions"]]
    assert "pgedge-coldfront" in names and "pgedge-lakekeeper" in names and "pgedge-coldfront_17" not in names


def test_standalone_install_is_unchanged(monkeypatch):
    m = load(monkeypatch, _STANDALONE)
    monkeypatch.setattr(m, "client", _Client(_Container(_pkgs([]))))
    ip, pinned = _Spy((True, "rhel", "installed")), _Spy((True, "ok", "f" * 64))
    monkeypatch.setattr(m.package_management, "install_package", ip)
    monkeypatch.setattr(m.package_management, "install_pinned", pinned)
    for pkg in m.COLDFRONT_PACKAGES:
        m.test_component_install("rocky9-amd64", "rhel", pkg)
    assert pinned.calls == [] and [c[0][1] for c in ip.calls] == [
        "pgedge-coldfront_17", "pgedge-pg-duckdb_17", "pgedge-coldfront", "pgedge-coldfront-duckdb-extensions",
        "pgedge-lakekeeper"]


def test_upgrade_and_package_version_by_mode(monkeypatch, tmp_path):
    m = load(monkeypatch, dict(_RPM, UPGRADE="true"))
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs([])))
    up, vp = _Spy((True, "rhel", "upgraded")), _Spy((True, "rhel", "x", "ok"))
    monkeypatch.setattr(m.package_management, "upgrade_package", up)
    monkeypatch.setattr(m.package_management, "verify_package_version", vp)
    assert _outcome(m.test_component_upgrade, "rocky9-amd64", "rhel", _ext(m))[0] == "skipped"
    outcome, msg = _outcome(m.test_component_package_version, "rocky9-amd64", "rhel", _ext(m))
    assert outcome == "skipped" and "test_coldfront_identity" in msg
    assert up.calls == [] and vp.calls == []
    m = load(monkeypatch, _STANDALONE)                     # standalone: the configured version
    monkeypatch.setattr(m, "client", _Client(_Container(_pkgs([]))))
    monkeypatch.setattr(m.package_management, "verify_package_version", vp)
    m.test_component_package_version("rocky9-amd64", "rhel", m.COLDFRONT_PACKAGES[0])
    assert vp.calls[0][0][1:] == ("pgedge-coldfront_17", "1.0.0-beta4")


# --------------------------------------------------------------------------- identity
@pytest.mark.parametrize("observed,ok", [("9.8.7-1.el9", True), ("9.8.6-1.el9", False),
                                         ("9.8.7-rc1_1.el9", False), ("1.0.0-1.el9", False)],
                         ids=["exact", "older", "rc", "config-release"])
def test_identity_proves_the_exact_requested_version(monkeypatch, tmp_path, observed, ok):
    m = load(monkeypatch, _RPM)
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs([])))
    m.pep_integration_mode.pep_evidence.write_install_evidence(
        m.INTEGRATION_REQUEST, "run-A", "pinned", "9.8.7-1.el9", str(tmp_path / "install-evidence.json"),
        installed_sha256="f" * 64)
    monkeypatch.setattr(m.package_management, "query_installed_version", lambda c, n: observed)
    if ok:
        m.test_coldfront_identity("rocky9-amd64", "rhel")
    else:
        with pytest.raises(AssertionError, match="not proven"):
            m.test_coldfront_identity("rocky9-amd64", "rhel")
    assert json.loads((tmp_path / "identity-evidence.json").read_text())["l2a"] == ("proven" if ok else "not_proven")


def test_identity_without_install_evidence_fails_and_is_integration_only(monkeypatch, tmp_path):
    m = load(monkeypatch, _RPM)
    _wire(monkeypatch, tmp_path, m, _Container(_pkgs([])))
    with pytest.raises(pytest.fail.Exception, match="install-before-identity precondition failed"):
        m.test_coldfront_identity("rocky9-amd64", "rhel")
    assert (tmp_path / "identity-evidence.json").exists()
    m = load(monkeypatch, _STANDALONE)
    assert _outcome(m.test_coldfront_identity, "rocky9-amd64", "rhel") == ("skipped", "integration mode only")


# --------------------------------------------------------------------------- CREATE EXTENSION + binding
def _server(owner="pgedge-coldfront_17", control_owner=None, version="170011", ext="1.0", default="1.0",
            libdir="/usr/pgsql-17/lib", sharedir="/usr/pgsql-17/share", create=(0, "CREATE EXTENSION\n")):
    control_owner = owner if control_owner is None else control_owner

    def respond(cmd):
        if isinstance(cmd, str) and "/psql " in cmd:          # pg_server_management.execute_psql_query
            if "CREATE EXTENSION IF NOT EXISTS coldfront CASCADE;" in cmd:
                return create
            return 1, "unexpected %r" % (cmd,)
        if cmd[0] == "psql":                                    # pep_extension_checks.psql_value
            sql = cmd[-1]
            if "PKGLIBDIR" in sql:
                return 0, libdir + "\n"
            if "SHAREDIR" in sql:
                return 0, sharedir + "\n"
            if "server_version_num" in sql:
                return 0, version + "\n"
            if "default_version" in sql and "'coldfront'" in sql:
                return 0, default + "\n"
            if "extversion" in sql and "'coldfront'" in sql:
                return 0, ext + "\n"
        if cmd[:2] in (["rpm", "-qf"], ["dpkg-query", "-S"]):
            who = control_owner if cmd[-1].endswith("/coldfront.control") else owner
            if cmd[0] == "rpm":
                return (0, who + "\n") if who else (1, "file %s is not owned by any package" % cmd[-1])
            return (0, "%s: %s\n" % (who, cmd[-1])) if who else (1, "no path found matching pattern")
        return 1, "unexpected %r" % (cmd,)
    return respond


def test_the_extension_is_created_and_its_library_and_control_file_bind(monkeypatch):
    m = load(monkeypatch, _RPM)
    c = _Container(_server())
    monkeypatch.setattr(m, "client", _Client(c))
    m.test_coldfront_requested_extension("rocky9-amd64", "rhel")
    assert isinstance(c.cmds[0], str) and c.cmds[0].startswith("/usr/pgsql-17/bin/psql ")
    assert ["rpm", "-qf", "--queryformat", "%{NAME}\\n", "/usr/pgsql-17/share/extension/coldfront.control"] in c.cmds
    assert ["rpm", "-qf", "--queryformat", "%{NAME}\\n", "/usr/pgsql-17/lib/coldfront.so"] in c.cmds
    m = load(monkeypatch, _DEB)
    monkeypatch.setattr(m, "client", _Client(_Container(_server(
        owner="pgedge-postgresql-17-coldfront", libdir="/usr/lib/postgresql/17/lib",
        sharedir="/usr/share/postgresql/17"))))
    m.test_coldfront_requested_extension("debian13-amd64", "deb")


# The ext-* cases inject an extversion a freshly initialized cluster cannot produce (CREATE
# EXTENSION installs default_version): they pin the consistency check's wiring, not a binding.
@pytest.mark.parametrize("over,msg", [
    ({"owner": "pgedge-coldfront_16", "control_owner": "pgedge-coldfront_17"}, "coldfront.so belongs to"),
    ({"control_owner": "pgedge-coldfront_16"}, "coldfront.control belongs to"),
    ({"owner": ""}, "not the requested"),
    ({"version": "160004"}, "runs PostgreSQL 160004, not the requested PG17"),
    ({"ext": "1.0.1"}, "extension version is '1.0.1', expected exactly '1.0'"),
    ({"ext": "0.1"}, "extension version is '0.1', expected exactly '1.0'"),
    ({"ext": "9.8.7"}, "extension version is '9.8.7', expected exactly '1.0'"),     # the package version
    ({"ext": ""}, "extension version is ''"),
    ({"default": ""}, "coldfront default_version query failed"),
    ({"create": (1, 'ERROR:  required extension "pg_duckdb" is not installed')}, "CREATE EXTENSION coldfront failed"),
], ids=["so-owner", "control-owner", "unowned", "pg-major", "ext-longer", "ext-older", "ext-package-version",
        "ext-missing", "no-default", "create-fails"])
def test_binding_rejects_a_wrong_owner_major_or_extension_version(monkeypatch, over, msg):
    m = load(monkeypatch, _RPM)
    monkeypatch.setattr(m, "client", _Client(_Container(_server(**over))))
    with pytest.raises(AssertionError, match=msg.replace(".", r"\.")):
        m.test_coldfront_requested_extension("rocky9-amd64", "rhel")


def test_binding_is_integration_only_and_the_configured_version_check_standalone_only(monkeypatch):
    m = load(monkeypatch, _STANDALONE)
    monkeypatch.setattr(m, "client", _Client(None))
    assert _outcome(m.test_coldfront_requested_extension, "rocky9-amd64", "rhel") == (
        "skipped", "integration mode only")
    m = load(monkeypatch, _RPM)
    outcome, msg = _outcome(m.test_extension_version, "rocky9-amd64", "rhel", "coldfront", "1.0")
    assert outcome == "skipped" and "test_coldfront_requested_extension" in msg


# --------------------------------------------------------------------------- strip check
@pytest.mark.parametrize("file_out,ok", [
    ("ELF 64-bit LSB executable, x86-64, statically linked, stripped", True),
    ("ELF 64-bit LSB executable, x86-64, statically linked, not stripped", False),
    ("ELF 64-bit LSB pie executable, ARM aarch64, with debug_info, not stripped", False),
    ("POSIX shell script, ASCII text executable", False),
], ids=["stripped", "not-stripped", "debug-info", "not-elf"])
def test_the_strip_check_rejects_not_stripped(monkeypatch, file_out, ok):
    # `file` prints "not stripped" for an unstripped binary; the base check (a substring test for
    # "stripped") accepted it.
    m = load(monkeypatch, _STANDALONE)
    monkeypatch.setattr(m, "client", _Client(_Container(lambda cmd: (0, file_out + "\n"))))
    outcome, msg = _outcome(m.test_binary_stripped, "rocky9-amd64", "rhel", "/usr/bin/archiver", "9.8.7")
    if ok:
        assert outcome == "passed", msg
    else:
        assert outcome == "failed" and ("is not stripped" in msg or "is not an ELF file" in msg), msg


# --------------------------------------------------------------------------- readme and license paths
def _doc_container(present):
    """A container where ``test -s <path>`` succeeds only for the paths in ``present``."""
    return _Container(lambda cmd: (0, "PRESENT\n") if cmd[-1].split()[2] in present else (1, ""))


_CONFIGURED_16 = dict(_STANDALONE, COLDFRONT_PACKAGE="pgedge-coldfront_16",
                      DEB_COLDFRONT_PACKAGE="pgedge-postgresql-16-coldfront")


@pytest.mark.parametrize("env,ctype,container,readme,license_", [
    (_RPM, "rhel", "rocky9-amd64", "/usr/share/doc/pgedge-coldfront_17/README.md",
     "/usr/share/licenses/pgedge-coldfront_17/LICENSE.md"),
    (_DEB, "deb", "debian13-amd64", "/usr/share/doc/pgedge-postgresql-17-coldfront/README.md.gz", None),
    (_CONFIGURED_16, "rhel", "rocky9-amd64", "/usr/share/doc/pgedge-coldfront_16/README.md",
     "/usr/share/licenses/pgedge-coldfront_16/LICENSE.md"),
    (_CONFIGURED_16, "deb", "debian13-amd64", "/usr/share/doc/pgedge-postgresql-16-coldfront/README.md.gz", None),
], ids=["integration-rpm", "integration-deb", "standalone-rpm", "standalone-deb"])
def test_readme_and_license_paths_name_the_package_under_test(monkeypatch, env, ctype, container, readme, license_):
    # The configured package (PG16) and the requested one (PG17) differ, and only the expected paths
    # exist: integration mode checks the requested package's files, standalone the configured ones.
    m = load(monkeypatch, env)
    expected = [p for p in (readme, license_) if p]
    fake = _doc_container(expected)
    monkeypatch.setattr(m, "client", _Client(fake))
    pkg = m.COLDFRONT_PACKAGES[0]
    readme_outcome = _outcome(m.test_verify_readme_file, container, ctype, pkg)
    license_outcome = _outcome(m.test_verify_license_file, container, ctype, pkg)
    assert [cmd[-1].split()[2] for cmd in fake.cmds] == expected      # the paths checked
    assert readme_outcome == ("passed", ""), readme_outcome[1]
    if license_:
        assert license_outcome == ("passed", ""), license_outcome[1]
    else:                                                             # the DEB ships no license
        assert license_outcome[0] == "skipped" and "ships no LICENSE file on deb" in license_outcome[1]


# --------------------------------------------------------------------------- missing references
_NEEDS_CONTAINER = ["test_configure_repository", "test_init_cluster", "test_start_server", "test_check_connection",
                    "test_stop_server", "test_pgedge_cleanup"]
_PKG_NEEDS_CONTAINER = ["test_component_install", "test_verify_bundled_files", "test_verify_sbom",
                        "test_verify_readme_file", "test_package_uninstall"]


@pytest.mark.parametrize("name", _NEEDS_CONTAINER + _PKG_NEEDS_CONTAINER
                         + ["test_coldfront_identity", "test_coldfront_requested_extension"])
def test_a_missing_container_fails_in_integration_mode(monkeypatch, name):
    m = load(monkeypatch, _RPM)
    monkeypatch.setattr(m, "client", _Client(None))
    args = ("rocky9-amd64", "rhel") + ((_ext(m),) if name in _PKG_NEEDS_CONTAINER else ())
    outcome, msg = _outcome(getattr(m, name), *args)
    assert outcome == "failed" and "rocky9-amd64 not found" in msg


@pytest.mark.parametrize("name", _NEEDS_CONTAINER + _PKG_NEEDS_CONTAINER)
def test_a_missing_container_still_skips_standalone(monkeypatch, name):
    m = load(monkeypatch, _STANDALONE)
    monkeypatch.setattr(m, "client", _Client(None))
    args = ("rocky9-amd64", "rhel") + ((m.COLDFRONT_PACKAGES[0],) if name in _PKG_NEEDS_CONTAINER else ())
    outcome, msg = _outcome(getattr(m, name), *args)
    assert outcome == "skipped" and "rocky9-amd64 not found" in msg


_NO_REFERENCE = Exception("No expected file found for coldfront-ext at /x/expected-output/rpm (checked: /x/a)")


def _bundled_outcome(monkeypatch, env, verify):
    m = load(monkeypatch, env)
    monkeypatch.setattr(m, "client", _Client(_Container(_pkgs([]))))
    monkeypatch.setattr(m.file_management, "verify_bundled_files", verify)
    return _outcome(m.test_verify_bundled_files, "rocky9-amd64", "rhel", m.COLDFRONT_PACKAGES[0])


def _raises(exc):
    def verify(**kwargs):
        raise exc
    return verify


def test_a_missing_bundled_file_reference_fails_in_integration_mode_and_skips_standalone(monkeypatch):
    outcome, msg = _bundled_outcome(monkeypatch, _RPM, _raises(_NO_REFERENCE))
    assert outcome == "failed" and "No expected file found for coldfront-ext" in msg
    outcome, msg = _bundled_outcome(monkeypatch, _STANDALONE, _raises(_NO_REFERENCE))
    assert outcome == "skipped" and "No expected file found for coldfront-ext" in msg


# --------------------------------------------------------------------------- expected file lists
# What packaging/coldfront at the caller's base (pgEdge/coldfront 302f6909) builds, from the source:
#   * extension/coldfront/Makefile: MODULE_big coldfront, DATA = coldfront--1.0.sql coldfront--0.1--1.0.sql;
#     coldfront.control;
#   * RPM, packaging/coldfront/rpm/coldfront.spec %files: %doc README.md, %license LICENSE.md, the .so,
#     the control and coldfront*.sql files, the signed SBOM under %{pginstdir}/sbom; with_llvm=no, so
#     no bitcode and no -llvmjit subpackage;
#   * DEB, packaging/coldfront/deb/debian: rules builds with_llvm=no and installs README.* (36748
#     bytes, so README.md.gz) and the changelog; the .install file puts the SBOM under
#     /usr/lib/postgresql/<pg>/sbom/; there is no debian/docs or copyright, so no license file.
# The expected-output references are written for PG18; the shared normalization maps any major.
_EXPECTED = {
    "rpm": ["/usr/pgsql-18/lib/coldfront.so", "/usr/pgsql-18/sbom/coldfront-sbom.json",
            "/usr/pgsql-18/sbom/coldfront-sbom.json.asc", "/usr/pgsql-18/share/extension/coldfront--0.1--1.0.sql",
            "/usr/pgsql-18/share/extension/coldfront--1.0.sql", "/usr/pgsql-18/share/extension/coldfront.control",
            "/usr/share/doc/pgedge-coldfront_18", "/usr/share/doc/pgedge-coldfront_18/README.md",
            "/usr/share/licenses/pgedge-coldfront_18/LICENSE.md"],
    "deb": ["/usr/lib/postgresql/18/lib/coldfront.so", "/usr/lib/postgresql/18/sbom/coldfront-sbom.json",
            "/usr/lib/postgresql/18/sbom/coldfront-sbom.json.asc", "/usr/share/doc/pgedge-postgresql-18-coldfront",
            "/usr/share/doc/pgedge-postgresql-18-coldfront/README.md.gz",
            "/usr/share/doc/pgedge-postgresql-18-coldfront/changelog.Debian.gz",
            "/usr/share/postgresql/18/extension/coldfront--0.1--1.0.sql",
            "/usr/share/postgresql/18/extension/coldfront--1.0.sql",
            "/usr/share/postgresql/18/extension/coldfront.control"],
}


def _listing(family):
    """The PG17 package's own listing (rpm -ql / dpkg -L, directories included)."""
    if family == "rpm":
        return ["/usr/lib/.build-id", "/usr/lib/.build-id/10", "/usr/lib/.build-id/10/b0fbeed1a7712fb61c09dd8be9c3f29b13c57b",
                "/usr/pgsql-17/lib/coldfront.so", "/usr/pgsql-17/sbom/coldfront-sbom.json",
                "/usr/pgsql-17/sbom/coldfront-sbom.json.asc", "/usr/pgsql-17/share/extension/coldfront--0.1--1.0.sql",
                "/usr/pgsql-17/share/extension/coldfront--1.0.sql", "/usr/pgsql-17/share/extension/coldfront.control",
                "/usr/share/doc/pgedge-coldfront_17", "/usr/share/doc/pgedge-coldfront_17/README.md",
                "/usr/share/licenses/pgedge-coldfront_17", "/usr/share/licenses/pgedge-coldfront_17/LICENSE.md"]
    doc = "/usr/share/doc/pgedge-postgresql-17-coldfront"
    return ["/.", "/usr", "/usr/lib", "/usr/lib/postgresql", "/usr/lib/postgresql/17", "/usr/lib/postgresql/17/lib",
            "/usr/lib/postgresql/17/lib/coldfront.so", "/usr/lib/postgresql/17/sbom",
            "/usr/lib/postgresql/17/sbom/coldfront-sbom.json", "/usr/lib/postgresql/17/sbom/coldfront-sbom.json.asc",
            "/usr/share", "/usr/share/doc", doc, doc + "/README.md.gz", doc + "/changelog.Debian.gz",
            "/usr/share/postgresql", "/usr/share/postgresql/17", "/usr/share/postgresql/17/extension",
            "/usr/share/postgresql/17/extension/coldfront--0.1--1.0.sql",
            "/usr/share/postgresql/17/extension/coldfront--1.0.sql",
            "/usr/share/postgresql/17/extension/coldfront.control"]


@pytest.mark.parametrize("family", ["rpm", "deb"])
def test_the_expected_lists_name_exactly_what_the_packaging_builds(family):
    with open(os.path.join(_ROOT, "expected-output", family, "coldfront-ext")) as f:
        lines = [line.strip() for line in f if line.strip()]
    assert len(lines) == len(set(lines))
    assert sorted(lines) == sorted(_EXPECTED[family])


@pytest.mark.parametrize("env,ctype,alias,listing,family", [
    (_RPM, "rhel", "rocky9-amd64", "rpm -ql pgedge-coldfront_17", "rpm"),
    (_DEB, "deb", "debian13-amd64", "dpkg -L pgedge-postgresql-17-coldfront", "deb"),
], ids=["rpm", "deb"])
def test_bundled_file_references_pass_for_the_packaging_and_catch_a_missing_file(
        monkeypatch, env, ctype, alias, listing, family):
    m = load(monkeypatch, env)
    state = {"files": _listing(family)}

    def respond(cmd):
        assert cmd == listing, cmd
        return 0, "\n".join(state["files"]) + "\n"
    monkeypatch.setattr(m, "client", _Client(_Container(respond)))
    assert _outcome(m.test_verify_bundled_files, alias, ctype, _ext(m)) == ("passed", "")
    for suffix in ("/coldfront.so", "/coldfront.control", "-sbom.json.asc"):
        state["files"] = [f for f in _listing(family) if not f.endswith(suffix)]
        outcome, msg = _outcome(m.test_verify_bundled_files, alias, ctype, _ext(m))
        assert outcome == "failed" and "Missing files (1)" in msg, (suffix, msg)
    # Known limit of the shared normalization: coldfront--1.0.sql and coldfront--0.1--1.0.sql collapse
    # to one name, so a missing install script still passes here. CREATE EXTENSION coldfront (which
    # needs the default_version script) in test_coldfront_requested_extension is what catches it.
    state["files"] = [f for f in _listing(family) if not f.endswith("/coldfront--1.0.sql")]
    assert _outcome(m.test_verify_bundled_files, alias, ctype, _ext(m)) == ("passed", "")
