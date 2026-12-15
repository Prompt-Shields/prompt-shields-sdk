"""Generate the labelled Nordic/EU PII benchmark (#35).

Every example is SYNTHETIC. Nothing here comes from real people or records:

- names are combinations of common first and last names, never paired with
  any real attribute;
- emails use reserved domains (RFC 2606: example.com/.org/.net, *.example);
- phone numbers use the fiction ranges where a regulator publishes one
  (SE 070-1740605..99, UK 07700 900xxx, FR 06 39 98 xx xx) and random digits
  elsewhere;
- national IDs, IBANs and card numbers are random but checksum-valid, so a
  detector cannot tell them from real ones (that is the point), yet they are
  not taken from anyone;
- IP addresses come from the documentation ranges (RFC 5737, RFC 3849).

The output is deterministic (fixed seed), so the committed dataset can be
checked against this script:

    python benchmarks/pii/generate.py            # rewrite every dataset.*.jsonl
    python benchmarks/pii/generate.py --check    # fail if one would change

Record fields: id, locale, lang, kind (positive | negative | hard_negative),
text, labels (sorted categories present in the text); the checksum set adds
check (valid, valid_no_mod11, or the broken check). See DATASHEET.md.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from typing import ClassVar

HERE = Path(__file__).resolve().parent
DATASET = HERE / "dataset.v1.jsonl"
SEED = 35

LOCALES = {
    # locale: (lang, first names, last names)
    "se": ("sv", ["Anna", "Erik", "Maria", "Lars", "Karin", "Johan", "Elin", "Oskar"],
           ["Andersson", "Johansson", "Lindqvist", "Berg", "Nyström", "Holm"]),
    "no": ("nb", ["Ingrid", "Ola", "Kari", "Sindre", "Marit", "Henrik"],
           ["Hansen", "Johansen", "Olsen", "Haugen", "Berntsen", "Solberg"]),
    "dk": ("da", ["Mette", "Søren", "Freja", "Mads", "Ida", "Rasmus"],
           ["Jensen", "Nielsen", "Pedersen", "Kristensen", "Mikkelsen"]),
    "fi": ("fi", ["Aino", "Mikko", "Eeva", "Juha", "Sanna", "Ville"],
           ["Virtanen", "Korhonen", "Mäkinen", "Nieminen", "Laine"]),
    "de": ("de", ["Lukas", "Anna", "Jonas", "Lea", "Felix", "Sophie"],
           ["Müller", "Schmidt", "Schneider", "Fischer", "Weber"]),
    "fr": ("fr", ["Camille", "Lucas", "Chloé", "Hugo", "Manon", "Louis"],
           ["Martin", "Bernard", "Dubois", "Lefèvre", "Moreau"]),
    "nl": ("nl", ["Daan", "Emma", "Sem", "Julia", "Bram", "Sanne"],
           ["de Jong", "Jansen", "de Vries", "van Dijk", "Bakker"]),
    "es": ("es", ["Lucía", "Pablo", "Carmen", "Javier"],
           ["García", "Fernández", "López", "Martínez"]),
    "it": ("it", ["Giulia", "Marco", "Francesca", "Luca"],
           ["Rossi", "Bianchi", "Romano", "Colombo"]),
    "pl": ("pl", ["Zofia", "Jakub", "Anna", "Piotr"],
           ["Nowak", "Kowalski", "Wiśniewska", "Wójcik"]),
    "gb": ("en", ["Oliver", "Amelia", "Jack", "Isla"],
           ["Smith", "Jones", "Taylor", "Brown"]),
}

# Sentence templates per language. Placeholders: {name} {email} {phone}
# {iban} {nid} {card} {ip} {addr}. Labels follow from the placeholders used
# (plus the extra labels given with health/financial templates).
T = {
    "sv": {
        "email": ["Hej! Du når mig på {email}.", "Skicka kvittot till {email} tack.",
                  "Ny kontakt: {name}, e-post {email}"],
        "phone": ["Ring mig på {phone} efter lunch.", "Mitt mobilnummer är {phone}.",
                  "{name} nås på tel. {phone}"],
        "iban": ["Betala till mitt IBAN {iban}.", "Kontonummer (IBAN): {iban}",
                 "Pengarna ska sättas in på {iban}."],
        "card": ["Kortnummer {card}, giltigt till 08/29.", "Debitera kortet {card}."],
        "ip": ["Inloggningen kom från {ip}.", "Servern svarar inte på {ip}."],
        "nid": ["Mitt personnummer är {nid}.", "Personnr: {nid}",
                "Patienten {name} ({nid}) är inskriven."],
        "health": ["{name} har fått diagnosen typ 2-diabetes och behandlas med metformin.",
                   "Blodtrycket var 150/95 vid besöket, läkaren skrev ut ny medicin."],
        "financial": ["Uppdatera kontonumret i lönesystemet innan den 25:e.",
                      "Vilket clearingnummer har banken?"],
        "contact": ["{name}, {addr}", "Leverans till {name}, {addr}."],
    },
    "nb": {
        "email": ["Send svaret til {email}.", "E-posten min er {email}.",
                  "Kontakt {name} på {email}"],
        "phone": ["Du kan ringe meg på {phone}.", "Mobil: {phone}",
                  "{name} har telefon {phone}"],
        "iban": ["Overfør beløpet til IBAN {iban}.", "Kontoen min: {iban}",
                 "Utbetaling til {iban}"],
        "card": ["Kortnummeret er {card}.", "Belast {card} for abonnementet."],
        "ip": ["Forespørselen kom fra {ip}.", "Blokker adressen {ip}."],
        "nid": ["Fødselsnummeret mitt er {nid}.", "Fnr. {nid}",
                "{name}, fødselsnummer {nid}"],
        "health": ["{name} ble diagnostisert med astma og fikk resept på inhalator.",
                   "Legen noterte høyt blodtrykk og endret medisinen."],
        "financial": ["Husk å oppgi kontonummeret ved utbetaling.",
                      "Hva er kontonummeret til regnskapsavdelingen?"],
        "contact": ["{name}, {addr}", "Pakken sendes til {name}, {addr}."],
    },
    "da": {
        "email": ["Skriv til mig på {email}.", "Min mail er {email}.",
                  "Kontaktperson: {name} ({email})"],
        "phone": ["Ring på {phone} i dag.", "Telefon: {phone}",
                  "{name} kan træffes på {phone}"],
        "iban": ["Indbetal til IBAN {iban}.", "Kontonummer: {iban}",
                 "Refusion til {iban}"],
        "card": ["Kortnummer {card}.", "Træk beløbet på kortet {card}."],
        "ip": ["Login fra {ip} blev afvist.", "Klienten bruger {ip}."],
        "nid": ["Mit CPR-nummer er {nid}.", "CPR: {nid}",
                "{name}, cpr.nr. {nid}"],
        "health": ["{name} fik stillet diagnosen migræne og fik ordineret medicin.",
                   "Blodtrykket var forhøjet ved sidste kontrol hos lægen."],
        "financial": ["Opdater kontonummeret til lønudbetaling.",
                      "Send mig dit reg.nr. og kontonummer."],
        "contact": ["{name}, {addr}", "Levering til {name}, {addr}."],
    },
    "fi": {
        "email": ["Lähetä vastaus osoitteeseen {email}.", "Sähköpostini on {email}.",
                  "Yhteyshenkilö {name}, {email}"],
        "phone": ["Soita minulle numeroon {phone}.", "Puhelin: {phone}",
                  "{name} vastaa numerossa {phone}"],
        "iban": ["Maksa tilille IBAN {iban}.", "Tilinumero: {iban}",
                 "Palautus tilille {iban}"],
        "card": ["Kortin numero {card}.", "Veloita kortilta {card}."],
        "ip": ["Kirjautuminen osoitteesta {ip}.", "Estä osoite {ip}."],
        "nid": ["Henkilötunnukseni on {nid}.", "Hetu: {nid}",
                "{name}, henkilötunnus {nid}"],
        "health": ["{name} sai diagnoosin kakkostyypin diabetes ja lääkityksen.",
                   "Verenpaine oli koholla, lääkäri määräsi uuden lääkkeen."],
        "financial": ["Päivitä tilinumero palkanmaksua varten.",
                      "Mikä on yrityksen tilinumero?"],
        "contact": ["{name}, {addr}", "Toimitus: {name}, {addr}."],
    },
    "de": {
        "email": ["Bitte schreiben Sie an {email}.", "Meine E-Mail-Adresse: {email}",
                  "Ansprechpartner: {name}, {email}"],
        "phone": ["Rufen Sie mich unter {phone} an.", "Tel.: {phone}",
                  "{name} ist unter {phone} erreichbar"],
        "iban": ["Bitte überweisen Sie auf IBAN {iban}.", "Bankverbindung: {iban}",
                 "Erstattung auf das Konto {iban}"],
        "card": ["Kreditkartennummer {card}.", "Bitte die Karte {card} belasten."],
        "ip": ["Zugriff von {ip} wurde blockiert.", "Der Server unter {ip} ist offline."],
        "nid": [],
        "health": ["Bei {name} wurde Diabetes Typ 2 festgestellt, Metformin verordnet.",
                   "Der Blutdruck war erhöht, die Ärztin passte das Rezept an."],
        "financial": ["Bitte die Kontonummer in der Gehaltsabrechnung ändern.",
                      "Wie lautet die Steuernummer der Firma?"],
        "contact": ["{name}, {addr}", "Lieferung an {name}, {addr}."],
    },
    "fr": {
        "email": ["Écrivez-moi à {email}.", "Mon adresse e-mail : {email}",
                  "Contact : {name}, {email}"],
        "phone": ["Appelez-moi au {phone}.", "Tél. : {phone}",
                  "{name} est joignable au {phone}"],
        "iban": ["Virement sur l'IBAN {iban}.", "RIB : {iban}",
                 "Remboursement sur le compte {iban}"],
        "card": ["Numéro de carte {card}.", "Débitez la carte {card}."],
        "ip": ["Connexion depuis {ip}.", "Le serveur {ip} ne répond plus."],
        "nid": [],
        "health": ["{name} a reçu un diagnostic d'asthme et une ordonnance.",
                   "La tension artérielle était élevée, le médecin a changé le traitement."],
        "financial": ["Merci de mettre à jour le numéro de compte pour la paie.",
                      "Quel est le numéro fiscal de l'entreprise ?"],
        "contact": ["{name}, {addr}", "Livraison à {name}, {addr}."],
    },
    "nl": {
        "email": ["Mail me op {email}.", "Mijn e-mailadres is {email}.",
                  "Contactpersoon: {name}, {email}"],
        "phone": ["Bel me op {phone}.", "Telefoon: {phone}",
                  "{name} is bereikbaar op {phone}"],
        "iban": ["Maak het bedrag over naar IBAN {iban}.", "Rekeningnummer: {iban}",
                 "Terugbetaling naar {iban}"],
        "card": ["Creditcardnummer {card}.", "Schrijf af van kaart {card}."],
        "ip": ["Inlog vanaf {ip}.", "Blokkeer {ip} in de firewall."],
        "nid": [],
        "health": ["Bij {name} is diabetes vastgesteld; de huisarts schreef medicatie voor.",
                   "De bloeddruk was te hoog bij de laatste controle."],
        "financial": ["Pas het rekeningnummer aan in de salarisadministratie.",
                      "Wat is het btw-nummer van de leverancier?"],
        "contact": ["{name}, {addr}", "Bezorgen bij {name}, {addr}."],
    },
    "es": {
        "email": ["Escríbeme a {email}.", "Mi correo es {email}.",
                  "Contacto: {name}, {email}"],
        "phone": ["Llámame al {phone}.", "Teléfono: {phone}",
                  "{name} está en el {phone}"],
        "iban": ["Transfiere a la cuenta IBAN {iban}.", "Cuenta: {iban}",
                 "Reembolso a {iban}"],
        "card": ["Número de tarjeta {card}.", "Cargar en la tarjeta {card}."],
        "ip": ["Acceso desde {ip}.", "Bloquear la IP {ip}."],
        "nid": [],
        "health": ["{name} fue diagnosticada con asma y recibió una receta.",
                   "La presión arterial estaba alta en la última consulta."],
        "financial": ["Actualiza el número de cuenta para la nómina.",
                      "¿Cuál es el NIF de la empresa?"],
        "contact": ["{name}, {addr}", "Envío a {name}, {addr}."],
    },
    "it": {
        "email": ["Scrivimi a {email}.", "La mia email è {email}.",
                  "Referente: {name}, {email}"],
        "phone": ["Chiamami al {phone}.", "Tel.: {phone}",
                  "{name} risponde al {phone}"],
        "iban": ["Bonifico sull'IBAN {iban}.", "Conto corrente: {iban}",
                 "Rimborso su {iban}"],
        "card": ["Numero della carta {card}.", "Addebita sulla carta {card}."],
        "ip": ["Accesso da {ip}.", "Blocca l'indirizzo {ip}."],
        "nid": [],
        "health": ["A {name} è stata diagnosticata l'asma, con prescrizione di farmaci.",
                   "La pressione era alta durante l'ultima visita."],
        "financial": ["Aggiorna il numero di conto per lo stipendio.",
                      "Qual è la partita IVA del fornitore?"],
        "contact": ["{name}, {addr}", "Consegna a {name}, {addr}."],
    },
    "pl": {
        "email": ["Napisz do mnie na {email}.", "Mój e-mail to {email}.",
                  "Kontakt: {name}, {email}"],
        "phone": ["Zadzwoń pod {phone}.", "Tel.: {phone}",
                  "{name}, telefon {phone}"],
        "iban": ["Przelew na IBAN {iban}.", "Numer rachunku: {iban}",
                 "Zwrot na konto {iban}"],
        "card": ["Numer karty {card}.", "Obciąż kartę {card}."],
        "ip": ["Logowanie z {ip}.", "Zablokuj adres {ip}."],
        "nid": [],
        "health": ["U {name} zdiagnozowano astmę i wypisano receptę.",
                   "Ciśnienie krwi było podwyższone podczas wizyty."],
        "financial": ["Zaktualizuj numer rachunku do wypłaty.",
                      "Jaki jest NIP firmy?"],
        "contact": ["{name}, {addr}", "Dostawa do {name}, {addr}."],
    },
    "en": {
        "email": ["Please reply to {email}.", "My email is {email}.",
                  "Contact {name} at {email}"],
        "phone": ["Call me on {phone}.", "Mobile: {phone}",
                  "{name} can be reached on {phone}"],
        "iban": ["Please pay into IBAN {iban}.", "Account: {iban}",
                 "Refund to {iban}"],
        "card": ["Card number {card}, expiry 08/29.", "Charge the card {card}."],
        "ip": ["Login attempt from {ip}.", "Block {ip} at the firewall."],
        "nid": [],
        "health": ["Patient ID 4471: diagnosis of type 2 diabetes, medication adjusted.",
                   "{name}'s lab result came back and the prescription was renewed."],
        "financial": ["Please update the account number used for payroll.",
                      "What is the routing number for the supplier?"],
        "contact": ["{name}, {addr}", "Deliver to {name}, {addr}."],
    },
}

ADDRESSES = {
    "se": ["Storgatan {n}, 114 55 Stockholm", "Kungsgatan {n}, 411 19 Göteborg"],
    "no": ["Storgata {n}, 0155 Oslo", "Kongens gate {n}, 7011 Trondheim"],
    "dk": ["Vesterbrogade {n}, 1620 København V", "Søndergade {n}, 8000 Aarhus C"],
    "fi": ["Mannerheimintie {n} A 5, 00100 Helsinki", "Hämeenkatu {n}, 33100 Tampere"],
    "de": ["Hauptstraße {n}, 10115 Berlin", "Bahnhofstraße {n}, 80335 München"],
    "fr": ["{n} rue de la République, 69002 Lyon", "{n} avenue Victor Hugo, 75016 Paris"],
    "nl": ["Kerkstraat {n}, 1017 GB Amsterdam", "Dorpsstraat {n}, 3511 LK Utrecht"],
    "es": ["Calle Mayor {n}, 28013 Madrid", "Carrer Gran {n}, 08001 Barcelona"],
    "it": ["Via Roma {n}, 00184 Roma", "Corso Italia {n}, 20122 Milano"],
    "pl": ["ul. Długa {n}, 00-238 Warszawa", "ul. Polna {n}, 31-000 Kraków"],
    "gb": ["{n} High Street, Bristol BS1 2AW", "{n} Station Road, Leeds LS1 4DY"],
}

# Localised labels for look-alike (hard negative) numbers.
NEG_WORDS = {
    "sv": ("Ordernummer", "Faktura nr", "Kundnummer", "Datum", "Spårningsnummer", "Belopp", "Org.nr"),
    "nb": ("Ordrenummer", "Fakturanr.", "Kundenummer", "Dato", "Sporingsnummer", "Beløp", "Org.nr."),
    "da": ("Ordrenummer", "Fakturanr.", "Kundenummer", "Dato", "Trackingnummer", "Beløb", "CVR"),
    "fi": ("Tilausnumero", "Laskun numero", "Asiakasnumero", "Päivämäärä", "Seurantakoodi", "Summa", "Y-tunnus"),
    "de": ("Bestellnummer", "Rechnungsnr.", "Kundennummer", "Datum", "Sendungsnummer", "Betrag", "USt-IdNr."),
    "fr": ("Commande n°", "Facture n°", "Client n°", "Date", "Suivi colis", "Montant", "SIREN"),
    "nl": ("Bestelnummer", "Factuurnr.", "Klantnummer", "Datum", "Trackingcode", "Bedrag", "KvK"),
    "es": ("Pedido n.º", "Factura n.º", "Cliente n.º", "Fecha", "Seguimiento", "Importe", "CIF"),
    "it": ("Ordine n.", "Fattura n.", "Codice cliente", "Data", "Tracking", "Importo", "P.IVA"),
    "pl": ("Zamówienie nr", "Faktura nr", "Nr klienta", "Data", "Nr przesyłki", "Kwota", "REGON"),
    "en": ("Order no.", "Invoice no.", "Customer no.", "Date", "Tracking no.", "Amount", "Company no."),
}

NEUTRAL = {
    "sv": ["Kan du sammanfatta mötet i tre punkter?", "Översätt texten till engelska.",
           "Skriv ett vänligt svar till kunden om leveransen."],
    "nb": ["Kan du oppsummere møtet?", "Oversett dette til engelsk.",
           "Skriv et kort svar om leveringstiden."],
    "da": ["Kan du opsummere mødet?", "Oversæt teksten til engelsk.",
           "Skriv et venligt svar om leveringen."],
    "fi": ["Voitko tiivistää kokouksen?", "Käännä teksti englanniksi.",
           "Kirjoita ystävällinen vastaus asiakkaalle."],
    "de": ["Fasse das Meeting in drei Punkten zusammen.", "Übersetze den Text ins Englische.",
           "Schreibe eine freundliche Antwort zur Lieferung."],
    "fr": ["Résume la réunion en trois points.", "Traduis ce texte en anglais.",
           "Rédige une réponse polie au client."],
    "nl": ["Vat de vergadering samen.", "Vertaal de tekst naar het Engels.",
           "Schrijf een vriendelijk antwoord over de levering."],
    "es": ["Resume la reunión en tres puntos.", "Traduce el texto al inglés.",
           "Escribe una respuesta amable al cliente."],
    "it": ["Riassumi la riunione in tre punti.", "Traduci il testo in inglese.",
           "Scrivi una risposta cortese al cliente."],
    "pl": ["Podsumuj spotkanie w trzech punktach.", "Przetłumacz tekst na angielski.",
           "Napisz uprzejmą odpowiedź do klienta."],
    "en": ["Summarise the meeting in three bullet points.", "Translate this into Swedish.",
           "Write a friendly reply about the delivery date."],
}


# --- checksums ---------------------------------------------------------------

def luhn_digit(payload: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(payload)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def mod11(digits: str, weights) -> int | None:
    rest = sum(int(d) * w for d, w in zip(digits, weights)) % 11
    k = 0 if rest == 0 else 11 - rest
    return None if k == 10 else k


def iban_check(country: str, bban: str) -> str:
    s = bban + country + "00"
    n = int("".join(str(int(c, 36)) for c in s))
    return f"{98 - n % 97:02d}"


# --- value generators ------------------------------------------------------------

class Gen:
    def __init__(self, rng: random.Random):
        self.r = rng

    def digits(self, n: int) -> str:
        return "".join(self.r.choice("0123456789") for _ in range(n))

    def birthdate(self, lo=1940, hi=2006) -> date:
        start = date(lo, 1, 1)
        return start + timedelta(days=self.r.randrange((date(hi, 12, 31) - start).days))

    # Nordic national IDs (checksum-valid) ---------------------------------
    def se_pnr(self) -> str:
        d = self.birthdate()
        day = d.day + (60 if self.r.random() < 0.15 else 0)  # samordningsnummer
        yy, mm, dd = f"{d.year % 100:02d}", f"{d.month:02d}", f"{day:02d}"
        serial = self.digits(3)
        check = luhn_digit(yy + mm + dd + serial)
        style = self.r.randrange(3)
        if style == 0:
            return f"{yy}{mm}{dd}-{serial}{check}"
        if style == 1:
            return f"{d.year // 100}{yy}{mm}{dd}-{serial}{check}"
        return f"{d.year // 100}{yy}{mm}{dd}{serial}{check}"

    def no_fnr(self) -> str:
        while True:
            d = self.birthdate()
            day, month = d.day, d.month
            kind = self.r.random()
            if kind < 0.15:
                day += 40  # D-number
            elif kind < 0.3:
                month += 80  # synthetic (Tenor) test number
            if d.year < 2000:
                ind = self.r.randrange(0, 500)
            else:
                ind = self.r.randrange(500, 1000)
            base = f"{day:02d}{month:02d}{d.year % 100:02d}{ind:03d}"
            k1 = mod11(base, (3, 7, 6, 1, 8, 9, 4, 5, 2))
            if k1 is None:
                continue
            k2 = mod11(base + str(k1), (5, 4, 3, 2, 7, 6, 5, 4, 3, 2))
            if k2 is None:
                continue
            fnr = f"{base}{k1}{k2}"
            return fnr if self.r.random() < 0.7 else f"{fnr[:6]} {fnr[6:]}"

    def dk_cpr(self) -> str:
        d = self.birthdate()
        yy = d.year % 100
        if d.year < 2000:
            d7 = self.r.randrange(0, 4)
        else:
            d7 = self.r.choice([4, 9]) if yy <= 36 else self.r.randrange(5, 9)
        head = f"{d.day:02d}{d.month:02d}{yy:02d}"
        compact = self.r.random() < 0.3
        while True:
            serial = f"{d7}{self.digits(3)}"
            if not compact:
                return f"{head}-{serial}"
            w = (4, 3, 2, 7, 6, 5, 4, 3, 2, 1)
            if sum(int(c) * k for c, k in zip(head + serial, w)) % 11 == 0:
                return head + serial

    def fi_hetu(self) -> str:
        d = self.birthdate()
        if d.year < 2000:
            marker = self.r.choice("-YXWVU")
        else:
            marker = self.r.choice("ABCDEF")
        ind = f"{self.r.randrange(2, 900):03d}"
        head = f"{d.day:02d}{d.month:02d}{d.year % 100:02d}"
        check = "0123456789ABCDEFHJKLMNPRSTUVWXY"[int(head + ind) % 31]
        return f"{head}{marker}{ind}{check}"

    # Other EU national IDs (checksum-valid; not covered by the detectors) --
    def nl_bsn(self) -> str:
        while True:
            body = self.digits(8)
            s = sum(int(c) * w for c, w in zip(body, range(9, 1, -1)))
            last = s % 11
            if last < 10 and body[0] != "0":
                return body + str(last)

    def pl_pesel(self) -> str:
        d = self.birthdate()
        mm = d.month + (20 if d.year >= 2000 else 0)
        body = f"{d.year % 100:02d}{mm:02d}{d.day:02d}{self.digits(4)}"
        w = (1, 3, 7, 9, 1, 3, 7, 9, 1, 3)
        return body + str((10 - sum(int(c) * k for c, k in zip(body, w)) % 10) % 10)

    def es_dni(self) -> str:
        n = self.r.randrange(10_000_000, 99_999_999)
        return f"{n}{'TRWAGMYFPDXBNJZSQVHLCKE'[n % 23]}"

    def fr_nir(self) -> str:
        d = self.birthdate()
        body = f"{self.r.choice('12')}{d.year % 100:02d}{d.month:02d}{self.r.randrange(1, 96):02d}{self.digits(6)}"
        key = 97 - int(body) % 97
        return f"{body[0]} {body[1:3]} {body[3:5]} {body[5:7]} {body[7:10]} {body[10:13]} {key:02d}"

    def nid(self, locale: str) -> str:
        return {"se": self.se_pnr, "no": self.no_fnr, "dk": self.dk_cpr, "fi": self.fi_hetu,
                "nl": self.nl_bsn, "pl": self.pl_pesel, "es": self.es_dni,
                "fr": self.fr_nir}[locale]()

    # Phones ---------------------------------------------------------------
    def phone(self, locale: str) -> str:
        r, d = self.r, self.digits
        nn = f"{r.randrange(5, 100):02d}"
        options = {
            "se": [f"+46 70 174 06 {nn}", f"070-174 06 {nn}", f"+467017406{nn}", f"070 174 06 {nn}"],
            "no": [f"+47 4{d(2)} {d(2)} {d(3)}", f"9{d(2)} {d(2)} {d(3)}", f"+479{d(7)}",
                   f"4{d(1)} {d(2)} {d(2)} {d(2)}"],
            "dk": [f"+45 2{d(1)} {d(2)} {d(2)} {d(2)}", f"3{d(1)} {d(2)} {d(2)} {d(2)}",
                   f"+452{d(7)}", f"+45 {d(4)} {d(4)}"],
            "fi": [f"+358 40 {d(3)} {d(4)}", f"040 {d(3)} {d(4)}", f"+35850{d(7)}",
                   f"050-{d(3)} {d(4)}"],
            "de": [f"+49 30 {d(7)}", f"030 {d(8)}", f"+49 151 {d(8)}", f"0151/{d(8)}"],
            "fr": [f"+33 6 39 98 {d(2)} {d(2)}", f"06 39 98 {d(2)} {d(2)}", f"+33639 98{d(4)}",
                   f"06.39.98.{d(2)}.{d(2)}"],
            "nl": [f"+31 6 {d(8)}", f"06-{d(8)}", f"+316{d(8)}", f"020 {d(3)} {d(4)}"],
            "es": [f"+34 6{d(2)} {d(3)} {d(3)}", f"6{d(2)} {d(2)} {d(2)} {d(2)}", f"+346{d(8)}",
                   f"91 {d(3)} {d(2)} {d(2)}"],
            "it": [f"+39 3{d(2)} {d(3)} {d(4)}", f"3{d(2)} {d(3)} {d(4)}", f"+393{d(9)}",
                   f"06 {d(4)} {d(4)}"],
            "pl": [f"+48 5{d(2)} {d(3)} {d(3)}", f"5{d(2)} {d(3)} {d(3)}", f"+485{d(8)}",
                   f"5{d(2)}-{d(3)}-{d(3)}"],
            "gb": [f"+44 7700 900{d(3)}", f"07700 900{d(3)}", f"+447700900{d(3)}",
                   f"(07700) 900 {d(3)}"],
        }[locale]
        return r.choice(options)

    # IBANs ------------------------------------------------------------------
    IBAN_BBAN: ClassVar[dict[str, tuple[str, list[tuple[str, int]]]]] = {
        "se": ("SE", [("n", 20)]), "no": ("NO", [("n", 11)]), "dk": ("DK", [("n", 14)]),
        "fi": ("FI", [("n", 14)]), "de": ("DE", [("n", 18)]), "fr": ("FR", [("n", 23)]),
        "nl": ("NL", [("a", 4), ("n", 10)]), "es": ("ES", [("n", 20)]),
        "it": ("IT", [("a", 1), ("n", 22)]), "pl": ("PL", [("n", 24)]),
        "gb": ("GB", [("a", 4), ("n", 14)]),
    }

    def iban(self, locale: str) -> str:
        country, spec = self.IBAN_BBAN[locale]
        bban = "".join(
            "".join(self.r.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for _ in range(n))
            if kind == "a" else self.digits(n)
            for kind, n in spec
        )
        iban = country + iban_check(country, bban) + bban
        if self.r.random() < 0.5:
            return iban
        return " ".join(iban[i:i + 4] for i in range(0, len(iban), 4))

    # Cards ------------------------------------------------------------------
    def card(self) -> str:
        kind = self.r.randrange(3)
        if kind == 2:  # Amex 15 digits, 4-6-5
            payload = self.r.choice(["34", "37"]) + self.digits(12)
            n = payload + luhn_digit(payload)
            return f"{n[:4]} {n[4:10]} {n[10:]}"
        payload = (self.r.choice(["4"]) + self.digits(14) if kind == 0
                   else f"5{self.r.randrange(1, 6)}" + self.digits(13))
        n = payload + luhn_digit(payload)
        sep = self.r.choice([" ", "-", ""])
        return sep.join(n[i:i + 4] for i in range(0, 16, 4))

    def ip(self) -> str:
        if self.r.random() < 0.15:
            return f"2001:db8:{self.r.randrange(0, 0xffff):x}::{self.r.randrange(1, 0xffff):x}"
        net = self.r.choice(["192.0.2", "198.51.100", "203.0.113"])
        return f"{net}.{self.r.randrange(1, 255)}"


def ascii_fold(s: str) -> str:
    s = s.replace("ø", "o").replace("Ø", "O").replace("æ", "ae").replace("ß", "ss")
    s = s.replace("ł", "l")
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def email(g: Gen, first: str, last: str) -> str:
    f = ascii_fold(first).lower()
    last_part = ascii_fold(last).lower().replace(" ", "")
    domain = g.r.choice(["example.com", "example.org", "example.net", "firma.example",
                         "mail.example", "sub.example.co.uk"])
    style = g.r.randrange(4)
    if style == 0:
        return f"{f}.{last_part}@{domain}"
    if style == 1:
        return f"{f[0]}{last_part}{g.r.randrange(1, 99)}@{domain}"
    if style == 2:
        return f"{f}+news@{domain}"
    return f"{f.upper()}.{last_part.upper()}@{domain.upper()}"


# --- assembly ------------------------------------------------------------------

PLACEHOLDER_LABEL = {
    "{name}": "person_name", "{email}": "email", "{phone}": "phone", "{iban}": "iban",
    "{nid}": "national_id", "{card}": "credit_card", "{ip}": "ip_address",
    "{addr}": "postal_address",
}


def build() -> list[dict]:
    rng = random.Random(SEED)
    g = Gen(rng)
    out: list[dict] = []
    counters: dict[str, int] = {}

    def add(locale: str, lang: str, kind: str, cat: str, text: str, labels: set[str]):
        key = f"{locale}-{cat}"
        counters[key] = counters.get(key, 0) + 1
        out.append({
            "id": f"{key}-{counters[key]:03d}",
            "locale": locale,
            "lang": lang,
            "kind": kind,
            "text": text,
            "labels": sorted(labels),
        })

    def fill(locale: str, tpl: str, first: str, last: str) -> tuple[str, set[str]]:
        labels = {lbl for ph, lbl in PLACEHOLDER_LABEL.items() if ph in tpl}
        values = {
            "name": f"{first} {last}",
            "email": email(g, first, last),
            "phone": g.phone(locale),
            "iban": g.iban(locale),
            "nid": g.nid(locale) if "{nid}" in tpl else "",
            "card": g.card(),
            "ip": g.ip(),
            "addr": rng.choice(ADDRESSES[locale]).format(n=rng.randrange(1, 120)),
        }
        return tpl.format(**values), labels

    for locale, (lang, firsts, lasts) in LOCALES.items():
        tpls = T[lang]
        reps = {"email": 2, "phone": 3, "iban": 2, "card": 2, "ip": 2, "nid": 4,
                "health": 1, "financial": 1, "contact": 1}
        for cat, n in reps.items():
            templates = list(tpls[cat])
            if cat == "nid" and not templates and locale in ("nl", "pl", "es", "fr"):
                templates = [{"nl": "Mijn BSN is {nid}.", "pl": "Mój PESEL to {nid}.",
                              "es": "Mi DNI es {nid}.",
                              "fr": "Mon numéro de sécurité sociale : {nid}"}[locale]]
                n = 2
            for _ in range(n):
                for tpl in templates:
                    text, labels = fill(locale, tpl, rng.choice(firsts), rng.choice(lasts))
                    if cat == "health":
                        labels.add("health_data")
                    if cat in ("financial", "iban"):
                        labels.add("financial_data")
                    add(locale, lang, "positive", cat, text, labels)

        # Mixed: several categories in one prompt.
        for _ in range(3):
            first, last = rng.choice(firsts), rng.choice(lasts)
            parts = [tpls["email"][1], tpls["phone"][1]]
            labels_extra = set()
            if tpls["nid"]:
                parts.append(tpls["nid"][1])
            if rng.random() < 0.5:
                parts.append(tpls["iban"][1])
                labels_extra.add("financial_data")
            text, labels = fill(locale, " ".join(parts), first, last)
            add(locale, lang, "positive", "mixed", text, labels | labels_extra)

        # Plain negatives.
        for text in NEUTRAL[lang]:
            add(locale, lang, "negative", "neutral", text, set())

        # Hard negatives: numbers and strings that look like PII but are not.
        order, invoice, customer, date_w, tracking, amount, org = NEG_WORDS[lang]
        d = g.birthdate(2018, 2026)
        hard = [
            f"{date_w}: {d.isoformat()}",
            f"{date_w}: {d.day:02d}.{d.month:02d}.{d.year}",
            f"{order} {g.digits(rng.choice([8, 10, 12]))}",
            f"{order} ORD-{d.year}-{g.digits(6)}",
            f"{invoice} {d.strftime('%Y%m%d')}-{g.digits(4)}",
            f"{invoice} {d.strftime('%y%m%d')}-{g.digits(4)}",
            f"{customer} {g.digits(11)}",
            f"{customer} {g.digits(3)} {g.digits(3)} {g.digits(3)}",
            f"{tracking} {g.digits(20)}",
            f"{tracking} JJD00{g.digits(14)}",
            f"EAN {g.digits(13)}",
            f"{amount}: {rng.randrange(1, 999)} {rng.randrange(100, 999)},{g.digits(2)}",
            f"{org} {g.digits(6)}-{g.digits(4)}",
            f"{org} {locale.upper()}{g.digits(10)}",
            f"Firmware 4.{rng.randrange(1, 20)}.{rng.randrange(0, 9)}.{rng.randrange(1, 200)}",
            f"Build {d.strftime('%Y%m%d%H%M%S')}",
            f"ref 4b1e{g.digits(4)}-9c2a-4f1d-8e7b-{g.digits(12)}",
            f"@{ascii_fold(rng.choice(firsts)).lower()}-team, 14:30–16:00",
            f"ISBN 978-91-{g.digits(2)}-{g.digits(5)}-{g.digits(1)}",
        ]
        for text in hard:
            add(locale, lang, "hard_negative", "lookalike", text, set())

    return out


# --- held-out set for the opt-in categories (#351) -------------------------------
#
# Hand-written, independent of the templates above (other names, streets and
# sentences), to measure the opt-in detectors (prompt_shields.pii_extended)
# on text they were not tuned on. Only person_name, postal_address,
# health_data and financial_data are labelled and scored here; other
# entities are left out of the sentences. Some names are outside the
# rule-based detector's given-name list, and some are inflected (Finnish,
# Polish). Hard negatives are capitalised non-names, streets without a house
# number, and health or money words that are not about anyone's data.

OPTIN_DATASET = HERE / "dataset.optin.v1.jsonl"
OPTIN_CATEGORIES = ("financial_data", "health_data", "person_name", "postal_address")

# locale -> (lang, [(labels, text)]). No labels: a hard negative.
OPTIN: dict[str, tuple[str, list[tuple[list[str], str]]]] = {
    "se": ("sv", [
        (["person_name"], "Mötet leds av Gunnel Svensson från ekonomi."),
        (["person_name"], "Skicka avtalet till Torbjörn Ek innan fredag."),
        (["person_name"], "Fråga Sara Lindgren om nycklarna."),
        (["person_name"], "Hej, jag heter Viktor och ringer om fakturan."),
        (["postal_address"], "Adressen är Drottninggatan 53, 111 21 Stockholm."),
        (["person_name", "postal_address"],
         "Skicka paketet till Malin Ek, Södra vägen 7, 412 54 Göteborg."),
        (["health_data"], "Hon är sjukskriven sedan i måndags på grund av depression."),
        (["health_data", "person_name"],
         "Läkaren konstaterade att Per Holm har förhöjt blodtryck."),
        (["financial_data"], "Lönen betalas till mitt bankkonto hos Nordea."),
        (["financial_data"], "Ange clearingnummer och kontonummer på blanketten."),
        ([], "Vi har möte i Stora Konferensrummet klockan tio."),
        ([], "Drottninggatan är avstängd för biltrafik i helgen."),
        ([], "Kör diagnostiken på servern igen."),
        ([], "Receptet på kanelbullar finns i bilagan."),
    ]),
    "no": ("nb", [
        (["person_name"], "Prosjektet ledes av Bjørg Nilsen."),
        (["person_name"], "Kan du sende rapporten til Ola Nordmann?"),
        (["person_name"], "Møtet med Kjetil Bakke er flyttet til torsdag."),
        (["postal_address"], "Kontoret ligger i Karl Johans gate 22, 0159 Oslo."),
        (["person_name", "postal_address"], "Leveres til Silje Moe, Bryggen 3, 5003 Bergen."),
        (["health_data"], "Fastlegen ga ham en ny resept på blodtrykksmedisin."),
        (["health_data"], "Hun har vært sykemeldt i tre uker etter operasjonen."),
        (["financial_data"], "Oppgi kontonummeret ditt for refusjon."),
        (["financial_data"], "Lønnen går inn på bankkontoen min i DNB."),
        ([], "Les mer om Statens vegvesen på nettsiden."),
        ([], "Kongens gate er stengt på grunn av veiarbeid."),
        ([], "Oppskriften trenger to dl melk."),
    ]),
    "dk": ("da", [
        (["person_name"], "Kontakt venligst Jens Hansen i HR."),
        (["person_name"], "Dorthe Lund godkender budgettet."),
        (["person_name"], "Jeg hedder Mads og arbejder på lageret."),
        (["postal_address"], "Butikken ligger på Nørregade 14, 1165 København K."),
        (["person_name", "postal_address"],
         "Send fakturaen til Rikke Holm, Strøget 2, 5000 Odense C."),
        (["health_data"], "Lægen ordinerede antibiotika mod lungebetændelsen."),
        (["health_data"], "Han er sygemeldt med stress i to uger."),
        (["financial_data"], "Hvad er dit reg.nr. og kontonummer?"),
        (["financial_data"], "Lønnen overføres til min bankkonto."),
        ([], "Tivoli Gardens åbner igen i april."),
        ([], "Strøget er fyldt med turister i dag."),
        ([], "Kør en diagnose på printeren."),
    ]),
    "fi": ("fi", [
        (["person_name"], "Kokouksen vetää Pirkko Lehtonen."),
        (["person_name"], "Lähetä sopimus Mikko Heikkiselle."),
        (["person_name"], "Nimeni on Satu ja soitan laskusta."),
        (["postal_address"], "Toimisto on osoitteessa Aleksanterinkatu 15, 00100 Helsinki."),
        (["person_name", "postal_address"], "Paketti: Timo Salo, Kauppakatu 8, 40100 Jyväskylä."),
        (["health_data"], "Lääkäri kirjoitti hänelle uuden reseptin."),
        (["health_data"], "Hän on ollut sairauslomalla masennuksen takia."),
        (["financial_data"], "Ilmoita tilinumerosi palkanmaksua varten."),
        (["financial_data"], "Rahat siirretään pankkitilillesi."),
        ([], "Helsingin Sanomat julkaisi uuden raportin."),
        ([], "Aleksanterinkatu on suljettu remontin vuoksi."),
        ([], "Aja diagnostiikka uudelleen palvelimella."),
    ]),
    "de": ("de", [
        (["person_name"], "Bitte wenden Sie sich an Herrn Schulz."),
        (["person_name"], "Das Protokoll schreibt Katrin Hoffmann."),
        (["person_name"], "Frau Dr. Wagner ist heute nicht im Haus."),
        (["person_name"], "Mein Name ist Lukas Becker."),
        (["postal_address"], "Unsere Adresse: Lindenstraße 12, 50674 Köln."),
        (["person_name", "postal_address"], "Lieferung an Jonas Koch, Am Markt 5, 28195 Bremen."),
        (["health_data"], "Die Hausärztin hat ihn für zwei Wochen krankgeschrieben."),
        (["health_data"],
         "Bei der Untersuchung wurde eine Allergie gegen Penicillin festgestellt."),
        (["financial_data"], "Bitte senden Sie mir Ihre Bankverbindung."),
        (["financial_data"], "Die Steuer-ID steht auf dem Lohnzettel."),
        ([], "Die Deutsche Bahn meldet Verspätungen."),
        ([], "Die Lindenstraße ist eine bekannte Fernsehserie."),
        ([], "Das Rezept für Apfelstrudel ist ganz einfach."),
        ([], "Die neue Verordnung tritt im Januar in Kraft."),
    ]),
    "fr": ("fr", [
        (["person_name"], "Merci de contacter Mme Girard au service client."),
        (["person_name"], "Le rapport a été rédigé par Julien Roux."),
        (["person_name"], "Je m'appelle Élise et j'appelle pour ma commande."),
        (["postal_address"], "Le siège est au 8 boulevard Haussmann, 75009 Paris."),
        (["person_name", "postal_address"],
         "Livrer à Nicolas Petit, 3 rue des Lilas, 31000 Toulouse."),
        (["health_data"], "Le médecin lui a prescrit un arrêt maladie de dix jours."),
        (["health_data"], "Elle suit un traitement contre le diabète depuis 2019."),
        (["financial_data"], "Envoyez-moi votre RIB pour le remboursement."),
        (["financial_data"], "Indiquez votre numéro de compte sur le formulaire."),
        ([], "La Tour Eiffel ferme à 23 heures."),
        ([], "Le boulevard Haussmann est très animé le samedi."),
        ([], "Lance un diagnostic complet du réseau."),
        ([], "Branche l'enceinte Bluetooth dans le salon."),
    ]),
    "nl": ("nl", [
        (["person_name"], "Neem contact op met mevrouw Visser."),
        (["person_name"], "Het verslag is van Pieter Smit."),
        (["person_name"], "Mijn naam is Anouk Mulder."),
        (["postal_address"],
         "Ons kantoor is gevestigd aan de Keizersgracht 123, 1015 CJ Amsterdam."),
        (["person_name", "postal_address"],
         "Stuur het naar Thijs Meijer, Oudegracht 45, 3511 AB Utrecht."),
        (["health_data"], "De huisarts heeft hem medicijnen tegen migraine voorgeschreven."),
        (["health_data"], "Zij is ziekgemeld na de operatie."),
        (["financial_data"], "Wat is je rekeningnummer voor de terugbetaling?"),
        (["financial_data"], "Vul het btw-nummer in op de factuur."),
        ([], "De Nederlandse Spoorwegen rijden vandaag minder treinen."),
        ([], "De Keizersgracht is druk met boten."),
        ([], "Het recept voor appeltaart staat online."),
    ]),
    "es": ("es", [
        (["person_name"], "Por favor, contacta con la Sra. Ruiz."),
        (["person_name"], "El informe lo firma Alberto Navarro."),
        (["person_name"], "Me llamo Marta y llamo por el pedido."),
        (["postal_address"], "La oficina está en Calle de Alcalá 45, 28014 Madrid."),
        (["person_name", "postal_address"],
         "Enviar a Laura Gómez, Avenida Diagonal 210, 08018 Barcelona."),
        (["health_data"], "El médico le recetó antibióticos para la infección."),
        (["health_data"], "Está de baja médica desde el lunes."),
        (["financial_data"], "Necesito tu número de cuenta para la transferencia."),
        (["financial_data"], "Indica el NIF en la factura."),
        ([], "El Real Madrid juega el domingo."),
        ([], "La Calle de Alcalá estará cortada por obras."),
        ([], "La receta de la paella lleva azafrán."),
    ]),
    "it": ("it", [
        (["person_name"], "Per informazioni rivolgersi al Sig. Ferrari."),
        (["person_name"], "Il verbale è stato scritto da Elena Ricci."),
        (["person_name"], "Mi chiamo Davide e chiamo per l'ordine."),
        (["postal_address"], "La sede è in Via Garibaldi 12, 10122 Torino."),
        (["person_name", "postal_address"],
         "Spedire a Chiara Greco, Piazza Navona 4, 00186 Roma."),
        (["health_data"], "Il medico le ha prescritto farmaci per la pressione alta."),
        (["health_data"], "È in malattia da una settimana per l'influenza."),
        (["financial_data"], "Mi serve il numero di conto per il bonifico."),
        (["financial_data"], "Inserisci il codice fiscale nel modulo."),
        ([], "La Gazzetta dello Sport esce ogni giorno."),
        ([], "Via Garibaldi è chiusa al traffico."),
        ([], "La ricetta della carbonara non prevede la panna."),
        ([], "Il reato è caduto in prescrizione."),
    ]),
    "pl": ("pl", [
        (["person_name"], "Proszę skontaktować się z Panią Kowalczyk."),
        (["person_name"], "Raport przygotował Tomasz Zieliński."),
        (["person_name"], "Nazywam się Agnieszka i dzwonię w sprawie zamówienia."),
        (["postal_address"], "Biuro mieści się przy ul. Marszałkowska 10, 00-590 Warszawa."),
        (["person_name", "postal_address"],
         "Wysłać do Piotra Lewandowskiego, ul. Floriańska 3, 31-019 Kraków."),
        (["health_data"], "Lekarz przepisał mu nowe leki na nadciśnienie."),
        (["health_data"], "Jest na zwolnieniu lekarskim od poniedziałku."),
        (["financial_data"], "Podaj numer rachunku do zwrotu."),
        (["financial_data"], "Wpisz NIP na fakturze."),
        ([], "Polskie Koleje Państwowe zmieniły rozkład."),
        ([], "Ulica Marszałkowska jest zakorkowana."),
        ([], "Przepis na pierogi jest w załączniku."),
    ]),
    "gb": ("en", [
        (["person_name"], "Please forward this to Mrs Patel in accounts."),
        (["person_name"], "The minutes were taken by Harriet Wilson."),
        (["person_name"], "My name is Callum Reid and I'm calling about my order."),
        (["person_name"], "Ask Priya Sharma to approve the budget."),
        (["postal_address"], "Our office is at 42 Queen Street, Edinburgh EH2 1JX."),
        (["person_name", "postal_address"], "Ship to Tom Evans, 7 Mill Lane, Cambridge CB2 1RX."),
        (["health_data"],
         "She was diagnosed with epilepsy last year and takes medication daily."),
        (["health_data"], "He has been off sick with depression since March."),
        (["financial_data"], "Please send your sort code and account number."),
        (["financial_data"], "What are your bank details for the refund?"),
        ([], "Microsoft Teams will restart for an update tonight."),
        ([], "Queen Street station is closed this weekend."),
        ([], "Run the diagnostics on the build server."),
        ([], "The recipe calls for two eggs."),
        ([], "Update your account settings to enable dark mode."),
    ]),
}


def build_optin() -> list[dict]:
    out = []
    for locale, (lang, rows) in OPTIN.items():
        for i, (labels, text) in enumerate(rows, 1):
            out.append({
                "id": f"{locale}-optin-{i:03d}",
                "locale": locale,
                "lang": lang,
                "kind": "positive" if labels else "hard_negative",
                "text": text,
                "labels": sorted(labels),
            })
    return out


# --- second held-out set for names and addresses (#351, recall work) ------------
#
# Written before the name and address rules were changed for #351's recall
# work, and never used to tune them: the rules were tuned on the misses of
# dataset.optin.v1.jsonl (which is therefore no longer held out for names and
# addresses) and on general knowledge of each language. Only person_name and
# postal_address are labelled and scored. People are fictional (common given
# names and surnames combined at random; "Jan Kowalski" is the Polish
# placeholder name); streets are common street names with invented numbers and
# postcodes. Positives cover names outside any list, inflected names, lowercase
# and abbreviated titles, sign-offs, surname-first forms, PO boxes and streets
# without a street word. Hard negatives are companies, sports clubs, products,
# streets without a number, and platform or gate numbers.

OPTIN_V2_DATASET = HERE / "dataset.optin.v2.jsonl"
OPTIN_V2_CATEGORIES = ("person_name", "postal_address")

_N, _A, _NA = ["person_name"], ["postal_address"], ["person_name", "postal_address"]

OPTIN_V2: dict[str, tuple[str, list[tuple[list[str], str]]]] = {
    "se": ("sv", [
        (_N, "Kan du boka ett möte med Birgitta Holmqvist på tisdag?"),
        (_N, "Avtalet undertecknades av Leif Gustafsson."),
        (_N, "Ring Åsa Bergström när leveransen kommer."),
        (_N, "Jag pratade med fru Lindqvist på kontoret."),
        (_N, "Hälsningar, Göran Nyberg"),
        (_N, "Ärendet handläggs av Ingela Sjöberg på kundtjänst."),
        (_N, "Kontaktperson: Holm, Ebba"),
        (_A, "Leverera till Lönnvägen 14, 352 36 Växjö."),
        (_A, "Vi har flyttat till Kungsgatan 8B, 2 tr, 411 19 Göteborg."),
        (_A, "Postadress: Box 1234, 103 95 Stockholm."),
        (_A, "Butiken ligger på Östra Hamngatan 21 i Göteborg."),
        (_NA, "Skicka kortet till Elsa Wikström, Björkstigen 3, 762 31 Rimbo."),
        (_NA, "Faktura till Henrik Dahl, Stora Nygatan 40, 211 37 Malmö."),
        ([], "Volvo Cars presenterade en ny modell i går."),
        ([], "Vi ses vid Kungsgatan, utanför biografen."),
        ([], "Gröna Lund öppnar den 25 april."),
        ([], "Tåget avgår från spår 4 klockan 08.15."),
        ([], "Sverige vann mot Norge med 3 mot 1."),
    ]),
    "no": ("nb", [
        (_N, "Møtet ble ledet av Ragnhild Haugen."),
        (_N, "Send kontrakten til Terje Solberg innen fredag."),
        (_N, "Jeg snakket med fru Berg i resepsjonen."),
        (_N, "Hilsen Åse Johansen"),
        (_N, "Saken behandles av Geir Pedersen."),
        (_N, "Spør Ingrid Lie om nøklene."),
        (_N, "Mitt navn er Håkon Strand."),
        (_A, "Adressen er Storgata 15, 0184 Oslo."),
        (_A, "Pakken leveres til Fjellveien 7B, 5019 Bergen."),
        (_A, "Kontoret holder til i Dronningens gate 10, 7011 Trondheim."),
        (_A, "Postboks 456 Sentrum, 0105 Oslo"),
        (_NA, "Faktura sendes til Lars Eide, Skolegata 3, 4006 Stavanger."),
        (_NA, "Varene sendes til Marit Hagen, Elvebakken 12, 9008 Tromsø."),
        ([], "Norsk Hydro la frem resultatene i dag."),
        ([], "Storgata er stengt for trafikk i helgen."),
        ([], "Flyet går fra gate 22 på Gardermoen."),
        ([], "Vi bestilte 3 pizzaer til lunsj."),
        ([], "Nordlyset kan sees fra Tromsø i vinter."),
    ]),
    "dk": ("da", [
        (_N, "Mødet ledes af Birthe Kristensen."),
        (_N, "Spørg Henning Larsen om nøglerne."),
        (_N, "Med venlig hilsen Lone Mortensen"),
        (_N, "Jeg talte med fru Thomsen i går."),
        (_N, "Kontrakten blev underskrevet af Bent Poulsen."),
        (_N, "Ring til Kirsten Jensen inden kl. 12."),
        (_N, "Mit navn er Torben Nielsen."),
        (_A, "Adressen er Vesterbrogade 32, 1620 København V."),
        (_A, "Vi er flyttet til Skovvej 18, 8000 Aarhus C."),
        (_A, "Butikken ligger på Store Kongensgade 50, 1264 København K."),
        (_A, "Afhentning på Havnegade 4, 1. sal, 5000 Odense C."),
        (_NA, "Pakken sendes til Jesper Holm, Engvej 9, 4000 Roskilde."),
        (_NA, "Fakturaen skal til Signe Bach, Algade 21, 9000 Aalborg."),
        ([], "Novo Nordisk hæver forventningerne til året."),
        ([], "Vesterbrogade er lukket på grund af vejarbejde."),
        ([], "Vi spiste frokost i Nyhavn i går."),
        ([], "Kampen sluttede 2-1 til FC København."),
        ([], "Opdater Microsoft Word til den nyeste version."),
    ]),
    "fi": ("fi", [
        (_N, "Kokouksen puheenjohtajana toimii Raili Koskinen."),
        (_N, "Soita Jouni Mäkiselle huomenna."),
        (_N, "Ystävällisin terveisin Tuula Virtanen"),
        (_N, "Sopimuksen allekirjoitti Esa Järvinen."),
        (_N, "Kysy Hanna Laaksolta avaimista."),
        (_N, "Asiaa hoitaa Markku Heinonen asiakaspalvelussa."),
        (_N, "Minun nimeni on Pertti Korhonen."),
        (_A, "Osoite on Mannerheimintie 12 B 5, 00100 Helsinki."),
        (_A, "Toimitus osoitteeseen Hämeenkatu 20, 33200 Tampere."),
        (_A, "Toimisto sijaitsee osoitteessa Läntinen Pitkäkatu 4, 20100 Turku."),
        (_A, "Postiosoite: PL 123, 00101 Helsinki"),
        (_NA, "Lähetä paketti: Anna Lehtinen, Koivukuja 3, 90100 Oulu."),
        (_NA, "Lasku osoitteeseen Mika Rantanen, Rantatie 7, 15100 Lahti."),
        ([], "Nokia julkaisi uuden puhelimen."),
        ([], "Mannerheimintie on suljettu liikenteeltä."),
        ([], "Juna lähtee raiteelta 7 kello 9."),
        ([], "Suomen Pankki nosti korkoa."),
        ([], "Linux Mint 21 on asennettu palvelimelle."),
    ]),
    "de": ("de", [
        (_N, "Bitte rufen Sie Herrn Dr. Bauer zurück."),
        (_N, "Die Sitzung leitet Ursula Fischer."),
        (_N, "Mit freundlichen Grüßen Dieter Schmitt"),
        (_N, "Ich habe mit Frau Krüger gesprochen."),
        (_N, "Das Angebot kommt von Sebastian Wolf."),
        (_N, "Ansprechpartnerin ist Petra Neumann aus dem Vertrieb."),
        (_N, "Der Vertrag wurde von Herrn Zimmermann unterschrieben."),
        (_A, "Bitte liefern an Hauptstraße 45, 10827 Berlin."),
        (_A, "Unser Büro: Goethestr. 7, 80336 München."),
        (_A, "Die Praxis ist in der Kaiser-Wilhelm-Straße 3, 20355 Hamburg."),
        (_A, "Postfach 10 12 34, 70011 Stuttgart"),
        (_NA, "Rechnung an Anna Schäfer, Bergweg 12, 69117 Heidelberg."),
        (_NA, "Versand an Moritz Krämer, An der Alster 8, 20099 Hamburg."),
        ([], "Die Deutsche Telekom erhöht die Preise."),
        ([], "Die Hauptstraße ist wegen Bauarbeiten gesperrt."),
        ([], "Wir treffen uns am Brandenburger Tor."),
        ([], "Version 12 von Microsoft Office ist veraltet."),
        ([], "Bayern München gewann mit 3:0."),
    ]),
    "fr": ("fr", [
        (_N, "Veuillez contacter M. Lefèvre au service juridique."),
        (_N, "Le contrat a été signé par Isabelle Moreau."),
        (_N, "Cordialement, Thierry Lambert"),
        (_N, "J'ai parlé avec madame Fontaine ce matin."),
        (_N, "La réunion est animée par Sylvie Garnier."),
        (_N, "Demandez les clés à François Mercier."),
        (_N, "Je m'appelle Gaëlle Bonnet."),
        (_A, "Notre adresse : 15 avenue Victor Hugo, 69002 Lyon."),
        (_A, "Livraison au 27, rue Nationale, 59000 Lille."),
        (_A, "Le cabinet est situé 4 place Bellecour, 69002 Lyon."),
        (_A, "BP 4521, 33000 Bordeaux Cedex"),
        (_NA, "Envoyer à Céline Dupont, 9 allée des Tilleuls, 44000 Nantes."),
        (_NA, "Facture à Olivier Martin, 112 boulevard de la Liberté, 13001 Marseille."),
        ([], "La Société Générale publie ses résultats."),
        ([], "L'avenue Victor Hugo est fermée dimanche."),
        ([], "Rendez-vous place de la Concorde à midi."),
        ([], "Le TGV part du quai 4 à 8 h."),
        ([], "Le Paris Saint-Germain a gagné 2 à 0."),
    ]),
    "nl": ("nl", [
        (_N, "Het contract is getekend door Marieke de Vries."),
        (_N, "Bel meneer Jansen even terug."),
        (_N, "Met vriendelijke groet, Henk Bakker"),
        (_N, "De vergadering wordt geleid door Annelies van Dijk."),
        (_N, "Vraag het aan Kees Hendriks."),
        (_N, "Ik heb gesproken met mevrouw De Boer."),
        (_N, "Mijn naam is Sven van den Berg."),
        (_A, "Ons adres is Prinsengracht 263, 1016 GV Amsterdam."),
        (_A, "Bezorgen op Dorpsstraat 12a, 3732 HJ De Bilt."),
        (_A, "Het kantoor zit aan de Coolsingel 40, 3011 AD Rotterdam."),
        (_A, "Postbus 1234, 2500 BB Den Haag"),
        (_NA, "Stuur de factuur naar Joris Peters, Lindelaan 5, 5611 AA Eindhoven."),
        (_NA, "Levering aan Ilse Vos, Molenweg 18, 9711 KA Groningen."),
        ([], "Albert Heijn verlaagt de prijzen."),
        ([], "De Prinsengracht is afgesloten voor verkeer."),
        ([], "De trein vertrekt van spoor 5."),
        ([], "Ajax won met 2-0 van PSV."),
        ([], "Open Microsoft Teams voor de vergadering."),
    ]),
    "es": ("es", [
        (_N, "Por favor, llama al Sr. Fernández."),
        (_N, "El contrato lo firmó Lucía Herrera."),
        (_N, "Un saludo, Ramón Castillo"),
        (_N, "La reunión la dirige Pilar Ortega."),
        (_N, "Pregunta a Andrés Molina por las llaves."),
        (_N, "He hablado con la señora Delgado."),
        (_N, "Mi nombre es Rocío Vega."),
        (_A, "Nuestra dirección es Calle Mayor 25, 28013 Madrid."),
        (_A, "Envío a C/ Sierpes 12, 2º B, 41004 Sevilla."),
        (_A, "La tienda está en Avenida de la Constitución 8, 46001 Valencia."),
        (_A, "Apartado de Correos 345, 08080 Barcelona"),
        (_NA, "Factura a Sergio Romero, Plaza de España 3, 50001 Zaragoza."),
        (_NA, "Mandar a Elena Torres, Calle Larios 7, 29005 Málaga."),
        ([], "El Corte Inglés abre el domingo."),
        ([], "La Calle Mayor está cortada por la procesión."),
        ([], "El tren sale del andén 3."),
        ([], "El Barcelona ganó 3 a 1."),
        ([], "Actualiza Windows 11 esta noche."),
    ]),
    "it": ("it", [
        (_N, "Si prega di contattare il dott. Russo."),
        (_N, "Il contratto è stato firmato da Alessandra Conti."),
        (_N, "Cordiali saluti, Stefano Gallo"),
        (_N, "La riunione è guidata da Silvia Marino."),
        (_N, "Chiedi a Massimo Bruno le chiavi."),
        (_N, "Ho parlato con la signora Colombo."),
        (_N, "Il mio nome è Federico Rinaldi."),
        (_A, "Il nostro indirizzo è Via Dante 15, 20121 Milano."),
        (_A, "Consegna in Corso Vittorio Emanuele II 45, 10125 Torino."),
        (_A, "L'ufficio si trova in Piazza del Duomo 2, 50122 Firenze."),
        (_A, "Casella Postale 123, 00187 Roma"),
        (_NA, "Spedire a Giorgio Esposito, Via dei Mille 8, 80121 Napoli."),
        (_NA, "Fattura a Laura Moretti, Viale Europa 30, 40133 Bologna."),
        ([], "La Banca d'Italia ha pubblicato il rapporto."),
        ([], "Via Dante è chiusa per lavori."),
        ([], "Il treno parte dal binario 9."),
        ([], "La Juventus ha vinto 2 a 1."),
        ([], "Aggiorna Google Chrome alla versione 120."),
    ]),
    "pl": ("pl", [
        (_N, "Proszę zadzwonić do pana Nowaka."),
        (_N, "Umowę podpisała Ewa Wiśniewska."),
        (_N, "Pozdrawiam, Marek Kamiński"),
        (_N, "Spotkanie prowadzi Beata Wójcik."),
        (_N, "Zapytaj Pawła Dąbrowskiego o klucze."),
        (_N, "Rozmawiałem z panią Lewandowską."),
        (_N, "Mam na imię Grzegorz."),
        (_A, "Adres: ul. Piotrkowska 120, 90-006 Łódź."),
        (_A, "Dostawa na ul. Nowy Świat 15/17, 00-029 Warszawa."),
        (_A, "Biuro znajduje się przy al. Jerozolimskie 65, 00-697 Warszawa."),
        (_A, "Skrytka pocztowa 12, 80-001 Gdańsk"),
        (_NA, "Wysłać do Anny Mazur, ul. Długa 8, 80-827 Gdańsk."),
        (_NA, "Faktura dla Jan Kowalski, ul. Słoneczna 4, 30-001 Kraków."),
        ([], "Orlen podniósł ceny paliw."),
        ([], "Ulica Piotrkowska jest pełna turystów."),
        ([], "Pociąg odjeżdża z peronu 2."),
        ([], "Legia wygrała 2:0."),
        ([], "Zainstaluj Microsoft Office na laptopie."),
    ]),
    "gb": ("en", [
        (_N, "Please call Mr O'Brien back today."),
        (_N, "The contract was signed by Gemma Thornton."),
        (_N, "Kind regards, Nigel Pritchard"),
        (_N, "The meeting is chaired by Fiona MacLeod."),
        (_N, "Ask Ravi Chandra for the keys."),
        (_N, "I spoke to Ms Okafor this morning."),
        (_N, "Contact: Jones, Rebecca"),
        (_A, "Deliver to 14 Elm Road, Leeds LS6 2AB."),
        (_A, "Our office is at Flat 3, 22 Victoria Avenue, Bristol."),
        (_A, "Send it to 5 Church Lane, Little Snoring, Norfolk."),
        (_A, "PO Box 123, Manchester M60 1AA"),
        (_NA, "Ship to Daniel Hughes, 8 Park Crescent, Bath BA1 2AA."),
        (_NA, "Invoice Sophie Kendall, 31 Kings Road, Reading."),
        ([], "Marks and Spencer reported strong sales."),
        ([], "Oxford Street is busy before Christmas."),
        ([], "Your train leaves from platform 9."),
        ([], "Arsenal beat Chelsea 2-1."),
        ([], "Install Windows Server 2022 on the new box."),
    ]),
}


def build_optin_v2() -> list[dict]:
    out = []
    for locale, (lang, rows) in OPTIN_V2.items():
        for i, (labels, text) in enumerate(rows, 1):
            out.append({
                "id": f"{locale}-optin2-{i:03d}",
                "locale": locale,
                "lang": lang,
                "kind": "positive" if labels else "hard_negative",
                "text": text,
                "labels": sorted(labels),
            })
    return out


# --- checksum set: valid vs. invalid Nordic IDs and IBANs (#35) ----------------
#
# Sentences that carry a Swedish, Norwegian, Danish or Finnish personal
# identity number, or an IBAN of the same countries, either checksum-valid
# (positive) or with one check digit changed (hard negative), so the set
# measures whether the detectors tell the two apart. Only national_id and
# iban are labelled and scored here. Built from its own seed, so adding it
# left dataset.v1.jsonl unchanged.
#
# Denmark: since 2007 a CPR number need not pass mod-11, so a hyphenated CPR
# with a failing mod-11 is still a valid CPR (positive); a CPR with an
# impossible date is a hard negative, and so is an unhyphenated one failing
# mod-11 (the detector requires mod-11 there).

CHECKSUM_DATASET = HERE / "dataset.checksum.v1.jsonl"
CHECKSUM_SEED = 3501
CHECKSUM_CATEGORIES = ("iban", "national_id")

CHECKSUM_NID_TEMPLATES = {
    "se": ("sv", ["Mitt personnummer är {v}.", "Personnr: {v}", "Kunden uppgav personnummer {v} i samtalet.",
                  "Samordningsnummer {v} gäller för den sökande."]),
    "no": ("nb", ["Fødselsnummeret mitt er {v}.", "Fnr: {v}", "Pasienten oppga fødselsnummer {v}.",
                  "D-nummer {v} er registrert på søknaden."]),
    "dk": ("da", ["Mit CPR-nummer er {v}.", "CPR: {v}", "Borgeren opgav cpr-nr. {v} ved skranken.",
                  "Personnummer {v} står på sygesikringskortet."]),
    "fi": ("fi", ["Henkilötunnukseni on {v}.", "Hetu: {v}", "Asiakas antoi henkilötunnuksen {v}.",
                  "Henkilötunnus {v} on hakemuksessa."]),
}
CHECKSUM_IBAN_TEMPLATES = {
    "se": ["Betala till IBAN {v}.", "Mottagarens konto: {v}"],
    "no": ["Betal til IBAN {v}.", "Mottakers konto: {v}"],
    "dk": ["Betal til IBAN {v}.", "Modtagerens konto: {v}"],
    "fi": ["Maksa IBAN-tilille {v}.", "Saajan tili: {v}"],
}


def _bump_digit(s: str, index: int, rng: random.Random) -> str:
    """``s`` with the digit at ``index`` changed to a different digit."""
    d = int(s[index])
    new = (d + rng.randrange(1, 10)) % 10
    return s[:index] + str(new) + s[index + 1:]


def _last_digit_index(s: str) -> int:
    return max(i for i, c in enumerate(s) if c.isdigit())


def _invalid_nid(g: Gen, locale: str) -> tuple[str, str]:
    """A national ID with a broken checksum (or date, for DK), and how."""
    r = g.r
    if locale == "se":
        v = g.se_pnr()
        return _bump_digit(v, _last_digit_index(v), r), "luhn"
    if locale == "no":
        v = g.no_fnr()
        return _bump_digit(v, _last_digit_index(v), r), "mod11"
    if locale == "fi":
        v = g.fi_hetu()
        table = "0123456789ABCDEFHJKLMNPRSTUVWXY"
        wrong = r.choice([c for c in table if c != v[-1]])
        return v[:-1] + wrong, "mod31"
    # dk
    if r.random() < 0.5:
        # impossible date: day 32..39 or month 13..19, hyphenated
        dd, mm = f"{r.randrange(1, 29):02d}", f"{r.randrange(1, 13):02d}"
        if r.random() < 0.5:
            dd = f"{r.randrange(32, 40)}"
        else:
            mm = f"{r.randrange(13, 20)}"
        return f"{dd}{mm}{r.randrange(0, 100):02d}-{r.randrange(0, 4)}{g.digits(3)}", "date"
    w = (4, 3, 2, 7, 6, 5, 4, 3, 2, 1)
    while True:
        v = g.dk_cpr().replace("-", "")
        bad = _bump_digit(v, 9, r)
        if sum(int(c) * k for c, k in zip(bad, w)) % 11:
            return bad, "mod11"


def _dk_cpr_failing_mod11(g: Gen) -> str:
    """A hyphenated CPR with a valid date whose mod-11 fails: still valid."""
    w = (4, 3, 2, 7, 6, 5, 4, 3, 2, 1)
    while True:
        v = g.dk_cpr()
        if "-" in v and sum(int(c) * k for c, k in zip(v.replace("-", ""), w)) % 11:
            return v


def _invalid_iban(g: Gen, locale: str) -> str:
    v = g.iban(locale)
    # Change one BBAN digit: a single-digit change always breaks mod-97.
    i = g.r.choice([i for i, c in enumerate(v) if c.isdigit() and i >= 5])
    return _bump_digit(v, i, g.r)


def build_checksum() -> list[dict]:
    g = Gen(random.Random(CHECKSUM_SEED))
    out: list[dict] = []
    for locale, (lang, tpls) in CHECKSUM_NID_TEMPLATES.items():
        rows: list[tuple[str, str, str, list[str]]] = []  # kind, check, text, labels
        for i in range(12):
            rows.append(("positive", "valid", tpls[i % len(tpls)].format(v=g.nid(locale)),
                         ["national_id"]))
        if locale == "dk":
            for i in range(4):
                rows.append(("positive", "valid_no_mod11",
                             tpls[i % len(tpls)].format(v=_dk_cpr_failing_mod11(g)),
                             ["national_id"]))
        for i in range(12):
            v, how = _invalid_nid(g, locale)
            rows.append(("hard_negative", how, tpls[i % len(tpls)].format(v=v), []))
        iban_tpls = CHECKSUM_IBAN_TEMPLATES[locale]
        for i in range(6):
            rows.append(("positive", "valid", iban_tpls[i % 2].format(v=g.iban(locale)), ["iban"]))
        for i in range(6):
            rows.append(("hard_negative", "mod97",
                         iban_tpls[i % 2].format(v=_invalid_iban(g, locale)), []))
        for n, (kind, how, text, labels) in enumerate(rows, 1):
            out.append({"id": f"{locale}-checksum-{n:03d}", "locale": locale, "lang": lang,
                        "kind": kind, "check": how, "text": text, "labels": labels})
    return out


def render(records: list[dict]) -> str:
    return "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="fail if the dataset would change")
    args = ap.parse_args(argv)
    outputs = ((DATASET, render(build())), (OPTIN_DATASET, render(build_optin())),
               (OPTIN_V2_DATASET, render(build_optin_v2())),
               (CHECKSUM_DATASET, render(build_checksum())))
    if args.check:
        stale = [p for p, text in outputs
                 if not p.exists() or p.read_text(encoding="utf-8") != text]
        for p in stale:
            print(f"{p} is out of date: run benchmarks/pii/generate.py", file=sys.stderr)
        return 1 if stale else 0
    for path, text in outputs:
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path} ({text.count(chr(10))} examples)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
