import io
import os
import sys
import tarfile
import time
from pathlib import Path

import pytest
import docker
from dotenv import load_dotenv

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from aspects import (
    configure_repository, package_management, pg_server_management,
    machine_prereq_setup, container_management, machine_cleanup
)

load_dotenv()
client = docker.from_env()

# ============================================================================
# CONFIGURATION SECTION
# ============================================================================

rhel_containers = [c.strip() for c in os.getenv("CONTAINERS", "").split(",") if c.strip()]
deb_containers = [c.strip() for c in os.getenv("DEB_CONTAINERS", "").split(",") if c.strip()]
all_containers = [(c, "rhel") for c in rhel_containers] + [(c, "deb") for c in deb_containers]

platform_filter = os.getenv("PLATFORM_FILTER", "").lower()
if platform_filter == "rpm":
    all_containers = [(c, t) for c, t in all_containers if t == "rhel"]
elif platform_filter == "deb":
    all_containers = [(c, t) for c, t in all_containers if t == "deb"]

repo = os.getenv("REPO", "release")
pg_major_version = os.getenv("PG_MAJOR_VERSION", "16")

# Spock-Patroni Failover topology
# n1: standalone Spock node (port n1_port)
# n2: Spock node managed by Patroni as primary (port n2_port)
# n3: Patroni physical standby of n2 (port n3_port)
no_of_nodes       = int(os.getenv("PATRONI_FAILOVER_NO_OF_NODES", "2"))
base_port         = int(os.getenv("PATRONI_FAILOVER_BASE_PORT", "5432"))
standby_port      = int(os.getenv("PATRONI_STANDBY_PORT", "6432"))
patroni_scope     = os.getenv("PATRONI_SCOPE", "zone-n2")
n2_restapi_port   = int(os.getenv("PATRONI_N2_RESTAPI_PORT", "8008"))
n3_restapi_port   = int(os.getenv("PATRONI_N3_RESTAPI_PORT", "8009"))
etcd_host         = os.getenv("PATRONI_ETCD_HOST", "localhost:2379")

# Spock major version (e.g. "60" -> pgedge-spock60_xx). spock60 is a separate
# major version from spock50; both coexist in the repo, so it is selectable.
# Unset means Spock 5 (50), as in the config files; Spock 6 (beta) is opt-in.
spock_major = os.getenv("SPOCK_MAJOR", "50")

# Zodan cross-wiring script — must match the spock major. spock60 renamed
# internal catalog columns (e.g. remote_lsn -> remote_commit_lsn), so it needs
# zodan-600.sql; spock50 uses zodan-508.sql. Resolution order:
#   1. per-major override  LATEST_ZODAN_SQL_SPOCK<major>
#   2. legacy LATEST_ZODAN_SQL (honored for spock50 for back-compat)
#   3. built-in per-major default
_default_zodan_by_major = {"50": "zodan-508.sql", "60": "zodan-600.sql"}
zodan_sql = (
    os.getenv(f"LATEST_ZODAN_SQL_SPOCK{spock_major}")
    or (os.getenv("LATEST_ZODAN_SQL") if spock_major == "50" else None)
    or _default_zodan_by_major.get(spock_major, "zodan-508.sql")
)
zodan_sql_script = (Path(__file__).parent.parent / "config" / "spock" / zodan_sql).resolve()

# User / auth
rhel_pguser = os.getenv("PG_USER", "postgres")
deb_pguser  = os.getenv("DEB_PG_USER", "postgres")
pg_password = os.getenv("PG_PASSWORD", "postgres")

# Binary paths
rhel_pgbin = os.getenv("PG_BIN_PATH", f"/usr/pgsql-{pg_major_version}/bin").rstrip('/')
deb_pgbin  = os.getenv("DEB_PG_BIN_PATH", f"/usr/lib/postgresql/{pg_major_version}/bin").rstrip('/')

# Derived port constants
n1_port = base_port          # 5432
n2_port = base_port + 1      # 5433
n3_port = standby_port       # 6432


def get_container_config(container_type):
    if container_type == "rhel":
        return {
            "pgbin":  rhel_pgbin,
            "pguser": rhel_pguser,
            "bin_dir": f"/usr/pgsql-{pg_major_version}/bin",
            # Install spock first — it pulls pgedge-postgresql*-server as a dependency.
            # contrib is required separately for dblink (used by zodan cross-wiring).
            "server_packages": [
                f"pgedge-spock{spock_major}_{pg_major_version}",
                f"pgedge-postgresql{pg_major_version}-contrib",
            ],
            "patroni_packages": [
                p.strip()
                for p in os.getenv(
                    "PATRONI_PACKAGE",
                    "pgedge-patroni-consul,pgedge-patroni-etcd,pgedge-etcd,pgedge-patroni-aws,pgedge-patroni-zookeeper"
                ).split(",")
                if p.strip()
            ],
        }
    else:
        return {
            "pgbin":  deb_pgbin,
            "pguser": deb_pguser,
            "bin_dir": f"/usr/lib/postgresql/{pg_major_version}/bin",
            # Install spock first — it pulls pgedge-postgresql-* as a dependency.
            # contrib is required separately for dblink (used by zodan cross-wiring).
            "server_packages": [
                f"pgedge-postgresql-{pg_major_version}-spock{spock_major}",
                f"pgedge-postgresql-{pg_major_version}",
            ],
            "patroni_packages": [
                p.strip()
                for p in os.getenv("DEB_PATRONI_PACKAGE", "pgedge-patroni,pgedge-etcd").split(",")
                if p.strip()
            ],
        }


def _get_container(container_name):
    try:
        return client.containers.get(container_name)
    except docker.errors.NotFound:
        pytest.skip(f"Container {container_name} not found or not running.")


def _exec(container, cmd, user="root", check=True, msg=""):
    exit_code, output = container.exec_run(["bash", "-c", cmd], user=user)
    out = output.decode()
    if check:
        assert exit_code == 0, f"{msg or cmd}\n{out}"
    return exit_code, out


def _copy_file_to_container(container, local_path, remote_path, msg=""):
    """Copy a local file into the target.

    On AWS (SSHExecutor) large files must go over SFTP — inlining them as a
    `cat > ... << heredoc` command through paramiko's exec_command sends the
    whole file as one SSH request and resets the connection (EOFError). For
    Docker containers the heredoc is fine.
    """
    from aspects.ssh_executor import SSHExecutor as _SSHExecutor
    if isinstance(container, _SSHExecutor):
        container.put_file(str(local_path), remote_path)
        return
    # Docker: stream the file in via the archive (tar) API. Inlining it as a
    # `cat > ... << heredoc` bash -c argument fails for large files — a single
    # argv element is capped at MAX_ARG_STRLEN (128 KiB on a 4 KiB-page kernel),
    # so e.g. northwind.sql (~342 KB) aborts with "argument list too long".
    with open(local_path, "rb") as fh:
        data = fh.read()
    tar_stream = io.BytesIO()
    with tarfile.open(fileobj=tar_stream, mode="w") as tar:
        info = tarfile.TarInfo(name=os.path.basename(remote_path))
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    dest_dir = os.path.dirname(remote_path) or "/"
    ok = container.put_archive(dest_dir, tar_stream.getvalue())
    assert ok, msg or f"Copy {remote_path}: put_archive to {dest_dir} failed"


# ============================================================================
# STEP 0 – Sanity: node ports must be distinct
# ============================================================================

def test_failover_port_layout_is_sane():
    """Step 0: n1/n2/n3 must listen on distinct ports.

    n2_port is PATRONI_FAILOVER_BASE_PORT + 1 and n3_port is
    PATRONI_STANDBY_PORT. If they collide (e.g. base_port=6431 makes n2=6432 =
    n3's 6432), only one server binds the port: n3 never starts and every 'n3'
    check silently hits n2, the primary — so the read-only INSERT at step 16
    succeeds and the failure masquerades as a spock/read-only bug. Fail here
    instead, with the real cause.
    """
    ports = {"n1": n1_port, "n2": n2_port, "n3": n3_port}
    assert len(set(ports.values())) == 3, (
        f"Node ports must be distinct but overlap: {ports}. "
        f"Check PATRONI_FAILOVER_BASE_PORT (n2 = base + 1) vs "
        f"PATRONI_STANDBY_PORT (n3)."
    )


