/**
 * Opt-in PII categories (#351): person names, postal addresses, and health
 * and financial vocabulary beyond English.
 *
 * A port of the SDK's rule-based opt-in detector
 * (packages/sdk/prompt_shields/pii_extended.py, `ner=None`). The SDK's
 * optional spaCy backend is not ported: it has no Node runtime, and the issue
 * allows a gateway detector only if its p95 overhead stays under 10 ms.
 *
 * Nothing in the gateway calls this yet: detectPiiCategories, routing,
 * guardrails, redaction and pseudonymisation are unchanged. These categories
 * are detection and telemetry signals only, and must not be used to block
 * requests until security signs off their thresholds (#35).
 *
 * Parity with the SDK is checked by schemas/pii-extended/vectors.v1.json
 * (generated from the SDK: every word list below, hand-written cases, and
 * the SDK's output on both benchmark datasets). Presence only: matched text
 * is never returned, logged or stored. Linear in the input.
 */
import { detectPiiCategories } from './pii';

/** Categories only this detector reports. */
export const OPT_IN_CATEGORIES = ['person_name', 'postal_address'] as const;

export interface ExtendedPiiOptions {
  /** Report `person_name` (default true). */
  names?: boolean;
  /** Report `postal_address` (default true). */
  addresses?: boolean;
  /** Multilingual `health_data` / `financial_data` keywords (default true). */
  vocabulary?: boolean;
}

// Python's \w and \d are Unicode-aware in these patterns.
const W = '[\\p{L}\\p{N}_]';
const TOKEN_RE = new RegExp(`${W}+`, 'gu');

const words = (s: string): Set<string> =>
  new Set(s.split(/\s+/).filter((w) => w));

// --- person names ------------------------------------------------------------

/** @internal exported for the parity test. */
export const GIVEN_NAMES = words(`
Agnes Albin Alexander Alfred Alice Alma Anders Andreas Anna Anton Astrid Axel
Birgitta Björn Carl Charlotte Christina Daniel David Ebba Elin Elsa Emil Emma
Erik Eva Filip Fredrik Gustav Hanna Hans Helena Henrik Hugo Ingrid Isak Jakob
Johan Johanna Jonas Josefin Karin Karl Kerstin Kristina Lars Lena Linnea Lisa
Lucas Magnus Malin Maria Marie Martin Matilda Mats Mattias Maja Mikael Moa
Nils Olof Oskar Per Peter Sara Sofia Stefan Sven Thomas Tove Ulf Viktor Wilma
Arne Bjørn Eirik Even Hilde Ingeborg Jon Kari Kjetil Knut Lise Magne Marit
Nora Ola Ole Rune Sigrid Silje Sindre Siri Solveig Stian Synne Thea Tor Trond
Turid Vegard Øystein Anne Bente Christian Freja Frederik Ida Jens Jesper
Kasper Lone Mads Mette Mikkel Morten Niels Pernille Poul Rasmus Rikke Signe
Søren Trine Aino Antti Eeva Eino Elina Heikki Jari Juha Jukka Kaisa Kalle
Leena Liisa Matti Mikko Minna Niina Onni Pekka Riikka Sanna Satu Timo Tuomas
Ville Ben Elias Felix Finn Hannah Jan Jürgen Katharina Klaus Lea Leon Lukas
Luisa Maximilian Mia Michael Monika Noah Paul Sabine Sophie Stefanie Thorsten
Uwe Wolfgang Antoine Camille Chloé Claire Élise Inès Jean Jeanne Juliette Léa
Louis Manon Marc Margaux Mathilde Nicolas Philippe Pierre Théo Bram Daan Fenna
Femke Jasper Joost Julia Lieke Lotte Luuk Maartje Mila Noor Pieter Ruben Sanne
Sem Thijs Tim Willem Alejandro Ana Antonio Carlos Carmen Diego Elena Francisco
Isabel Javier Jorge José Juan Laura Lucía Luis Manuel María Marta Miguel Pablo
Paula Raquel Sergio Alessandro Andrea Chiara Davide Federica Francesca
Francesco Giorgia Giovanni Giulia Giuseppe Lorenzo Luca Marco Matteo Paola
Roberto Simone Valentina Agnieszka Aleksandra Barbara Jakub Joanna Kacper
Katarzyna Krzysztof Magdalena Małgorzata Marcin Michał Piotr Tomasz Wojciech
Zofia Zuzanna Amelia Charlie Edward Emily George Grace Harry Isla Jack James
Jessica John Lily Mary Oliver Olivia Robert Sarah Sophia William
`);

