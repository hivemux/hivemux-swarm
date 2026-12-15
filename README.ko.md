# hivemux swarm

Claude Code가 돌리는 테스트, 빌드, 개발 서버, Docker를 여러 Mac 가운데 여유 있는 곳에서 돌립니다. 작업은 Mac 한
대(마스터)에서 그대로 하고, Claude가 실행하는 무거운 명령만 다른 Mac(일꾼)으로 나갔다가 여기서 돈 것처럼 돌아옵니다.
출력도, 종료 코드도 같고, `localhost` 포트도 그대로 열립니다.

혼자서도 `hivemux-swarm` 으로 씁니다. Claude Code, macOS, 그리고 일꾼의 원격 로그인만 있으면 됩니다.
[hivemux](https://hivemux.dev)가 있으면 `hivemux swarm` 으로도 부를 수 있고, 지우면 hivemux는 원래대로입니다.
아래 예시는 `hivemux swarm` 으로 적었습니다. hivemux 없이 쓸 때는 `hivemux-swarm` 으로 입력하십시오.

[English](README.md)

<p align="center"><img src="docs/img/status-ko.png" alt="hivemux swarm status: Mac 두 대에서 작업 세 개가 돌고, 개발 서버 포트 하나가 마스터로 열린 화면" width="880"></p>

## 동작 방식

- **Claude Code 훅:** 켜 둔 프로젝트에서 `npm test`, `cargo build`, `npm run dev` 같은 Bash 명령을 보면
  `hivemux swarm run`을 거쳐 실행하게 바꿉니다. Claude는 평소처럼 출력을 받습니다.
- **배정 담당:** 마스터의 프로세스 하나(`hivemux-swarmd`)가 맡습니다.
  - 2초마다 컴퓨터마다 코어, 메모리, 디스크를 재고, 작업이 보통 얼마나 쓰는지(실행 기록)를 보고 가장 잘 맞는 곳에 보냅니다.
  - 마스터도 일꾼입니다. 다만 Claude와 사용자 몫으로 코어 2개와 메모리 4GB를 남깁니다.
  - 모두 바쁘면 프로젝트마다 번갈아 줄을 세웁니다. 10초가 지나면 마스터가 어쨌든 맡으므로, 작업은 반드시 시작합니다.
- **파일:**
  - 실행 전에 일꾼의 사본을 맞춥니다. git이 추적하는 파일(서브모듈과 안에 든 저장소의 것 포함)과 `.env*`를 rsync로
    보내며, 보통 0.1초 안에 끝납니다.
  - 잠금 파일이 바뀌면 일꾼에서 의존성을 다시 설치합니다. 루트와 그 아래 두 단계까지의 폴더 가운데 사본에 가는 것에서
    찾습니다(npm, pnpm, yarn, bun, uv, poetry, 그리고 루트의 Bundler와 mix). 루트 아래 폴더의 Bundler와 mix의
    것(CocoaPods용 `ios/` Gemfile 등), 그리고 `examples/`, `docs/` 같은 폴더의 것은 그것이 필요한 작업이 올 때만
    설치합니다. 설치가 실패하면 그것이 필요한 작업(그 폴더, 그 위, 그 아래의 작업. Bundler와 mix의 것은 그것을 쓰는
    작업)만 그 일꾼에서 빠집니다.
  - 설치에는 프로젝트의 저장소 설정이 부르는 Claude 셸의 변수(`.npmrc`의 `${GITHUB_NPM_TOKEN}` 등)와 패키지 관리자가
    스스로 읽는 변수(`NPM_TOKEN`, `UV_INDEX_*` 등)가 그곳 작업과 똑같이 갑니다. 배정 담당은 이것을 메모리에만 둡니다.
  - `node_modules`, `target`, `.venv` 같은 것은 복사하지 않고 컴퓨터마다 따로 둡니다.
  - 일꾼은 첫 사본을 한 번에 둘까지 만들고, 만든 뒤에도 거기 `min_disk_gb` 가 남을 때만 만듭니다(파일과 설치를 여기
    크기만큼으로 셉니다). git 밖의 폴더는 통째로 복사하며, 소켓과 훑는 사이에 생겼다 사라지는
    파일은 지나칩니다.
  - 연결된 git 워크트리(`git worktree add`. hivemux 팀의 `.hivemux/worktrees/*`, Claude의 `.claude/worktrees/*`)는
    따로 프로젝트입니다. 사본, 설치, 빌드 집이 따로 있고, 설정과 켜고 끔은 그것이 든 프로젝트(또는 본 체크아웃의
    프로젝트)를 따릅니다. 프로젝트의 사본에는 워크트리가 들어가지 않습니다. 같은 저장소의 다른 가지 사본이 있는
    일꾼에서는 첫 사본을 그 사본의 APFS 복제로 시작합니다. `node_modules`까지 함께 오므로 다른 파일만 보내고, 잠금
    파일이 같으면 설치도 건너뜁니다. 그래서 한 저장소의 워크트리들은 그 일꾼에서 첫 사본을 차례로 만듭니다. 워크트리의 사본은 마스터에서 워크트리가
    사라지면 곧 지우고, 다른 사본처럼 `copy_keep_days` 동안 쓰지 않아도 지웁니다.
- **여기서와 같은 작업:** 일꾼의 작업은 Claude 셸의 환경(`settings.json`의 `env`, `DATABASE_URL` 등. 이 Mac 자신의
  `PATH`, `HOME`, `JAVA_HOME`, `CC`, `LDFLAGS`, `RUSTC_WRAPPER` 같은 툴체인 설정, 프로젝트 밖에 있는 이 Mac 경로를
  가리키는 값은 빼고. URL의 `/app`이나 `/dev/null`은 갑니다), 프로젝트의 `.venv`, 마스터와 같은 도구 버전(Python,
  Swift, Go는 작은 버전까지. 자신의 Python을 가져오는 uv나 Poetry 프로젝트에서 Python은 큰 버전만)으로 돕니다. 거기서
  같게 돌지 않을 명령은 마스터에 남습니다. 출력을 파일로 쓰는 명령(`> 파일`, `tee`), 마스터나 프로젝트 밖의 경로를
  가리키는 명령, 창을 여는 명령(`open`), 기기용으로 서명하거나 아카이브를 만드는 명령(`xcodebuild -sdk iphoneos`,
  `archive`, `-exportArchive`, `CODE_SIGN_IDENTITY=`, `-allowProvisioningUpdates`), 시뮬레이터용이나
  `CODE_SIGNING_ALLOWED=NO`가 아닌 다른 `xcodebuild`(프로젝트에 둔 서명은 명령줄에 보이지 않습니다), `xcodebuild`
  조회(`-list`, `-show...`, `-version`, `-download...`), `cargo fix`와 `cargo clippy --fix`(사본에 없는 git 기록이
  필요합니다. `--allow-no-vcs`면 나갑니다), `jest -o`/`--changedSince`, `&`로 뒤에서 도는 명령이 그렇습니다(`run --on
  이름`은 이런 줄을 거절합니다. 거기서 띄운 것이 줄과 함께 끝나기 때문입니다). git 프로젝트가 아니면 `-u` 스냅숏
  갱신과 `--fix`도 남습니다. 훅을 거칠 때는 `cd`가 든 줄도 남습니다. Claude Code는 돌린 명령의 폴더를 따라가기
  때문입니다. 이런 줄이 단순한 명령을 `&&`, `||`, `;`, `|`로 이은 것이고 무거운 명령이 하나뿐이면, 훅은 그 명령만
  내보내고 그 명령의 출력 보내기는 바깥에 둡니다. `mkdir -p out && npx vite build > out/build.txt 2>&1; echo $?`는
  `mkdir -p out && hivemux-swarm run -c 'npx vite build' > out/build.txt 2>&1; echo $?`가 되어, 나머지는 쓴 그대로
  여기서 돌고 출력은 마스터의 파일에 들어갑니다. 그 명령이 입력을 받거나(파이프로 받기, `<`), `cd` 뒤에 오거나,
  혼자서도 여기 남을 명령이거나, 개발 서버이거나, 줄에 무거운 명령이 둘이거나 덜 단순한 것(`$(...)`, 서브셸,
  변수)이 있거나, 줄의 다른 명령이 빌드 산출물을 쓰면 줄은 통째로 여기 남습니다.
- **돌아오는 것:** git 프로젝트에서는 일꾼의 작업이 소스에서 바꾼 것이 작업 뒤에 돌아옵니다. 맞춘 파일 가운데 바꾸거나
  이름을 바꾸거나 지운 것, 그리고 git이 무시하지 않는 새 파일(만든 코드, `node_modules` 밖의 Prisma 클라이언트, 소스
  옆의 `.d.ts`, `go generate`, `-u`가 쓴 스냅숏, `--fix`)입니다. 에이전트가 사본을 맞춘 때와 비교하므로(파일 목록과
  파일마다 시각과 크기) 그 파일만 오가고, 한 번에 제자리에 놓입니다. 그사이 마스터에서 바꾼 파일은 그대로 두고 짧게
  이름을 알립니다. git이 무시하는 빌드 산출물(`dist/`, `target/`, `.next/`, `build/`, `.build/`, `node_modules`)은
  만든 곳에 남습니다. 서브모듈 안의 새 파일과 다른 OS나 CPU용으로 빌드된 프로그램도 남습니다(알림에 이름이 나옵니다).
- **빌드:** 테스트처럼 일꾼으로 갑니다. 프로젝트에서 마지막으로 잘 끝난(종료 코드 0) 빌드가 돈 컴퓨터가 빌드
  집입니다(`build-homes.json`). 마스터에서 빌드하면 다시 마스터가 집입니다. 빌드는
  [share/commands.toml](share/commands.toml)의 `outputs` 패턴이고, `make`는 `-n`이거나 대상이 모두 `clean`, `help`,
  `install`, `test`, `check`, `lint` 같은 것일 때 말고는 빌드입니다(`make clean all`, `make server`는 빌드). 산출물을
  쓰는 명령은 빌드 집으로 따라갑니다. `./target/...`, `node dist/...`, `npm start`, `npm run start|preview|serve`,
  `cargo run`, `swift run`, `go run`, `python -m http.server`(`uses`, `[commands] uses`로 더함), 그리고 산출물 폴더 안
  경로를 가리키는 명령입니다(`output_dirs`: git이 아무것도 추적하지 않는 `dist/`, `build/`, `out/`, `target/` 등,
  그리고 Xcode 산출물 경로). `[commands] remove`에 적은 명령은 여기 남습니다. 포트와 출력은 다른 작업처럼 돌아옵니다.
  프로젝트의 다음 빌드와 테스트는 들어갈 수 있으면 빌드 집을 고릅니다. 캐시를 다시 쓰기 위해서입니다. 빌드 집이
  없어졌거나, 그 명령을 결코 받을 수 없거나, `queue_wait_s`가 지나도록 바쁘면 산출물이 필요한 명령은 실패하며(꺼진
  빌드 집은 20초와 `queue_wait_s` 가운데 긴 만큼 기다립니다. 재시작이나 짧은 끊김 뒤에는 곧 돌아오기 때문입니다)
  "`<빌드>`의 산출물은 <일꾼>에 있습니다 (...). 다시 빌드하세요"라고 알리고, Claude가 빌드를 다시 돌립니다. swarm이
  스스로 다시 빌드하지는 않고, 다른 컴퓨터의 낡은 산출물로 돌지도 않습니다. 훅을 거칠 때 산출물을 쓰지만 여기 남아야
  하는 줄(`cd`, 파일로 보내는 출력)은 같은 안내와 함께 거절합니다.
- **앱:** 일꾼에서 빌드한 `.app`이나 산출물 폴더 안의 프로그램을 `open`하면 그것만 가져와 마스터 화면에서 엽니다.
  일꾼이 macOS이고 CPU 종류가 마스터와 같을 때만입니다. 아니면, 산출물 폴더의 다른 것(페이지는 주변 파일이
  필요합니다)이나 마스터가 직접 빌드한 앱 위로는 가져오지 않고 여기서 빌드하라고 알립니다. 시뮬레이터용 Xcode
  빌드(또는 `CODE_SIGNING_ALLOWED=NO`)는 `-derivedDataPath`를 사본 안(`.hivemux/swarm/DerivedData`, 명령에 따로
  없을 때)으로 정해 내보내므로,
  `open`이 앱을 찾습니다.
- **도구:** 일꾼에 없는 도구는 마스터에서 설치한 방법 그대로(Homebrew, mise, rustup, cargo, npm -g, uv, pipx) 뒤에서
  설치합니다. 그동안 그 작업은 다른 곳에서 돕니다.
- **개발 서버:** 시작한 컴퓨터에서 계속 돌고, 포트는 마스터의 `localhost`에 열립니다. hivemux connect로 붙어 있으면
  노트북에서도 열립니다.
- **Docker:** 일꾼의 엔진을 씁니다. 일꾼마다 OrbStack과 Docker Desktop 가운데 고를 수 있습니다. 프로젝트의 Docker
  명령은 하루 동안 한 엔진에 머뭅니다. 일꾼에서 `docker compose up`을 했다면 `docker compose logs`, `ps`, `down`도
  그리로 갑니다. 컨테이너가 연 포트는 마스터로 이어 오며, 다시 연결하거나 배정 담당을 다시 띄운 뒤에도 그렇습니다.
- **통신:** 모두 ssh입니다. 일꾼에는 설치할 것이 없습니다. 연결할 때 작은 에이전트(Python 파일 하나)를 보냅니다.

## 장애는 그 자리에서 끝남

- 일꾼끼리는 서로 연결하지 않습니다. 연결, 사본, 설치 줄, 시간 제한이 일꾼마다 따로입니다.
- 실행 중에 일꾼이 사라지면, 그 일꾼의 테스트와 빌드는 다른 컴퓨터에서 저절로 처음부터 다시 돕니다. 컴퓨터가 사라진
  경우에만 그렇고, 명령이 실패한 경우는 다시 돌리지 않습니다. 개발 서버는 끊겼다고 알립니다.
- 배정 담당이 멈추거나 죽으면 명령은 마스터에서 돕니다. swarm이 없을 때와 같습니다.
- 마스터가 사라지면(잠들거나 네트워크에서 빠지면) 일꾼이 30초 안에 작업이 띄운 프로세스를 모두 끝냅니다. Docker
  작업이 띄운 컨테이너는 엔진의 것이라 계속 돕니다.
- 도구 설치가 실패하면 그 일꾼만 그 도구가 필요한 일에서 빠집니다.
- 업그레이드가 하던 일을 끊지 않습니다. 배정 담당은 한가해지면(작업, 줄, 중계하는 포트, 설치가 없을 때) 새 코드로
  스스로 다시 뜨고, 그때까지 명령은 그 예전 말로 이야기합니다. 이 릴리스 전의 배정 담당은 한가해지면 다음 명령이 다시
  띄웁니다. launchd 로그인 항목이 다른 swarm 사본을 띄우는 경우는 그대로 둡니다.

## 설치

```sh
brew install hivemux/tap/hivemux-swarm
```

일꾼 Mac은 한 줄을 붙여 넣으면 추가됩니다. 마스터에서:

```sh
hivemux swarm add                   # 한 줄을 보여 주고(클립보드에도 복사) 기다림
```

그 줄을 일꾼 Mac의 터미널에 붙여 넣습니다. swarm 전용 키를 등록하고(마스터의 `~/.ssh`는 건드리지 않음),
**원격 로그인**이 꺼져 있으면 공유 설정을 열어 켤 때까지 기다리고, Xcode 명령행 도구가 없으면 설치 창을 띄우고,
마스터에 자기 주소를 알립니다. 그러면 마스터가 Mac을 점검하고 일꾼으로 더합니다. 내려받은 코드는 실행하지 않습니다.
이미 비밀번호 없이 ssh가 되면 `hivemux swarm add me@pc2.local`도 됩니다.

Apple 계정이 다른 Mac에는 이 줄을 옮기기가 번거로우므로 방법이 두 가지 더 있습니다.

- **AirDrop**: `hivemux swarm add --airdrop`은 그 줄을 텍스트 파일에 담아 AirDrop 창을 엽니다. 일꾼 Mac에서
  파일을 열어 줄을 붙여 넣습니다.
- **join**: 마스터가 `hivemux swarm add`로 기다리는 동안 일꾼 Mac에 swarm을 설치하고 `join`을 실행합니다.
  같은 네트워크에서 마스터를 찾고(Bonjour), 두 Mac에 같은 숫자 6자리가 나오면 양쪽에서 `y`를 누릅니다.
  숫자는 마스터의 키와 양쪽이 하나씩 고른 수로 만들기 때문에, 중간에 누가 끼어들면 숫자가 달라집니다.

  ```sh
  brew install hivemux/tap/hivemux-swarm
  hivemux-swarm join                  # 네트워크에서 안 보이면: hivemux-swarm join 192.168.0.10
  ```

```sh
cd ~/project/shop && hivemux swarm on
hivemux swarm hook install          # 이제부터 시작하는 Claude 세션이 씀
hivemux swarm status
```

## 언어

swarm이 보여 주는 문구는 모두 그 Mac의 언어 설정을 따릅니다. hivemux와 같이 영어, 한국어, 일본어,
중국어(간체), 독일어, 프랑스어, 스페인어가 있고, 그 밖의 언어는 영어로 나옵니다. 마스터와 일꾼 Mac은 각자 자기 설정을
따릅니다. `HIVEMUX_SWARM_LANG=en`(또는 `ko`, `ja`, `zh`, `de`, `fr`, `es`)으로 고를 수도 있습니다.
새 언어는 파일 하나면 됩니다. `share/lang/ko.json`을 `share/lang/XX.json`으로 복사해 값만 옮기면 되고, 빠진 문구는 영어로 나옵니다.

## 일꾼 Mac에서 보기

일꾼 Mac마다 `~/.local/bin`에 `hivemux-swarm-worker`가 생깁니다. 이 명령은 swarm이 그 Mac에서 하는 일을
실시간으로 보여 줍니다: 마스터와 연결 상태, 주소와 마지막 알림, CPU·메모리·디스크, 도는 작업(프로젝트, 시간,
CPU, 메모리, 명령), 진행 중인 설치, 사본과 마지막으로 맞춘 때, 최근에 끝난 작업. `q`나 Esc로 나갑니다(작업은 계속 돕니다). `--once`는 한 번만 출력합니다.

<p align="center"><img src="docs/img/worker-ko.png" alt="일꾼 Mac의 hivemux-swarm-worker: 마스터에 연결되어 작업 두 개를 돌리는 화면" width="880"></p>

일꾼에서 작업이나 설치가 도는 동안에는 그 Mac 이 잠들지 않게 합니다(`caffeinate`). 쉬면 잠들도록 설정된 Mac 은 작업
사이에는 빠지며, 사무실 페이지의 그 카드에 그렇다고 나옵니다.

작업은 일꾼의 로그인 셸 환경에서 돕니다. 그 환경은 한 번 읽어 두고 셸 설정 파일이 바뀔 때만 다시 읽으므로, 느린 설정
(nvm 은 0.5초)을 작업마다 치르지 않습니다. 설정 파일이 만든 함수를 부르는 줄(`nvm use`)은 지금처럼 로그인 셸로 돕니다.

## 주소가 바뀔 때

일꾼과 마스터가 서로 자기 주소를 알려 주므로, 어느 쪽 IP가 바뀌어도 따로 할 일이 없습니다.

- **일꾼 → 마스터:** 일꾼마다 작은 로그인 항목(`~/Library/LaunchAgents/dev.hivemux.swarm.beacon.plist`)이 있어서,
  망이 바뀌면 마스터에 자기 주소를 알립니다. 확인 삼아 1분마다도 알립니다.
- **마스터 → 일꾼:** 연결할 때마다, 그리고 마스터 주소가 바뀔 때마다 마스터가 일꾼에 자기 주소를 적어 둡니다.
  로그인 항목은 그 주소로 알립니다.
- **일꾼 다시 찾기:** 일꾼이 답하지 않으면 마스터는 마지막으로 들은 주소, 일꾼이 있던 LAN 대역(/24)의 ssh 포트,
  Tailscale 순서로 찾습니다. LAN이 더 빨라서 먼저 쓰고, Tailscale은 LAN에서 못 찾을 때와 밖에서 들어올 때 씁니다.
  Tailscale로 붙어 있어도 LAN에서 답하고 도는 작업이 없으면 LAN으로 돌아갑니다.
- **같은 기계만:** 일꾼 호스트 키를 주소가 아니라 이름으로 swarm 전용 `known_hosts`에 적어 둡니다. 옛 주소에 있는
  다른 기계는 거절합니다. 마스터의 `~/.ssh`는 건드리지 않습니다.
- 마스터는 이 알림을 47321번 포트로 받습니다(`[master] beacon_port`, 0이면 끔). `hivemux swarm remove`는 일꾼의
  로그인 항목과 swarm 키를 지웁니다.

## 명령

| 명령 | 하는 일 |
|---|---|
| `hivemux swarm add [--airdrop]` | 새 Mac을 기다림: 거기에 붙여 넣을 한 줄, 또는 거기서 `join` |
| `hivemux-swarm join [MASTER]` | 새 Mac에서: 마스터를 찾고 숫자 6자리를 맞춘 뒤 들여보냄 |
| `hivemux swarm add HOST [--name N] [--root DIR] [--docker auto\|orbstack\|docker]` | ssh로 Mac을 점검(로그인, Python, 잠자기, 디스크, 도구, 세션 한도)하고 더함 |
| `hivemux swarm remove NAME` | 일꾼과 그 안의 사본을 정리 |
| `hivemux swarm on [DIR]` / `off [DIR]` | 훅이 그 프로젝트의 명령을 내보내게 하거나 멈춤 |
| `hivemux swarm assign [DIR] NAME\|here\|off` | 그 프로젝트 폴더를 일꾼 하나에 맡김: 갈 만한 줄(시험, 빌드, 서버, Docker. 반복문이나 감싼 명령 안이어도 같음. 또는 지난번에 3초 이상 걸린 줄)만 그리로 감(한 번 가는 데 1초쯤 들기 때문). 다른 프로그램 줄은 더 빠른 여기서 돌고, 그 뒤의 훅(`PostToolUse`)이 걸린 시간을 남겨 오래 걸린 줄은 다음부터 감. 파일 보기·작은 고치기·git·로그인이 필요한 일은 여기서 돎. 출력을 이 Mac 의 파일로 쓰는 줄(`> /tmp/x.log; tail x.log`)은 프로그램만 가고 파일은 여기에 씀. 자기 자리로 부른 도구(`/opt/homebrew/bin/mise`)는 일꾼이 받는 도구로 보고, 감싸서 돌리는 것(`bin/run node x`, `mise exec -- node`)도 마스터의 도구 버전을 씀. 폴더의 전체 경로를 적은 스크립트는 그 경로의 링크로 거기서 돌지만, 잠금이나 hivemux 팀이 `.hivemux/`에 함께 두는 것(여기서 도는 것과 함께 씀. 팀원마다의 `.hivemux/work`는 감), 폴더 안의 다른 프로젝트를 적었으면 여기 남음. 줄이 쓴 파일은 무시 목록에 있어도 돌아옴. 다른 폴더로 옮겨 가는 줄도 가고, 여기 셸도 그 폴더에서 끝남. `&` 로 뒤에 보내는 부분은 그리로 가고, 그것을 기다리거나 로그를 보는 부분은 여기 남으며, 로그는 자라는 대로 옴. 명령을 하지 않아도 swarm 이 폴더의 첫 프로그램 줄에서 여유가 가장 많은 일꾼을 스스로 고르고, 그 일꾼이 사라지면 다시 고름(`[assign] auto = false` 로 끔). 이 명령은 바꿀 때만: `here`는 이 Mac 에 고정, 인자 없이는 목록 |
| `hivemux swarm run -c 'CMD'` | 명령 하나를 여유 있는 곳에서 실행(`--on NAME`으로 컴퓨터 지정) |
| `hivemux swarm status` | 컴퓨터마다 CPU, 메모리, 디스크, 작업, 줄, 사본, 설치, 포트를 실시간 화면으로 (`--once`는 한 번만, `--json`은 스크립트용) |
| `hivemux swarm doctor` | 연결, 도구, 사본, 훅, 배정 담당 점검 |
| `hivemux swarm install NAME TOOL` | 일꾼에 도구를 여기서 설치한 방법 그대로 설치 |
| `hivemux swarm hook install\|uninstall` | `~/.claude/settings.json`의 PreToolUse 훅과, 여기 남긴 줄이 걸린 시간을 남기는 Bash 호출 뒤의 훅 |
| `hivemux swarm daemon start\|stop\|restart\|log\|install` | 배정 담당(필요할 때 저절로 뜸, `install`은 로그인 때) |

명령 하나만 끄기: `HIVEMUX_SWARM=0`. 실행마다 어느 컴퓨터인지 한 줄 보기: `HIVEMUX_SWARM_VERBOSE=1`.

## 설정

전체 설정은 `~/.config/hivemux-swarm/config.toml`(일꾼 목록은 `add`와 `remove`가 고침), 프로젝트 설정은
`.hivemux-swarm.toml`(없어도 되며, 있으면 그 프로젝트가 켜짐)입니다. 형식은 [README.md](README.md#settings)와 같습니다.
기본으로 내보내는 명령은 [share/commands.toml](share/commands.toml)에 있습니다.

## 권한

Claude Code는 훅이 돌려준 명령으로 권한 규칙을 따집니다. 그래서 훅은 원래 명령이 사용자의 허용 규칙에 맞을 때만
"허용"이라고 답합니다. 그렇지 않으면 Claude Code가 평소처럼, 바뀐 명령을 보여 주며 묻습니다. 거부 규칙이나 확인 규칙(또는
`claude --disallowedTools`)에 걸리는 명령은 바꾸지 않으므로 여전히 묻습니다. 설정 파일이나 claude의 인자를 읽을 수
없으면 그 세션의 명령은 그대로 두고, 배정 담당의 로그에 그렇다고 남깁니다. auto 모드에서는 auto 모드가 정하게 둡니다.

## 일꾼의 사본

일꾼은 사본을 `~/hivemux-swarm.noindex/` 아래(그 아래에 마스터 경로 그대로)에 둡니다. 그래서 그 Mac 의 작업 폴더와
섞이지 않고, Spotlight 도 색인하지 않습니다. 이름이 `.noindex` 로 끝나는 폴더는 색인하지 않으므로 첫 복사와
`node_modules` 때문에 `mds` 가 바빠지지 않습니다. 출력의 경로는 마스터 경로로 바꿔 돌려줍니다. 일꾼 설정에
`root = "/"` 를 두면 마스터와 같은 경로를 쓰고, 그 경로에 일꾼 자신의 파일이 있으면 그 사본만 `~/hivemux-swarm.noindex/`
아래에 둡니다. 일꾼 자신의 파일은 건드리지 않습니다. 14일 동안 쓰지 않은 사본은 지웁니다.

## 시험

`tests/run`은 가짜 일꾼(127.0.0.1의 sshd, Docker가 있으면 Linux 컨테이너)을 띄우고 위의 모든 경우를 돌립니다. 배정,
종료 코드, 결과 가져오기, 실행 중 일꾼 사라짐, 취소, 멈춘 배정 담당, 훅, 포트 중계, Docker입니다.

## 라이선스

MIT