# ============================================================================
# STEP 1 – Prerequisites
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_install_prerequisites(container_name, container_type):
    """Step 1: Install prerequisites and clear any pip-installed Patroni.

    The pip cleanup runs here, after the prerequisites, for two reasons: pip
    itself may only exist once the prerequisites are installed, and this test
    drives patroni/patronictl straight off PATH. A leftover pip install in
    /usr/local/bin would be the binary actually running the cluster — a
    different build than the one under test. Distro-owned files are detected
    and left untouched, so this is a no-op on a clean machine.
    """
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("No container defined in env")

    container, created, message = container_management.ensure_container_running(
        client, container_name, container_type
    )
    print(f"{'Created: ' if created else ''}{message}")
    assert container.status == "running"

    success, os_info, message = machine_prereq_setup.install_prerequisites_on_container(container)
    assert success, f"Prerequisites installation failed: {message}"
    print(f"Prerequisites installed on {container_name} ({os_info}): {message}")

    success, cleanup_summary, message = machine_cleanup.cleanup_pip_patroni(container)
    assert success, f"pip Patroni cleanup failed: {message}"
    print(message)
    for removed in cleanup_summary["pip_installs_removed"]:
        print(f"   Removed pip install: {removed}")
    for script in cleanup_summary["scripts_removed"]:
        print(f"   Removed orphaned script: {script}")
    for kept in cleanup_summary["package_owned_skipped"]:
        print(f"   Left intact: {kept}")


# ============================================================================
# STEP 2 – Repository
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_configure_repository(container_name, container_type):
    """Step 2: Configure pgEdge repository"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    success, platform, message = configure_repository.configure_pgedge_repository(container, repo)
    assert success, f"Repository configuration failed: {message}"
    print(f"Repository configured ({platform}): {message}")


# ============================================================================
# STEP 3 – Install packages
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_install_server_packages(container_name, container_type):
    """Step 3a: Install Spock package (auto-installs PostgreSQL server) and contrib"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    # On DEB systems, prevent apt from auto-initializing a PostgreSQL cluster
    # during package installation — we initialize clusters manually in later steps.
    if container_type == "deb":
        _exec(container, "mkdir -p /etc/postgresql-common", msg="mkdir /etc/postgresql-common")
        _exec(container,
              "echo 'create_main_cluster = false' > /etc/postgresql-common/createcluster.conf",
              msg="Disable auto cluster creation")
        print("DEB: auto cluster creation disabled")

    config = get_container_config(container_type)
    failed = []
    for pkg in config["server_packages"]:
        success, platform, message = package_management.install_package(
            container=container,
            package_name=pkg,
            pg_major_version=pg_major_version,
            install_pg_server=False,
        )
        if success:
            print(f"Installed {pkg} on {platform}")
        else:
            failed.append(f"{pkg}: {message}")

    assert not failed, "Server package installation failures:\n" + "\n".join(failed)


@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_install_patroni_packages(container_name, container_type):
    """Step 3b: Install Patroni and etcd packages"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    packages = config["patroni_packages"]

    # Log which env var is driving the package list so misconfigurations are obvious
    if container_type == "rhel":
        env_var = "PATRONI_PACKAGE"
        env_val = os.getenv("PATRONI_PACKAGE", "<default>")
    else:
        env_var = "DEB_PATRONI_PACKAGE"
        env_val = os.getenv("DEB_PATRONI_PACKAGE", "<default>")
    print(f"\n{env_var}={env_val}")
    print(f"Packages to install: {packages}")

    failed = []
    for pkg in packages:
        success, platform, message = package_management.install_package(container, pkg)
        if success:
            print(f"Installed {pkg} on {platform}")
        else:
            failed.append(f"{pkg}: {message}")

    assert not failed, "Patroni package installation failures:\n" + "\n".join(failed)


# ============================================================================
# STEP 4 – Initialize n1 and n2 clusters
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_initialize_clusters(container_name, container_type):
    """Step 4: Initialize and start both n1 (port 5432) and n2 (port 5433)"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config  = get_container_config(container_type)
    pgbin   = config["pgbin"]
    pguser  = config["pguser"]

    guc_parameters = {
        "shared_preload_libraries": "'spock'",
        "wal_level":                "logical",
        "max_worker_processes":     "16",
        "max_replication_slots":    "10",
        "max_wal_senders":          "10",
        "track_commit_timestamp":   "on",
        "hot_standby_feedback":     "on",
    }

    # PG >= 16.15 / 17.11 / 18.5 / 19.0beta3 require logical decoding output
    # plugins to be allow-listed before they can be loaded. Returns {} on older
    # point releases, which do not recognise the GUC. Decided by the installed
    # server's own version, not the configured PG_VERSION.
    guc_parameters.update(
        pg_server_management.output_plugin_libraries_guc_for_server(container, pgbin, pguser))

    for node_name, pgdata, port in [("n1", "/tmp/n1", n1_port), ("n2", "/tmp/n2", n2_port)]:
        print(f"\nInitializing {node_name} at {pgdata} (port {port})")
        success, _, message = pg_server_management.init_cluster(
            container, pgbin, pgdata, pguser, guc_parameters
        )
        assert success, f"Failed to initialize {node_name}: {message}"
        print(message)

        success, _, message = pg_server_management.start_server(
            container, pgbin, pgdata, str(port), pguser
        )
        assert success, f"Failed to start {node_name}: {message}"
        print(f"{node_name} started on port {port}")




# ============================================================================
# STEP 6 – Configure etcd
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_configure_etcd(container_name, container_type):
    """Step 6: Write etcd configuration file"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    # RHEL uses etcd.yml (YAML format); DEB uses etcd.conf (systemd
    # EnvironmentFile / ETCD_* key=value format) — different file AND format.
    if container_type == "deb":
        etcd_conf = """\
ETCD_NAME="default"
ETCD_DATA_DIR="/var/lib/etcd/default.etcd"
ETCD_LISTEN_CLIENT_URLS="http://localhost:2379"
ETCD_ADVERTISE_CLIENT_URLS="http://localhost:2379"
"""
    else:  # rhel
        etcd_conf = """\
name: "default"
data-dir: "/var/lib/etcd/default.etcd"
listen-peer-urls: "http://localhost:2380"
listen-client-urls: "http://localhost:2379"
initial-advertise-peer-urls: "http://localhost:2380"
advertise-client-urls: "http://localhost:2379"
initial-cluster: "default=http://localhost:2380"
initial-cluster-state: "new"
"""

    _exec(container, "mkdir -p /etc/etcd", msg="mkdir /etc/etcd")
    _exec(container, "mkdir -p /var/lib/etcd && chmod 700 /var/lib/etcd", msg="mkdir /var/lib/etcd")

    etcd_conf_path = "/etc/etcd/etcd.conf" if container_type == "deb" else "/etc/etcd/etcd.yml"
    write_cmd = f"cat > {etcd_conf_path} << 'ETCDEOF'\n{etcd_conf}\nETCDEOF"
    _exec(container, write_cmd, msg=f"Write {etcd_conf_path}")
    print(f"etcd configuration written to {etcd_conf_path}")


# ============================================================================
# STEP 7 – Start etcd
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_start_etcd(container_name, container_type):
    """Step 7: Start etcd service"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    container.exec_run(["bash", "-c", "pkill -x etcd 2>/dev/null || true"], user="root")
    time.sleep(1)

    rc, out = container.exec_run(["bash", "-c", "systemctl is-active etcd 2>/dev/null"], user="root")
    if rc == 0 and "active" in out.decode():
        print("etcd already active via systemd")
        return

    rc, _ = container.exec_run(["bash", "-c", "systemctl enable etcd && systemctl start etcd 2>&1"], user="root")
    if rc == 0:
        time.sleep(3)
        rc, out = container.exec_run(["bash", "-c", "systemctl is-active etcd 2>/dev/null"], user="root")
        if rc == 0 and "active" in out.decode():
            print("etcd started via systemctl")
        else:
            container.exec_run(["bash", "-c", "systemctl stop etcd 2>/dev/null || true"], user="root")
            rc = 1

    if rc != 0:
        etcd_bin = "/usr/bin/etcd"
        rc_which, _ = container.exec_run(["bash", "-c", f"command -v {etcd_bin}"], user="root")
        if rc_which != 0:
            rc_which, out = container.exec_run(["bash", "-c", "command -v etcd"], user="root")
            assert rc_which == 0, f"etcd binary not found on PATH: {out.decode()}"
            etcd_bin = out.decode().strip()

        start_cmd = (
            f"nohup {etcd_bin} "
            "--name default "
            "--data-dir /var/lib/etcd/default.etcd "
            "--listen-peer-urls http://localhost:2380 "
            "--listen-client-urls http://localhost:2379 "
            "--advertise-client-urls http://localhost:2379 "
            "--initial-cluster 'default=http://localhost:2380' "
            "--initial-cluster-state new "
            "> /tmp/etcd.log 2>&1 &"
        )
        container.exec_run(["bash", "-c", start_cmd], user="root")
        print("etcd started directly (no systemd)")

    time.sleep(5)
    for attempt in range(6):
        rc, out = container.exec_run(
            ["bash", "-c", "etcdctl endpoint health --endpoints=http://localhost:2379 2>&1"],
            user="root"
        )
        if rc == 0:
            print(f"etcd healthy: {out.decode().strip()}")
            return
        time.sleep(3)

    _, log = container.exec_run(["bash", "-c", "tail -20 /tmp/etcd.log 2>/dev/null || true"], user="root")
    pytest.fail(f"etcd did not become healthy.\nLog:\n{log.decode()}")


