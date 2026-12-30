# Batterijdashboard

Een dashboard voor thuis, voor klanten van NextEnergy met de plug-in batterij (FoxESS MQ2200-M-AC). Je ziet op één
scherm wat je batterij, het stroomnet en je zonnepanelen doen, wat stroom per uur kost en wat de batterij opbrengt.

> **Dit is geen officiële app van NextEnergy.** Het project is niet gemaakt, goedgekeurd of ondersteund door NextEnergy,
> FoxESS, SolarEdge, HomeWizard, Homebridge of EnergyZero. Je gebruikt het op eigen risico. Aan de cijfers kun je geen rechten ontlenen.

![Het dashboard met verzonnen cijfers](docs/voorbeeld-met-zonnepanelen.png)

*Alle cijfers op de afbeeldingen zijn verzonnen.* [Zo ziet het eruit zonder zonnepanelen.](docs/voorbeeld-zonder-zonnepanelen.png)

- **Alleen uitlezen.** De app stuurt de batterij en de omvormer nooit aan. De NextEnergy-app blijft gewoon werken.
- **Zien waar je stroom heen gaat.** Per apparaat of groep, met stekkers uit Homebridge of met apparaten die je zelf invult.
- **Een seintje als er iets niet klopt.** Bijvoorbeeld als een meter zwijgt of als het huis 's nachts meer verbruikt dan normaal.
- **Eerdere jaren.** Vul je energierekeningen in en vergelijk je verbruik per kalenderjaar.
- **Je metingen blijven thuis.** Geen cloud, geen account, geen Docker. Alleen voor de stroomprijzen is internet nodig, en daarbij gaat alleen een datum mee.
- **Eerst proberen kan.** Zonder gekoppelde apparaten toont de app verzonnen cijfers.

## Wat heb je nodig?