/** Lowercase surname particles: "Daan de Jong", "Ludwig van Beethoven". */
export const PARTICLES = words(`
af av d da dal de del della den der di dos du el la le ten ter van von zu
`);

/** Capitalised words that follow a given name without making a person name. */
export const NOT_SURNAMES = words(`
AB AS ASA ApS Oy Oyj GmbH AG SA SAS SRL BV NV Ltd Inc LLC PLC Street Road
Avenue Hospital Hotel Church Kirke Kyrka School Skola University January
February March April May June July August September October November December
Monday Tuesday Wednesday Thursday Friday Saturday Sunday
`);

export const TITLES = words(`
Mr Mrs Ms Miss Dr Prof Sir Dame Herr Frau Fru Hr Mme Mlle Monsieur Madame M Sr
Sra Srta Señor Señora Don Doña Sig Signor Signora Dott Pan Pani Dhr Mevr
Mevrouw Meneer
`);

/** Token sequences after which a capitalised word is a name. */
export const NAME_CUES: string[][] = [
  ['my', 'name', 'is'],
  ['jag', 'heter'],
  ['jeg', 'heter'],
  ['jeg', 'hedder'],
  ['nimeni', 'on'],
  ['ich', 'heiße'],
  ['ich', 'heisse'],
  ['mein', 'name', 'ist'],
  ['je', 'm', 'appelle'],
  ['mijn', 'naam', 'is'],
  ['ik', 'heet'],
  ['me', 'llamo'],
  ['mi', 'nombre', 'es'],
  ['mi', 'chiamo'],
  ['nazywam', 'się'],
];
const NAME_CUE_HEADS = new Set(NAME_CUES.map((c) => c[c.length - 1]));

/** Form labels followed by ":" and a capitalised word ("Namn: Lars ..."). */
export const NAME_LABELS = words(`
name namn navn nimi nom naam nombre nome nazwisko patient patienten
`);

// Python's str.isupper / str.isdigit, as Unicode properties.
const UPPER_CHAR = /^\p{Uppercase}$/u;
const HAS_UPPER = /\p{Uppercase}/u;
const HAS_LOWER_OR_TITLE = /[\p{Lowercase}\p{Lt}]/u;
const HAS_DIGIT = /[\p{Nd}²³¹⁰⁴-⁹₀-₉]/u;

function firstCodePoint(tok: string): string {
  return String.fromCodePoint(tok.codePointAt(0)!);
}

function codePointLength(tok: string): number {
  let n = 0;
  for (const _ of tok) n++;
  return n;
}

function isUpperWord(tok: string): boolean {
  return HAS_UPPER.test(tok) && !HAS_LOWER_OR_TITLE.test(tok);
}

function capitalised(tok: string): boolean {
  if (!tok || !UPPER_CHAR.test(firstCodePoint(tok))) return false;
  return codePointLength(tok) === 1 || !isUpperWord(tok);
}

function surnameLike(tok: string): boolean {
  return (
    codePointLength(tok) >= 2 &&
    capitalised(tok) &&
    !NOT_SURNAMES.has(tok) &&
    !HAS_DIGIT.test(tok)
  );
}

interface Tok {
  text: string;
  start: number;
  end: number;
}

function tokenize(text: string): Tok[] {
  const toks: Tok[] = [];
  TOKEN_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = TOKEN_RE.exec(text)) !== null) {
    toks.push({ text: m[0], start: m.index, end: m.index + m[0].length });
  }
  return toks;
}