# ============================================================================
# STEP 8 – Create Patroni configuration directories and pgpass files
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_create_patroni_directories(container_name, container_type):
    """Step 8: Create /etc/patroni directory and pgpass files"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    _exec(container, "mkdir -p /etc/patroni", msg="mkdir /etc/patroni")
    _exec(container, f"chown {pguser}:{pguser} /etc/patroni", msg="chown /etc/patroni")
    _exec(container, "chmod 750 /etc/patroni", msg="chmod /etc/patroni")

    # n3 data dir (/tmp/n2 already exists from test_initialize_clusters)
    _exec(container, f"mkdir -p /tmp/n3", msg="mkdir /tmp/n3")
    _exec(container, f"chown {pguser}:{pguser} /tmp/n3", msg="chown /tmp/n3")
    _exec(container, f"chmod 700 /tmp/n3", msg="chmod /tmp/n3")


    pgpass_content = f"*:*:*:{pguser}:{pg_password}"
    for node in ["n2", "n3"]:
        pgpass_path = f"/tmp/pgpass_{node}"
        _exec(container, f"echo '{pgpass_content}' > {pgpass_path}", msg=f"Write {pgpass_path}")
        _exec(container, f"chmod 600 {pgpass_path}", msg=f"chmod {pgpass_path}")
        _exec(container, f"chown {pguser}:{pguser} {pgpass_path}", msg=f"chown {pgpass_path}")

    print("Patroni directories and pgpass files created")


# ============================================================================
# STEP 9 – Create Patroni YAML configurations
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_create_patroni_yml_n2(container_name, container_type):
    """Step 9a: Write Patroni configuration for n2 (primary/leader)"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config   = get_container_config(container_type)
    pguser   = config["pguser"]
    bin_dir  = config["bin_dir"]

    # Patroni renders postgresql.conf itself, so the output plugin allow-list has
    # to be injected into the DCS parameters block rather than passed as a GUC
    # dict. Empty on PG releases that predate output_plugin_libraries; decided by
    # the server in bin_dir that Patroni will run, not the configured PG_VERSION.
    output_plugin_yaml = "".join(
        f"\n        {key}: '{value}'"
        for key, value in pg_server_management.output_plugin_libraries_guc_for_server(
            container, bin_dir, pguser, quoted=False).items()
    )

    # The spock.*_ddl_* parameters go in the cluster-wide DCS block below, not
    # just via ALTER SYSTEM on n1/n2, so Patroni applies them to every member —
    # including the n3 standby. Otherwise n3 comes up with them at their 'off'
    # defaults and, once promoted by a failover, would replicate no DDL.
    n2_yml = f"""\
scope: {patroni_scope}
name: n2
namespace: /service/

restapi:
  listen: 0.0.0.0:{n2_restapi_port}
  connect_address: localhost:{n2_restapi_port}

etcd3:
  hosts:
    - {etcd_host}

bootstrap:
  dcs:
    ttl: 30
    loop_wait: 10
    retry_timeout: 10
    maximum_lag_on_failover: 1048576
    postgresql:
      use_pg_rewind: true
      use_slots: true
      parameters:
        wal_level: logical
        hot_standby: "on"
        hot_standby_feedback: "on"
        max_wal_senders: 10
        max_replication_slots: 10
        max_worker_processes: 16
        track_commit_timestamp: "on"
        shared_preload_libraries: 'spock'
        # Spock auto-DDL replication: cluster-wide so n3 inherits it (see note above)
        spock.enable_ddl_replication: "on"
        spock.include_ddl_repset: "on"
        spock.allow_ddl_from_functions: "on"{output_plugin_yaml}
    slots:
      n3:
        type: physical

postgresql:
  listen: 0.0.0.0:{n2_port}
  connect_address: localhost:{n2_port}
  data_dir: /tmp/n2
  bin_dir: {bin_dir}
  pgpass: /tmp/pgpass_n2
  authentication:
    replication:
      username: {pguser}
      password: {pg_password}
    superuser:
      username: {pguser}
      password: {pg_password}
    rewind:
      username: {pguser}
      password: {pg_password}
  parameters:
    unix_socket_directories: '/var/run/postgresql,/tmp'
    port: {n2_port}

tags:
  nofailover: false
  noloadbalance: false
  clonefrom: true
"""

    write_cmd = f"cat > /etc/patroni/n2.yml << 'PATRONIEOF'\n{n2_yml}\nPATRONIEOF"
    _exec(container, write_cmd, msg="Write /etc/patroni/n2.yml")
    print(f"Patroni n2.yml written (port {n2_port}, restapi {n2_restapi_port})")


@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_create_patroni_yml_n3(container_name, container_type):
    """Step 9b: Write Patroni configuration for n3 (standby/replica)"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config   = get_container_config(container_type)
    pguser   = config["pguser"]
    bin_dir  = config["bin_dir"]

    n3_yml = f"""\
scope: {patroni_scope}
name: n3
namespace: /service/

restapi:
  listen: 0.0.0.0:{n3_restapi_port}
  connect_address: localhost:{n3_restapi_port}

etcd3:
  hosts:
    - {etcd_host}

postgresql:
  listen: 0.0.0.0:{n3_port}
  connect_address: localhost:{n3_port}
  data_dir: /tmp/n3
  bin_dir: {bin_dir}
  pgpass: /tmp/pgpass_n3
  authentication:
    replication:
      username: {pguser}
      password: {pg_password}
    superuser:
      username: {pguser}
      password: {pg_password}
    rewind:
      username: {pguser}
      password: {pg_password}
  parameters:
    unix_socket_directories: '/var/run/postgresql,/tmp'
    port: {n3_port}

tags:
  nofailover: false
  noloadbalance: false
  clonefrom: false
"""

    write_cmd = f"cat > /etc/patroni/n3.yml << 'PATRONIEOF'\n{n3_yml}\nPATRONIEOF"
    _exec(container, write_cmd, msg="Write /etc/patroni/n3.yml")
    print(f"Patroni n3.yml written (port {n3_port}, restapi {n3_restapi_port})")


# ============================================================================
# STEP 10 – Fix Patroni file permissions
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_verify_patroni_file_permissions(container_name, container_type):
    """Step 10: Set correct ownership on Patroni YAML files"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    for yml in ["n2.yml", "n3.yml"]:
        path = f"/etc/patroni/{yml}"
        _exec(container, f"chown {pguser}:{pguser} {path}", msg=f"chown {path}")
        _exec(container, f"chmod 640 {path}", msg=f"chmod {path}")
        print(f"Permissions set on {path}")