| | |
|---|---|
| **Batterij** | NextEnergy plug-in batterij, FoxESS MQ2200-M-AC, op je thuisnetwerk. Volgens [deze Home Assistant-koppeling](https://github.com/wimb0/home-assistant-nextenergy-battery-modbus) werkt uitlezen met BMS-firmware 1.007 en 1.010, en niet met 1.000. |
| **Computer die altijd aanstaat** | Een Synology-NAS, of een andere Linux-computer zoals een Raspberry Pi, met Python 3.8 of nieuwer. |
| **Zonnepanelen** | Niet nodig. Alleen omvormers van **SolarEdge** zijn te koppelen. |
| **P1-meter** | Niet nodig: de batterij geeft meestal zelf door wat je van het net afneemt. Met een **HomeWizard P1-meter** zie je ook gas en je echte meterstanden. |

De app is in het echt gebruikt op één Synology-NAS, met een batterij, een SolarEdge-omvormer, een HomeWizard P1-meter en Homebridge.
Andere Linux-computers zijn nog niet geprobeerd.

## Installeren op een Synology-NAS

1. **Downloaden.** Kies op GitHub **Code > Download ZIP** en pak het bestand uit. Noem de map `batterijdashboard`.
2. **Map neerzetten.** Zet de map met File Station in een gedeelde map. Het echte pad zie je via
   rechtsklik > Eigenschappen > Locatie, bijvoorbeeld `/volume1/homes/JOUWNAAM/batterijdashboard`.
3. **Taak maken.** Ga naar Configuratiescherm > Taakplanner > Maken > Geactiveerde taak > Door gebruiker gedefinieerd script.
   - Gebruiker: je eigen account (niet `root`), met schrijfrechten op de map
   - Gebeurtenis: Opstarten
   - Script, met jouw pad: `sh /volume1/homes/JOUWNAAM/batterijdashboard/start.sh`
4. **Starten.** Selecteer de taak en kies Uitvoeren. Daarna start de app vanzelf mee met de NAS.
5. **Openen.** Ga naar `http://IP-VAN-JE-NAS:8585`. Werkt dat niet, kijk dan in `data/energie.log`.
   Ontbreekt Python, installeer dan Python 3.9 of nieuwer via Package Center. Staat de firewall van DSM aan, laat poort 8585 dan toe voor je thuisnetwerk.

**Andere Linux-computer:** pak de map uit en start `sh start.sh`. Laat dat bij het opstarten van de computer uitvoeren, bijvoorbeeld met `cron` en `@reboot`.

Op een tablet of telefoon kun je de pagina op je beginscherm zetten. Dan opent hij als een app.

## Alleen thuis gebruiken

**Het dashboard heeft geen wachtwoord.** Iedereen die erbij kan, ziet je verbruik en kan de instellingen wijzigen.
Zet daarom **nooit een poort open naar internet** (port forwarding) en gebruik geen openbare doorverwijzing.
Wil je er onderweg bij, gebruik dan een VPN naar je eigen netwerk.

## Instellen

Geef alle apparaten in je router een vast IP-adres (DHCP-reservering), anders raakt de app ze na een tijd kwijt.
Alles staat achter de knop **Instellingen**. Zodra je een apparaat koppelt, gaan de verzonnen cijfers uit. Die staan in een apart bestand en komen nooit tussen je metingen.

**1. Batterij.** Kies **Zoek batterij** en daarna Verbinden. Vindt de app niets, controleer dan of de batterij aanstaat en op
hetzelfde netwerk zit als de NAS, niet op een gastnetwerk.

**2. Zonnepanelen.** Geef aan of je zonnepanelen hebt. Aantal en wattpiek zijn niet verplicht en staan alleen ter informatie in beeld.
   - *Geen zonnepanelen:* de app toont dan gewoon je huisverbruik.
   - *SolarEdge:* zet op de omvormer Modbus TCP aan, dat staat standaard uit. Met een schermpje: Communication > LAN Conf > Modbus TCP,
     poort 502. Zonder schermpje: Site Communication > Modbus TCP op de installatiepagina van de omvormer. Kies daarna overdag
     **Zoek zonnepanelen**. Sluit de omvormer met een netwerkkabel aan. Hij praat maar met één programma tegelijk.
     Vul daarna één keer "Deze maand" en "Dit jaar" in, zoals de SolarEdge-app die toont. De omvormer geeft lokaal alleen een totaal door.
   - *Een ander merk:* de rest werkt gewoon, maar overdag zie je **Huis min zon** in plaats van je echte huisverbruik.

**3. Je energiecontract.** Vul bij Stroomprijs je inkoopvergoeding, vaste leveringskosten en netbeheerkosten in, inclusief btw. Je vindt
ze op je contract of jaarafrekening. Zolang die leeg zijn, toont de app geen prijzen en kosten. De energiebelasting en de
belastingkorting zijn landelijk en staan al ingevuld. Die van 2027 waren bij het maken nog voorlopig, dus **kijk alles in januari na**.

**4. HomeWizard P1-meter, als je die hebt.** Installeer hem eerst met de HomeWizard-app. Vul het IP-adres in, kies Koppelen en druk
binnen een minuut op de knop van de meter. Lukt dat niet, zet dan in de HomeWizard-app bij Instellingen > Meters > je meter
"Lokale API" aan en kies in het dashboard "Oude API (v1)".
Weet je sinds wanneer je stroom- en gasmeter er hangen, vul die datum dan ook in. Hij staat daarna bij de meterstanden.

**5. Slijtage, als je die wilt zien.** Vul bij Plug-in batterij in wat je batterij heeft gekost en hoeveel laadcycli de fabrikant opgeeft.
Deze velden beginnen leeg, en dan laat de app geen slijtage zien.

Is een apparaat gekoppeld, dan staat er "Gekoppeld", met het adres en de laatste meting. De velden en zoekknoppen komen terug na **Wijzigen**.

## Verbruikers

Met de knop **Verbruikers** zie je waar je stroom heen gaat, per groep en per apparaat. **Nu** toont watt, de andere tabbladen tonen
kWh sinds het begin van de dag, de week, de maand of het jaar. De lijst begint leeg.

![Verbruikers met verzonnen cijfers](docs/voorbeeld-verbruikers.png)

**Stekkers uit Homebridge.** Gebruik je [Homebridge](https://homebridge.io), kies dan **Homebridge koppelen**. Draait het op dezelfde
computer, laat het adres dan op `127.0.0.1` staan. De poort is meestal 8581. In de instellingen van de Homebridge UI moet het bedienen
van accessoires (insecure mode) aan staan. Maak in Homebridge liefst een aparte gebruiker voor deze app, zonder beheerdersrechten en
zonder 2FA. De app leest alleen welke stekkers aan staan en schakelt niets.

De stekkers hoeven zelf niets te meten. Gaat er een aan of uit, dan vergelijkt de app het huisverbruik van ruim een minuut ervoor met dat
van ruim een minuut erna. Schakel een stekker daarvoor een paar keer, met steeds minstens drie minuten ertussen. Het blijft een
**schatting**: onder ongeveer 10 W is het verschil meestal te klein, en een apparaat dat steeds wisselt klopt minder goed. Je kunt het
vermogen ook zelf invullen. Met **Stekkers kiezen** bepaal je wat meetelt.

**Apparaten zonder stekker** voeg je toe met **Apparaat toevoegen**: op vaste tijden (koken, lampen), een aantal uren per dag (router,
pomp) of met de kWh per jaar van het energielabel (koelkast). Wordt iets maar een deel van het jaar gebruikt, kies dan ook de maanden.
Weet je het vermogen niet, kies dan **Vermogen nu meten**.

De app deelt apparaten in op hun naam. Met **Indelen** pas je dat aan en maak je eigen groepen, hooguit acht. **Overig** is het gemeten
huisverbruik min alle apparaten in de lijst. Staat dat onder nul, dan zijn je apparaten samen te hoog ingesteld. Heb je zonnepanelen die
niet zijn gekoppeld, dan is je huisverbruik niet bekend en ontbreekt Overig.

**Samen meten.** Stekkers die altijd tegelijk schakelen, zoals alle lampen in huis, verstoren elkaars meting. Zet ze daarom met **Samen meten**
in een set. Gaat de hele set binnen een minuut aan of uit, dan meet de app het geheel. In de lijst staat de set als één regel. Staat maar een
deel aan, dan verdeelt de app het totaal naar de watts die per stekker bekend zijn, en anders gelijk. Een set onder 15 W is te klein om te
meten. Schakelen er twee sets, laat er dan minstens drie minuten tussen. Verandert de set van stekkers, dan begint het meten opnieuw.

**Beurten.** Voor een koffiezetter, vaatwasser of wasmachine vul je in hoe vaak per dag of week het apparaat aan staat en hoeveel kWh een beurt
kost, met één of twee tijdvensters. Het aantal is het totaal voor beide vensters samen. Met **Beurten in de nacht zelf herkennen** zoekt de app
elke ochtend na 8:00 in het huisverbruik van de nacht: eerst een tijd ongeveer 2000 W, daarna minstens een half uur een klein vermogen. Eén keer
verwarmen is meestal de wasmachine, twee keer de vaatwasser. Zo'n beurt telt met wat er echt is verbruikt. Klopt het apparaat niet, kies dan bij
**Beurten bekijken** het goede; de app leert daarvan. Een beurt overdag, een koude was en een beurt die om 8:00 nog draait herkent de app niet.
Gebruik je 's morgens vroeg een fornuis, voeg dat dan toe met die tijden, dan slaat de app het over.

**Vergelijken.** Bij Vandaag, Week, Maand en Jaar kies je tussen Overzicht en Vergelijken. Vergelijken zet elke groep naast gisteren, dezelfde
dag vorige week, of de vorige week, maand of het vorige jaar. Beide kanten zijn geteld tot hetzelfde moment, dus een halve dag staat naast een
halve dag. Het kan pas als de hele eerdere periode is gemeten. Tot die tijd staat er vanaf welke dag het kan.

## Aandachtspunten

Klopt er iets niet, dan verschijnt naast de titel een knop met een oranje stip. Is alles in orde, dan is er geen knop. De app let hierop:

- een meter geeft een paar minuten geen nieuwe cijfers (de omvormer alleen overdag en na een half uur), of meldt zelf een storing;
- de zonnepanelen leverden een hele dag niets, terwijl de omvormer wel antwoordde;
- het huis gebruikte tussen 2:00 en 5:00 uur minstens 30% en 40 W meer dan normaal. Normaal is het midden van de laatste 14 gemeten nachten.
  Met **Dit is normaal** meldt de app dat verbruik niet meer;
- de zonnepanelen leverden in een maand minder dan 60% van dezelfde maand een jaar eerder.

Een aandachtspunt verdwijnt vanzelf als het is opgelost. Staat de batterij stil of laadt hij op een duur uur, dan is dat geen aandachtspunt:
dat bepaalt NextEnergy. Bij Instellingen, bovenaan, staan de laatste meting van elke meter en vanaf wanneer elke controle werkt.

## Eerdere jaren

Met de knop **Eerdere jaren** vergelijk je per kalenderjaar hoeveel stroom je van het net haalde en teruggaf, en hoeveel gas je
gebruikte. Neem met **Rekening toevoegen** van elke jaarafrekening de periode en de drie totalen over.

- Een rekening loopt meestal niet van januari tot januari. De app verdeelt hem over de dagen en houdt rekening met zomer en winter.
  Zo'n jaar heet daarom geschat. Het totaal van elke rekening blijft precies gelijk en staat in de tabel eronder.
- Met een HomeWizard P1-meter tellen de echte meterstanden mee vanaf de eerste hele dag na het koppelen. Zijn je meters hooguit drie maanden
  voor het koppelen geplaatst en heb je die datum ingevuld, dan tellen ze vanaf de plaatsing. Er telt niets dubbel, ook niet als een rekening doorloopt.
- Ontbreekt er een rekening, dan staat dat erbij. Alleen het begin van het eerste jaar, hooguit drie maanden, schat de app met dezelfde
  dagen in andere jaren.

## Wat betekenen de cijfers?

- **Huisverbruik** is afname min teruglevering, plus zonne-opwek, plus ontladen, min geladen. De apparaten worden niet precies
  tegelijk gelezen, dus bij snelle wisselingen kan het getal van nu even afwijken.
- **Huis min zon** is je huisverbruik min wat je zonnepanelen leveren. Je ziet dit als je wel panelen hebt, maar de app ze niet kan uitlezen.
- **Totaalprijs** is de beursprijs per uur plus btw, inkoopvergoeding en energiebelasting. Vaste kosten zitten er niet in.
  De prijzen van morgen verschijnen in de loop van de middag.
- **Soort prijs.** Boven de grafiek met uurprijzen kies je tussen beursprijs (kaal, zonder btw), all-in (beursprijs, btw en
  inkoopvergoeding) en totaalprijs (all-in plus energiebelasting). De keuze wordt per apparaat onthouden en verandert alleen deze grafiek.
  "Goedkoopst" telt aansluitende uren samen als ze hooguit 0,1 cent van het laagste uur verschillen.
- **Waar gaat de stroom naartoe** en **waar komt de stroom vandaan** laten elke soort apart zien, geteld vanaf 0. Je leest dus
  direct af hoeveel er naar het huis ging en hoeveel naar de batterij. Laadt de batterij uit het net, dan ligt de lijn "Van het net"
  hoger dan het huisverbruik, want daar komt de stroom voor allebei vandaan.
- **Kwartaal** loopt van januari tot en met maart, april tot en met juni, enzovoort. De staven zijn daar weken.
- **Stroomkosten.** Levering is de stroom van het net maal de beursprijs met inkoopvergoeding, per uur. Vaste kosten zijn
  leveringskosten en netbeheer min de belastingkorting, per dag, en staan daarom vaak onder nul. Teruglevering staat in 2026 op
  € 0,00, omdat die op je jaarafrekening wordt verrekend (salderen). Vanaf 1 januari 2027 rekent de app met de beursprijs van dat uur
  zonder btw. **Dat is een aanname:** kijk in je contract wat je echt krijgt. Een Zonnebonus telt niet mee.
- **Opbrengst batterij** laat zien wat goedkoop laden en duur ontladen heeft opgeleverd. Het bedrag is al verwerkt in de stroomkosten.
  Het verlies in de batterij is meegerekend, en stroom telt pas mee als je hem weer gebruikt. Laden met zonnestroom kost wat je anders
  voor terugleveren had gekregen.
- **Slijtage** is de aanschafprijs van de batterij gedeeld door het aantal laadcycli maal de capaciteit, per ontladen kWh. De capaciteit geeft
  de batterij zelf door. Je betaalt slijtage niet nu, dus de opbrengst op het hoofdscherm en je stroomkosten veranderen er niet door.
- **Verlies bij omzetten.** De batterij geeft het vermogen van de cellen door (gelijkstroom). In huis komt iets minder aan, en laden kost iets
  meer. Elke keer als de batterij start of stopt, vergelijkt de app de sprong met de P1-meter. Vanaf 20 vergelijkingen per richting die genoeg
  op elkaar lijken, rekent de app met het verlies: als eigen regel bij Verbruikers en in Opbrengst batterij. Het totale huisverbruik verandert
  niet, want het verlies zit daar al in. De stand staat op de pagina Batterijdetails.
- **Huisverbruik, % eigen** is het deel van je huisverbruik dat van je eigen zonnepanelen kwam, direct of later uit de batterij. De app houdt per
  kwartier bij hoeveel zonnestroom en hoeveel netstroom er in de batterij zit. Netstroom uit de batterij telt niet als eigen, en stroom die er
  al in zat toen het meten begon ook niet.
- **Zelf gebruikte zonnestroom** is de zonne-opwek min de teruglevering. Levert de batterij aan het net, dan valt dit iets te laag uit.
- **Geschat** betekent dat de meting onderbroken was. Het totaal klopt met de tellers, de verdeling over uren of dagen is evenredig ingevuld.
- **Kilowattuur over** is de capaciteit die de batterij doorgeeft maal het laadniveau. Het is een benadering.
- **Richting van de batterij en het net.** De documentatie spreekt zich tegen over welk teken laden betekent. De app controleert dat zelf
  met de tellers. Tot dat gelukt is, staat er een melding in beeld.

Metingen beginnen op het moment van koppelen. Eerdere historie haalt de app niet op.

## Beheer

- **Bijwerken:** download de nieuwe zip en zet hem **zonder uitpakken** in de map `batterijdashboard`. De naam moet met `batterijdashboard`
  beginnen. Binnen een minuut werkt de app zichzelf bij. Je instellingen en metingen in `data` blijven staan.
  Onderaan bij Instellingen zie je welke versie draait en welke zip is gevonden.
- **Herstarten:** voer de taak opnieuw uit. **Stoppen:** maak een tweede taak met `sh /pad/naar/start.sh stop`.
- **Back-up:** neem de map `data` mee. Daarin staan ook het token van de P1-meter, je energierekeningen en,
  als je Homebridge koppelt, de gebruikersnaam en het wachtwoord daarvan. Deel die map dus met niemand.
- **Meer instellingen:** in `data/config.json` kun je, met de app gestopt, onder meer `poort` (8585) en `opslaan_elke_minuten` (5) aanpassen.
  Geen prijzen ophalen? Zet bij `prijs` de waarde `aan` op `false`.
- **Wit scherm na rust van een tablet:** in rust staat de pagina stil en bij het wakker worden tekent hij alles opnieuw. Blijft het scherm
  toch wit, open de app dan opnieuw. Onderaan bij Instellingen staat een logboek van rust en wakker worden, dat alleen op dat apparaat wordt bewaard.
- **Slaapstand:** de app schrijft elke 5 minuten naar schijf, waardoor de schijven van je NAS meestal niet in slaap gaan.

## Vragen en meehelpen

Dit is een hobbyproject **zonder ondersteuning**. Een fout melden mag, maar een antwoord is niet beloofd. Zet geen IP-adressen,
serienummers, tokens of je map `data` in een melding. Voor vragen over de batterij zelf ga je naar NextEnergy.

Tests: `python3 -m unittest discover -s tests`. Die gebruiken nagemaakte apparaten en hebben `openssl` nodig.

## Licentie

[MIT](LICENSE): je mag de app gratis gebruiken, aanpassen en verspreiden, zonder garantie. Zie ook [het werk van anderen](LICENTIES-DERDEN.md)
waarop deze app voortbouwt.