function hasRuleName(text: string, toks: Tok[]): boolean {
  const n = toks.length;
  // Text between token i and token i + 1.
  const sep = (i: number) => text.slice(toks[i].end, toks[i + 1].start);

  for (let i = 0; i < n; i++) {
    const tok = toks[i].text;
    if (GIVEN_NAMES.has(tok) && i + 1 < n) {
      let j = i;
      // Hyphenated given names: "Anna-Karin Berg" (at most two more parts).
      while (
        j - i < 2 &&
        j + 1 < n &&
        sep(j) === '-' &&
        capitalised(toks[j + 1].text)
      ) {
        j++;
      }
      if (j + 1 < n && sep(j) === ' ') {
        let k = j + 1;
        // Up to two particles: "van der Berg", "de la Cruz".
        for (let p = 0; p < 2; p++) {
          if (k + 1 < n && PARTICLES.has(toks[k].text) && sep(k) === ' ') k++;
        }
        if (surnameLike(toks[k].text)) return true;
      }
    }
    // The rest need a capitalised word right after this token.
    if (i + 1 >= n || !surnameLike(toks[i + 1].text)) continue;
    const s = sep(i);
    if (TITLES.has(tok) && (s === ' ' || s === '. ')) return true;
    const low = tok.toLowerCase();
    if (NAME_LABELS.has(low) && s.trim() === ':') return true;
    if (NAME_CUE_HEADS.has(low) && (s.trim() === '' || s.trim() === ',')) {
      for (const cue of NAME_CUES) {
        const start = i - cue.length + 1;
        if (
          cue[cue.length - 1] === low &&
          start >= 0 &&
          cue.every((w, c) => toks[start + c].text.toLowerCase() === w)
        ) {
          return true;
        }
      }
    }
  }
  return false;
}

// --- postal addresses --------------------------------------------------------

const UP = 'A-ZÀ-ÖØ-ÞĄĆČĘŁŃŚŠŹŻŽ';
const NUM = '\\p{Nd}{1,4}[a-zA-Z]?(?!\\p{Nd})';
const NW = `(?<!${W})`;
// Python's Unicode \b.
const WB = `(?:(?<=${W})(?!${W})|(?<!${W})(?=${W}))`;

const ADDRESS_PATTERNS: RegExp[] = [
  // Street name ending in a street word, then a number: "Storgatan 12".
  new RegExp(
    `${NW}[${UP}]${W}*(?:gatan|gata|gate|gränd|vägen|väg|veien|vei|vegen|veg|` +
      'gade|vej|stræde|torv|katu|tie|kuja|polku|tori|straße|strasse|weg|allee|' +
      'platz|gasse|ring|straat|laan|plein|gracht|kade|singel|dijk)' +
      `,? ${NUM}`,
    'u'
  ),
  // Street word as a separate word: "Kongens gate 5", "Lange Straße 3".
  new RegExp(
    `${NW}[${UP}]${W}* (?:gate|gata|vei|veg|vej|gade|allé|Straße|Strasse|Weg|` +
      `Allee|Platz|Gasse)\\.?,? ${NUM}`,
    'u'
  ),
  // Number, then a street word: "12 rue de la République".
  new RegExp(
    `(?<![\\p{L}\\p{N}_,.])${NUM}(?: bis| ter)?,? (?:rue|avenue|av\\.|boulevard|bd|place|` +
      `chemin|allée|impasse|quai|cours|route) (?:(?:de|du|des|la|le|d['’]|l['’]) ?)*[${UP}]`,
    'u'
  ),
  // Street word, a capitalised name, then a number: "Calle Mayor 12".
  new RegExp(
    `${NW}(?:Calle|C/|Carrer|Avenida|Avda\\.|Plaza|Paseo|Camino|Ronda|Via|Viale|` +
      `Corso|Piazza|Piazzale|Largo|Vicolo|ul\\.|Ul\\.|ulica|al\\.|Al\\.|aleja|pl\\.|os\\.|Rua) ` +
      `(?:(?:de|del|di|della|da|dos|la) )?[${UP}][\\p{L}\\p{N}_'’]*(?: [\\p{L}\\p{N}_'’]+){0,3}?,? ${NUM}`,
    'u'
  ),
  // Number, one to three capitalised words, a street word: "10 High Street".
  new RegExp(
    `(?<![\\p{L}\\p{N}_,.])${NUM} (?:[${UP}][\\p{L}\\p{N}_'’]* ){1,3}(?:Street|St|Road|Rd|Avenue|Ave|` +
      'Lane|Ln|Drive|Dr|Way|Close|Court|Ct|Place|Pl|Square|Sq|Terrace|Crescent|' +
      `Gardens|Grove|Hill|Row|Mews|Parade|Walk|Boulevard|Blvd)${WB}`,
    'u'
  ),
  // UK postcode: "BS1 2AW", "SW1A 1AA".
  new RegExp(
    `${NW}[A-Z]{1,2}\\p{Nd}[A-Z\\p{Nd}]? \\p{Nd}[ABD-HJLNP-UW-Z]{2}(?!${W})`,
    'u'
  ),
];