# ============================================================================
# STEP 11 – Hand n2 over to Patroni (existing cluster, no re-init)
# ============================================================================
@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_start_patroni_n2(container_name, container_type):
    """Step 11: Start Patroni for n2 from /tmp and wait for it to become leader"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    # cd /tmp inside the sudo context so Patroni's cwd is /tmp (accessible to postgres).
    # Without this, multiprocessing workers inherit whatever cwd the Docker exec had.
    start_cmd = (
        "nohup sudo -u postgres bash -c "
        "'cd /tmp && exec /usr/bin/patroni /etc/patroni/n2.yml' "
        "> /tmp/patroni_n2.log 2>&1 </dev/null &"
    )
    container.exec_run(["bash", "-c", start_cmd], user="root")
    print("Patroni n2 started (sudo -u postgres /usr/bin/patroni /etc/patroni/n2.yml)")

    print("Waiting for n2 to become Patroni leader (up to 90s)...")
    for attempt in range(30):
        time.sleep(3)
        rc, out = container.exec_run(
            ["bash", "-c",
             "timeout 10 patronictl -c /etc/patroni/n2.yml list 2>/dev/null || true"],
            user="root"
        )
        output = out.decode()
        if "Leader" in output and "n2" in output:
            print(f"n2 is now Patroni leader:\n{output}")
            return
        if attempt % 5 == 4:
            _, log = container.exec_run(
                ["bash", "-c", "tail -5 /tmp/patroni_n2.log 2>/dev/null || true"],
                user="root"
            )
            print(f"  Still waiting... ({(attempt + 1) * 3}s)\n{log.decode().strip()}")

    _, log = container.exec_run(["bash", "-c", "tail -30 /tmp/patroni_n2.log 2>/dev/null || true"], user="root")
    pytest.fail(f"n2 did not become Patroni leader within 90s.\nLog:\n{log.decode()}")


# ============================================================================
# STEP 12 – Start Patroni for n3 (clones from n2 as replica)
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_start_patroni_n3(container_name, container_type):
    """Step 12: Start Patroni for n3 from /tmp and wait for it to join as replica"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    # cd /tmp inside the sudo context so Patroni's cwd is /tmp (accessible to postgres).
    # Without this, multiprocessing workers inherit whatever cwd the Docker exec had.
    start_cmd = (
        "nohup sudo -u postgres bash -c "
        "'cd /tmp && exec /usr/bin/patroni /etc/patroni/n3.yml' "
        "> /tmp/patroni_n3.log 2>&1 </dev/null &"
    )
    container.exec_run(["bash", "-c", start_cmd], user="root")
    print("Patroni n3 started (sudo -u postgres /usr/bin/patroni /etc/patroni/n3.yml)")

    # n3 clones via pg_basebackup which can take longer than n2's bootstrap.
    # timeout 10 prevents patronictl from hanging when the REST API is slow.
    print("Waiting for n3 to join as Patroni replica (up to 3 minutes)...")
    for attempt in range(60):
        time.sleep(3)
        rc, out = container.exec_run(
            ["bash", "-c",
             "timeout 10 patronictl -c /etc/patroni/n3.yml list 2>/dev/null || true"],
            user="root"
        )
        output = out.decode()
        if "Replica" in output and "n3" in output:
            print(f"n3 is now Patroni replica:\n{output}")
            print("Waiting 40s for n2/n3 streaming replication to stabilise...")
            time.sleep(40)
            return
        if attempt % 10 == 9:
            _, log = container.exec_run(
                ["bash", "-c", "tail -5 /tmp/patroni_n3.log 2>/dev/null || true"],
                user="root"
            )
            print(f"  Still waiting... ({(attempt + 1) * 3}s)\n{log.decode().strip()}")

    _, log = container.exec_run(["bash", "-c", "tail -30 /tmp/patroni_n3.log 2>/dev/null || true"], user="root")
    pytest.fail(f"n3 did not join as Patroni replica within 180s.\nLog:\n{log.decode()}")


# ============================================================================
# STEP 13 – Validate Patroni cluster (n2=Leader, n3=Replica)
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_validate_patroni_cluster(container_name, container_type):
    """Step 13: Verify patronictl list shows n2 as Leader and n3 as Replica"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    rc, out = container.exec_run(
        ["bash", "-c", "patronictl -c /etc/patroni/n3.yml list 2>&1"],
        user="root"
    )
    output = out.decode()
    print(f"\nPatronictl list output:\n{output}")

    assert rc == 0, f"patronictl list failed: {output}"
    assert "n2" in output and "Leader" in output, \
        f"Expected n2 as Leader in patronictl output:\n{output}"
    assert "n3" in output and "Replica" in output, \
        f"Expected n3 as Replica in patronictl output:\n{output}"
    print("Patroni cluster validated: n2=Leader, n3=Replica")
# ============================================================================
# STEP 5 – Setup Spock on n1 and n2, then cross-wire
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_create_spock_extension_on_spock_nodes(container_name, container_type):
    """Step 5a: Create Spock extension on n1 and n2"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    for node_name, port in [("n1", n1_port), ("n2", n2_port)]:
        print(f"\nCreating Spock extension on {node_name} (port {port})")
        _exec(container,
              f'psql -h localhost -p {port} -U {pguser} -d postgres '
              f'-c "CREATE EXTENSION IF NOT EXISTS spock;" 2>&1',
              msg=f"CREATE EXTENSION spock on {node_name}")
        print(f"Spock extension created on {node_name}")

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_cross_wire_n1_n2(container_name, container_type):
    """Step 5c: Cross-wire n1 and n2 via zodan SQL"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    if not zodan_sql_script.exists():
        pytest.skip(f"Zodan SQL script not found: {zodan_sql_script}")

    config = get_container_config(container_type)
    pguser = config["pguser"]
    pgbin  = config["pgbin"]

    container_zodan_path = f"/tmp/{zodan_sql}"
    # zodan-600.sql (~144 KB) exceeds the 128 KiB single-argv limit, so stream it
    # in via the archive API rather than an inline heredoc, which aborts with
    # "argument list too long" (see _copy_file_to_container).
    _copy_file_to_container(container, zodan_sql_script, container_zodan_path,
                            msg=f"Copy {zodan_sql} to container")

    # Verify the file was written correctly
    exit_code, output = container.exec_run(["wc", "-l", container_zodan_path], user="root")
    if exit_code == 0:
        print(f"Zodan SQL copied ({output.decode().strip().split()[0]} lines)")

    src_node = "n1"
    src_dsn  = f"host=127.0.0.1 dbname=postgres port={n1_port} user={pguser} password={pg_password}"
    new_node = "n2"
    new_dsn  = f"host=127.0.0.1 dbname=postgres port={n2_port} user={pguser} password={pg_password}"

    print(f"\nCross-wiring: {src_node} <-> {new_node}")

    # dblink is required by zodan; contrib package provides it
    _exec(container,
          f'{pgbin}/psql -h 127.0.0.1 -p {n2_port} -U {pguser} -d postgres '
          f'-c "CREATE EXTENSION IF NOT EXISTS dblink;" 2>&1',
          msg="CREATE EXTENSION dblink on n2")

    _exec(container,
          f"{pgbin}/psql -h 127.0.0.1 -p {n2_port} -U {pguser} -d postgres "
          f"-f {container_zodan_path} 2>&1",
          msg="Load zodan procedures on n2")

    add_node_sql = (
        f"CALL spock.add_node("
        f"'{src_node}', '{src_dsn}', '{new_node}', '{new_dsn}', true);"
    )
    rc, out = container.exec_run(
        ["bash", "-c",
         f'{pgbin}/psql -h 127.0.0.1 -p {n2_port} -U {pguser} -d postgres '
         f'-c "{add_node_sql}" 2>&1'],
        user="root"
    )
    output_str = out.decode()
    print(output_str)
    assert rc == 0, f"spock.add_node failed: {output_str}"
    assert "Success rate: %100" in output_str, \
        f"Expected 'Success rate: %100' in output:\n{output_str}"

    time.sleep(5)
    print(f"Cross-wiring complete: {src_node} <-> {new_node}")

    # Enable auto-DDL replication on the directly-managed nodes.
    # n1 is standalone and n2 is the Patroni leader, so each gets it via
    # ALTER SYSTEM here. n3 (the Patroni standby) is NOT set here: it inherits
    # these from the cluster-wide DCS parameters block in n2.yml, so it comes up
    # with them on and keeps them on after a failover/promotion.
    # ALTER SYSTEM must be issued in separate psql -c calls — it cannot run
    # inside a multi-statement batch sent via a single -c invocation.
    ddl_statements = [
        "ALTER SYSTEM SET spock.enable_ddl_replication=on",
        "ALTER SYSTEM SET spock.include_ddl_repset=on",
        "ALTER SYSTEM SET spock.allow_ddl_from_functions=on",
        "SELECT pg_reload_conf()",
    ]
    for node_name, port in [("n1", n1_port), ("n2", n2_port)]:
        for sql in ddl_statements:
            _exec(container,
                  f'{pgbin}/psql -h 127.0.0.1 -p {port} -U {pguser} -d postgres '
                  f'-c "{sql}" 2>&1',
                  msg=f"{sql} on {node_name}")
        print(f"Auto-DDL replication enabled on {node_name}")


# ============================================================================
# STEP 14 – Create table on n1, verify replication to n2
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_create_table_n1_verify_n2(container_name, container_type):
    """Step 14: Create 'test' table on n1, insert rows, verify replication to n2"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    create_table_sql = (
        "CREATE TABLE IF NOT EXISTS test ("
        "id SERIAL PRIMARY KEY, data TEXT, ts TIMESTAMP DEFAULT NOW());"
    )

    # n1: enable DDL replication in this session, create the table, add it to the
    # default repset. Setting spock.enable_ddl_replication at the session level (in
    # addition to the ALTER SYSTEM done during cross-wiring) guarantees the CREATE
    # TABLE is captured for replication regardless of reload timing.
    n1_setup_sql = (
        "SET spock.enable_ddl_replication = on;\n"
        "SET spock.include_ddl_repset = on;\n"
        "SET spock.allow_ddl_from_functions = on;\n"
        f"{create_table_sql}\n"
        "SELECT spock.repset_add_table('default', 'test');\n"
    )

    sql_file = "/tmp/create_test_table.sql"
    _exec(container,
          f"cat > {sql_file} << 'EOF'\n{n1_setup_sql}\nEOF",
          msg="Write create_test_table.sql")

    print(f"\nCreating 'test' table on n1 (port {n1_port})")
    rc, out = container.exec_run(
        ["bash", "-c", f"psql -h localhost -p {n1_port} -U {pguser} -d postgres -f {sql_file} 2>&1"],
        user="root"
    )
    assert rc == 0, f"Failed to setup test table on n1: {out.decode()}"
    print(out.decode())

    # Ensure the table schema also exists on n2. Spock replicates row DATA for
    # repset tables, but the subscriber must already have the table (DDL
    # replication of the CREATE can lag or be gated by the subscribed repsets).
    # Creating it explicitly (IF NOT EXISTS — a no-op if DDL already replicated it)
    # makes n1 -> n2 DML replication deterministic.
    print(f"Ensuring 'test' table exists on n2 (port {n2_port})")
    rc, out = container.exec_run(
        ["bash", "-c",
         f'psql -h localhost -p {n2_port} -U {pguser} -d postgres -c "{create_table_sql}" 2>&1'],
        user="root"
    )
    assert rc == 0, f"Failed to ensure test table on n2: {out.decode()}"

    print(f"Inserting 3 rows on n1 (port {n1_port})")
    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n1_port} -U {pguser} -d postgres "
         f"-c \"INSERT INTO test (data) VALUES ('from_n1_row1'),('from_n1_row2'),('from_n1_row3');\" 2>&1"],
        user="root"
    )
    assert rc == 0, f"Failed to insert rows on n1: {out.decode()}"
    print(out.decode())

    print("Waiting 10s for replication to n2...")
    time.sleep(10)

    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n2_port} -U {pguser} -d postgres "
         f"-t -c 'SELECT COUNT(*) FROM test;' 2>&1"],
        user="root"
    )
    output = out.decode()
    print(f"Count on n2: {output}")
    assert rc == 0, f"Query failed on n2: {output}"
    assert int(output.strip()) == 3, f"Expected 3 rows on n2 after replication, got:\n{output}"
    print("'test' table replicated from n1 to n2 successfully")


