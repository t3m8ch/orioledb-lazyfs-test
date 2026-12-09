# OrioleDB + LazyFS Crash-Recovery Reproducer

Minimal, deterministic reproducer for an OrioleDB crash-recovery issue under [LazyFS](https://github.com/dsrhaslab/lazyfs) when un-fsynced page-cache writes are lost after `CHECKPOINT` + `SIGKILL`.

## Scenario

1. Mount LazyFS as `PGDATA` and initialize a PostgreSQL + OrioleDB cluster (`--enable-cassert`).
2. Create an OrioleDB table, insert one row, and run `CHECKPOINT;`:
   ```sql
   CREATE EXTENSION orioledb;
   CREATE TABLE t (id int PRIMARY KEY, val text) USING orioledb;
   INSERT INTO t VALUES (1, 'a');
   CHECKPOINT;
   ```
3. Terminate the PostgreSQL process group with `SIGKILL`.
4. Drop un-fsynced writes in LazyFS (`lazyfs::clear-cache`).
5. Restart PostgreSQL and run two queries against `t`:
   - `SELECT val FROM t WHERE id = 1;`
   - `INSERT INTO t VALUES (1, 'b') ON CONFLICT (id) DO UPDATE SET val = 'b';`

## Observed behavior

- After `lazyfs::clear-cache`, `orioledb_data/1/2` becomes `0` bytes while `orioledb_data/1/2-1.map` remains `48` bytes.
- On restart, PostgreSQL logs:
  ```text
  evictable_tree_init_meta: orioledb_data/1/2-1.map names pages of an empty data file orioledb_data/1/2, loading the tree empty
  ```
- Subsequent queries abort the backend with assertions:
  ```text
  TRAP: failed Assert("o_table"), File: "src/tableam/scan.c", Line: 417
  TRAP: failed Assert("descr"), File: "src/tableam/handler.c", Line: 580
  ```
- Running the same scenario with standard PostgreSQL `heap` tables (`heap`) passes.

## Quick start (Docker Compose)

Prerequisites: Docker (or Podman) with `/dev/fuse` available on the host.

```bash
# Build PostgreSQL (with --enable-cassert), OrioleDB, and LazyFS:
docker compose build

# Run on OrioleDB (exits 1 when the issue reproduces):
docker compose run --rm orioledb

# Run on standard PostgreSQL heap (exits 0):
docker compose run --rm heap
```

To also save the full `postgresql.log` and `lazyfs.log` on the host:

```bash
mkdir -p out && chmod 0777 out
docker compose run --rm -v "$PWD/out:/out" orioledb --engine orioledb --log-dir /out
```

## Testing another ref

Override `ORIOLEDB_REF` or `POSTGRES_REF` (branch, tag, or commit SHA):

```bash
ORIOLEDB_REF=<branch-or-sha> docker compose build orioledb
docker compose run --rm orioledb
```

## Running without Docker

If PostgreSQL + OrioleDB and LazyFS are already installed locally (as a non-root user with FUSE access):

```bash
PG_BIN=/opt/jepsen/pgsql/bin \
LAZYFS_BIN=/opt/jepsen/lazyfs/lazyfs/build/lazyfs \
python3 repro.py --log-dir ./out
```
