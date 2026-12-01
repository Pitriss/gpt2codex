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
