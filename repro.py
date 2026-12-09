#!/usr/bin/env python3
"""Minimal LazyFS crash-recovery reproducer for OrioleDB."""

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PG_BIN = Path(os.environ.get("PG_BIN", "/opt/pgsql/bin"))
LAZYFS_BIN = Path(os.environ.get("LAZYFS_BIN", "/opt/lazyfs/lazyfs/build/lazyfs"))


def wait_until(desc: str, predicate, timeout: float = 20.0, step: float = 0.05) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(step)
    raise TimeoutError(f"Timed out waiting for: {desc}")


def read_from(path: Path, offset: int = 0) -> str:
    if not path.exists():
        return ""
    with path.open("rb") as f:
        f.seek(offset)
        return f.read().decode("utf-8", errors="replace")


def fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDWR if path.is_file() else os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def psql(work: Path, sql: str) -> subprocess.CompletedProcess[str]:
    cmd = [str(PG_BIN / "psql"), "-h", str(work), "-d", "postgres", "-XAt", "-v", "ON_ERROR_STOP=1", "-c", sql]
    return subprocess.run(cmd, text=True, capture_output=True, timeout=15)


def start_pg(pgdata: Path, work: Path, pg_log: Path) -> subprocess.Popen[bytes]:
    with pg_log.open("ab") as f:
        proc = subprocess.Popen([str(PG_BIN / "postgres"), "-D", str(pgdata)], stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
    wait_pg_ready(work, proc)
    return proc


def wait_pg_ready(work: Path, proc: subprocess.Popen[bytes]) -> None:
    def ready() -> bool:
        if proc.poll() is not None:
            raise RuntimeError(f"postmaster exited unexpectedly (rc={proc.returncode})")
        res = psql(work, "SELECT 1;")
        return res.returncode == 0 and res.stdout.strip() == "1"

    wait_until("PostgreSQL SELECT 1", ready, timeout=30.0, step=0.1)


def kill_pg(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=15)

    def group_dead() -> bool:
        res = subprocess.run(["ps", "-o", "stat=", "-g", str(proc.pid)], text=True, capture_output=True)
        return not any(s.strip() and not s.strip().startswith("Z") for s in res.stdout.splitlines())

    wait_until(f"pgid {proc.pid} exit", group_dead, timeout=15.0)


def mount_lazyfs(pgdata: Path, backing: Path, conf: Path, fifo: Path, log_path: Path) -> subprocess.Popen[bytes]:
    # LazyFS 0.3.0 rejects --config-path containing "-o" (case-insensitive).
    assert "-o" not in str(conf).lower(), f"config path must not contain '-o': {conf}"
    conf.write_text(
        f'[faults]\nfifo_path = "{fifo}"\n'
        f'[cache]\napply_eviction = false\n'
        f'[cache.simple]\ncustom_size = "0.25gb"\nblocks_per_page = 1\n'
        f'[filesystem]\nlog_all_operations = false\nlogfile = "{log_path}"\n'
    )
    cmd = [str(LAZYFS_BIN), str(pgdata), "--config-path", str(conf), "-o", "modules=subdir", "-o", f"subdir={backing}", "-f"]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

    def ready() -> bool:
        if proc.poll() is not None:
            err = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            raise RuntimeError(f"LazyFS exited early (rc={proc.returncode}): {err}")
        mnt = subprocess.run(["findmnt", "-n", "-o", "FSTYPE", "-M", str(pgdata)], text=True, capture_output=True)
        return mnt.stdout.strip() == "fuse.lazyfs" and fifo.exists() and "waiting for fault commands..." in read_from(log_path)

    wait_until("LazyFS mount", ready, timeout=20.0)
    return proc


def file_size(path: Path) -> str:
    return f"{path.stat().st_size}B" if path.exists() else "missing"


def main() -> int:
    if os.geteuid() == 0:
        fuse = Path("/dev/fuse")
        if fuse.exists():
            fuse.chmod(0o666)
        os.execvp(
            "setpriv",
            [
                "setpriv",
                "--reuid=postgres",
                "--regid=postgres",
                "--clear-groups",
                "--inh-caps=+sys_admin",
                "--ambient-caps=+sys_admin",
                sys.executable,
                *sys.argv,
            ],
        )

    ap = argparse.ArgumentParser(description="Reproduce OrioleDB crash-recovery issue with LazyFS.")
    ap.add_argument("--engine", choices=("orioledb", "heap"), default="orioledb")
    ap.add_argument("--log-dir", type=Path, default=None)
    args = ap.parse_args()

    work = Path(tempfile.mkdtemp(prefix="oriole_lazyfs_"))
    pgdata, backing = work / "pgdata", work / "backing"
    pgdata.mkdir()
    backing.mkdir()
    fifo, lazyfs_log, pg_log = work / "faults.fifo", work / "lazyfs.log", work / "postgresql.log"

    lazyfs_proc = pg_proc = None
    try:
        lazyfs_proc = mount_lazyfs(pgdata, backing, work / "lazyfs.toml", fifo, lazyfs_log)
        subprocess.run([str(PG_BIN / "initdb"), "-D", str(pgdata), "--locale=C", "--encoding=UTF8"], check=True, stdout=subprocess.DEVNULL)

        conf = [f"listen_addresses = ''", f"unix_socket_directories = '{work}'", "log_min_messages = debug1"]
        if args.engine == "orioledb":
            conf += ["shared_preload_libraries = 'orioledb'", "default_table_access_method = 'orioledb'"]
        with (pgdata / "postgresql.conf").open("a") as f:
            f.write("\n" + "\n".join(conf) + "\n")
        for p in (pgdata / "postgresql.conf", pgdata / "pg_hba.conf", pgdata):
            fsync_path(p)

        pg_proc = start_pg(pgdata, work, pg_log)
        setup = (
            ("CREATE EXTENSION orioledb;\n" if args.engine == "orioledb" else "")
            + f"CREATE TABLE t (id int PRIMARY KEY, val text) USING {'orioledb' if args.engine == 'orioledb' else 'heap'};\n"
            + "INSERT INTO t VALUES (1, 'a');\nCHECKPOINT;\n"
        )
        res = psql(work, setup)
        if res.returncode != 0:
            raise RuntimeError(f"Setup failed:\n{res.stderr}")

        sys_data, sys_map = pgdata / "orioledb_data/1/2", pgdata / "orioledb_data/1/2-1.map"
        if args.engine == "orioledb":
            print(f"[before clear-cache] 1/2={file_size(sys_data)}  1/2-1.map={file_size(sys_map)}")

        kill_pg(pg_proc)
        pg_proc = None

        offset = lazyfs_log.stat().st_size
        fifo.write_text("lazyfs::clear-cache\n")
        wait_until("LazyFS cache clear", lambda: "cache is cleared." in read_from(lazyfs_log, offset))

        if args.engine == "orioledb":
            print(f"[after  clear-cache] 1/2={file_size(sys_data)}  1/2-1.map={file_size(sys_map)}")

        restart_offset = pg_log.stat().st_size
        pg_proc = start_pg(pgdata, work, pg_log)

        sel = psql(work, "SELECT val FROM t WHERE id = 1;")
        print(f"[probe SELECT] rc={sel.returncode} out={sel.stdout.strip()!r}")
        wait_pg_ready(work, pg_proc)

        ups = psql(work, "INSERT INTO t VALUES (1, 'b') ON CONFLICT (id) DO UPDATE SET val = 'b';")
        print(f"[probe UPSERT] rc={ups.returncode} err={ups.stderr.strip().splitlines()[:1]}")
        wait_pg_ready(work, pg_proc)

        after_log = read_from(pg_log, restart_offset)
        empty_msgs = re.findall(r"evictable_tree_init_meta: .* names pages of an empty data file .*", after_log)
        asserts = re.findall(r"TRAP: failed Assert\(.*", after_log)
        for line in empty_msgs[:2] + asserts:
            print(f"  log: {line}")

        ok = sel.returncode == 0 and sel.stdout.strip() == "a" and ups.returncode == 0 and not empty_msgs and not asserts
        print(f"VERDICT ({args.engine}): {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1
    finally:
        kill_pg(pg_proc)
        if args.log_dir:
            args.log_dir.mkdir(parents=True, exist_ok=True)
            for src in (pg_log, lazyfs_log):
                if src.exists():
                    shutil.copy2(src, args.log_dir / f"{args.engine}-{src.name}")
        for _ in range(20):
            if (
                subprocess.run(["fusermount3", "-u", str(pgdata)], capture_output=True).returncode == 0
                or subprocess.run(["umount", str(pgdata)], capture_output=True).returncode == 0
            ):
                break
            time.sleep(0.1)
        if lazyfs_proc and lazyfs_proc.poll() is None:
            lazyfs_proc.wait(timeout=5)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