# ============================================================================
# STEP 15 – Insert from n2, verify on n1 and n3
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_insert_from_n2_verify_n1_and_n3(container_name, container_type):
    """Step 15: Insert into 'test' from n2; verify replication to n1 (Spock) and n3 (physical)"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    print(f"\nInserting rows into 'test' from n2 (port {n2_port})")
    # Advance the sequence past rows replicated from n1 to avoid primary-key conflicts.
    # Spock replicates the actual id values (1,2,3) but does not advance n2's sequence.
    _exec(container,
          f"psql -h localhost -p {n2_port} -U {pguser} -d postgres "
          f"-c \"SELECT setval('test_id_seq', (SELECT MAX(id) FROM test));\" 2>&1",
          msg="Advance test_id_seq on n2 past replicated rows")
    _exec(container,
          f"psql -h localhost -p {n2_port} -U {pguser} -d postgres "
          f"-c \"INSERT INTO test (data) VALUES ('from_n2_row1'), ('from_n2_row2');\" 2>&1",
          msg="Insert into test on n2")

    print("Waiting 10s for replication to n1 and n3...")
    time.sleep(10)

    # n1: Spock logical replication — total = 3 from n1 + 2 from n2 = 5
    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n1_port} -U {pguser} -d postgres "
         f"-t -c 'SELECT COUNT(*) FROM test;' 2>&1"],
        user="root"
    )
    n1_output = out.decode()
    print(f"Count on n1: {n1_output}")
    assert rc == 0, f"Query on n1 failed: {n1_output}"
    assert int(n1_output.strip()) == 5, f"Expected 5 rows on n1, got:\n{n1_output}"

    # n3: physical streaming replica of n2 — same rows as n2
    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n3_port} -U {pguser} -d postgres "
         f"-t -c 'SELECT COUNT(*) FROM test;' 2>&1"],
        user="root"
    )
    n3_output = out.decode()
    print(f"Count on n3: {n3_output}")
    assert rc == 0, f"Query on n3 failed: {n3_output}"
    assert int(n3_output.strip()) == 5, f"Expected 5 rows on n3, got:\n{n3_output}"

    print("Insert from n2 replicated to n1 (Spock) and n3 (physical streaming) successfully")


# ============================================================================
# STEP 16 – n3 refuses writes (read-only standby)
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_readonly_n3_refuses_insert(container_name, container_type):
    """Step 16: Confirm n3 is read-only and rejects INSERT"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    # First confirm n3 is actually a read-only standby. If a port collision or an
    # unexpected promotion left a *primary* answering on n3_port, the INSERT below
    # would succeed and the failure would read as a spock/read-only bug rather than
    # the real cause. pg_is_in_recovery() makes the diagnosis unambiguous.
    print(f"\nChecking n3 (port {n3_port}) is in recovery (read-only standby)")
    rc_rec, out_rec = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n3_port} -U {pguser} -d postgres "
         f"-tAc 'SELECT pg_is_in_recovery();' 2>&1"],
        user="root"
    )
    recovery = out_rec.decode().strip()
    print(f"n3 pg_is_in_recovery: {recovery!r} (rc={rc_rec})")
    assert rc_rec == 0 and recovery == "t", (
        f"n3 (port {n3_port}) is not a read-only standby (pg_is_in_recovery={recovery!r}, "
        f"rc={rc_rec}). A primary is answering on n3's port — check for a port collision "
        f"(n2_port={n2_port} vs n3_port={n3_port}) or an unexpected promotion/failover."
    )

    print(f"\nAttempting INSERT on n3 (port {n3_port}) — should be refused")
    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n3_port} -U {pguser} -d postgres "
         f"-c \"INSERT INTO test (data) VALUES ('should_fail');\" 2>&1"],
        user="root"
    )
    output = out.decode()
    print(f"n3 response: {output}")

    assert rc != 0, \
        f"n3 should have refused the INSERT (read-only standby), but got rc={rc}:\n{output}"
    print("n3 correctly refused the INSERT (read-only standby confirmed)")


