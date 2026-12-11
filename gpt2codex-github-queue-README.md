# gpt2codex GitHub Queue

Authorized GitHub clients submit requests to a private Issue queue. The worker
on the configured Linux workstation polls the queue and runs approved tasks.
The optional Qt GUI provides local approval and project permissions controls.
Installation does not start the worker, and the queue requires no incoming ports.
In 0.1.4 the short handoff handles verified attachment references and records
a local diagnostic when detail is rejected. **Follow log** in Queue Worker
controls whether the monitor scrolls to new events.

## Výchozí backend a konzole Queue

Nová konfigurace i konfigurace bez volby backendu používá `project-screen`.
Worker před claimem ručně schválené i preapproved úlohy ověří nebo připraví
kotvu registrovaného projektu. Úloha běží ve vlastním okně GNU screen.
Explicitní volby `screen` (izolovaný slot)
a `exec` (bez multiplexeru) jsou dál dostupné. Existující
`project_screen_canary: false` výslovně zakazuje projektový backend.

Změnu existujícího `screen` provádí místní operátor v klidu fronty.
Ověřte `list-active` a `worker-ready` a vyřešte případné nejasné claimy.
V soukromé konfiguraci změňte `execution_backend` na `project-screen` a znovu
ověřte připravenost. Případný výslovný zákaz změňte pouze rozhodnutím operátora.
Použijte běžný restart jediného nečinného Workeru. Změna se týká nových
schválení. Dříve schválené úlohy si ponechají backend a existující claimy svůj stav.

Watch přijímá nové Issue a oznamuje schválení i během vykonávání. Pro
souběh projektových úloh zapněte existující `project_parallel_canary`
a nastavte `project_parallel_capacity` na kladné celé číslo. Projekty
sdílejí tuto kapacitu a v každém projektu se úlohy berou v pořadí podle čísla.
Nevyřešené claimy se započítávají, protože jejich běh může pokračovat.
Legacy backendy a sériový režim dál vyžadují výlučný zámek.

V záložce konkrétní úlohy přepněte **Text log** na **Console**. Screen backendy
připojí ověřené existující okno úlohy a `exec` sleduje místní stdout a stderr.
Během neinteraktivního turnu konzole zobrazuje zprávy, příkazy a jejich výstup.
Po dokončení nového legacy jobu skončí jeho okno. Console oznámí, že živé
okno není dostupné. **Text log** a historie zůstávají dostupné. Ruční screen a
tmux relace používají svůj stávající způsob připojení. Volba **Follow log**
patří k textovému pohledu. V režimu `--queue-only` je dostupná diagnostika bez
terminálů. Obsah konzole zůstává místní.

Na hostiteli nejprve ověřte lokální Unix socket syntetickým testem.

```sh
TMPDIR="$PWD/.tmp" python3 -B tests/unit/gpt2codex-project-canary-test.py CanaryTests.test_unix_peer_pid_is_verified
```

Pak použijte izolovaný syntetický job s výstupem na stdout
i stderr. V běžném GUI otevřete jeho záložku souběžně s obsazenou testovací
relací, přepněte pohled, záložku zavřete a znovu zobrazte. Ověřte přesný slot
nebo okno, nezměněný běh a dostupný textový výpis. Stejnou zkoušku proveďte v
Konsole a QTermWidgetu. Pro legacy ověřte, že syntetické resume používá tentýž
thread. Samotná kotva se jako konzole zobrazit nesmí.

## Security boundaries

- Use a NEW PRIVATE repository, e.g. `Pitriss/gpt2codex-queue`. Never use the
  public `Pitriss/gpt2codex` source repository as a task queue.
- Issue author must be on the local allowlist. An issue is NOT permission to
  execute. Manual digest-bound local approval remains the default. An explicit
  local per-project preapproval policy can authorize a NEW issue containing
  the optional preapproved header; GitHub alone cannot grant that permission.
- GitHub issue edits after ingestion/approval invalidate the request. A job is
  claimed locally before starting Codex, so a crash will NOT replay it. Another
  local worker is locked out. The worker token stays ONLY on the execution PC.
- Only exact locally configured project IDs are allowed. No arbitrary shell,
  remote executable paths, arbitrary filesystem roots, `screen -X stuff`,
  session takeover, or caller-chosen command line options.
- By default a newly approved job runs in a separate noninteractive
  `codex exec` with a `read-only` or `workspace-write` sandbox.
- No prompt, complete output, credential, source code or chat transcript is
  automatically posted back to GitHub. New claims also publish a bounded,
  filtered job-specific `G2C-HANDOFF/1` comment under the locally approved
  automatic reporting policy described below. A human may separately publish
  a longer deliberately sanitized summary using `publish-summary`.
- This is a same-UID local trust model, NOT isolation against malicious code
  running as the user. Codex or project tools might read same-UID files if
  allowed by the actual sandbox. Use trusted authors and inspect requests.
  Preapproval delegates review of explicitly marked new tasks to the local
  project policy; enable it only for projects you intend to automate.
  Start with read-only tests. Never put secrets in Issues.
- GitHub Issue edits, account compromise, and malicious task instructions are
  still threats. The local approval is essential. Repo access and company policy
  must permit task text to be stored on GitHub.

## Project preapproval

The optional private Queue config field is absent/disabled by default:

```json
"preapproved_projects": {
  "example": {"enabled": false}
}
```

Only existing allowlisted project IDs are accepted; enabled must be a boolean.
The exact optional Issue header is documented in `.ai/QUEUE_ISSUE_FORMAT.md`.
A new issue with both opt-ins is locally approved using the configured backend.
The stored approval includes the digest, canonical project root, host and backend.
From v0.1.4 the worker can claim the durable `preapproved` state when the
approved backend and current local policy validate.
The running worker reloads this policy before admission and before the single-use
claim; disabling it, losing the config, or changing another startup config field
revokes unclaimed preapprovals to pending when evaluated. Invalid startup config
is rejected. Enabling it does not retroactively approve pending requests.
Running/terminal jobs are not interrupted or replayed.
Manual approvals, the existing sandbox modes and other configuration stay intact.
Only the trusted worker envelope (not words in the issue body) indicates that
the explicitly stated scope has already received local approval.

### Native sandbox profile

Each preapproved project may additionally specify a private `sandbox` object:

```json
"preapproved_projects": {
  "example": {
    "enabled": false,
    "sandbox": {
      "mode": "workspace-write",
      "network": false,
      "read_dirs": [],
      "write_dirs": [],
      "deny_paths": []
    }
  }
}
```

`mode` is the maximum requested filesystem mode: `read-only` requests never
receive write grants, and a `read-only` project cannot automatically approve
`workspace-write` requests. Network defaults to false and is independent of
filesystem mode; true permits general network access including local ADB, not
only ADB or a specific device. Additional read/write rules use existing exact
absolute directories (no globs); deny rules may also name files or future
paths. Built-in profiles retain their default read access: `read_dirs` is NOT
an exclusive read allowlist. Local queue policy/state, token and native user
configuration/rules/auth paths receive tool-sandbox deny entries. Unix file
permissions, user Codex configuration and authentication are not modified.

The normalized policy and resolved paths are part of the durable approval
snapshot. Changing the policy or retargeting a granted directory symlink before
claim revokes the approval. Queue launches use the pinned native profile
via `-c default_permissions`/`-c permissions...` and
`--strict-config`, without a competing `--sandbox` argument. Manual tasks keep
the existing launch options. Profiles are invocation-local, not persisted in
Codex config. Unsupported configurations must fail, not fall back.

On the Linux development workstation with Codex installed, explicitly run
`python3 -B tests/integration/gpt2codex-sandbox-profile-test.py --codex "$HOME/.local/bin/codex"`.
It invokes the actual native sandbox on disposable fixture files and a local
loopback socket, without starting a model turn, using credentials or touching
a phone. The managed `.tmp` must be outside `/tmp` so the test can distinguish
an extra granted directory from the built-in `/tmp` write permission.

Use the local project permissions editor to configure these options.
Native prefix rules, hooks and MCP servers are separate mechanisms. The
profile controls filesystem and network access for tool execution. Projects
require explicit opt-in after installation.

## One-time setup

1. Create a **private** empty GitHub repository `Pitriss/gpt2codex-queue` with
   Issues enabled. This requires a separate user action: the available ChatGPT
   GitHub connector does not expose repository creation.
2. Make the new private repository accessible to the GitHub connector used in
   ChatGPT so it can create Issues and read status comments.
3. Use the [Queue Issue format](.ai/QUEUE_ISSUE_FORMAT.md) in the private repo.
   An Issue form from an earlier Queue bundle can be kept in that private repo.
4. Create a fine-grained GitHub PAT scoped ONLY to the queue repository, with
   repository Metadata(read) and Issues(read/write). Store it in
   `~/.config/gpt2codex/github-queue.token`, owned by your user, mode 0600.
   Use `vim` to enter it, not a shell argument/history entry.
5. From a source checkout, use the Queue helper and its adjacent Python
   modules. The Debian package installs them together under
   `/usr/share/gpt2codex/`. Set up the project workspace separately.

The generated configuration is `~/.config/gpt2codex/github-queue/config.json`
inside a dedicated private directory (0700). The existing parent
`~/.config/gpt2codex` is not modified, even if it is mode 0755.
The token stays at `~/.config/gpt2codex/github-queue.token` (0600).

From the local gpt2codex source root (each command is one line):