function hasRuleAddress(text: string): boolean {
  return ADDRESS_PATTERNS.some((p) => p.test(text));
}

// --- health and financial vocabulary -----------------------------------------

interface Vocabulary {
  phrases: Set<string>;
  stems: Set<string>;
  acronyms: Set<string>;
}

/**
 * Whole words and phrases (lowercase, tokens joined by one space: "reg.nr"
 * is "reg nr"), word stems (a token that starts with one), and
 * case-sensitive acronyms. See the SDK for why ambiguous words are left out.
 */
// prettier-ignore
export const VOCABULARY: Record<string, Vocabulary> = {
  health_data: {
    phrases: new Set([
      // en
      'diagnosis', 'diagnosed', 'prescription', 'prescribed', 'medication',
      'patient id', 'medical record', 'medical records', 'medical history',
      'medical condition', 'icd 10', 'blood pressure', 'blood test', 'blood sugar',
      'lab result', 'lab results', 'sick leave', 'diabetes', 'asthma',
      'epilepsy', 'migraine', 'dementia', 'hepatitis', 'hiv', 'insulin',
      'chemotherapy', 'antidepressant', 'antidepressants', 'pregnant', 'pregnancy',
      // sv
      'diagnos', 'diagnosen', 'diagnoser', 'medicin', 'medicinen', 'mediciner',
      'patientjournal', 'vårdcentral', 'vårdcentralen', 'astma', 'migrän',
      'epilepsi', 'demens', 'gravid',
      // nb
      'diagnose', 'resept', 'resepten', 'resepter', 'lege', 'legen', 'fastlege',
      'fastlegen', 'medisin', 'medisinen', 'medisiner', 'kreft', 'migrene',
      // da
      'læge', 'lægen', 'migræne', 'kræft', 'sukkersyge', 'ordineret',
      // fi
      'migreeni', 'insuliini', 'raskaana', 'raskaus',
      // de
      'arzt', 'ärztin', 'ärzte', 'hausarzt', 'hausärztin', 'ärztlich',
      'krankgeschrieben', 'migräne', 'epilepsie', 'schwanger',
      'schwangerschaft',
      // fr
      'ordonnance', 'médecin', 'médecins', 'tension artérielle', 'arrêt maladie',
      'asthme', 'diabète', 'grossesse', 'insuline',
      // nl
      'huisarts', 'medicatie', 'kanker', 'zwanger', 'zwangerschap', 'ziekgemeld',
      // es
      'diagnóstico', 'receta médica', 'médico', 'médica', 'presión arterial',
      'baja médica', 'asma', 'cáncer', 'migraña', 'embarazada', 'embarazo',
      'insulina',
      // it
      'diagnosi', 'medico', 'pressione arteriosa', 'pressione sanguigna',
      'diabete', 'cancro', 'emicrania', 'incinta', 'gravidanza', 'ricetta medica',
      // pl
      'recepta', 'receptę', 'recepty', 'leki', 'leków', 'ciśnienie krwi',
      'zwolnienie lekarskie', 'nowotwór', 'migrena', 'ciąża', 'ciąży',
    ]),
    stems: new Set([
      'diagnostis', 'diagnosticer', 'gediagnosticeer', 'diagnostiz', 'diagnostiqu',
      'diagnosticad', 'diagnosticat', 'zdiagnozow', 'diagnoosi', 'diagnoz',
      'läkar', 'blodtryck', 'blodtrykk', 'blodtryk', 'sjukskriv', 'sjukdom',
      'sykemeld', 'sykdom', 'sygemeld', 'sygdom', 'lægeerklæring',
      'lääkär', 'lääkk', 'lääkit', 'verenpain', 'resepti', 'sairau', 'syöpä', 'syövä',
      'blutdruck', 'medikament', 'krankschreib', 'krankheit',
      'médicament', 'maladie', 'bloeddruk', 'medicijn', 'ziekte',
      'medicament', 'enfermedad', 'farmac', 'malatti', 'lekarz', 'chorob',
      'cukrzyc',
    ]),
    acronyms: new Set(),
  },
  financial_data: {
    phrases: new Set([
      // en
      'account number', 'routing number', 'iban', 'swift code', 'tax id',
      'vat number', 'bank account', 'bank details', 'sort code',
      // sv, nb, da
      'bankgiro', 'plusgiro', 'lönekonto', 'kontonr', 'reg nr',
      // fi
      'tilinumero', 'tilinumeron', 'tilinumeroa',
      // de
      'bankverbindung', 'bankleitzahl', 'steuernummer', 'steuer id',
      'steueridentifikationsnummer',
      // fr
      'numéro de compte', 'numéro fiscal', 'compte bancaire', 'coordonnées bancaires',
      // nl
      'btw nummer', 'bankrekening',
      // es
      'número de cuenta', 'cuenta bancaria', 'datos bancarios',
      // it
      'numero di conto', 'conto corrente', 'partita iva', 'codice fiscale',
      'coordinate bancarie',
      // pl
      'numer rachunku', 'numer konta', 'rachunek bankowy', 'konto bankowe',
    ]),
    stems: new Set([
      'kontonum', 'clearingnummer', 'bankkonto', 'rekeningnummer', 'pankkitil',
    ]),
    acronyms: new Set(['RIB', 'NIF', 'NIP', 'BLZ', 'IBAN', 'BIC']),
  },
};