# ============================================================================
# STEP 17 – Promote n3 to leader via Patroni switchover
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_promote_n3_to_leader(container_name, container_type):
    """Step 17: Promote n3 as new Patroni leader via switchover from n2"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    # Patroni copies the spock logical slot onto the n3 standby only on its
    # periodic HA loop, and only while n3 is still a replica — once n3 is the
    # leader that sync stops. The manual procedure "wins" this race by accident
    # (the human spends time answering the switchover prompts, giving Patroni's
    # loop time to sync the slot). Automation answers instantly, so we must
    # explicitly wait for the slot to appear on the n3 standby BEFORE switching
    # over; otherwise n3 gets promoted without the spk_% slot.
    print(f"\nWaiting for spock slot to sync to the n3 standby (port {n3_port}) before switchover")
    slot_synced = False
    for attempt in range(18):  # up to ~90s
        rc, out = container.exec_run(
            ["bash", "-c",
             f"psql -h localhost -p {n3_port} -U {pguser} -d postgres "
             f"-t -c \"SELECT slot_name FROM pg_replication_slots WHERE slot_name LIKE 'spk_%';\" 2>&1"],
            user="root"
        )
        if rc == 0 and "spk_" in out.decode():
            slot_synced = True
            print(f"   spock slot present on n3 standby: {out.decode().strip()}")
            break
        print(f"   attempt {attempt + 1}: spock slot not synced to n3 yet")
        time.sleep(5)
    if not slot_synced:
        print("   ⚠️  spock slot not observed on n3 standby before switchover — "
              "proceeding anyway (post-switchover check will catch it)")

    print(f"\nInitiating Patroni switchover: n2 -> n3")

    # Drive the switchover from /tmp using the candidate's config (n3.yml) and
    # answer the interactive prompts via stdin (rather than --force), mirroring
    # the working manual procedure.
    #
    # Prompt sequence answered below (printf lines):
    #   Primary [n2]:                        -> n2
    #   Candidate ['n3'] []:                 -> n3
    #   When should the switchover ... [now]: -> (empty = now)
    #   Are you sure you want to switchover? [y/N]: -> y
    switchover_cmd = (
        f"cd /tmp && printf 'n2\\nn3\\n\\ny\\n' | "
        f"patronictl -c /etc/patroni/n3.yml switchover {patroni_scope} 2>&1"
    )
    rc, out = container.exec_run(["bash", "-c", switchover_cmd], user="root")
    output = out.decode()
    print(f"Switchover output:\n{output}")

    # if rc != 0 and "switchover" not in output.lower() and "failover" not in output.lower():
    #     # Failover prompts only for the candidate then confirmation.
    #     failover_cmd = (
    #         f"cd /tmp && printf 'n3\\ny\\n' | "
    #         f"patronictl -c /etc/patroni/n3.yml failover {patroni_scope} 2>&1"
    #     )
    #     rc, out = container.exec_run(["bash", "-c", failover_cmd], user="root")
    #     output = out.decode()
    #     print(f"Failover output:\n{output}")

    print("Waiting 20s for switchover to complete...")
    time.sleep(20)

    rc, out = container.exec_run(
        ["bash", "-c", "patronictl -c /etc/patroni/n3.yml list 2>&1"],
        user="root"
    )
    list_output = out.decode()
    print(f"Cluster after switchover:\n{list_output}")

    assert rc == 0, f"patronictl list failed: {list_output}"
    assert "n3" in list_output and "Leader" in list_output, \
        f"n3 should be Leader after switchover:\n{list_output}"

    print("n3 is now the Patroni leader — failover successful")


# ============================================================================
# STEP 17a – Verify the Spock replication slot exists on the new leader (n3)
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_verify_spock_slot_on_new_leader(container_name, container_type):
    """Step 17a: After promotion, the spock logical replication slot (spk_%) must
    exist on the new leader n3. It may be inactive (active = f) until n1's
    subscription is re-pointed to n3 in the next step; we only require presence."""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    slot_query = (
        "SELECT slot_name, active FROM pg_replication_slots "
        "WHERE slot_name LIKE 'spk_%';"
    )

    print(f"\nChecking for spock replication slot(s) on new leader n3 (port {n3_port})")
    output = ""
    slot_found = False
    for attempt in range(12):  # up to ~60s for Patroni to sync the slot to n3
        time.sleep(5)
        rc, out = container.exec_run(
            ["bash", "-c",
             f"psql -h localhost -p {n3_port} -U {pguser} -d postgres "
             f"-c \"{slot_query}\" 2>&1"],
            user="root"
        )
        output = out.decode()
        if rc == 0 and "spk_" in output:
            slot_found = True
            break
        print(f"   attempt {attempt + 1}: no spk_ slot yet")

    print(f"\npg_replication_slots (spk_%) on n3:\n{output}")
    assert slot_found, \
        f"Expected a 'spk_%' replication slot on the new leader n3:\n{output}"
    print("Spock replication slot present on new leader n3")


# ============================================================================
# STEP 17b – Redirect n1's Spock subscription to n3 (new Patroni leader)
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_update_spock_subscription_after_failover(container_name, container_type):
    """Step 17b: Redirect n1's sub_n2_n1 subscription to n3's port, then verify replication."""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    sub_name   = "sub_n2_n1"
    iface_name = f"n2_at_{n3_port}"
    new_dsn    = f"host=localhost port={n3_port} dbname=postgres user={pguser} password={pg_password}"

    def psql_n1(sql, msg):
        _exec(container,
              f'psql -h localhost -p {n1_port} -U {pguser} -d postgres -c "{sql}" 2>&1',
              msg=msg)

    # 1. Disable subscription while we update the interface. immediate := true
    #    stops the apply worker right away so the interface change is clean.
    psql_n1(f"SELECT spock.sub_disable('{sub_name}', true)", f"Disable {sub_name}")

    # 2. Add a new interface pointing to n3's port
    psql_n1(
        f"SELECT spock.node_add_interface('n2', '{iface_name}', '{new_dsn}')",
        f"Add interface {iface_name} for n2 node"
    )

    # 3. Switch the subscription to the new interface
    psql_n1(
        f"SELECT spock.sub_alter_interface('{sub_name}', '{iface_name}')",
        f"Switch {sub_name} to {iface_name}"
    )

    # 4. Re-enable. immediate := true restarts the apply worker now; without it
    #    sub_enable defers until the next worker cycle and the subscription stays
    #    'down' rather than transitioning to 'replicating'.
    psql_n1(f"SELECT spock.sub_enable('{sub_name}', true)", f"Re-enable {sub_name}")

    # 5. Poll sub_show_status() until the subscription reports 'replicating'.
    #    The apply worker needs a few seconds to reconnect to the promoted n3.
    print("Waiting for subscription to reach 'replicating'...")
    output = ""
    replicating = False
    for attempt in range(12):  # up to ~60s
        time.sleep(5)
        rc, out = container.exec_run(
            ["bash", "-c",
             f"psql -h localhost -p {n1_port} -U {pguser} -d postgres "
             f"-c \"SELECT * FROM spock.sub_show_status();\" 2>&1"],
            user="root"
        )
        output = out.decode()
        if rc == 0 and "replicating" in output.lower():
            replicating = True
            break
        print(f"   attempt {attempt + 1}: not replicating yet")

    print(f"\nspock.sub_show_status() on n1:\n{output}")
    assert replicating, \
        f"Expected 'replicating' in sub_show_status() on n1 after redirect:\n{output}"
    print(f"Subscription {sub_name} redirected to n3 (port {n3_port}) and replicating")


# ============================================================================
# STEP 18 – Verify n3 accepts writes after promotion and replicates to n1
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_n3_accepts_writes_after_promotion(container_name, container_type):
    """Step 18: Verify n3 accepts writes as new Patroni leader and replication flows back to n1"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n1_port} -U {pguser} -d postgres "
         f"-t -c 'SELECT COUNT(*) FROM test;' 2>&1"],
        user="root"
    )
    assert rc == 0, f"Pre-insert count on n1 failed: {out.decode()}"
    n1_count_before = int(out.decode().strip())

    print(f"\nInserting into 'test' from n3 (port {n3_port}) after promotion")
    _exec(container,
          f"psql -h localhost -p {n3_port} -U {pguser} -d postgres "
          f"-c \"INSERT INTO test (data) VALUES ('from_n3_after_promotion');\" 2>&1",
          msg="Insert into test on n3 after promotion")

    print("Waiting 10s for Spock replication back to n1...")
    time.sleep(10)

    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n1_port} -U {pguser} -d postgres "
         f"-t -c 'SELECT COUNT(*) FROM test;' 2>&1"],
        user="root"
    )
    assert rc == 0, f"Post-insert count on n1 failed: {out.decode()}"
    n1_count_after = int(out.decode().strip())

    assert n1_count_after == n1_count_before + 1, (
        f"Expected n1 row count to increase by 1 after n3 insert "
        f"(was {n1_count_before}, got {n1_count_after}) — Spock replication may be broken"
    )
    print(f"n3 insert replicated to n1 via Spock (n1 count: {n1_count_before} -> {n1_count_after})")