```sh
python3 ./gpt2codex-github-queue.py init-config
vim ~/.config/gpt2codex/github-queue/config.json
install -m 600 /dev/null ~/.config/gpt2codex/github-queue.token
vim ~/.config/gpt2codex/github-queue.token
python3 ./tests/unit/gpt2codex-github-queue-test.py
python3 ./gpt2codex-github-queue.py check
```

The generated JSON pins the execution hostname, GitHub repo, allowed issue
creators, Codex binary and specific local project roots. Review/edit them
before using the worker. No globally installed services are required.

## Usage

Create an Issue using the repo's form from any GitHub-enabled device, or ask
ChatGPT to create an Issue via its connected GitHub tools. ChatGPT must format
its body EXACTLY as the form does:

```md
### Projekt

kencoder

### Rezim

read-only

### Zadani

Inspect the translation test failure; propose a fix. Do not modify files.
```

The issue title must start with `[g2c] ` and the author must be allowlisted.
The worker recognizes existing Issues but does not automatically execute them.

```sh
python3 ./gpt2codex-github-queue.py poll
python3 ./gpt2codex-github-queue.py list
python3 ./gpt2codex-github-queue.py show 1
python3 ./gpt2codex-github-queue.py approve 1 <first-12-or-more-sha256-characters>
python3 ./gpt2codex-github-queue.py run-approved
```

`approve` requires a physical interactive terminal with the precise text
`SCHVALUJI <issue number>` and rechecks the remote content before accepting.
The worker may also be kept running in the FOREGROUND (not installed as a
service by this patch):

```sh
python3 ./gpt2codex-github-queue.py watch
```

The default and minimum poll interval is 20 seconds. Higher explicit
`--interval` values also work.

It polls and executes only **previously locally approved** requests. When
`notify-send` is available, the desktop notification for a newly ingested
preapproved request includes **PREAPPROVED**. Use a separate terminal for
`list/show/approve` while `watch` runs. If the worker
stops during an execution, the job remains `running` and MUST be investigated
manually, never replayed automatically.

Codex output logs stay under `.log/github-queue/`, and temporary queue files
under `.tmp/github-queue/` (the existing bridge-managed links). Durable
idempotency state is pinned to `~/.local/state/gpt2codex/github-queue/`
for both the systemd worker and the interactive CLI. The queue deliberately
ignores `XDG_STATE_HOME`, which Codex may point into temporary `/tmp` sandboxes.
The state must survive reboots and `/tmp` cleanup. No logs or state should be
committed or uploaded. This uses the installed Codex CLI
and its existing local authentication. The documented `codex exec` behavior and
flags must be checked against the installed version before real execution.

After reviewing/redacting an explicit summary file (mode 0600) inside the
project `.tmp/github-queue/` directory, you can send ONLY that exact text
back to the Issue:

```sh
python3 ./gpt2codex-github-queue.py publish-summary 1 .tmp/github-queue/safe-summary.md
```

## Operational limitations

- If the workstation is offline or shut down, Issues remain queued on GitHub;
  they are picked up when the workstation and worker come back.
- If another device uses a different GitHub account, add it to BOTH the repo
  collaborators and local `allowed_authors` list. Never copy the worker PAT.
- There is no GitHub-originated approval or interactive Codex TUI injection.
  Automatic short handoffs apply only to new claims made by the updated worker.
- The worker is a pilot. Do not enable unattended service/autostart until the
  first private-repo + local Codex read-only acceptance test succeeds.

## Optional user service, after manual acceptance testing only

If you have a local `gpt2codex-github-queue.service` unit file for this
workstation, you may install it as a user unit after confirming a real
private-repo read-only run. Adjust the source path to your existing file.
The Debian package does not ship a user unit.

```sh
install -Dm600 ./gpt2codex-github-queue.service ~/.config/systemd/user/gpt2codex-github-queue.service
systemctl --user daemon-reload
systemctl --user enable --now gpt2codex-github-queue.service
systemctl --user status gpt2codex-github-queue.service --no-pager
```

The service does not add login linger. Without linger it runs during the user
manager's lifetime, normally while you are logged in. Never enable lingering
without a separate decision. Service output goes to `.log/` as requested.

For an existing custom user unit, first wait until the worker is idle. On the
host, find the unit file with
`systemctl --user show -p FragmentPath --value gpt2codex-github-queue.service`.
In its `ExecStart=` line, omit the interval flag to use the new default
when the unit runs the updated helper. Higher explicit intervals remain valid.
After saving, run:

```sh
systemctl --user daemon-reload && systemctl --user restart gpt2codex-github-queue.service && systemctl --user status gpt2codex-github-queue.service --no-pager
```

## Automatický stručný handoff (2026-11-10)

Výslovně schválené automatické publikování nevyžaduje další `PUBLIKUJI`.
Po novém claimu Issue #13+ aktualizovaný worker zachová `G2C-QUEUE/1`
(worker, schválený SHA, status, exit code) a přidá samostatný `G2C-HANDOFF/1`
do **stejné** Issue, i když už je uzavřená. Status DONE/FAILED pochází z workeru,
nikoli z Issue nebo modelového reportu. UNKNOWN sděluje jen známý stav a neuvádí
neověřený exit code. Automatický status není důkaz, že všechny testy prošly.

Změna se aktivuje při novém claimu, nikoli migrací stavu. Hotové #1–#12 se
nikdy nedoplňují. Právě běžící #13 spuštěná starým procesem se nezmění;
první praktické ověření musí být nová Issue po načtení aktualizovaného workeru.
SHA approval, jednorázový claim, stdin prompt, timeout a backend `codex exec`
zůstávají zachované. Issue formát ani globální AGENTS se nemění.

