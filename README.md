Backup keeps encrypted, restorable copies of selected folders in a restic repository.

## Try a local restore

Use Python 3.11 or later plus restic on `PATH` (tested version: 0.19.1). No Python packages, agent, service or network are needed for this example. Run it from the unpacked distribution as an ordinary user. For deployment verify the release SHA-256 against a separately trusted pin, keep the entire tree in a protected directory, then put that directory on `PATH`. Never run an owner job from a writable checkout.

```sh
app="$PWD/backup" &&
work=$(mktemp -d) &&
cp example-config.yml "$work/" &&
cd "$work" &&
mkdir input published &&
printf 'first copy\n' > input/note &&
"$app" setup --config example-config.yml &&
"$app" init --config example-config.yml &&
"$app" run --config example-config.yml &&
"$app" status --published published/backup.json --json &&
"$app" restore notes latest note recovered --config example-config.yml &&
cmp input/note recovered/note
```

`cmp` prints nothing on success. The temporary folder holds the password, repository and restored note. Keep a separate offline password copy before using this for real data. `setup` will not invent a replacement for an existing or remote repository. For a remote store, supply the password file yourself.

## Settings

Use `--config FILE` with every operation except help or published status. `example-config.yml` uses JSON syntax; only JSON is parsed. Relative file paths start at the settings file. Commands are argument arrays, not shell strings. Protect the file and the executables it names; they run with your rights. Do not put credentials in command arguments or repository URLs.

| Field | Meaning |
|---|---|
| `repo`, `password_file` | Required restic address (folder, `sftp:`, `s3:`, etc.) and private password file. |
| `repo_env` | Optional private file of literal `KEY=value` lines for provider credentials. Use owner-only files (0600) in closed folders (0700). |
| `sources` | Required list. Each has a unique `name` and one of `path` (directory) or `source_cmd` (uncompressed tar on stdout, zero exit on complete success). Use stable, public-safe names unique within the repository. |
| `sources[].sqlite`, `sources[].exclude` | Relative SQLite paths to snapshot explicitly, plus automatic SQLite detection. A command producer must take its own consistent snapshots. Exclusion globs with `/` match relative paths; others match basenames. Both lists default to empty. |
| `retention` | Counts `daily`, `weekly`, `monthly` default to 14, 8, 12. Use a dedicated repository or distinct source names. |
| `wake_cmd`, `wake_address`, `wake_limit`, `sleep_cmd` | Optional wake command, TCP `host:port` probe, limit (120s), sleep command. The nightly job leaves an already reachable host awake. |
| `data_dir`, `log_days` | Private local state (default `~/.local/share/backup`) and `log.jsonl` retention (30 days; 0 keeps all). Keep outside input folders. |
| `status_file`, `late_after` | Public summary (default `/Users/Shared/underground-status/backup.json`); create the protected parent first. Stale after 48h. Durations accept seconds or `s`, `m`, `h`, `d`, `w`. |
| `alert` | Optional command. Receives one message on stdin with `format`, `program` and `event` (`begin` or `end`). Failed deliveries stay queued for the next run. Deduplicate by id, since and event if delivery can be interrupted. |

## Commands

- `setup` creates a missing password for a new local store. `init` creates the repository. Schedule `run` yourself. It checks credentials, calls `wake` and `unlock`, then `save NAME`, `check ID`, `forget NAME` per source before `sleep` if needed. It publishes status on success or failure. One failed source does not stop the others.
- For a manual migration test use `run --trial` with a separate `data_dir` and unique source names prefixed `trial-`. This writes separate tags but skips retention, alerts and shared publication. Keep the old schedule until you verify a restore.
- `read NAME` writes an uncompressed tar stream. With `--json`, specify `--output NEWFILE` for the tar. A producer can itself run `backup read` under another account. No privileges are granted by this program.
- `save NAME` runs `read` itself. A `staging:NAME` snapshot needs local proof that both succeeded. `check ID` or `check all` verifies data before promotion to `good:NAME`. Retagging changes the ID. `forget NAME` refuses a failed or unpromoted save. Expired copies cannot be recovered after pruning.
- `restore NAME ID|latest PATH TARGET` keeps source-relative paths in a new or empty target. Use `.` for everything. `latest` selects the newest good copy, not the newest attempt. On a replacement machine, supply the same source name, repository address and offline password; local records are not required. Verify the restored files before moving them. An administrator must set ownership when moving files to a different account.
- `status` uses local records only. `status --published [FILE]` needs no owner settings. `log [--last N] [--run ID] [--follow]` shows local history. `help exits` prints [all exit codes](exit-codes).

Use `--json` for format 1. Status returns `program`, `state` (`ok` or `attention`), `facts` (`name`, `text`) and `messages` (`id`, `text`, `do`, UTC `since`). Exit 0 is healthy, 1 needs attention, 78 means invalid settings. Logs are JSON lines with UTC `time`, `run`, `level`, `block`, `text` and `format`. New fields may be added; incompatible changes require a new format. See [command contracts](spec/commands.json).

The optional `omp/` extension calls `backup status --published --json` with a two-second limit. Set `BACKUP_STATUS_FILE` to use a different summary. Another client can run the same command at startup: show each message on exit 1, nothing on 0, and a single unavailable warning on timeout or invalid output. No client reads private state.

## Recover after a failed copy

A failed run can leave a staging snapshot. Do not use its ID for recovery. Use `latest` to restore the last verified copy into a new folder, then inspect it before replacing any live files. For the example above:

```sh
"$app" log --last 10 --config example-config.yml &&
"$app" restore notes latest . recovery-check --config example-config.yml
```

If there is no good copy, `latest` fails rather than falling back to staging. Fix the reported source or repository error before starting another run. If you need a specific verified version, use the new ID in `promoted[].snapshot` from `check --json`, not the ID from `save`.

## Development

Run `make test` with restic available. Bun runs the optional adapter tests. Contract fixtures live in `spec/`. `settings/` owns validation, `power/` the host, `collect/` tar and SQLite, `storage/` restic and promotion, `reports/` local messages and delivery. `backup` joins the blocks. Use `git -c core.hooksPath=.githooks push` to scan each outgoing commit for personal data.
