# Kreta Home Assistant

> **Fontos:** ez egy **nem hivatalos** Home Assistant integráció. Nem áll kapcsolatban a Kreta rendszer eredeti fejlesztőivel vagy üzemeltetőivel.

## Mi ez?

A Kreta Home Assistant egy olyan egyedi integráció, amely a Kreta rendszer egyes tanulói adatait megjeleníti a Home Assistant felületén.

Az integráció célja, hogy a napi iskolai információk egyszerűbben jelenjenek meg otthoni automatizálásban és családi információs felületeken.

## Főbb funkciók

- órarend megjelenítése a Home Assistant naptárában
- bejelentett számonkérések megjelenítése az órarendi bejegyzések mellett, vagy külön naptári eseményként
- gépileg jól feldolgozható JSON szöveges szenzor az órarendi és vizsgaadatokhoz
- bináris szenzor a mai és holnapi tanítási illetve számonkérési napokhoz
- `Utolsó frissítés` időbélyeg szenzor
- `Frissítési állapot` szenzor az utolsó adatfrissítés sikerességéről, részletekkel (hibaüzenet, időpont)
- kézi azonnali frissítés gomb
- automatikus frissítés minden éjfél után, hogy a napi adatok időben frissüljenek
- több tanuló kezelése külön integrációs példányokkal
- érdemjegyek: `Grades JSON` szenzor (alapértelmezésben kikapcsolva) a teljes lekérdezett adatokkal, valamint egy bekapcsolt `New Grades` darabszám-szenzor
- tantárgyi átlagok: a `Grades JSON` szenzor `subject_averages` mezője tantárgyanként tartalmazza a tanév eleje (szeptember 1.) óta kapott évközi jegyek súlyozott átlagát (`average`) és a jegyek számát (`grade_count`), a Kréta alkalmazásban látható átlaghoz hasonlóan; a félévi és év végi jegyek, valamint a nem osztályzat típusú értékelések nem számítanak bele. Az egyes jegyek is tartalmazzák a számértéket (`numeric_value`), a súlyt (`weight_percent`), valamint a típus- és értékfajta-kódot (`type_code`, `value_type`)
- házi feladatok: `Homework JSON` szenzor (alapértelmezésben kikapcsolva) a teljes lekérdezett adatokkal, valamint egy bekapcsolt `Upcoming Homework` darabszám-szenzor
- tanév rendje: `School Year Calendar JSON` szenzor (alapértelmezésben kikapcsolva) a teljes naptári adatokkal, valamint egy bekapcsolt `Next School Year Event` szenzor a következő tanévi eseménnyel
- `Profile` szenzor (alapértelmezésben bekapcsolva): állapotként a tanuló nevét mutatja, attribútumban a többi profiladatot (oktatási azonosító, osztály neve, osztályfőnök neve, iskola neve stb.), ha az e-Kréta visszaadja ezeket. Az érzékeny mezők (édesanya neve, születési adatok, telefonszám, e-mail cím) ki vannak zárva az előzményekből (recorder), de futásidőben elérhetők maradnak automatizálásokhoz és sablonokhoz

## Telepítés

### HACS használatával

1. Nyisd meg a HACS felületet a Home Assistantban.
2. Add hozzá ezt a tárolót, ha egyedi tárolóként van szükség rá.
3. Telepítsd a **Kreta Home Assistant** integrációt.
4. Indítsd újra a Home Assistantot, ha erre a rendszer figyelmeztet.

### Kézi telepítéssel

1. Másold a projekt `custom_components/kreta` mappáját a saját Home Assistant rendszered `custom_components` könyvtárába.
2. Indítsd újra a Home Assistantot.

## Beállítás

1. Nyisd meg a **Beállítások / Eszközök és szolgáltatások** oldalt.
2. Válaszd az **Integráció hozzáadása** lehetőséget.
3. Keresd meg a **Kreta** integrációt.
4. Add meg a szükséges adatokat:
   - Kreta KLIK azonosító
   - felhasználói azonosító
   - jelszó
   - frissítési időköz
   - naptári időtartam hetekben

Ha több gyermekhez több Kreta-hozzáférésed van, minden tanulóhoz külön integrációs példány hozható létre.

## Használat

- Az órák és a számonkérések a Home Assistant naptárában jelennek meg.
- A JSON szöveges szenzor külső eszközökkel vagy automatizmusokkal is felhasználható.
- Az **Utolsó frissítés** szenzor (diagnosztika) mutatja, mikor történt az utolsó sikeres adatlekérés.
- A **Frissítési állapot** szenzor (diagnosztika) jelzi az utolsó frissítés sikerességét (`ok` / `error`), és attribútumaiban tartalmazza a hibaüzenetet, a hiba időpontját, valamint az utolsó sikeres frissítés adatait.
- A **Refresh** gomb (diagnosztika) azonnali adatfrissítést indít.
- Az adatok a beállított frissítési időköz szerint frissülnek, valamint automatikusan minden éjfél után (00:00:30), hogy a napi adatok mindig naprakészek legyenek.

## Jogi megjegyzés

Ez a projekt közösségi, nem hivatalos megoldás. A Kreta név, a Kreta rendszer, valamint a kapcsolódó védjegyek és szolgáltatások a jogos tulajdonosaikhoz tartoznak. A projekt célja kizárólag a végfelhasználói integráció és az otthoni automatizálási felhasználás támogatása.