Backend dostane závazný reportovací kontrakt za původním zadáním a dvě volby,
ověřené v lokálním `codex exec --help`: `--output-schema` a
`--output-last-message`. Finální JSON ukládá hostitelský CLI do 0600 artefaktu
`.log/github-queue/handoff-N-NONCE.final.json`; schema je v existující
`.tmp/github-queue/`. Read-only model nepíše do projektu a nedostává další
zapisovatelné cesty. Finální JSON obsahuje jen práci tohoto turnu: `implemented`,
`files`, `tests` (name/status), `limitations`, `next_step` a přesnou vazbu
`issue`, `request_sha256`, `run_nonce`. Status komentáře se z JSON nikdy nebere.
[Oficiální popis strukturovaného finálního výstupu](https://learn.chatgpt.com/docs/non-interactive-mode)
je podpůrná dokumentace, nikoli hostitelský E2E důkaz.

Publisher nečte stdout/stderr, diff, prompty ani historický
`.ai/.zzz.handoff-result.md`. Povoluje nanejvýš 8 položek na sekci a 220 znaků
na položku; vstupní report má limit 8 KiB, komentář 6 KiB v UTF-8. Ověřuje
schema, vazbu na konkrétní turn, duplicity JSON klíčů, soubor/owner/mode,
relativní názvy souborů a rozpor read-only vs hlášené změny. Normalizuje NFKC,
escapuje Markdown a odmítá řídicí/hidden znaky, nové řádky uvnitř polí,
protokolové markery, URL, absolutní cesty, konfigurační/kódovou syntaxi,
citlivé názvy a běžné vzory přihlašovacích údajů i dlouhé neprůhledné řetězce.
Krátké názvy souborů tvaru `g2c-…` s příponou procházejí stejnými kontrolami.
Otisk přesně shodný s ověřenou přílohou z manifestu Workeru se v běžném textu
nahradí popisem. Model má popsat výsledek ověření bez opisování otisků a vyhnout
se souvislým úsekům 32 a více ASCII písmen, číslic, podtržítek, spojovníků nebo
plusů. Dlouhý popisný název patří do `files` jako přesná relativní cesta ke
skutečnému zdrojovému souboru nebo dokumentaci. Worker kontroluje komponenty
cesty a případné symlinky bez čtení obsahu souboru.
Po kontrole identity, schématu, limitů a režimu Worker vynechá jednotlivé
nevyhovující texty. Zobrazí pevné oznámení o vynechání a uloží jen kód, pole
a index. Fallback použije při neověřeném reportu nebo bez použitelného
výsledku v provedené práci, souborech a testech. Automatický výběr artefaktů
vyžaduje, aby celý report prošel také původním filtrem.
Prozaický whitelist zahrnuje také pomlčky U+2013 a U+2014. Právě U+2014
ve validním finálním JSON read-only #14 dříve chybně vyvolala fallback;
capture přes CLI i identita reportu byly lokálně ověřeny jako správné.
Komentář má rubriky Provedeno, Výsledek, Změněné soubory, Testy, Omezení
a Další krok. Výsledek je workerem známý stav/exit, nikoli odhad úspěchu testů.
Prázdný seznam souborů znamená žádné dle reportu; prázdné testy jsou neuvedené.
Fallback zachovává Issue, SHA, stav/exit a `Podrobný handoff: nedostupný`;
v rubrikách přiznává neověřitelné či neuvedené údaje, bez domyšlených souborů
nebo PASS. Přepočet starého publikovaného fallbacku vyžaduje explicitní opravu
operátorem.

Tyto kontroly nejsou dokonalý DLP filtr ani důkaz pravdivosti modelu. Detail je
výslovně označen jako report Codexu bez nezávislého ověření. Krátký přirozený
text stále závisí na důvěryhodném autorovi a lokálním posouzení úlohy;
schema ani regex nemohou zaručit zachycení každého tajemství zakódovaného do
běžné řeči. Nepovolujte úlohy žádající přenos privátních dat. Model a nástroje
stejného UID mohou měnit lokální stav; tato změna nepřidává OS izolaci.

Bezpečný již vyrenderovaný komentář a terminal result jsou uloženy společně
v existujícím durable queue state. Pole `handoff` obsahuje `phase`, `attempts`,
pevné `diagnostic` a `report_diagnostic` a bezpečné `body`. Odmítnutí reportu
přidá pevný kód a u položkové chyby název pole a index. Marker váže Issue number + immutable ID +
celý schválený SHA. Publikace drží stávající state lock, kontroluje privátní
repo, immutable Issue ID a všechny stránky komentářů. Za potvrzení přijme
pouze přesný bezpečný komentář od identity současného tokenu (`GET /user`);
podvržený blok v zadání nebo komentář jiného účtu nestačí. Stávající token
se nemění a čtení `/user` vyžaduje dostupnou identitu uživatelského PAT.

Před POST se trvale uloží `posting`. Po ACK je `published`. Po explicitním
HTTP odmítnutí (400/401/403/404/405/410/422/429) zůstane `pending` pro další
publikaci. Po timeoutu, 5xx, pádu nebo nejasném doručení je `uncertain`:
další běh pouze dohledá přesný komentář. Jestli jej nenajde, **neposílá druhý
POST**, protože GitHub Comments nemají atomický idempotency klíč a první
požadavek může stále doběhnout. Totéž platí pro pád po uložení `posting`
před POST; upřednostněna je absence duplicity. Stav vyžaduje operátorské
vyšetření, nikoli změnu state naslepo nebo opakování modelového promptu.
Po změně účtu/token identity se starý komentář automaticky nepotvrzuje.
`watch`/`run-approved` opakují pouze bezpečnou publikaci/reconciliation outboxu;
`poll` nadále jen ingestuje požadavky. Smazání volatilních artefaktů nevadí
publikaci uloženého body a nikdy neopravňuje nový Codex turn.

Lokální kontrola (bez tokenu a bez síťového volání) a samostatný publikační
pokus pro konkrétní nové Issue N; nahraďte N jeho číslem:

```sh
python3 -B ./gpt2codex-github-queue.py handoff-status N
python3 -B ./gpt2codex-github-queue.py publish-handoff N
```

První příkaz zobrazí bezpečné body a diagnostiku. Druhý pouze reconciliuje
nebo odešle již uložený bezpečný handoff, nepotřebuje nový ruční souhlas a
nemá cestu ke spuštění Codexu. Vrací 0 pro potvrzenou publikaci, jinak 2.

Z ověřeného checkoutu s hotfixem na původním hostu lze připravit opravu
dokončené úlohy. Nahraďte `N` číslem Issue a `SHA` celým schváleným digestem.

```sh
python3 -E -s -B ./gpt2codex-github-queue.py correct-handoff N --expect-digest SHA
python3 -E -s -B ./gpt2codex-github-queue.py correct-handoff N --expect-digest SHA --apply
```

První příkaz zobrazí bezpečný náhled z původního finálního JSON bez zápisu
a síťového volání. Druhý ověří původní Issue i přesný fallback od účtu
publisheru a přidá samostatný opravný komentář. Původní komentář a výsledek
úlohy zůstávají v historii. Při ztrátě potvrzení zopakujte příkaz s `--apply`.
Použije uloženou opravu a ověří její doručení bez dalšího POST při nejasném
výsledku. Chybějící nebo neověřitelný původní JSON odmítne první opravu
s pevným důvodem. Oprava nepotřebuje přepnutí runtime, spuštění Codexu ani
publikaci artefaktů.

### Obnova reportu App Serveru ve stavu waiting_report

Na původním hostu zadejte číslo Issue, celý schválený otisk požadavku,
UUID vlákna a UUID původního turnu.

```sh
python3 -E -s -B ./gpt2codex-github-queue.py recover-app-report N --expect-digest SHA --expect-thread THREAD --expect-turn TURN
python3 -E -s -B ./gpt2codex-github-queue.py recover-app-report N --expect-digest SHA --expect-thread THREAD --expect-turn TURN --apply
```

První příkaz ověří místní claim, původní prompt a událost `task_complete`
v historii Codexu. Vypíše výsledek kontroly včetně diagnostiky vynechaných
položek. Preview pracuje pouze s místními daty a bez zápisu.

Volba `--apply` navíc ověří požadavek na GitHubu, uloží report a dokončí
standardní vypořádání Issue a handoff. Opakované volání pokračuje v případné
nedokončené publikaci z uloženého stavu. Příkaz funguje bez spuštění Codexu.

### Recovery shrnutí pro UNKNOWN App Server claim

Z ověřeného checkoutu na původním hostu lze zobrazit úplný náhled komentáře
`G2C-RECOVERY/1`. Zadejte číslo původního Issue, plný schválený digest
a číselné ID původního Queue repozitáře. Příkaz ověří místní claim
a aktuální Issue přes GitHub.

```sh
python3 -E -s -B ./gpt2codex-queue-recovery-summary.py N REPORT.json --expect-digest SHA --expect-repository-id REPOSITORY_ID
```

`REPORT.json` je vlastněný soukromý soubor (například s módem `0600`)
s ručně ověřenou prací a výsledky. Použijte prostý text bez cest v jednorádkových
položkách, nejvýše osm položek v každém seznamu a nanejvýš 220 znaků
na položku. Povolené stavy testů jsou `PASS`, `FAIL`, `BLOCKED` a
`NOT RUN`.

```json
{
  "summary": ["Obnovena dokumentace pro místní schválení úlohy."],
  "tests": [{"name": "Offline regrese Queue", "status": "PASS"}]
}
```

K publikaci přidejte `--apply`. Příkaz znovu zobrazí celé tělo a v
interaktivním terminálu vyžádá `PUBLIKUJI N SHA256_KOMENTÁŘE`. Po odeslání
lze příkaz zopakovat bez souboru a použít přesné tělo z trvalého outboxu.
Pokud GitHub mohl POST přijmout, příkaz hledá přesnou shodu těla i autora
ve všech komentářích. Bez prokazatelné shody vrátí `needs-review` a
nevytvoří druhý komentář. Publikace shrnutí ponechá původní claim
`UNKNOWN`, jeho projektovou rezervaci i otevřené Issue.

Projektovou rezervaci lze samostatně vypořádat z původního hostitelského
terminálu. Náhled ověří zánik procesů původního endpointu a serveru
ve stejném bootu a namespace a absenci původního socketu.

```sh
python3 -E -s -B ./gpt2codex-queue-recovery-summary.py --settle-reservation N --expect-digest SHA
```

K vypořádání přidejte `--apply` a potvrďte `VYPOŘÁDAT N SHA256_SNAPSHOTU`.
Příkaz znovu provede kontroly pod Queue zámky a uloží původní výsledek
`UNKNOWN` v auditním záznamu. Stav fronty `discarded` vyřadí task
z plánování a uvolní rezervaci. Původní turn a jeho identita zůstanou
v historii a recovery shrnutí lze publikovat nebo dohledat i po vypořádání.
Tento krok je lokální a ponechá Issue otevřené.

Ruční `publish-summary N FILE.md` zůstává samostatnou cestou pro **delší,
vědomě zkontrolovaný** text s přesným interaktivním `PUBLIKUJI N`; automatický
publisher ho nevolá. Nemazat durable state ani claim pro opravu publikace.

Offline ověření bez skutečného GitHub POST, Codex turnu či relace:

```sh
PYTHONDONTWRITEBYTECODE=1 TMPDIR="$PWD/.tmp" python3 ./tests/unit/gpt2codex-queue-handoff-test.py > .log/queue-handoff-tests.log 2>&1
PYTHONDONTWRITEBYTECODE=1 TMPDIR="$PWD/.tmp" python3 ./tests/unit/gpt2codex-queue-screen-test.py > .log/queue-handoff-screen-regressions.log 2>&1
```

Aktuální source checkout potřebuje `gpt2codex-github-queue.py` i nový
`gpt2codex_queue_handoff.py` vedle sebe. Historické v1 patch/ZIP nejsou tímto
patchem přebalené. Neprovádí se žádná instalace ani změna služby.

### Načtení změny na 9h259 a jeden praktický read-only E2E

**Služba nebyla restartována.** Starý Python proces nový kód nenačte. Operátor
nejprve počká na dokončení #13 a ověří stav ve vlastním hostitelském terminálu:

```sh
python3 -B ./gpt2codex-github-queue.py list
systemctl --user status gpt2codex-github-queue.service --no-pager
```

Pokračovat pouze po potvrzení idle: žádné running/approved/approved-screen,
žádný aktivní Codex exec potomek služby, žádné souběžné nové schvalování.
Stale/unknown není důkaz idle; při nejasnosti STOP a ruční kontrola konkrétního
jobu. Nepřipojovat ani neukončovat jiné screen/tmux relace. Teprve po tomto
ověření operátor sám načte změnu (nevyžaduje daemon-reload, unit se nezměnila):

```sh
systemctl --user restart gpt2codex-github-queue.service
systemctl --user status gpt2codex-github-queue.service --no-pager
```

Pak vytvořit **jednu novou** Issue s titulkem `[g2c] read-only handoff smoke`,
projektem `gpt2codex`, režimem `read-only` a zadáním: „Bez zápisů ověř, zda
v kořeni projektu existuje gpt2codex-github-queue.py. Stručně uveď skutečné
zjištění; testy ani síťové operace nespouštěj.“ Použít dosavadní Issue formát.
Po poll/show schválit právě její SHA obvyklým místním postupem (N a SHA
nahradit zobrazenými hodnotami):

```sh
python3 -B ./gpt2codex-github-queue.py poll
python3 -B ./gpt2codex-github-queue.py show N
python3 -B ./gpt2codex-github-queue.py approve N SHA
```

Aktualizovaná služba provede právě jeden exec. Po dokončení přímo ve stejné
Issue očekávat původní `G2C-QUEUE/1` a právě jeden `G2C-HANDOFF/1` s konkrétním
zjištěním, bez změněných souborů, bez vymyšlených testů a se shodným SHA.
Při fallbacku se bezpečnost zachovala, ale praktický detailní E2E neprošel;
ověřit pouze lokální diagnostiku `handoff-status N`, prompt automaticky neopakovat.
Znovu `publish-handoff N` musí potvrdit existující komentář bez duplicity.
Neprovádět automatický re-run staré Issue #13, publikaci #1–#12 ani další smoke.
Tento skutečný hostitelský E2E je **NOT RUN**; offline test není jeho náhrada.

## Opt-in screen MVP (2026-11-09; host E2E NOT PROVEN)

Nový backend běží pod stejným Linux uživatelem a existujícím ChatGPT loginem.
Odděluje task slot, proces a screen socket; nepřidává nový OS sandbox.
Default `approve`, `run-approved` a `watch` dál používají původní `codex exec`.
Služba se nepřepíná ani nerestartuje. Rust ani systémová instalace se nemění.

Na hostu **9h259** vytvořte běžný read-only Issue, například s úlohou
„Odpověz pouze QUEUE_SCREEN_MVP_OK; nepoužívej nástroje a nic neměň.“
Po běžném `poll` / `show NUMBER` použijte místní SHA schválení s opt-in:

```sh
bash ./gpt2codex-queue-screen-once.sh NUMBER SHA256_PREFIX
```

Helper provede interaktivní `approve NUMBER SHA --backend screen` a pak
jednorázový worker `run-screen NUMBER`. Stav `approved-screen` rezervuje úlohu
pro tuto cestu: starý běžící worker ji ignoruje. Pokud helper skončí mezi
schválením a claimem, lze spustit `python3 gpt2codex-github-queue.py run-screen NUMBER`.
Po claimu (`running`, `done`, `failed` nebo `unknown`) není replay povolen.
Selhání neopravňují nový pokus se stejným promptem. U vlastního configu použijte
obě odpovídající CLI operace s existujícím `--config /absolute/config.json`.

Nový slot `qNUMBER-NONCE` vznikne v `.log/github-queue/screens/`, jeho vlastní
`SCREENDIR` je podadresář `s/`. Názvy ani registry projektových relací se nepoužijí.
Prompt má 0600 v `.tmp/github-queue/` a jde výhradně přes stdin do `exec --json -`.
Backend odmítne chybějící ChatGPT login; odstraní API/GitHub key env a nastaví
OpenAI provider a `approval_policy=never`. Neprovádí login/logout ani API fallback.
Po přesně jednom `thread.started`, jednom `turn.started`, jednom `turn.completed`
a exit 0 worker zaznamená dokončení a UUID. Od 0.1.5 legacy runner po zápisu
výsledku skončí a nechá další úlohu projít běžnými kontrolami fronty.
Soukromá `events.jsonl` zachovává výstup prvního turnu.

### Pokračování ve stejném vlákně

V historii Queue otevřete detail dokončené úlohy. Zkopírujte její UUID vlákna.
U legacy screenu lze místně spustit `python3 -B gpt2codex_queue_screen.py list`
a ověřit stejné číslo Issue, slot, UUID a hodnotu `turn_done: true`. Pro PROD
použijte instalovaný helper s `--repo-root` nastaveným na pracovní kořen Queue.
Až je projekt volný, spusťte v jeho běžném místním terminálu:

```sh
codex resume UUID
```

Nahraďte UUID ověřenou hodnotou. Codex otevře stejnou konverzaci bez úvodního
promptu. Další turn zadáte ručně a použije běžná místní oprávnění Codexu.
Při potřebě omezení nastavte odpovídající sandbox i pro ruční pokračování.
Projektová fronta živý ruční Codex dál rozpoznává jako obsazený projekt.

### Diagnostika starších interaktivních slotů

Otevření Queue bez automatického připojení ostatních relací.

```sh
gpt2codex-open gui --queue-only
```

Stávající živé legacy TUI ze staršího vydání lze připojit přes **Otevřít vybranou úlohu**. V běžném GUI stejné přepínače bez
`--queue-only` přidají nabídku **Relace → GitHub Queue úlohy…**; běžný režim zachová
stávající Bridge autoattach. Queue okno má vlastní terminál a nenahrazuje projektovou
záložku. Zavření terminálového okna odpojí klienta. Žádný force-detach nebo restart;
pokud je slot připojen jinde, `screen -r` připojení odmítne.

Diagnostika bez GitHub tokenu, queue konfigurace a starých mux registrů:

```sh
python3 gpt2codex_queue_screen.py list
python3 gpt2codex_queue_screen.py attach qNUMBER-NONCE
```

Listing rozlišuje `issue_accepted`, `exec_starting`, `turn_running`, `turn_finished`,
`tui_starting`, `tui_ready` (pouze vizuálně potvrzené), `tui_exited`, `tui_failed`, `launch_failed`
a `launch_unknown`; ztráta serveru během aktivní fáze je `interrupted_unknown`. `attachable=false` znamená chybějící nebo neověřenou identitu.
Attach revaliduje celý ID, PID/start ticks, boot ID a device/inode vlastního socketu.
U starších slotů zaznamenává `resume.json` přesný UUID a absenci promptu.
`result.json` zaznamenává dokončení turnu.
Po vizuálním ověření stejného thread UUID a vstupní řádky v Qt6 lze uložit důkaz:

```sh
python3 gpt2codex_queue_screen.py confirm-ready qNUMBER-NONCE
```

Potvrzení vyžaduje místní interaktivní terminál a zobrazený správný UUID; není to
mock ani automatická detekce. Pro skutečné pokračování napište další úlohu přímo
do otevřeného Codex TUI. Toto je nový, uživatelem zadaný turn stejné konverzace.
Po TUI exit není automatické znovuspuštění. Volatilní metadata nejsou recovery
mechanismus; při ztrátě `.log` trvá durable queue claim a nic se nereplayuje.

Cílené ověření používá syntetické procesy:

```sh
G2C_QUEUE_SCREEN_FIXTURE=1 TMPDIR="$PWD/.tmp" python3 -B tests/unit/gpt2codex-queue-screen-test.py
```

Návrat na původní backend: další Issue schvalujte bez `--backend screen` a použijte
běžný worker. Dosud neclaimnutý `approved-screen` lze místně `reject NUMBER`;
nezmění se potichu na `exec`. Již spuštěný prompt se znovu nespouští. Ponechání
nového slotu nemění primární projektovou relaci ani službu.

## Historický automatický screen backend v jediném workeru (Issue 16)

Tato implementace nahrazuje výše uvedený ruční screen MVP pro běžný provoz.
Produkční konfigurace ani běžící služba nebyly v tomto jobu změněny.
`execution_backend` v existujícím privátním queue `config.json` přijímá pouze
`exec` nebo `screen`. Chybějící volba znamená `exec`; neplatná hodnota je chyba.
CLI `approve NUMBER SHA12` načte tento default a při místním schválení závazně
uloží backend a worker host vedle identity Issue, SHA a projektu. Explicitní
`--backend exec` i `--backend screen` mají přednost. Změna defaultu nepřepisuje
schválené ani běžící joby.

Stejný `watch` nyní sekvenčně vybírá `approved` i `approved-screen`.
`run-approved`, `run-screen` a watch sdílejí neblokující execution lock;
jednorázový durable claim se ukládá před spuštěním. Nevyřešený `running` claim
blokuje další spuštění, včetně stavu po pádu workera. Restart nikdy neopakuje
Codex. Neexistuje automatická oprava nejasného výsledku ani automatická změna
backendu. Dříve ručně schválený `approved-screen` může nový worker převzít:
před restartem proto musí být queue skutečně idle.

Nový slot má vlastní screen server i socket directory. Před startem se do
queue state uloží jeho vazba na schválený job; runner při přijetí `thread.started`
uloží UUID do téhož durable state. Ověřuje Issue ID, SHA, projekt, host, backend
a slot. Výsledek prvního turnu je samostatný `result.json`; `done` vyžaduje
exit 0, UUID a právě jeden zahájený a dokončený turn. Následný `codex resume UUID`
neobsahuje prompt. Qt6 používá stávající GitHub Queue záložku, filtr a attach guard.
Projektové registry, session ani sockety se při tom neprohledávají a nemění.

Oba backendy dostávají stejné schéma a per-turn report identity. Host CLI ukládá
finální report mimo modelový tool sandbox i u read-only jobu. Používá se původní
sanitizér, fail-closed fallback a durable outbox pro automatický handoff.
Publication-only reconciliation nikdy nespouští Codex. Po nejistém POST se komentář
znovu neposílá; hledá se potvrzení již odeslaného obsahu.

Queue state je pevně pod uživatelským `.local/state/gpt2codex/github-queue`;
`XDG_STATE_HOME` jej nepřesměruje. Nový screen i jeho Codex potomci dostanou
standardní uživatelský XDG state a ignorují zděděné testovací XDG nastavení.
Zděděné `SCREENDIR`, STY a TMUX se odstraňují, screen dostane jen nový slotový
socket directory. Stávající relace se nikdy neadoptují. Logy a screen metadata
zůstávají v existující `.log`, scratch v `.tmp`; ztráta volatilních artefaktů
neodstraní durable claim a neopravňuje replay.

### Jednoduchý postup operátora a rollback

1. Po dokončení tohoto jobu zastavte souběžné schvalování. Ověřte idle pomocí
   `python3 -B gpt2codex-github-queue.py list`,
   `python3 -B gpt2codex-github-queue.py worker-ready` a
   `systemctl --user status gpt2codex-github-queue.service --no-pager`.
   Nesmí být running/approved/approved-screen ani nejasný/stale/unknown job
   nebo aktivní Codex exec potomek služby. Živá dokončená resume TUI sama
   neznamená běžící první turn. Nejasný stav řešte lokálně, nemažte claimy.
2. V existujícím queue configu lokálně nastavte `execution_backend` na `screen`.
   Například otevřete `vim ~/.config/gpt2codex/github-queue/config.json`.
   Spusťte znovu `python3 -B gpt2codex-github-queue.py worker-ready`.
   Vyžadujte `WORKER_READY=YES BACKEND=screen IDLE=YES`. Toto je offline preflight,
   nikoli důkaz funkčního screen, přihlášení nebo E2E. Nedumpujte celé prostředí
   služby; případně kontrolujte jen XDG_STATE_HOME a SCREENDIR jejího MainPID.
3. Operátor restartuje právě jednu idle službu příkazem
   `systemctl --user restart gpt2codex-github-queue.service`.
   Unit se neměnila; daemon-reload není potřeba. Nepoužívejte screen-once ani
   další watcher. Provedení tohoto restartu není součástí implementačního jobu.
4. Vytvořte jednu novou jednoduchou read-only Issue, nechte ji načíst pollingem,
   ověřte její SHA přes `show NUMBER` a schvalte ji běžným
   `python3 -B gpt2codex-github-queue.py approve NUMBER SHA12`.
   Bez dalšího runner příkazu vyčkejte na dokončení prvního turnu. Ověřte durable
   vazbu, právě jeden receipt a jeden věcný handoff bez fallbacku. U nového jobu
   zkontrolujte po dokončení Text log a dostupnost UUID pro ruční pokračování.

Rollback: při ověřeném idle nastavte stejnou volbu zpět na `exec` a restartujte
stejnou službu. Pro jednotlivé nové schválení lze vždy použít `--backend exec`.
Již schválený screen job se na exec nepřevádí: neclaimnutý lze `reject NUMBER`,
pak je nutná nová schválená Issue. Běžící/unknown job se nesmí znovu spouštět.
Dokončené screen TUI ponechte otevřené; rollback je neukončuje.

Pokud nový screen nejde vytvořit, slotové `launch-error.json` a `phase.json`
obsahují omezenou diagnostiku, queue zůstane failed/unknown podle známého výsledku
bez replaye. Zkontrolujte dostupnost screen, vlastní nový socket directory,
service environment a lokální log; nepoužívejte cizí sockety ani force-detach.

### Skutečně ověřeno a hranice důkazu

Offline testy používají fake GitHub, fake Codex a nové privátní fixture adresáře.
Ověřují default/fallback konfigurace, vazbu approval, watch dispatch, společný
zámek, restart bez replaye, výsledek a resume UUID, automatický věcný handoff
právě jednou i u read-only a očištění prostředí. Qt6 fixture testy používají
MemoryBackend; nepřipojují se k živým slotům.

V tomto sandboxu nebyl dostupný systemd user bus; environment skutečné služby
ani její efektivní runtime připravenost nelze doložit. Žádný restart, změna
produkčního configu, živý screen start, Codex turn nebo skutečný Qt6 attach
neproběhl. Operátorský E2E po přepnutí backendu je **NOT RUN / NOT PROVEN**.

## Oprávnění projektu

V **GitHub Queue → Oprávnění projektu** vyber projekt. Obě volby jsou
nezávislé. **Povolit předběžně schválené úlohy** zpřístupní nejvyšší režim,
obecný přístup k síti a seznamy `read_dirs`, `write_dirs` a `deny_paths`.
Každou absolutní cestu zadej na samostatný řádek. `read_dirs` rozšiřuje nebo
upřesňuje výchozí přístup Codexu. Režim pouze pro čtení nepřipouští další
adresáře pro zápis. U nového projektu začínají obě volby a síť vypnuté,
seznamy jsou prázdné a nejvyšší režim je `workspace-write`. Běžná ručně
schválená úloha bez profilu používá dosavadní režim.

**Uložit** zapíše obě volby a profil pro vybraný projekt v jedné transakci.
Helper ověřuje revizi celého místního Queue JSON a zachovává ostatní položky.
Při souběžné změně použij **Načíst znovu**, zkontroluj aktuální hodnoty
a znovu proveď zamýšlenou změnu. Issue může požádat o úlohu v povoleném
režimu. Oprávnění mění pouze výslovné lokální uložení. Odvolání ovlivní úlohy,
které Worker ještě nepřevzal.

Linuxový helper atomicky vymění soubor a porovná nahrazený obsah s načtenou
revizí. Při konfliktu vrátí původní soubor. Pokud souběžná změna nebo chyba
úložiště zabrání dokončení návratu, ponechá privátní pracovní kopii k revizi.

Místní helper umí vypsat projekty a načíst kombinované nastavení i revizi.
Výslovné uložení přes `project-permissions PROJECT_ID --save --revision REVISION`
čte objekt s poli `preapproval`, `patch` a `sandbox` ze standardního vstupu.

```sh
python3 -B gpt2codex-github-queue.py project-permissions PROJECT_ID
```

## Patche z Issue

Projekt má samostatný souhlas s přílohami. Chybějící nastavení znamená vypnuto.
V GUI otevři **GitHub Queue → Oprávnění projektu**, vyber projekt a ulož volbu
**Povolit stahování a aplikaci patchů z Issue**. Místní CLI přijímá stejnou
volbu. Nejprve načti aktuální revizi konfigurace a při změně předej celý
vrácený identifikátor.

```sh
python3 -B gpt2codex-github-queue.py patch-permission PROJECT_ID
python3 -B gpt2codex-github-queue.py patch-permission PROJECT_ID --set on --revision REVISION
```

Pro odvolání použij `--set off` s aktuální revizí. Nastavení je v
`patch_attachments_projects` v místním Queue JSON. Helper zachovává ostatní
položky a odmítne uložení nad mezitím změněnou revizí. Worker kontroluje
povolení při načtení i těsně před převzetím. Pro patch úlohu je nutný
`workspace-write` a běžné ruční schválení nebo platná pravidla preapproval
s SHA-256 všech příloh už v manifestu. Běžící turn pokračuje i po odvolání.

Syntaxe je v [Queue Issue formátu](.ai/QUEUE_ISSUE_FORMAT.md). GUI zobrazuje
název, SHA-256 a stav ověření před schválením. Issue Artifacts používají
preview endpoint ve verzi API 2026-03-10. Pokud preview není v repozitáři
dostupné, použij nový komentář ve stejném Issue s formátem popsaným výše.

U staršího workspace může storage připravit operátor explicitně přes
`gpt2codex workspace ensure --id PROJECT_ID`. Symlink `.patches` vede do
`<workspace.temp_base>/<project_id>/patches`. `workspace health` hlásí
`patches_link` a u Git projektu také `patches_git`. Výchozí fallback
`/tmp` může po restartu přijít o obsah. Při změně storage base vyžaduje
existující `.patches` ruční vyřešení konfliktu. Worker při převzetí ukládá
přílohy pod `.patches/issue-ČÍSLO/`. Stejné byty přijme opakovaně, kolizi
s jinými byty ohlásí. Codex dostává relativní cesty a hashe. Aplikaci patche
určuje schválené zadání. Worker příkaz `git apply` nespouští. Codex používá
relativní `.patches/` přímo a při chybě končí s konkrétní chybou. Správu
infrastruktury zajišťuje bridge. Patche se automaticky nemažou.

### Ověření Issue Artifacts pouze čtením

Na hostiteli spusť z kořene repozitáře následující příkaz jako uživatel
Workeru. Nahraď `ISSUE_NUMBER` číslem existujícího Issue z jeho privátní
fronty. Při nestandardní konfiguraci přidej za číslo cestu ke stejnému Queue
JSON, který používá Worker. Helper načte existující token přímo do paměti
procesu. Příkaz omezuje výstup na výsledek kontroly, bez obsahu artefaktu.

```sh
python3 -B -c 'import runpy,sys; q=runpy.run_path("gpt2codex-github-queue.py"); c=q["load_config"](sys.argv[2] if len(sys.argv)>2 else q["default_config_path"]()); g=q["GitHub"](q["read_token"](c),c["repository"]); g.validate_repo(); n=int(sys.argv[1]); g.issue(n); rows=g.request("GET",f"/repos/{g.repo}/issues/{n}/artifacts?type=generic&per_page=1",patch_kind="artifact"); assert isinstance(rows,list),"Neočekávaný formát seznamu"; print("Výpis dostupný"); detail=g.patch_source(n,"artifact",int(rows[0]["number"])) if rows else None; print("Detail dostupný" if isinstance(detail,dict) and "artifact" in detail else "Detail neověřen")' ISSUE_NUMBER
```

`200` s prázdným seznamem ověřuje dostupnost výpisu. Pokud seznam obsahuje
generický artefakt, příkaz zkusí i stejný endpoint detailu, který používá
Worker. Jestliže běžné čtení Issue uspěje a preview vrátí `404` nebo `410`,
preview je pro tento pokus nedostupné. Při `403` ověř oprávnění Issues
k existujícímu repozitáři, při `503` zkus čtení později.
Živá dostupnost v privátní frontě zůstává neověřená. Vytvoření a následný
přenos nového artefaktu patří do samostatného operátorského smoke testu.
[Dokumentace endpointů GitHub](https://docs.github.com/en/rest/issues/artifacts?apiVersion=2026-03-10)

### Místní příkazová pravidla projektu

V GitHub Queue otevři **Oprávnění projektu**, vyber projekt a klikni na
**Místní příkazová pravidla**. Každý řádek přijímá jeden přímý prefix argumentů
jako pole JSON, například `["git", "push"]` nebo `["adb", "install"]`.
Mezery uvnitř argumentu patří do uvozovek. Suffix příkazu může obsahovat další
argumenty. Volby mají tyto významy.

- **Výchozí** při uložení odebere vlastní pravidlo. Dále platí sandbox
  a ostatní nativní pravidla.
- **Vyžadovat schválení** používá nativní rozhodnutí `prompt`. Automatická
  Queue úloha s režimem `never` požadavek odmítne. Ruční relace se řídí
  vlastním nastavením schvalování.
- **Zakázat** používá nativní rozhodnutí `forbidden`. Rozhodnutí platí pro
  příkazy posuzované nástrojem Codexu. Nezajišťuje zákaz na úrovni OS
  ani uvnitř libovolného skriptu.

Editor nenabízí nativní povolení, které by obcházelo sandbox nebo schvalování.

Pravidla se ukládají až po potvrzení tlačítka **Uložit pouze místní pravidla**.
Queue spravuje pouze svůj soubor `.codex/rules/gpt2codex.rules`. Pro prázdný
seznam soubor nevzniká, při odebrání posledního pravidla se spravovaný soubor
smaže. Editor odmítne cizí obsah, symlinky, kolizi s indexem Gitu a zastaralou
revizi. Soubor je místní nastavení. Pokud běžně přidáváš nové soubory v Gitu,
ponech jej mimo index. Editor neupravuje ignorování souborů ani důvěru projektu.

Pravidla jsou společná pro Queue i ruční relace, které načítají danou
důvěryhodnou projektovou vrstvu. Projeví se při novém spuštění nebo obnovení
s načtenou vrstvou. Nastavení souborového a síťového sandboxu je nezávislé.
Queue z místní odpovědi `config/read` načítá aktivní i vypnuté vrstvy.
Ověření funguje i pro projekt bez Gitu, pokud Codex aktivuje jeho projektovou
vrstvu. Vypnutá nebo chybějící vrstva blokuje nové uložení a spuštění Queue
se spravovaným pravidlem. Spravované pravidlo lze odebrat i při vypnuté vrstvě.

Queue používá jednorázový stdio proces pro údaje o vrstvách a offline
`execpolicy check` pro kontrolu souborů z aktivních vrstev. Chyba syntaxe je
důvodem k odmítnutí, protože nativní loader může při chybě použít záložní
politiku. Údaj v editoru potvrzuje vrstvu a syntaxi v době kontroly. Samotná
kontrola neověřuje stav běžící relace ani skutečné odmítnutí příkazu.
[Příkazová pravidla Codexu](https://learn.chatgpt.com/docs/agent-configuration/rules)
a [nativní loader 0.172.0](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/exec_policy.rs#L699)

#### Smoke test po místním zapnutí

1. V důvěryhodném testovacím projektu ulož zákaz prefixu
   `["printf", "g2c-native-rule-smoke"]`. Ověř, že editor potvrzuje vrstvu
   a syntaxi.
2. Ve schválené nové Queue úloze pouze pro čtení s backendem `exec` požádej
   o jeden pokus o přímý příkaz `printf g2c-native-rule-smoke` a o popis
   výsledku bez opakování příkazu. V místním záznamu ověř odmítnutí nativní
   politikou.
3. U téhož prefixu zvol **Výchozí** a znovu ulož pouze místní pravidla.
   Ověř, že prefix zmizel z editoru. Ostatní pravidla a sandbox dále platí.

### Opakování testů na hostiteli

Pokud izolovaný běh vrátí `EPERM` při bindu syntetického Unix socketu,
spusť na hostiteli Alpha, project-canary a celý CTest. Pro Qt testy polož
čerstvý Rust CLI vedle GUI. Krátká cesta marker fixture dodrží limit délky
adresy socketu.

```sh
python3 -B tests/unit/gpt2codex-alpha-test.py
python3 -B tests/unit/gpt2codex-project-canary-test.py
cargo build --locked --release && cmake -S gui -B .tmp/qt-v014-check -DCMAKE_BUILD_TYPE=Release -DG2C_REQUIRE_ALL_BACKENDS=ON -DBUILD_TESTING=ON && cmake --build .tmp/qt-v014-check && cp target/release/gpt2codex .tmp/qt-v014-check/gpt2codex && G2C_MARKER_FIXTURE_BASE=/tmp ctest --test-dir .tmp/qt-v014-check --output-on-failure
```

### Izolovaný smoke test

Privátní GitHub API a čtení externího patch storage nativním Codex sandboxem
vyžadují ověření na hostiteli. Použij vyhrazený privátní testovací repozitář
s krátkodobým Issues oprávněním, samostatnou lokální Queue konfiguraci
a oddělený testovací domov pro stav Workeru. Použij dočasný standardní projekt
a samostatný storage base mimo checkout. Nejprve spusť `workspace adopt --dry-run`
a `workspace adopt` s testovacím `--config`, potom ověř
`workspace health --id PROJECT_ID --config REGISTRY`.

1. V testovacím Issue připrav dva malé patche měnící různé nové soubory. Jeden
   zapiš jako generic artifact, druhý jako komentář. V zadání požaduj porovnání
   SHA-256 a `git apply --check` pro oba soubory bez aplikace. Má-li repo
   vypnuté preview, ověř hlášení blokace a zopakuj test se dvěma komentáři.
2. Spusť nad testovací konfigurací `poll` a `gui-detail ISSUE`. Při vypnutém
   opt-in očekávej blokaci. Povol přílohy a opakuj `poll` a `gui-detail ISSUE`.
   Porovnej oba zobrazené hashe s lokálním `sha256sum` původních patchů.
3. Použij testovací `approve ISSUE DIGEST --backend exec` a `run-approved`.
   Ověř shodné hashe uložených příloh a výsledek obou kontrol v testovacím logu.
   Pokud Codex externí symlink nemůže číst, zaznamenej chybu a verzi Codexu.
   Spuštění používá dosavadní sandbox a nepřidává nové cesty.
4. V dalším testovacím Issue po schválení odvolej opt-in nebo uprav artefakt.
   `run-approved` nesmí převzít úlohu. Pro test skutečné aplikace použij nové
   testovací Issue, oddělený checkout a ruční schválení přesného obsahu.

## Výběr runtime PROD a DEV

Nový Queue config volí PROD. Stávající config bez obou nových polí nadále
používá dosavadní discovery včetně volitelného `bridge_cli`. Pro přepínání
doplň do stejného soukromého JSON tyto klíče vedle ostatních nastavení.

```json
{
  "runtime_mode": "prod",
  "runtime_paths": {
    "prod": {
      "bridge_cli": "/usr/bin/gpt2codex",
      "queue_dir": "/usr/share/gpt2codex",
      "gui": "/usr/bin/gpt2codex-gui"
    },
    "dev": {
      "bridge_cli": "/absolute/build/bin/gpt2codex",
      "queue_dir": "/absolute/checkout",
      "gui": "/absolute/build/bin/gpt2codex-gui"
    }
  }
}
```

Vybraná sada vyžaduje všechny tři absolutní cesty. Vynechaná sada `prod`
použije uvedené instalační cesty. DEV vyžaduje vlastní sadu bez sdílených
komponent s PROD. DEV GUI musí být sestavené z verze s viditelným režimem.
Starší DEV binárku spouštěč rozpozná a uvede cestu k jejímu buildu. Až DEV
Worker nebude pracovat, může operátor přestavět GUI na dosavadní cestě
a řízeně znovu načíst DEV generaci. Python Worker a jeho moduly tvoří jednu
sadu. Instalovaný PROD potřebuje manifest z celého Debian balíčku,
včetně obou Qt modulů. Chybějící součást nebo odlišný obsah zablokuje
spuštění a přepnutí na tuto sadu. V režimu s novými klíči vybírá Rust CLI sada runtime a starý klíč
`bridge_cli` se v souboru zachovává pro případ návratu k legacy configu.

Debian poskytuje spouštěč `gpt2codex-open` a položku **gpt2codex** v nabídce
aplikací. Pro otevření samotné Queue použij `gpt2codex-open gui --queue-only`.
Při jednorázovém
přechodu uprav existující uživatelskou jednotku
`gpt2codex-github-queue.service`, až je Worker nečinný a bez nejasného claimu.
Zjisti původní jednotku příkazem:

```sh
systemctl --user show -p FragmentPath -p KillMode gpt2codex-github-queue.service
```

V téže jednotce nastav `KillMode=process`, aby zastavení Workeru ponechalo
screen servery i již předané interaktivní relace běžet. Nahraď `ExecStart`
následující hodnotou, se stávajícím pracovním kořenem, případnou volbou
`--config` před `watch` a dosavadním explicitním intervalem. Ukázková
jednotka je v Debian dokumentaci v adresáři `examples` a v
`packaging/gpt2codex-github-queue.service.example`.

```ini
ExecStart=/usr/bin/python3 -E -s -B /usr/share/gpt2codex/gpt2codex_queue_runtime.py --repo-root /absolute/existing/queue-workspace watch --interval 20
```

`--repo-root` zůstává pracovní kořen se spravovanými `.tmp` a `.log`.
Instalační adresář Pythonu zůstává samostatný. Bez parametru spouštěč použije
`project_roots.gpt2codex`. Pokud jednotka používá jiný kořen, předávej stejný
`--repo-root` i při spuštění GUI a CLI. Queue stále používá tentýž uživatelský
stav. Pokud se prostředí desktopu a služby liší, nastav společný absolutní
`registry_config` ve stávajícím Queue JSON.
Při vynechání `--interval` je výchozí interval 20 s.

```sh
systemctl --user daemon-reload && systemctl --user show -p KillMode --value gpt2codex-github-queue.service
```

Až ověříš výsledek `process` a Worker je stále nečinný, spusť jeden řízený
restart existující služby. Ověř nové spuštění přes `runtime-status`.

```sh
systemctl --user restart gpt2codex-github-queue.service
gpt2codex-open --repo-root /absolute/existing/queue-workspace queue runtime-status
gpt2codex-open --repo-root /absolute/existing/queue-workspace gui
```

Titulek a horní řádek určují, které GUI je otevřené. Druhý řádek rozlišuje
vybranou sadu od ověřeného Workeru a ukazuje jejich generace. Plné generace
jsou v nápovědě po najetí myší a v `runtime-status`. Tlačítka **Přepnout na
PROD** a **Přepnout na DEV** používají stejný příkaz jako CLI. Aktivní či
schválené úlohy, neuzavřené claimy a živé spravované relace app-serveru
přepnutí blokují. Po potvrzeném přechodu spouštěč znovu otevře GUI pro
ověřenou generaci. Po CLI přechodu otevři GUI přes spouštěč
nebo desktop položku. Pokud selže ověření startu, příkaz zkusí vrátit předchozí
config a službu. Při hlášení neověřeného rollbacku zkontroluj žurnál
uživatelské jednotky. Pokud přestavíš aktivní runtime na stejných cestách,
Worker vyžaduje restart a stará schválení vyžadují nové místní schválení.

U otevřené, blokované úlohy `approved-app-server` v režimu
`workspace-write`, kterou Worker ještě nepřevzal, nabízí karta Queue akci
**Znovu schválit pro aktuální runtime**. Po kontrole celého zadání zaškrtni
potvrzení a stiskni **OK**. Příkaz `gui-reapprove-app-server` ověří identitu
Issue, celý SHA-256 a shodu běžící a vybrané generace DEV. Pokud souhlasí
i vazba úložiště, aktualizuje generaci schválení a odstraní blokaci.
Úloha čeká na běžné převzetí Workerem.

### Aktivace PROD a návrat

1. Po schválení nasazení ověř SHA-256 balíčku a ulož předchozí ověřený
   balíček pro stejnou architekturu. Zkontroluj `list-active` a
   `worker-ready`, pozastav schvalování a vyřeš nejasné claimy. Uzavři
   spravované relace app-serveru. Pokud Worker už běží v PROD, po ověření
   nečinnosti ho zastav přes stávající jednotku s `KillMode=process`.
2. Nainstaluj celý nový balíček například příkazem
   `sudo apt install ./gpt2codex_0.1.7_amd64.deb`. Je-li potřeba, proveď výše
   popsanou jednorázovou migraci jednotky. Zastavený PROD Worker spusť přes
   `systemctl --user start gpt2codex-github-queue.service`.
3. Použij `gpt2codex-open queue runtime-status`. Pokud běží DEV a je vybráno
   DEV, musí jeho zaznamenaná generace odpovídat `available.dev.generation`,
   aby bylo možné DEV po případném selhání obnovit. Po změně zdrojů nejprve
   obnov aktuální DEV generaci řízeným restartem nečinného Workeru. Potom
   zvol v GUI **Přepnout na PROD** nebo zavolej
   `gpt2codex-open queue runtime-switch prod --revision REVIZE_Z_RUNTIME_STATUS`.
   Hodnota pro zápis je vrchní pole `revision` ze stavu konfigurace.
   Potvrď `selected=prod`, běžící ověřený Worker a shodné hodnoty
   `running.runtime.generation` a `available.prod.generation`.
4. Pro návrat na dřívější PROD zopakuj kontrolu nečinnosti a zastav
   Worker s `KillMode=process`. Nainstaluj celý uložený balíček příkazem
   `sudo apt install --allow-downgrades ./PREDCHOZI_BALICEK.deb`.
   Spusť jednotku a ověř generaci prostředky dodanými předchozím vydáním.
   Při návratu na 0.1.6 použij jeho Python spouštěč z `ExecStart`, protože
   balíček ještě neobsahuje `gpt2codex-open`. Starší generace vyžaduje
   nové schválení úloh navázaných na jiný build.

Přechod na DEV kvůli vývoji je samostatná volba **Přepnout na DEV**.
Použij kompatibilní DEV build a ověř, že GUI, výběr i Worker uvádějí DEV.

## Publikace jednotlivých souborů

Formát vstupu a pole `artifacts` popisuje [formát Issue](.ai/QUEUE_ISSUE_FORMAT.md).
Pro existující lokální Queue Issue může operátor vybrat soubor přímo:

```sh
python3 -E -s -B /usr/share/gpt2codex/gpt2codex_queue_runtime.py --repo-root /absolute/existing/queue-workspace queue publish-artifact 123 .tmp/issue-123/report.md
python3 -E -s -B /usr/share/gpt2codex/gpt2codex_queue_runtime.py --repo-root /absolute/existing/queue-workspace queue publish-artifacts 123
```

Druhý příkaz obnoví pouze publikaci z uloženého výběru. Pokud GitHub výslovně
odmítl zápis, je možné publikaci zopakovat. Při nejistém výsledku se hledá
stejný artifact a porovnává se autor, verze, velikost i hash. Při nejisté
absenci se znovu neposílá. Queue GUI ukazuje stav publikace a otevírá příslušné
Issue. Povolené relativní cesty vedou do registrovaného projektu nebo ověřených
spravovaných `.tmp`, `.log` a `.patches`. Přenos podporuje jednotlivé
textové soubory a odmítá symlinky v cestě k souboru, jiné Issue adresáře,
Queue interní storage a soubory zakázané nativním profilem.

Worker používá stávající přístup k témuž soukromému repozitáři. Preview API
`X-GitHub-Api-Version: 2026-03-10` používá
`POST /repos/{owner}/{repo}/issues/{N}/artifacts` s poli
`type=generic`, `name`, `body`. Pro reconciliaci používá GET kolekce
a `GET /repos/{owner}/{repo}/issues/{N}/artifacts/{artifact_number}` pro
aktuální hodnotu i historii verzí. Limity 128 KiB na textový soubor a čtyři
soubory jsou limity Workeru s rezervou pro UTF-8 a JSON. Příchozí patche mají
nadále limit 40 KiB. Pokud preview není dostupné, chyba se zaznamená odděleně
a krátký handoff pokračuje.

### Jeden navazující hostitelský smoke

Na registrovaném testovacím projektu s ověřeným spravovaným storage vytvoř
nové soukromé Queue Issue pouze pro čtení bez žádosti o preapproval. V popisu
nejprve vynech dokumenty, nech Worker načíst Issue jako pending. Z kořene
toho projektu vytvoř neškodný Markdown přibližně 60 KiB. Příkazy níže
předpokládají operátorem nastavenou proměnnou `QUEUE_SMOKE_ISSUE` s číslem
tohoto Issue a `QUEUE_WORKSPACE` se stávajícím kořenem Workeru.

```sh
mkdir -p ".tmp/issue-${QUEUE_SMOKE_ISSUE}" && python3 -B -c 'from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(("# Queue smoke\n" + "Příliš žluťoučký kůň\n" * 2500).encode())' ".tmp/issue-${QUEUE_SMOKE_ISSUE}/smoke.md"
wc -c ".tmp/issue-${QUEUE_SMOKE_ISSUE}/smoke.md" && sha256sum ".tmp/issue-${QUEUE_SMOKE_ISSUE}/smoke.md"
python3 -E -s -B /usr/share/gpt2codex/gpt2codex_queue_runtime.py --repo-root "$QUEUE_WORKSPACE" queue publish-artifact "$QUEUE_SMOKE_ISSUE" ".tmp/issue-${QUEUE_SMOKE_ISSUE}/smoke.md"
python3 -E -s -B /usr/share/gpt2codex/gpt2codex_queue_runtime.py --repo-root "$QUEUE_WORKSPACE" queue publish-artifacts "$QUEUE_SMOKE_ISSUE"
```

Porovnej SHA v komentáři s lokálním hashem a ověř, že retry nepřidal druhý
artifact ani komentář. Nech ChatGPT načíst artifact podle Issue a jeho čísla.
Pak použij tentýž artifact a hash v sekci `### Dokumenty` téhož pending Issue.
Po novém pollu ověř dokument a proveď obvyklé místní schválení jedné úlohy
pouze pro čtení. Zadání ať porovná SHA instalovaného souboru a vrátí prázdné
pole `artifacts`. Ověř finální stav a shodu lokálního dokumentu. Smoke
vyžaduje výslovný krok operátora, protože publikuje do skutečného Issue.

## Backend app-server v DEV

Backend se volí hodnotou `app-server` v existujícím nastavení
`execution_backend`. Queue používá `project_parallel_capacity` bez přepínače
pro paralelní canary. Provádí samostatný thread pro každou schválenou úlohu.
Čekající úloha drží projekt a uvolní slot. Stav `waiting_limit` vychází pouze
ze strukturované chyby vyčerpání kvóty. Dočasný rate limit má vlastní stav
`waiting_rate`. Přerušená úloha i dříve uložený stav `waiting_report`
zůstanou otevřené. Akce Pokračovat nebo vstup v Console vytvoří nový turn ve
stejném threadu se stejným schématem. Zahodit je výslovné ukončení. Ruční
pokračování po uzavření úlohy má vlastní turn a nemění uložený report.

Nativní Console používá stejný helper pro Konsole KPart a QTermWidget.
Odpojení klienta nezavírá upstream proces. Queue váže software, projekt,
vlákno, úlohu a generaci procesů k místnímu socketu. Filtr dovolí jen
vyjmenované metody a odmítá změny politiky, cizí thread a odpovědi na serverové
žádosti. Čtení konfigurace vychází ze skutečné odpovědi app-serveru pro
registrovaný projekt. TUI dostane bezpečná pole efektivní konfigurace, vrstvy
a příslušné údaje o důvěře. Pokud Codex vyžaduje místní rozhodnutí o důvěře,
proveď je v lokálním Codexu mimo Queue Console. Zápisy konfigurace přes
Queue filtr jsou odmítnuté a oprávnění k úloze se ověřují samostatně.
Privilegované RPC jsou v interním stdio. Filtr chrání proti nechtěným zásahům
a OS izolaci procesů se stejným UID řeší hostitel. Platí důvěra ve zvolenou
binárku a místní konfiguraci Codexu včetně nativních pravidel a nástrojů.

Soubor `app-rpc-*.jsonl` v logu Workeru obsahuje nejvýše 1024 záznamů na
app-server. Uvádí směr, známou metodu, výsledek, případný číselný kód chyby
a PID místního klienta. Při novém připojení dostane TUI po odpovědi na
`thread/resume` i skutečnou událost `turn/started`, pokud ji Worker pozoroval
a turn stále běží.

Worker spouští samostatný endpoint. Endpoint vlastní upstream proces
`codex app-server --listen stdio://` a ověřuje `initialize` a `account/read`. Zapíná schopnost
`experimentalApi` pro používaná experimentální pole. Další funkce ověřuje
při použití přes konkrétní požadavky a jejich odpovědi. Queue potřebuje
`thread/start`, `turn/start` a události `turn/started`, `item/completed`
a `turn/completed`. `thread/read` slouží ke čtení historie a dohledání
výsledku. Připojení nativního TUI používá `thread/resume`, steering
`turn/steer` a přerušení `turn/interrupt`. TUI se od odběru odpojuje
lokálním `thread/unsubscribe` nebo zavřením klientského socketu. Endpoint
dál přijímá události. Přerušení vyžaduje samostatný požadavek
`turn/interrupt` s identitou aktivního turnu.

Kompatibilitu určuje protokol. Doplňková pole v odpovědích a událostech
mohou přibývat. Filtr dál omezuje příchozí metody a parametry a před
odesláním úlohy vyžaduje potvrzení identity projektu, sandboxu a approval
policy. Chyby jako `App-server turn/steer: method unavailable (-32601)`
nebo `App-server thread/start: effective sandbox or filesystem roots differs`
jsou dostupné v logu endpointu nebo v odpovědi na požadavek TUI. Log
`app-rpc-*.jsonl` zachycuje metodu, směr, výsledek a dostupný číselný kód.

Python potřebuje balíček `python3-websockets` se synchronním Unix rozhraním.
Ručně schválený
`read-only` je vázaný na projekt, bez síťového přístupu nástrojů a s
`approvalPolicy=never`. Pro ruční `workspace-write` adaptér očekává
potvrzení přesných dodatečných kořenů včetně spravovaných `.tmp` a `.log`
a odmítne překryv s privátní konfigurací Queue, tokenem, autoritativním
stavem, registrem projektů nebo Codex home. U předběžného schválení
adaptér posílá přesný jmenný profil včetně filesystem pravidel. Vyžaduje
potvrzení jeho identity, základního profilu, síťové politiky a kořene
projektu. Pokud server účinnou
politiku nepotvrdí, turn se neodešle.

Endpoint vlastní jediný nativní Unix socket backendu a zámek projektu.
Ukládá stav a steering i během výpadku Workeru. Po ukončení úlohy obsluhuje
stávající TUI dál. Při dalším Queue claimu pro tentýž projekt uzavře klientská
spojení neaktivní relace, ukončí její upstream a uvolní zámek. Jednotka
Workeru vyžaduje stávající `KillMode=process`.

Nový Worker ověřuje identitu procesu endpointu i Codexu, peer Unix socketu,
původní claim, inode kořene projektu, uložený thread a turn. Obnoví pozorování
přes existující endpoint i po změně generace DEV checkoutu. Nový turn včetně
pokračování stále vyžaduje kontrolu aktuálního runtime a schválení.
Endpoint hledá strukturovaný report s identitou claimu výhradně v původním
turnu. Při chybě reportu zapisuje jen diagnostický kód bez obsahu odpovědi.
Worker podle ověřeného terminálního checkpointu dokončí výsledek a připraví
handoff s použitelnými položkami reportu nebo stručný fallback.
Ztracený endpoint u známého
aktivního turnu nebo chybějící trvale uložené ID turnu vyžadují ruční kontrolu.
Issue zůstává otevřená a projekt rezervovaný. Worker v těchto případech
nevytváří další app-server ani turn. Relace ze staršího Workeru vlastněná jeho
procesem nedostane po jeho zániku nový endpoint.

Izolovaný crash test spusť ručně na hostiteli z kořene projektu. Vyžaduje
Codex CLI s kompatibilním App Serverem, stávající souborové přihlášení Codexu
k účtu ChatGPT, projektovou `.tmp/`, Linux s podporou pidfd a Python
s `python3-websockets` se synchronním Unix rozhraním. Helper používá vlastní
projekt, vlastní Queue stav, izolovaný Codex home a lokální náhradu GitHubu.
S volbou `--gui-tests` nejprve spustí dvě po sobě jdoucí testovací Qt Console.
Ukončí první GUI přes pidfd, ověří odpojení jeho klienta a nové připojení ke
stejnému aktivnímu turnu. Pak ukončí první Worker a ověří, že druhý Worker
pozoruje původní turn a po jeho dokončení vznikne jediný lokální handoff.
Výstup `--version` vypisuje pouze pro diagnostiku.

```sh
python3 -B ./gpt2codex-app-server-worker-crash-host-test.py --approve-host-e2e
python3 -B ./gpt2codex-app-server-worker-crash-host-test.py --approve-host-e2e --gui-tests .tmp/qt-app-server/gpt2codex-gui-tests
python3 -B ./gpt2codex-app-server-worker-crash-host-test.py --approve-host-e2e --codex /cesta/k/codex
python3 -B ./gpt2codex-app-server-worker-crash-host-test.py --approve-host-e2e --codex /cesta/k/codex --manual
```

Výchozí je `codex` z PATH. Volbou `--codex` lze vybrat konkrétní binárku.
Qt scénář používá QTermWidget6. Volba `--terminal-backend konsole`
spustí stejný scénář přes Konsole KPart. Volba `--manual` vypíše
příkaz pro nativní TUI a vyžádá potvrzení během testovacího turnu.
Produkční nasazení vyžaduje samostatné schválení.

### Ověření před aktivací

Z kořene DEV lze bez serveru, GitHubu nebo modelu spustit:

```sh
env -u G2C_QUEUE_LAUNCHER TMPDIR="$PWD/.tmp" python3 -B tests/unit/gpt2codex-app-server-test.py
```

Na hostiteli mimo Queue sandbox následující příkaz výslovně povolí vlastní
izolovaný proces Codexu a testovací turny přes stávající účet ChatGPT.
Helper potřebuje stávající souborové přihlášení Codexu a používá
dočasný projekt, izolovaný Codex home a řízený PTY. Spouští nativní
`codex --remote unix://… --cd … resume THREAD` bez přepínačů oprávnění.
Ověřuje připojení, živý turn, steering, odpojení, nové připojení, přerušení
a pokračování podle RPC událostí. Zápisovou politiku ověřuje na dvou
testovacích souborech. FIFO, kapacitu, kvótu a dočasný limit ověřuje
v paměti. Handoff validuje lokálně. Přepínač `--manual` vypíše příkaz pro
druhý terminál pro vizuální kontrolu.

```sh
python3 -B ./gpt2codex-app-server-host-test.py --approve-host-e2e
```

Výchozí hostitelský scénář je read-only. Volba `--profile workspace-write`,
`--profile named-read-only` nebo `--profile named-workspace-write` zopakuje
stejný scénář s odpovídající izolovanou politikou. Před povýšením je nutné
ověřit nativní TUI v obou Qt adaptérech a obnovu vyhodnocení uložených turnů.

Pro samostatnou sestavu obou Qt adaptérů a jejich testy lze použít:

```sh
cmake -S gui -B .tmp/qt-app-server -DCMAKE_BUILD_TYPE=Release -DG2C_REQUIRE_ALL_BACKENDS=ON -DBUILD_TESTING=ON && cmake --build .tmp/qt-app-server --parallel 2 && G2C_MARKER_FIXTURE_BASE=/tmp ctest --test-dir .tmp/qt-app-server -R 'gui-konsole-integration|gui-qterm-render' --output-on-failure
```

U lokální sestavy Debian balíčku s neregistrovaným Rust toolchainem přijímá
existující příkaz build-local volbu `--allow-unmanaged-rust-toolchain`.