interface CompiledVocabulary extends Vocabulary {
  category: string;
  stemLengths: number[];
  heads: Set<string>;
}

// Stem lengths in code points, as the SDK slices; the stems are all BMP, so
// UTF-16 slices of the same length match the same tokens.
const COMPILED: CompiledVocabulary[] = Object.entries(VOCABULARY)
  .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
  .map(([category, v]) => ({
    category,
    ...v,
    stemLengths: [...new Set([...v.stems].map((s) => s.length))].sort(
      (a, b) => a - b
    ),
    // A bigram or trigram is only built after a phrase's first word.
    heads: new Set(
      [...v.phrases].filter((p) => p.includes(' ')).map((p) => p.split(' ')[0])
    ),
  }));

function vocabularyCategories(toks: Tok[]): Set<string> {
  const found = new Set<string>();
  const lower = toks.map((t) => t.text.toLowerCase());
  const n = lower.length;
  for (const v of COMPILED) {
    for (let i = 0; i < n; i++) {
      const w = lower[i];
      if (
        v.phrases.has(w) ||
        v.acronyms.has(toks[i].text) ||
        v.stemLengths.some(
          (k) => k <= w.length && v.stems.has(w.slice(0, k))
        ) ||
        (v.heads.has(w) &&
          ((i + 1 < n && v.phrases.has(`${w} ${lower[i + 1]}`)) ||
            (i + 2 < n &&
              v.phrases.has(`${w} ${lower[i + 1]} ${lower[i + 2]}`))))
      ) {
        found.add(v.category);
        break;
      }
    }
  }
  return found;
}

// --- public API --------------------------------------------------------------

/**
 * detectPiiCategories(text) plus the opt-in categories, sorted.
 *
 * `names` / `addresses` add `person_name` / `postal_address`; `vocabulary`
 * adds the multilingual `health_data` / `financial_data` keywords (and
 * `financial_data` for a checksum-valid IBAN). Rule-based only, the same as
 * the SDK's detect_pii_categories_extended with ner=None.
 *
 * Best-effort signals for detection and telemetry; not for blocking until
 * their thresholds are signed off (#35).
 */
export function detectPiiCategoriesExtended(
  text: string | undefined | null,
  options: ExtendedPiiOptions = {}
): string[] {
  if (!text) return [];
  const { names = true, addresses = true, vocabulary = true } = options;
  const found = new Set(detectPiiCategories(text));
  const toks = names || vocabulary ? tokenize(text) : [];
  if (names && hasRuleName(text, toks)) found.add('person_name');
  if (addresses && hasRuleAddress(text)) found.add('postal_address');
  if (vocabulary) {
    for (const c of vocabularyCategories(toks)) found.add(c);
    if (found.has('iban')) found.add('financial_data');
  }
  return [...found].sort();
}
