# Formát Queue Issue

Titulek začíná přesně `[g2c] ` včetně mezery. V těle jsou povinné sekce
`### Projekt`, `### Rezim` a `### Zadani` v tomto pořadí a bez dalšího
úvodního textu. Použij přesné nadpisy bez diakritiky a prázdný řádek pod
každým nadpisem. V ukázce nahraď `txt-proc` přesným lokálním Project ID
povoleným v Queue. Režim je právě `read-only` nebo `workspace-write`
podle potřeb úlohy a místní politiky. Zadání musí být neprázdné a samostatné,
nejvýše 12 000 bytů UTF-8. Hodnotu `No response` worker odmítá. Celé tělo
Issue má limit 13 024 bytů UTF-8.
Při použití nepovinných sekcí je jejich pořadí `Schvaleni`, `Prilohy`,
`Dokumenty`, vždy za režimem a před zadáním.

## Vzor těla

```markdown
### Projekt

txt-proc

### Rezim

workspace-write

### Zadani

#### Cíl
Popis požadované implementace.

#### Výchozí stav
Co už existuje a funguje.

#### Rozsah změn
Co je dovoleno upravovat.

#### Omezení
Co se nesmí měnit.

#### Testy
Jak ověřit výsledek.

#### Definition of Done
Podmínky dokončení.
```

## Nepovinné předběžné schválení

Mezi sekce Rezim a Zadani lze vložit:

```markdown
### Schvaleni

preapproved
```

Jde pouze o žádost o předběžné schválení. Worker ji může schválit při prvním
přijetí jedině s výslovným lokálním povolením daného projektu. Bez něj se
použije ruční schvalování. Výskyt slova v textu zadání sám nic neschvaluje.
Zadání zůstává svázané s SHA256, projektem, hostem a backendem. Změny již
schválené úlohy jsou neplatné. Staré čekající úlohy se automaticky neschvalují.
Preapproval samo nerozšiřuje sandbox ani neruší zákazy mimo schválený rozsah.
Nativní profil oprávnění vybírá pouze místní konfigurace, nikoliv Issue.
Požadovaný Rezim nesmí překročit projektový limit; změna profilu před claimem
ruší dosavadní předběžné schválení. Síť a cesty nelze povolit textem zadání.

## Nepovinné přílohy patchů

Pro projekt s místním povolením a režimem `workspace-write` vlož před
`### Zadani` sekci `### Prilohy`. Pokud je uvedeno `### Schvaleni`, přílohy
následují po něm. Každý řádek má tvar `artifact:<číslo>` nebo
`comment:<ID>` a může končit jednou mezerou a 64 malými hexadecimálními
znaky SHA-256 přesných bytů. Pro preapproval je hash povinný u každé
přílohy. Bez hashů je možné ruční schválení nad ověřenou verzí.

```markdown
### Prilohy

artifact:2
comment:123456789

### Zadani

Ověř a aplikuj připojené patche podle schváleného rozsahu.
```

Artefakt musí být typu `generic` a musí patřit k témuž Issue. Pole `body`
se uloží v UTF-8 včetně původních konců řádků. Komentář musí patřit k
témuž Issue a pocházet od povoleného autora. Upravený komentář nahraď novým
komentářem s novým ID. Přesné tělo komentáře je dvouřádkové a může končit
jedním LF. Druhý řádek je kanonická standardní Base64 s paddingem bez
zalomení. Ukázka kódování bytů `abc` následovaných LF:

```text
g2c-patch-v1 uprava.patch
YWJjCg==
```

Povoleny jsou nejvýše čtyři přílohy po 40 KiB dekódovaného obsahu, každá
s jedinečným názvem s příponou `.patch`. Název začíná písmenem ASCII,
číslicí, podtržítkem nebo pomlčkou. Dále povoluje i tečku. Nejdelší název
má 120 znaků. Přílohy se načítají jen z explicitních referencí v manifestu
a z privátního Queue repozitáře. Běžné webové uploady a odkazy v zadání
tento formát nepodporuje.

## Textové dokumenty

Za případné `### Prilohy` a těsně před `### Zadani` vlož nepovinnou sekci
`### Dokumenty`. Každý dokument vyžaduje SHA-256 přesných bytů, i při ručním
schválení. Formát řádků je `artifact:ČÍSLO SHA256` nebo
`comment:ID SHA256`, mezi hodnotami je jedna mezera. Dokumenty fungují i
v režimu `read-only` bez projektového opt-in. Platí obvyklé schválení úlohy.
Dokumenty slouží jako vstup k přečtení. Worker odmítá příponu `.patch`
a běžné formáty diffu v této sekci. Pro patch použij `### Prilohy`.

Povoleny jsou nejvýše čtyři soubory s různými názvy a příponami `.md`,
`.txt`, `.json` nebo `.log`. Na soubor připadá nejvýše 128 KiB UTF-8 bez
binárních a řídicích dat kromě LF, CR a tabulátoru. Celkem nejvýše 512 KiB.
Při výpočtu SHA-256 zachovej původní konce řádků. Artifact typu `generic`
musí mít jedinou verzi v témže Issue a ověřeného autora. Komentář má první
řádek `g2c-document-v1 SOUBOR.md` a druhý řádek tvoří kanonická Base64
s paddingem bez zalomení. Změny publikuj jako nový artifact nebo komentář.

Worker ověřuje identitu a hash před převzetím úlohy a zkontroluje lokální
byty před spuštěním. Dokument uloží do `.tmp/issue-N/documents/SOUBOR`
v registrovaném projektu. Do promptu předá relativní cestu a SHA-256.
Sandbox úlohy se řídí schválenou politikou projektu.

## Soubory k předání

Požádej výslovně o publikaci konkrétních souborů. Nový strukturovaný report
obsahuje pole `artifacts` se seznamem jejich cest relativních k projektu,
případně prázdný seznam. Platí výše uvedený limit a navíc přípona `.patch`.
Worker po dokončení publikuje soubor a předá odkaz na Issue, číslo artifactu,
název, typ, velikost a SHA-256 v samostatném komentáři. ChatGPT může soubor
vyžádat podle čísla Issue a `artifact:N`. Výsledek úlohy i chyba publikace
mají samostatný stav. Původní krátký handoff má dál limit 6 KiB.
