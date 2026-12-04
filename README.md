# Concerten in België

Elke nacht verzamelt `concerten.py` de concerten en festivals van ruim 200 Belgische zalen en festivals
(`zalen.csv`) en zet ze op een website (`index.html`), met:

- tijdknoppen (Vandaag, Morgen, Dit weekend, Deze week, Deze maand, Vooruitblik) en een kalender;
- filters op stad en afstand, zoeken op artiest of zaal;
- sorteren op Aanbevolen (60% populariteit, 30% nabijheid, 10% prijs), Populariteit, Nabijheid, Prijs of Datum;
- per artiest: foto, genres, fans op Deezer en een Spotify-knop naar het populairste nummer;
- "Ik ga" en "Interesse", bewaard in je eigen browser.

## Hoe het draait

- `.github/workflows/concerten.yml` draait elke nacht (en op de knop **Actions → Concerten bijwerken → Run workflow**).
- Sites die hun agenda met JavaScript laden, worden opnieuw geprobeerd in een onzichtbare Chromium (browsermodus).
- Populariteit, foto's en nummers komen van Deezer, genres van MusicBrainz. Geen sleutels nodig.
- Ticketmaster doet mee zodra de sleutel als *repository secret* `TICKETMASTER_API_KEY` is ingesteld.
- `rapport.txt` toont per site wat er gevonden werd, en onderaan een controle op agenda's die verdacht vroeg stoppen.
- festivalinfo.nl vult festivals aan: data en namen van de volgende editie, en anders een schatting op basis van vorig jaar (zelfde weekend) en de prijs van vorig jaar
- out.be (grote agenda voor Brussel en Wallonië) en visit.brussels (de officiële Brusselse agenda) vullen aan met concerten in zalen die het script zelf niet leest
  (gemeenschapscentra, kerken, kleine zalen). Zalen die we al lezen worden overgeslagen, zodat niets dubbel komt.
- `lezers.py` bevat eigen lezers voor sites waar de gewone agendalezer niet mee overweg kan (bv. Bozar, Hot Club Gent).
- Festivals: de data van de volgende editie worden van de site gelezen. Elke festivaldag krijgt een kaart, met
  "Line-up not announced yet" of de namen die al bekend zijn en "More names to come".

Het script respecteert `robots.txt`, wacht tussen opvragingen en maakt zich bekend als
`BelgischeConcertTracker/1.0`.