@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_spock_load_test(container_name, container_type):
    """Step 19: Run Spock Northwind load test against n1 and n3 (promoted leader), then verify cluster health"""
    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pguser = config["pguser"]

    load_duration   = int(os.getenv("SPOCK_LOAD_TEST_DURATION",    "30"))
    load_interval   = int(os.getenv("SPOCK_LOAD_TEST_INTERVAL_US", "1000"))

    project_root        = Path(__file__).parent.parent
    northwind_sql_path  = project_root / "utillities" / "northwind.sql"
    load_test_py_path   = project_root / "utillities" / "spock utils" / "spock_load_test.py"

    if not northwind_sql_path.exists():
        pytest.skip(f"northwind.sql not found at {northwind_sql_path}")
    if not load_test_py_path.exists():
        pytest.skip(f"spock_load_test.py not found at {load_test_py_path}")

    # ── Ensure psycopg2 is available ──
    print(f"\n--- Ensuring psycopg2 is available in {container_name} ---")
    container.exec_run(
        ["bash", "-c",
         "pip3 install psycopg2-binary --quiet 2>&1 || pip install psycopg2-binary --quiet 2>&1"],
        user="root"
    )

    # ── Load Northwind schema + data on n1 ──
    print(f"\n--- Loading Northwind schema on n1 (port {n1_port}) ---")
    _copy_file_to_container(container, northwind_sql_path, "/tmp/northwind.sql",
                            msg="Copy northwind.sql to container")

    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n1_port} -U {pguser} -d postgres -f /tmp/northwind.sql 2>&1"],
        user="root"
    )
    out_str = out.decode()
    if rc != 0 and "already exists" not in out_str.lower():
        pytest.fail(f"Failed to load Northwind on n1:\n{out_str}")
    print(f"✅ Northwind loaded on n1")

    # ── Add all public tables to the default Spock replication set on n1 ──
    print(f"\n--- Adding Northwind tables to Spock default replication set ---")
    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n1_port} -U {pguser} -d postgres "
         f"-c \"SELECT spock.repset_add_all_tables('default', ARRAY['public']);\" 2>&1"],
        user="root"
    )
    repset_out = out.decode()
    if rc != 0:
        print(f"⚠️  repset_add_all_tables warning (may already be added): {repset_out.strip()}")
    else:
        print(f"✅ All public tables added to default replication set")

    # ── Provision Northwind schema on n3 so Spock can replicate rows into it ──
    print(f"\n--- Provisioning Northwind schema on n3 (port {n3_port}) ---")
    rc, out = container.exec_run(
        ["bash", "-c",
         f"psql -h localhost -p {n3_port} -U {pguser} -d postgres -f /tmp/northwind.sql 2>&1"],
        user="root"
    )
    out_str = out.decode()
    if rc != 0 and "already exists" not in out_str.lower() and "duplicate key" not in out_str.lower():
        print(f"⚠️  Warning provisioning Northwind on n3: {out_str[:300]}")
    else:
        print(f"✅ Northwind schema ready on n3")

    # ── Wait for initial replication sync ──
    print(f"\n⏳ Waiting 10 seconds for Spock replication to sync initial Northwind data...")
    time.sleep(10)

    # ── Copy spock_load_test.py to the container ──
    print(f"\n--- Copying spock_load_test.py to container ---")
    _copy_file_to_container(container, load_test_py_path, "/tmp/spock_load_test.py",
                            msg="Copy spock_load_test.py to container")
    print(f"✅ spock_load_test.py copied to /tmp/spock_load_test.py")

    # ── Non-interactive runner: reads config from env vars, calls module functions directly ──
    runner = (
        "import sys, time, os\n"
        "sys.path.insert(0, '/tmp')\n"
        "from spock_load_test import run_node, check_cluster_health, print_load_report\n"
        "from concurrent.futures import ThreadPoolExecutor, as_completed\n"
        "\n"
        "n1_port     = int(os.environ['LT_N1_PORT'])\n"
        "n3_port     = int(os.environ['LT_N3_PORT'])\n"
        "pguser      = os.environ['LT_PGUSER']\n"
        "pgpass      = os.environ['LT_PGPASS']\n"
        "duration    = int(os.environ['LT_DURATION'])\n"
        "interval_us = int(os.environ['LT_INTERVAL_US'])\n"
        "\n"
        "nodes = {\n"
        "    'n1': {'host': 'localhost', 'port': n1_port, 'database': 'postgres', 'user': pguser, 'password': pgpass},\n"
        "    'n3': {'host': 'localhost', 'port': n3_port, 'database': 'postgres', 'user': pguser, 'password': pgpass},\n"
        "}\n"
        "\n"
        "print('Running load test: n1=INSERT n3=UPDATE for {}s ...'.format(duration))\n"
        "all_stats = []\n"
        "with ThreadPoolExecutor(max_workers=2) as ex:\n"
        "    futures = {\n"
        "        ex.submit(run_node, 'n1', nodes['n1'], 'insert', duration, interval_us): 'n1',\n"
        "        ex.submit(run_node, 'n3', nodes['n3'], 'update', duration, interval_us): 'n3',\n"
        "    }\n"
        "    for f in as_completed(futures):\n"
        "        r = f.result()\n"
        "        if r:\n"
        "            all_stats.append(r)\n"
        "\n"
        "if all_stats:\n"
        "    print_load_report(all_stats)\n"
        "    total_fail = sum(s.summary()['failure'] for s in all_stats)\n"
        "    total_ops  = sum(s.summary()['total']   for s in all_stats)\n"
        "    fail_pct   = (total_fail / total_ops * 100) if total_ops > 0 else 0\n"
        "    print('LOAD_RESULT ops={} failures={}'.format(total_ops, total_fail))\n"
        "    print('FAIL_PCT={:.2f}'.format(fail_pct))\n"
        "\n"
        "print('Waiting 15s for replication to settle...')\n"
        "time.sleep(15)\n"
        "\n"
        "health = check_cluster_health(nodes)\n"
        "consistent = health.get('all_consistent', False)\n"
        "print('HEALTH_CONSISTENT={}'.format(consistent))\n"
        "print('COUNT_MISMATCHES={}'.format(health.get('count_mismatches', 0)))\n"
        "print('CHECKSUM_DIVERGENCES={}'.format(health.get('checksum_divergences', 0)))\n"
        "sys.exit(0 if consistent else 1)\n"
    )

    _exec(container,
          f"cat > /tmp/lt_runner.py << 'RNEOF'\n{runner}\nRNEOF",
          msg="Copy load test runner to container")

    # ── Execute the load test ──
    print(f"\n--- Executing Spock load test (duration={load_duration}s, interval={load_interval}µs) ---")
    print(f"   n1 (port {n1_port}): INSERT into Northwind tables")
    print(f"   n3 (port {n3_port}): UPDATE Northwind tables")

    env_prefix = (
        f"LT_N1_PORT={n1_port} LT_N3_PORT={n3_port} "
        f"LT_PGUSER={pguser} LT_PGPASS={pg_password} "
        f"LT_DURATION={load_duration} LT_INTERVAL_US={load_interval}"
    )
    rc, output = container.exec_run(
        ["bash", "-c", f"{env_prefix} python3 /tmp/lt_runner.py 2>&1"],
        user="root"
    )
    out = output.decode()
    print(out)

    assert rc == 0, f"Spock load test runner exited with code {rc}:\n{out}"
    assert "HEALTH_CONSISTENT=True" in out, (
        f"Cluster health check failed after load test — nodes are inconsistent:\n{out}"
    )
    print(f"\n✅ Spock load test passed — cluster is consistent after {load_duration}s of load")


# ============================================================================
# CLEANUP
# ============================================================================

