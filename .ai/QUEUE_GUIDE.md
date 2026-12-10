# Volitelná GitHub Queue

Queue přenáší samostatné zadání z ChatGPT v prohlížeči do místního
gpt2codex a vrací stručný výsledek do stejného Issue. Pro přímou práci
používej dál Codex CLI, místní GUI/Console nebo existující relaci. Queue
použij na výslovnou žádost o delegování.

## Připrav a vytvoř Issue

1. V projektovém `AGENTS.md` najdi přesné lokální Project ID. V prohlížeči
   si jej nech potvrdit uživatelem, pokud jej zadání neuvádí. Registrace
   workspace pouze identifikuje projekt. Možnost běhu závisí na místní
   konfiguraci Queue, povoleném autorovi a režimu. Při neznámé dostupnosti
   ji označ za neověřenou a ověř ji u místního operátora.
2. Zkopíruj povinné hodnoty a přesný formát z [reference Issue](QUEUE_ISSUE_FORMAT.md).
   Do zadání vlož cíl, nezbytný výchozí stav, rozsah a zakázané operace,
   očekávané testy a Definition of Done (DoD). Uveď potřebné vstupy, přesné
   relativní cesty a požadované výstupy. Verzi nebo stav worktree uváděj,
   pokud na něm záleží. Codex má vycházet z aktuálního worktree a zachovat
   rozpracované změny.
3. Po výslovném pokynu vytvoř Issue v soukromém
   [Pitriss/gpt2codex-queue](https://github.com/Pitriss/gpt2codex-queue/issues).
   Použij formulář na GitHubu nebo stávající GitHub konektor s pluginem
   `gpt2codex`. Když konektor nemá zápis nebo přístup k repozitáři, připrav
   titulek a tělo pro ruční vytvoření. Po potvrzeném zápisu předej číslo a
   odkaz na Issue. Zdrojový repozitář slouží k práci na zdrojích.

Projektová paměť, historie chatu a soubory jiných projektů se nesdílejí.
Všechny potřebné informace předej výslovně v rámci vybraného projektu.
Do Issue, komentářů, dokumentů, patchů ani výstupů nevkládej hesla, tokeny,
soukromé klíče, privátní konfiguraci ani jiné tajné údaje.

## Schválení a spuštění

- **Vytvoření Issue** zpřístupní návrh místnímu workeru. Samo o sobě
  neschvaluje spuštění.
- **Ruční schválení** uděluje místní operátor po kontrole projektu, režimu,
  obsahu, vstupů a otisku požadavku. Změny schváleného zadání vyžadují
  nové projednání s operátorem.
- **Preapproval** je nepovinná žádost podle reference. Platí jen při
  prvním přijetí žádosti a při splnění výslovně nastavených místních
  podmínek. Bez nich rozhoduje místní operátor. Výchozí návrh žádost
  vynechává. ChatGPT ani Codex místní nastavení nemění.
- **Spuštění** nastává po převzetí schválené úlohy místním workerem.
  Schválený stav sám nepotvrzuje běh. Při přerušení nebo neznámém stavu
  požádej operátora o ověření. Úlohu automaticky neopakuj.

## Vstupy a výstupy

Pro patche použij `### Prilohy`, pro textové vstupy `### Dokumenty`.
[Reference Issue](QUEUE_ISSUE_FORMAT.md) určuje pořadí, podobu odkazů,
otisky, povolené zdroje, formáty a limity. Vstupy náleží stejnému Issue.
Ověř SHA-256 přesných bytů včetně konců řádků. Pro náhradu vstupu použij
nový zdroj a znovu ověř schválení. Běžné webové uploady a odkazy v zadání
worker tímto způsobem nestahuje.

Pro publikaci výstupu v zadání výslovně požaduj konkrétní textové soubory
a jejich relativní cesty v poli `artifacts` finálního reportu. Bez
takového požadavku použij prázdný seznam. Platí limity z reference a
místní pravidla pro bezpečné cesty a obsah. V režimu pouze pro čtení lze
žádat o schválené předání existujícího souboru v mezích pravidel. Vytvoření
nového souboru vyžaduje zápisové oprávnění.

Po úspěšné publikaci worker připojí ke stejnému Issue samostatný komentář
s názvem, číslem, velikostí a SHA-256 artefaktu. ChatGPT jej může zkusit
načíst pomocí čísla Issue a reference `artifact:N`, pokud má konektor
přístup k příslušnému rozhraní GitHub Issue Artifacts a privátnímu
repozitáři. Při stažení ověř velikost a otisk před použitím souboru.
Publikace i načtení závisí na oprávněních a dostupnosti preview API.
Komentář s metadaty sám soubor neobsahuje. Pokud publikace nebo načtení
selže, uveď konkrétní stav a nech místního operátora ověřit soubor nebo
zvolit povolený způsob ručního předání. Lokální soubor, log ani celý
transkript se vytvořením Issue pro prohlížeč nezpřístupní.

## Vyhodnoť výsledek

Přečti v témže Issue komentáře důvěryhodného workeru. `G2C-QUEUE/1` je
potvrzení se stavem, otiskem schváleného požadavku a dostupným návratovým
kódem. `G2C-HANDOFF/1` přidává stručný přehled práce, změněné soubory,
testy a omezení. Spáruj stejné Issue a plný `request_sha256` z potvrzení
s `Request SHA256` z handoffu. Pokud máš místně potvrzený otisk schválené
verze, ověř shodu i s ním. Otisk se váže k požadavku a podle použitých
vstupů i k ověřeným přílohám. SHA-256 jednotlivého souboru je samostatný
údaj. Chybějící či neshodné komentáře nebo náhradní handoff bez věcného
výstupu označ jako neověřené.

`DONE` s návratovým kódem nula popisuje dokončení procesu. Splnění DoD
posuď podle věcných výsledků a testů. Chybějící nebo nespouštěné testy
označ jako neověřené. `FAILED` nebo nenulový kód mohou zanechat částečnou
práci. U `UNKNOWN` může chybět ověřený kód. Stav publikace souborů
vyhodnoť samostatně.

## Text pro globální instrukce ChatGPT

> Když výslovně požádám o delegování do gpt2codex Queue, použij plugin
> gpt2codex a stávající GitHub konektor. Ověř přesné Project ID, drž se
> kontextu daného projektu a připrav samostatné zadání bez tajných údajů.
> Možnost spuštění a schválení ověřuje místní operátor. Při běžné práci
> pokračuj v aktuálním chatu nebo přímém místním workflow.

## Podklady pro další vydání pluginu

Při budoucí synchronizaci soukromého pluginu předej Skills tuto referenci
a aktuální [formát Issue](QUEUE_ISSUE_FORMAT.md) jako společné zdroje.

- **delegate-task** — použít přesné ID, formát a soukromé Queue repo.
  Vyžádat výslovnou delegaci, připravit nezávislé zadání, rozlišit
  vytvoření Issue, místní schválení a skutečný běh. Nežádat preapproval
  bez výslovného pokynu.
- **inspect-result** — párovat potvrzení a handoff podle Issue a úplného
  otisku, hodnotit podmínky dokončení podle důkazů a přiznat chybějící
  report nebo testy. Stav publikace souborů uvádět zvlášť.
- **artifact-transfer** — používat manifesty z reference, ověřovat
  přesné byty, předem pojmenovat požadované výstupy a respektovat skutečné
  možnosti konektoru i preview API. Při chybě předat konkrétní stav
  operátorovi. Zachovat izolaci projektů a ochranu citlivých údajů.
