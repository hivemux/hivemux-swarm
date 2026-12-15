# hivemux swarm

Run Claude Code's tests, builds, dev servers and Docker on whichever of your Macs has room. You keep working on
one Mac (the master); the heavy commands Claude starts go out to the others (workers) and come back as if they
had run here: the same output, the same exit code, `localhost` ports that just work.

Works on its own as `hivemux-swarm`; it needs only Claude Code, macOS and Remote Login on the workers. With
[hivemux](https://hivemux.dev) installed it is also `hivemux swarm`; remove it and hivemux is as it was. The
examples below say `hivemux swarm`; without hivemux, type `hivemux-swarm`.

[한국어](README.ko.md)

<p align="center"><img src="docs/img/status-en.png" alt="hivemux swarm status: two Macs running three jobs, one dev server port forwarded" width="880"></p>

## How it works

- **A Claude Code hook** sees a Bash command such as `npm test`, `cargo build` or `npm run dev` in a project you
  turned on, and runs it through `hivemux swarm run`. Claude reads the output as usual.
- **The scheduler** (`hivemux-swarmd`, one process on the master) knows every computer's cores, memory and disk
  (measured every 2 s), what each job usually takes (its history), and puts the job where it fits best. The
  master is a worker too, minus 2 cores and 4 GB kept for Claude and you. When everything is busy, jobs wait in
  line with projects taking turns; after 10 s the master takes it anyway, so a job always starts.
- **Files**: before a run the worker's copy of the project is brought up to date (what git tracks, submodules and
  repositories inside included, plus `.env*`, over rsync, usually under 0.1 s). Dependencies are installed on the
  worker when a lock file changes, at the root and in folders up to two levels down that the copy gets (npm, pnpm,
  yarn, bun, uv, poetry, and the root's Bundler and mix); Bundler's and mix's below the root (an `ios/` Gemfile for
  CocoaPods), and those under `examples/`, `docs/` and the like, only when a job that needs them comes. A failed
  install keeps only the jobs that need it (in its folder, above it, or below it; Bundler's and mix's only the jobs
  that use them) off that worker. An install gets the variables of Claude's shell that the project's registry
  settings name (an `.npmrc`'s `${GITHUB_NPM_TOKEN}`) and those package managers read by themselves (`NPM_TOKEN`,
  `UV_INDEX_*`, ...), as a job there would; they are kept in the scheduler's memory only. `node_modules`, `target`,
  `.venv` and the like are never copied; each computer has its own. A worker makes two first copies at a time, and
  one only when it leaves `min_disk_gb` free there (its files and installs counted as big as here).
  Outside git the whole folder is copied, past sockets and files that come and go while it is walked. A linked git
  worktree (`git worktree add`: a hivemux team's `.hivemux/worktrees/*`, Claude's
  `.claude/worktrees/*`) is a project of its own, with its own copy, installs and build home, and the settings and
  on/off of the project it lies in (or of its main checkout's); the project's copy leaves worktrees out. Its first
  copy on a worker where another branch of the same repository has one starts as an APFS clone of that copy, with its
  `node_modules`, so only what differs is sent, and the install is skipped when the lock file is the same; worktrees
  of one repository get their first copies there one after another for that. A worktree's copy goes soon after the worktree is gone on the master, and like any copy after `copy_keep_days` unused.
- **The same job as here**: a job on a worker gets the environment of Claude's shell (`settings.json` `env`,
  `DATABASE_URL`, ...; not this Mac's own `PATH`, `HOME`, toolchain settings such as `JAVA_HOME`, `CC`, `LDFLAGS`,
  `RUSTC_WRAPPER`, nor any value naming a path that exists on this Mac outside the project; `/app` of a URL and
  `/dev/null` go), the project's `.venv`, and the master's tool versions (Python, Swift and Go down to the minor
  version; Python's major only in a uv or Poetry project, which brings its own). What would not do the same there
  stays on the master: commands that write a file of their output (`> file`, `tee`), that name paths of the master or
  outside the project, that open a window (`open`), that sign for a device or archive (`xcodebuild -sdk iphoneos`,
  `archive`, `-exportArchive`, `CODE_SIGN_IDENTITY=`, `-allowProvisioningUpdates`), any other `xcodebuild` that is not
  for a simulator or `CODE_SIGNING_ALLOWED=NO` (signing set in the project does not show on the command line),
  `xcodebuild` queries (`-list`, `-show...`, `-version`, `-download...`), `cargo fix` and `cargo clippy --fix` (they
  need git history, which copies lack, unless `--allow-no-vcs`), `jest -o`/`--changedSince`, or that run in the
  background with `&` (`run --on NAME` refuses those: what they start would end with the line there); outside a git
  project, also `-u` snapshot updates and `--fix`; and, through the hook, a line with `cd`, since Claude Code follows
  the folder of what it ran. When such a line is a plain chain of simple commands (`&&`, `||`, `;`, `|`) with one
  heavy command, the hook sends only that one out, with its own redirects outside: `mkdir -p out && npx vite build >
  out/build.txt 2>&1; echo $?` becomes `mkdir -p out && hivemux-swarm run -c 'npx vite build' > out/build.txt 2>&1;
  echo $?`, so the rest runs here as written and the output lands in the master's file. The line stays here whole
  when the command takes input (a pipe into it, `<`), comes after a `cd`, would stay here by itself, is a dev server,
  when the line has two heavy commands or anything less plain (`$(...)`, a subshell, a variable), or when another
  command of it uses a build's outputs.
- **What comes back**: in a git project, what a job on a worker changed in the sources comes back after it: the
  synced files it changed, renamed or deleted, and new files git does not ignore (generated code, a Prisma client
  outside `node_modules`, `.d.ts` files next to the sources, `go generate`, snapshots written by `-u`, `--fix`).
  The agent compares the copy with what was synced (the file list and each file's time and size), so only those
  files travel, and they are put in place at once. A file you changed on the master meanwhile is kept, and a short
  note names it. Build output git ignores (`dist/`, `target/`, `.next/`, `build/`, `.build/`, `node_modules`) stays
  where it was made, and so do new files inside submodules and programs built for another OS or CPU (each named in
  a note).
- **Builds** go to workers like tests. The computer of a project's last build that ended well (exit 0) is its build
  home (`build-homes.json`); a build on the master makes the master the home again. Builds are the `outputs` patterns
  in [share/commands.toml](share/commands.toml); `make` counts unless it is `-n` or every target is one such as
  `clean`, `help`, `install`, `test`, `check`, `lint` (`make clean all` and `make server` count). Commands that use
  the outputs follow the home: `./target/...`, `node dist/...`, `npm start`, `npm run start|preview|serve`, `cargo
  run`, `swift run`, `go run`, `python -m http.server` (`uses`; `[commands] uses` adds more), and commands naming a
  path inside an output folder (`output_dirs`: `dist/`, `build/`, `out/`, `target/`, ... that git tracks nothing in,
  plus Xcode's derived path). `[commands] remove` keeps a command here. Their ports and output come back as for any
  job. The next build or test of the project prefers the build home when it fits, so its caches are reused. When the
  home is gone, can never take the command, or is busy past `queue_wait_s`, a command that needs its outputs fails (an
  offline home is waited for up to 20 s or `queue_wait_s`, whichever is longer: it is back soon after a restart or a
  short drop) with ``the outputs of `<build>` are on <worker> (...); build again``, and Claude runs the build again;
  swarm never rebuilds by itself, and never runs on old outputs of another computer. Through the hook, a line that
  uses them but has to stay here (a `cd`, a redirect) is refused with the same advice.
- **Apps**: `open` of an `.app` or a program in an output folder built on a worker brings only that back and opens it
  on the master's screen, when the worker runs macOS on the master's CPU type; otherwise, for anything else in an
  output folder (a page needs the files around it), and over an app the master built itself, it says to build here.
  Xcode builds for the simulator (or with `CODE_SIGNING_ALLOWED=NO`) go out with `-derivedDataPath` inside the copy
  (`.hivemux/swarm/DerivedData`, unless the command names one), so `open` finds the app.
- **Tools**: a tool missing on a worker is installed there the way it is installed on the master (Homebrew,
  mise, rustup, cargo, npm -g, uv, pipx), in the background; meanwhile the job runs elsewhere.
- **Dev servers** stay on the computer they started on; their ports open on the master's `localhost` (and with
  hivemux connect, on your laptop).
- **Docker** jobs use a worker's engine: OrbStack or Docker Desktop, your choice per worker. A project's Docker
  commands stay with one engine for a day: after `docker compose up` on a worker, `docker compose logs`, `ps` and
  `down` go there too. The ports its containers publish come back to the master, also after a reconnect or a
  restart of the scheduler.
- Everything goes over ssh. Nothing is installed on workers: a small agent (one Python file) is sent on connect.

## Failures stay where they happen

- Workers never talk to each other. Each has its own connections, copy, install queue and time limits.
- A worker that goes away mid-run: its tests and builds start again on another computer by themselves (only when
  the computer went away, not when the command failed). Dev servers report it.
- The scheduler stuck or gone: commands run on the master, as if swarm were not installed.
- The master gone (asleep, off the network): within 30 s workers end every process the jobs started. Containers a
  Docker job started belong to the engine and keep running.
- A failed tool install keeps that worker out of jobs that need the tool, nothing more.
- An upgrade never cuts off work: the scheduler restarts itself with the new code once it is idle (no job, queue,
  relayed port or install), and until then commands speak its older protocol. A scheduler from a release before this
  one is restarted by the next command once idle, unless launchd's login item starts another copy of swarm.

## Install

```sh
brew install hivemux/tap/hivemux-swarm
```

Adding a worker Mac takes one pasted line. On the master:

```sh
hivemux swarm add                   # prints one line (also on the clipboard) and waits
```

Paste that line in Terminal on the worker Mac. It lets swarm's own key in (`~/.ssh` on the master is not
touched), opens Sharing settings if **Remote Login** is off and waits until you turn it on, asks for the Xcode
command line tools if they are missing, and tells the master its address. The master then checks the Mac and adds
it. It runs nothing downloaded. If you already ssh in without a password, `hivemux swarm add me@pc2.local` works too.

Copying the line to a Mac on another Apple account is the hard part, so there are two other ways:

- **AirDrop**: `hivemux swarm add --airdrop` opens the AirDrop window with the line in a text file. Open it on the
  worker and paste the line.
- **join**: install swarm on the worker and run `join` there while the master waits in `hivemux swarm add`.
  It finds the master on the network (Bonjour), both Macs show the same 6 digits, and you press `y` on each.
  The digits come from the master's key and a number from each side, so nobody in between can make them match.

  ```sh
  brew install hivemux/tap/hivemux-swarm
  hivemux-swarm join                  # or: hivemux-swarm join 192.168.0.10 when the network hides it
  ```

```sh
cd ~/project/shop && hivemux swarm on
hivemux swarm hook install          # Claude sessions started from now on use it
hivemux swarm status
```

## Language

Everything swarm prints follows each Mac's language: English, Korean, Japanese, Chinese (Simplified), German,
French or Spanish, the same languages as hivemux; English otherwise. The master and each worker go by their own
setting. `HIVEMUX_SWARM_LANG=en` (or `ko`, `ja`, `zh`, `de`, `fr`, `es`) chooses. A new language is one file:
copy `share/lang/ko.json` to `share/lang/XX.json` and translate the values; anything left out shows in English.

## On a worker

`hivemux-swarm-worker` (put in `~/.local/bin` on each worker) shows, live, what swarm is doing on that Mac:
the master and whether it is connected, its addresses and the last beacon, CPU, memory and disk, the jobs running
(project, time, CPU, memory, command), installs in progress, copies and when they were synced, and the last jobs
that finished. `q` or Esc leaves (jobs keep running); `--once` prints it one time.

While a job or an install runs there, the worker is kept awake (`caffeinate`); a Mac set to sleep when idle still
drops out between jobs, and the office page says so on its card.

A job runs in the worker's login shell environment, read once and again only when a profile file changes, so a
slow profile (nvm takes half a second) is not paid for every job; a line that calls a function the profile defines
(`nvm use`) still gets the login shell itself.

<p align="center"><img src="docs/img/worker-en.png" alt="hivemux-swarm-worker on a worker Mac: connected to the master, two jobs running" width="880"></p>

## When addresses change

Workers and the master tell each other where they are, so a new IP on either side needs nothing from you.

- **Worker → master:** a small login item on each worker (`~/Library/LaunchAgents/dev.hivemux.swarm.beacon.plist`)
  tells the master its addresses when its network changes, and every minute as a check.
- **Master → workers:** on every connect, and whenever its own addresses change, the master writes them on each
  worker, so the login item knows where to send.
- **Finding a worker:** when a worker stops answering, the master tries the addresses it last heard, then scans
  the worker's last LAN /24 for its ssh port, then Tailscale. The LAN comes first because it is faster;
  Tailscale is the fallback (and the way in from outside), and the master moves back to the LAN when it answers
  there and nothing is running.
- **Only the same machine:** workers' host keys are filed under their names in swarm's own `known_hosts`, so a
  different machine at an old address is refused. `~/.ssh` on the master is not touched.
- The master listens for these messages on port 47321 (`[master] beacon_port`, 0 = off). `hivemux swarm remove`
  takes the login item and swarm's key off the worker.

## Commands

| Command | What it does |
|---|---|
| `hivemux swarm add [--airdrop]` | wait for a new Mac: one line to paste there, or `join` on it |
| `hivemux-swarm join [MASTER]` | on the new Mac: find the master, match 6 digits, let it in |
| `hivemux swarm add HOST [--name N] [--root DIR] [--docker auto\|orbstack\|docker]` | check a Mac over ssh (login, Python, sleep, disk, tools, session limit) and add it |
| `hivemux swarm remove NAME` | drop a worker and the copies on it |
| `hivemux swarm on [DIR]` / `off [DIR]` | let the hook send a project's commands out, or stop |
| `hivemux swarm assign [DIR] NAME\|here\|off` | give that project folder to one worker: a line worth the trip goes there (a test, a build, a server or Docker, also inside a loop or a wrapper, or a line that took 3 s or more the last times), as each trip costs about a second; any other program line runs here, sooner, and the hook after it (`PostToolUse`) keeps how long it took, so a long one goes from the next time; looking at files, small edits, git and anything needing a login stay here. A line that writes its output to a file of this Mac (`> /tmp/x.log; tail x.log`) sends only its program; the file is written here. A tool named by its own place (`/opt/homebrew/bin/mise`) is a tool the worker gets, and what a wrapper runs (`bin/run node x`, `mise exec -- node`) gets the master's tool versions. A script naming the folder's full path runs there through a link at that path, but not when it names a lock or what a hivemux team keeps in `.hivemux/` (shared with whoever runs here; each member's `.hivemux/work` goes) or a project inside the folder. What a line writes comes back, even into ignored folders. A line that moves to another folder goes too, and the shell here ends in that folder; what a line sends to the background with `&` goes, while the wait for it and the look at its log stay here, the log arriving as it grows. With no command at all, swarm picks the worker with the most room at the folder's first program line, and picks again when it goes away (`[assign] auto = false` turns that off); this command only changes it: `here` keeps the folder on this Mac; with no arguments it lists them |
| `hivemux swarm run -c 'CMD'` | run one command where there is room (`--on NAME` to pick the computer) |
| `hivemux swarm status` | live screen of every computer: CPU, memory, disk, jobs, queue, copies, installs, ports (`--once` prints it one time, `--json` for scripts) |
| `hivemux swarm doctor` | check connections, tools, copies, the hook and the scheduler |
| `hivemux swarm install NAME TOOL` | install a tool on a worker the way it is installed here |
| `hivemux swarm hook install\|uninstall` | the PreToolUse hook in `~/.claude/settings.json`, and the hooks after a Bash call that keep how long a line left here took |
| `hivemux swarm daemon start\|stop\|restart\|log\|install` | the scheduler (starts on demand; `install` = at login) |

Off for one command: `HIVEMUX_SWARM=0`. One line naming the computer for each run: `HIVEMUX_SWARM_VERBOSE=1`.

## Settings

`~/.config/hivemux-swarm/config.toml` (`add` and `remove` edit the worker list):

```toml
[master]
reserve_cores = 2
reserve_mem_gb = 4

[limits]
min_disk_gb = 10
queue_wait_s = 10
copy_keep_days = 14

[install]
mode = "on-demand"          # on-demand | eager | ask | off

[[worker]]
host = "me@pc2.local"
docker = "auto"             # auto (OrbStack when there, else Docker Desktop) | orbstack | docker
```

In a project, `.hivemux-swarm.toml` (optional; having one also turns the project on):

```toml
[commands]
add = ["make e2e"]          # more commands to send out
remove = ["npm run dev"]    # keep these here
uses = ["./bin/server"]     # more commands that use build outputs: they follow the build home

[results]
paths = ["coverage", "test-results"]   # brought back after a run, ignored or not (cleared on the worker before it;
                                       # a path git tracks files in is synced and comes back as changed files)

[ports]
needs = [5432, 6379]        # master ports a worker must reach as localhost (your database)

[files]
env = true                  # send .env* files to workers
```

The commands sent out by default are in [share/commands.toml](share/commands.toml).

## Permissions

Claude Code checks its permission rules against the command a hook returns. The hook therefore says "allow" only
when your rules allowed the original command; otherwise Claude Code asks as it always does, showing the wrapped
command. A command your deny or ask rules match (or `claude --disallowedTools`) is never rewritten, so you are still
asked. When the hook cannot read a settings file or claude's arguments, it leaves the session's commands alone and
says so in the scheduler's log. In auto mode the hook leaves the decision to auto mode.

## Copies on workers

A worker keeps copies under `~/hivemux-swarm.noindex/` (the master's path below it), so they stay out of that
Mac's own folders, and Spotlight skips them: a folder whose name ends in `.noindex` is not indexed, so a first copy
and its `node_modules` do not keep `mds` busy. Paths in the output are mapped back to the master's. `root = "/"`
for a worker keeps the master's paths as they are; if the same path there holds the worker's own files, that
copy goes under `~/hivemux-swarm.noindex/` after all. The worker's own files are never touched. Copies unused for 14 days are removed.

## Tests

`tests/run` starts fake workers (sshd on 127.0.0.1, and a Linux container when Docker answers) and runs every
scenario above: placement, exit codes, results, a worker dying mid-run, cancel, a stuck scheduler, the hook,
port relays and Docker.

## License

MIT