@pytest.mark.parametrize("container_name,container_type", all_containers)
def test_cleanup(container_name, container_type):
    """Cleanup: Stop Patroni processes and PostgreSQL nodes"""
    if os.getenv("SKIP_CLEANUP", "false").lower() == "true":
        pytest.skip("SKIP_CLEANUP=true")

    container_name = container_name.strip()
    if not container_name:
        pytest.skip("Invalid container")

    container = _get_container(container_name)
    assert container.status == "running"

    config = get_container_config(container_type)
    pgbin  = config["pgbin"]
    pguser = config["pguser"]

    # Cleanup ORDER matters:
    #   1. Kill Patroni first  — else it respawns Postgres AND rewrites the etcd
    #      DCS keys that reset_patroni.sh is about to clear.
    #   2. Run reset_patroni.sh — REQUIRED: it clears the etcd DCS state for the
    #      Patroni scope; effective only now that Patroni is dead and while etcd
    #      is still up (etcd is stopped in step 4).
    #   3. Stop Postgres with the platform-correct pgbin.
    #   4. Stop etcd.
    #
    # We do NOT depend on pkill/pgrep being installed — the helper below uses a
    # /proc scan needing only coreutils, retries, and verifies, so a silent
    # "pkill missing/missed" becomes a deterministic teardown.
    kill_helper = r"""
kill_by_pattern() {
  # NOTE: deliberately NOT using `pkill -f "$pat"` — that would also match this
  # cleanup shell's own `bash -c <script>` command line (which contains the
  # pattern text) and SIGKILL the teardown mid-run. The /proc scan below skips
  # our own shell ($self) and its parent ($ppid), so it is self-safe.
  pat="$1"
  self=$$
  ppid=$(awk '{print $4}' /proc/$self/stat 2>/dev/null)
  for d in /proc/[0-9]*; do
    pid=${d##*/}
    [ "$pid" = "$self" ] && continue
    [ "$pid" = "$ppid" ] && continue
    cmd=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
    case "$cmd" in
      *"$pat"*) kill -9 "$pid" 2>/dev/null || true ;;
    esac
  done
}
count_by_pattern() {
  pat="$1"; n=0
  for d in /proc/[0-9]*; do
    cmd=$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null) || continue
    case "$cmd" in *"$pat"*) n=$((n+1)) ;; esac
  done
  echo "$n"
}
"""

    # Step 1: Kill Patroni FIRST — otherwise it keeps supervising/respawning the
    #         Postgres it manages (n2/n3) AND rewrites the etcd DCS keys that
    #         Step 2 clears. Retry until no 'bin/patroni' process remains (matches
    #         both the `sudo … exec /usr/bin/patroni` wrapper and the python
    #         patroni process).
    patroni_kill = kill_helper + r"""
for i in 1 2 3 4 5; do
  kill_by_pattern 'bin/patroni'
  sleep 2
  [ "$(count_by_pattern 'bin/patroni')" = "0" ] && break
done
echo "patroni_remaining=$(count_by_pattern 'bin/patroni')"
"""
    _, out = container.exec_run(["bash", "-c", patroni_kill], user="root")
    print(f"Patroni teardown: {out.decode().strip()}")

    # Step 2: run reset_patroni.sh — REQUIRED. Its key job is clearing the etcd
    # DCS state for the Patroni scope (etcdctl del --prefix /service/<scope>/).
    # It runs here — after Patroni is dead (Step 1) so the cleared keys are not
    # immediately repopulated, and before etcd is stopped (Step 4) so etcdctl can
    # still reach it. It also best-effort stops Postgres via a hardcoded
    # /usr/pgsql-18 pg_ctl path, so Step 3 re-stops Postgres with the right pgbin.
    reset_script = (Path(__file__).parent.parent / "utillities" / "reset_patroni.sh").resolve()
    if reset_script.exists():
        with reset_script.open('r') as f:
            script_content = f.read()
        container_script_path = "/tmp/reset_patroni.sh"
        exit_code, output = container.exec_run(
            ["bash", "-c", f"cat > {container_script_path} << 'RESETEOF'\n{script_content}\nRESETEOF"],
            user="root"
        )
        if exit_code == 0:
            container.exec_run(["bash", "-c", f"chmod +x {container_script_path}"], user="root")
            rc, out = container.exec_run(["bash", container_script_path], user="root")
            print(f"reset_patroni.sh output:\n{out.decode()}")
            if rc != 0:
                print(f"WARNING: reset_patroni.sh exited {rc} — continuing cleanup")
        else:
            print(f"WARNING: failed to copy reset_patroni.sh — continuing cleanup")
    else:
        print(f"WARNING: reset_patroni.sh not found at {reset_script} — skipping")

    # Step 3: Stop every node's Postgres with the platform-correct pgbin, then
    #         force-kill any postmaster still bound to a /tmp/n* data dir.
    for node_name, node_port in [("n1", n1_port), ("n2", n2_port), ("n3", n3_port)]:
        node_pgdata = f"/tmp/{node_name}"
        container.exec_run(
            ["bash", "-c",
             f"[ -d {node_pgdata} ] && {pgbin}/pg_ctl -D {node_pgdata} -m immediate stop 2>/dev/null; true"],
            user="root"
        )
    postgres_kill = kill_helper + r"""
for i in 1 2 3; do
  kill_by_pattern 'postgres -D /tmp/n'
  sleep 2
  [ "$(count_by_pattern 'postgres -D /tmp/n')" = "0" ] && break
done
echo "postgres_remaining=$(count_by_pattern 'postgres -D /tmp/n')"
"""
    _, out = container.exec_run(["bash", "-c", postgres_kill], user="root")
    print(f"Postgres teardown: {out.decode().strip()}")

    # Step 4: Stop etcd — cover BOTH the systemd unit and a standalone
    #         (`nohup /usr/bin/etcd …`) launch. 'bin/etcd ' (trailing space)
    #         matches the binary while sparing etcdctl.
    etcd_kill = kill_helper + r"""
systemctl stop etcd 2>/dev/null || true
systemctl disable etcd 2>/dev/null || true
systemctl reset-failed etcd 2>/dev/null || true
for i in 1 2 3; do
  command -v pkill >/dev/null 2>&1 && pkill -9 -x etcd 2>/dev/null || true
  kill_by_pattern 'bin/etcd '
  sleep 2
  [ "$(count_by_pattern 'bin/etcd ')" = "0" ] && break
done
echo "etcd_remaining=$(count_by_pattern 'bin/etcd ')"
"""
    _, out = container.exec_run(["bash", "-c", etcd_kill], user="root")
    print(f"etcd teardown: {out.decode().strip()}")

    # Step 5: verify nothing survived; surface a clear warning if it did.
    verify = kill_helper + r"""
echo "patroni=$(count_by_pattern 'bin/patroni') postgres=$(count_by_pattern 'postgres -D /tmp/n') etcd=$(count_by_pattern 'bin/etcd ')"
"""
    _, out = container.exec_run(["bash", "-c", verify], user="root")
    survivors = out.decode().strip()
    print(f"Post-teardown process check: {survivors}")
    if any(f"{name}=0" not in survivors for name in ("patroni", "postgres", "etcd")):
        print(f"WARNING: some processes survived cleanup on {container_name}: {survivors}")

    # Step 6: remove all files and directories under /tmp/
    # This covers PG data dirs (n1/n2/n3), Patroni logs, pgpass files,
    # copied scripts (zodan, reset_patroni, northwind, spock_load_test, etc.)
    rc, out = container.exec_run(
        ["bash", "-c", "find /tmp -mindepth 1 -exec rm -rf {} + 2>/dev/null; echo 'tmp cleaned'"],
        user="root"
    )
    print(f"/tmp cleanup: {out.decode().strip()}")

    # Step 7: remove all pgedge-* packages
    rc, out = container.exec_run(
        ["bash", "-c",
         "if command -v dnf &>/dev/null; then "
         "  dnf remove -y 'pgedge-*' 2>&1 || true; "
         "elif command -v yum &>/dev/null; then "
         "  yum remove -y 'pgedge-*' 2>&1 || true; "
         "elif command -v apt-get &>/dev/null; then "
         "  apt-get remove -y 'pgedge-*' 2>&1 || true; "
         "fi"],
        user="root"
    )
    print(f"Package removal output:\n{out.decode()}")

    print("Cleanup completed")