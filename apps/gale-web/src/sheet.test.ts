// src/sheet.ts and the sheets it joins (ui-review PLAN.md, Phase 0, Task 0.2).
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { applyScreenRow, clearFallback, coreText, DEFAULT_LANG, DEFAULT_PROFILE, fallbackDrawn, fill, fmt, joinSheet, keysOf, keyWords, lang, languages, layoutOf, look, PROFILES, profile, screenRow, setLang, setProfile, SHEETS, stubScreenRow, t, textIdOf, tt } from './sheet';
import { fkeyBar, screenDef, SCREENS } from './screens';

const DIR = join(__dirname, '..', 'sheets');
const LANG_DIR = join(__dirname, '..', 'lang');
const TEST_DIR = join(__dirname, '..', 'tests', 'test-lang');
afterEach(() => { setProfile(null); setLang(null); clearFallback(); });

/**
 * What the new profile's sheets hold that classic's do not: a screen built in a chosen alternative (Phase 7) adds its keys
 * and layout lists here, and the code reads them only where its layout names the part that uses them. Classic is pinned to
 * its snapshot (below), so it never gains one. Words are no part of this list: both profiles word every entry.
 */
const NEW_ONLY: readonly string[] = [
  // MSG-COMPOSE (E15): the rows the standards do not set fold under one line, opened by one key.
  '/keys/compose/more/help', '/keys/compose/more/key', '/keys/compose/more/label', '/keys/compose/more/show', '/layout/compose-standard',
];

describe('the sheets', () => {
  it.each([['sheets', DIR], ['lang/en', join(LANG_DIR, 'en')]])('each profile has the same group files in %s, with the same key paths (the words may differ)', (_n, DIR) => {
    const files = (p: string) => readdirSync(join(DIR, p)).sort();
    const paths = (v: unknown, at = ''): string[] => (v && typeof v === 'object' && !Array.isArray(v)
      ? Object.entries(v as Record<string, unknown>).flatMap(([k, x]) => paths(x, `${at}/${k}`)) : [at]);
    expect(files('new')).toEqual(files('classic'));
    for (const f of files('classic')) {
      const read = (p: string) => paths(JSON.parse(readFileSync(join(DIR, p, f), 'utf8'))).sort();
      const extra = DIR === join(LANG_DIR, 'en') ? [] : NEW_ONLY.filter((x) => read('new').includes(x));
      expect(`${f}\n${read('new').join('\n')}`).toBe(`${f}\n${[...read('classic'), ...extra].sort().join('\n')}`);
    }
  });
  it('every file is canonical JSON: sorted keys, two-space indent, one trailing newline', () => {
    const sorted = (v: unknown): unknown => (Array.isArray(v) ? v.map(sorted)
      : v && typeof v === 'object' ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, sorted((v as Record<string, unknown>)[k])])) : v);
    const trees = [DIR, ...readdirSync(LANG_DIR).map((c) => join(LANG_DIR, c)), ...readdirSync(TEST_DIR).map((c) => join(TEST_DIR, c))];
    for (const tree of trees) for (const p of readdirSync(tree)) for (const f of readdirSync(join(tree, p))) {
      const text = readFileSync(join(tree, p, f), 'utf8');
      expect(`${tree}/${p}/${f}\n${text}`).toBe(`${tree}/${p}/${f}\n${JSON.stringify(sorted(JSON.parse(text)), null, 2)}\n`);
    }
  });
  it('a profile holds keys, layout and look; a language holds text and formats', () => {
    const sections = (tree: string) => readdirSync(tree).flatMap((p) => readdirSync(join(tree, p)).flatMap((f) => Object.keys(JSON.parse(readFileSync(join(tree, p, f), 'utf8')) as object)));
    expect(new Set(sections(DIR))).toEqual(new Set(['keys', 'layout', 'look']));
    expect(new Set(sections(join(LANG_DIR, 'en')))).toEqual(new Set(['formats', 'text']));
    // a language other than the default also words the label and help of keys (#165)
    expect(new Set(sections(join(LANG_DIR, 'ste')))).toEqual(new Set(['formats', 'keys', 'text']));
    expect(readdirSync(LANG_DIR)).toEqual(['en', 'ste']); // the shipped languages; the test language is not among them
  });
  it('a key written in two group files is refused', () => {
    expect(() => joinSheet('x', { a: { text: { k: '1' } }, b: { text: { k: '2' } } })).toThrow(/text\.k is in both a\.json and b\.json/);
    expect(() => joinSheet('x', { a: { words: {} } })).toThrow(/unknown section 'words'/);
  });
  it('fills named slots and leaves any other {word} alone', () => {
    expect(fill('{a} and {b} and {c}', { a: 1, b: 'x' })).toBe('1 and x and {c}');
  });
  it('reads text, formats, keys, layout and look by tag, and refuses a tag with no entry', () => {
    for (const p of PROFILES) {
      setProfile(p);
      expect(t('state-word', { word: 'IDLE' })).toBe('* IDLE');
      expect(fmt('clock', { hh: '01', mm: '02', ss: '03' })).toBe('01:02:03Z');
      expect(keysOf('screens')['MSG-INBOX']).toEqual({ fkey: 'F3', key: 'm' });
      expect(layoutOf('rail')[0]).toBe('MAIN');
      expect(look('day')['--bg']).toBe('#f4f1e8');
      expect(look('amber')['--font']).toBe("'IBM Plex Mono', monospace");
      expect(() => t('no-such-tag')).toThrow(/no text 'no-such-tag'/);
    }
  });
  it('the screens read their label, help, keys and rail from the sheet', () => {
    expect(screenDef('MSG-INBOX').label).toBe(SHEETS.classic.text['screen-MSG-INBOX']);
    expect(SCREENS.filter((s) => s.rail).map((s) => s.id)).toEqual(layoutOf('rail'));
    expect(fkeyBar('operate').map((f) => f.fkey)).toEqual(['F1', 'F2', 'F3', 'F5', 'F8', 'F10', 'F11', 'F12']);
    expect(fkeyBar('station').find((f) => f.fkey === 'F8')?.label).toBe('Back to operate');
  });
  it("the stub's ?profile= and ?lang= name the stub core's screen-profile row, beside the stub's own head", () => {
    expect(stubScreenRow('?stub=1&profile=classic')).toBe('classic:en');
    expect(stubScreenRow('?stub=1&profile=head,new')).toBe('new:en');
    expect(stubScreenRow('?stub=1&profile=head')).toBeNull();
    expect(stubScreenRow('?stub=1&lang=zz')).toBe('new:zz');
    expect(stubScreenRow('?stub=1&profile=classic&lang=zz')).toBe('classic:zz');
    expect(stubScreenRow('?profile=classic')).toBeNull(); // outside the stub it does nothing
  });
});

describe('the text id (PLAN.md design point 4)', () => {
  it('tt() gives an element the words of one entry and data-text-id naming it', () => {
    expect(tt('strip.waiting', { n: 2 })).toEqual({ 'data-text-id': 'strip.waiting', children: t('strip.waiting', { n: 2 }) });
    expect(coreText('AS SENT')).toEqual({ 'data-text-id': 'core', children: 'AS SENT' });
    expect(() => tt('no-such-tag-here')).toThrow(/no text 'no-such-tag-here'/);
  });
  it('textIdOf() names the entry whose words are exactly the text, and no entry for anything else', () => {
    const w = t('strip.waiting', { n: 7 });
    expect(textIdOf(w)).toBe('strip.waiting');
    expect(textIdOf(`${w} and more`)).toBeUndefined(); // words joined from more than one place
    expect(textIdOf('NOT FROM THE SHEET 12345')).toBeUndefined(); // core text
    expect(textIdOf('')).toBeUndefined();
    expect(textIdOf(null)).toBeUndefined();
  });
  it.each(PROFILES)('textIdOf() names no entry when two entries drew the same words (%s)', (p) => {
    setProfile(p);
    const same = Object.entries(SHEETS[p].text).filter(([, v]) => !v.includes('{'));
    const seen = new Map<string, string>();
    const pair = same.map(([k, v]) => { const was = seen.get(v); seen.set(v, k); return was ? [was, k, v] : null; }).find(Boolean);
    expect(pair).toBeTruthy();
    const [a, b, v] = pair!;
    t(a); t(b);
    expect(textIdOf(v)).toBeUndefined();
  });
});

describe('the screen-profile row selects the profile and the language (#166)', () => {
  it('names both: <profile>:<lang>', () => {
    expect(screenRow('classic:en')).toEqual({ profile: 'classic', lang: 'en', unknown: false });
    expect(screenRow('new:zz')).toEqual({ profile: 'new', lang: 'zz', unknown: false });
    expect(screenRow('New:EN')).toEqual({ profile: 'new', lang: 'en', unknown: false });
    expect(DEFAULT_PROFILE).toBe('new');
    expect(DEFAULT_LANG).toBe('en');
  });
  it('shows the default for a row that is not there or names nothing', () => {
    for (const v of [undefined, null, '']) expect(screenRow(v)).toEqual({ profile: 'new', lang: 'en', unknown: false });
    expect(screenRow('classic')).toEqual({ profile: 'classic', lang: 'en', unknown: false });
  });
  it('shows the default language for a language the bundle does not have, and the profile it names', () => {
    expect(languages()).toContain('zz');
    expect(screenRow('classic:xx')).toEqual({ profile: 'classic', lang: 'en', unknown: true });
    expect(screenRow('classic:xx:yy')).toEqual({ profile: 'classic', lang: 'en', unknown: true });
    applyScreenRow('classic:xx');
    expect(profile()).toBe('classic');
    expect(lang()).toBe('en');
    expect(t('state-word', { word: 'IDLE' })).toBe('* IDLE');
  });
  it('shows the default profile for a profile the bundle does not have', () => {
    expect(screenRow('modern:zz')).toEqual({ profile: 'new', lang: 'zz', unknown: true });
    expect(screenRow('modern:xx')).toEqual({ profile: 'new', lang: 'en', unknown: true });
  });
  it('applyScreenRow draws what the row names and says whether that changed', () => {
    expect(applyScreenRow('new:zz')).toBe(true);
    expect([profile(), lang()]).toEqual(['new', 'zz']);
    expect(applyScreenRow('new:zz')).toBe(false);
    expect(applyScreenRow('classic:en')).toBe(true);
    expect([profile(), lang()]).toEqual(['classic', 'en']);
    expect(applyScreenRow(undefined)).toBe(true);
    expect([profile(), lang()]).toEqual(['new', 'en']);
  });
  it('the test language is not an operator choice: the stub row offers new:en, classic:en and new:ste only', async () => {
    const { opTable } = await import('./core/stub-optable');
    expect(opTable().find((r) => r.key === 'screen-profile')).toMatchObject({ group: 'Display', class: 'operator', type: 'choice', choices: ['new:en', 'classic:en', 'new:ste'], def: 'new:en' });
  });
});

describe('a language words the sheet its own way (#166)', () => {
  const words = (p: 'new' | 'classic', l: string) => { setProfile(p); setLang(l); return t('state-word', { word: 'IDLE' }); };
  it('draws an entry with its slots in the order the language gives them', () => {
    const tag = 'bbs-acts.lost';
    const slots = { what: 'AAA', why: 'BBB' };
    setProfile('new');
    const inEn = t(tag, slots);
    setLang('zz');
    const inZz = t(tag, slots);
    expect(inEn.indexOf('AAA')).toBeLessThan(inEn.indexOf('BBB'));
    expect(inZz.indexOf('BBB')).toBeLessThan(inZz.indexOf('AAA'));
  });
  it('draws the words of the language, not English, for an entry the language has', () => {
    const zz = JSON.parse(readFileSync(join(TEST_DIR, 'zz', 'new', 'msg.json'), 'utf8')) as { text: Record<string, string> };
    const [tag, zzWords] = Object.entries(zz.text).find(([k, v]) => !v.includes('{') && v !== SHEETS.new.text[k])!;
    setProfile('new');
    expect(t(tag)).toBe(SHEETS.new.text[tag]);
    setLang('zz');
    expect(t(tag)).toBe(zzWords);
    expect(t(tag)).not.toBe(SHEETS.new.text[tag]);
    setLang('en');
    expect(words('new', 'en')).toBe('* IDLE');
  });
  it('draws an entry the language lacks in the default language, and records which', () => {
    setProfile('new');
    setLang('zz');
    const zzText = JSON.parse(readFileSync(join(TEST_DIR, 'zz', 'new', 'msg.json'), 'utf8')) as { text: Record<string, string> };
    const enText = JSON.parse(readFileSync(join(LANG_DIR, 'en', 'new', 'msg.json'), 'utf8')) as { text: Record<string, string> };
    const lacking = Object.keys(enText.text).filter((k) => !(k in zzText.text));
    expect(lacking.length).toBeGreaterThan(0);
    clearFallback();
    const tag = lacking[0];
    expect(t(tag)).toBe(enText.text[tag]);
    expect(fallbackDrawn()).toEqual([tag]);
    expect(tt(tag)).toEqual({ 'data-text-id': tag, 'data-text-lang': 'en', children: enText.text[tag] });
    // an entry the language has carries no mark
    const has = Object.keys(zzText.text)[0];
    expect(tt(has)).toEqual({ 'data-text-id': has, children: zzText.text[has] });
    expect(fallbackDrawn()).toEqual([tag]);
  });
  it('shows English throughout for a profile the language does not word', () => {
    setProfile('classic');
    setLang('zz');
    clearFallback();
    expect(t('state-word', { word: 'IDLE' })).toBe('* IDLE');
    expect(fallbackDrawn()).toEqual(['state-word']);
  });
  it('English never marks a fallback', () => {
    for (const p of PROFILES) {
      setProfile(p);
      clearFallback();
      for (const k of Object.keys(SHEETS[p].text)) if (!SHEETS[p].text[k].includes('{')) t(k);
      expect(fallbackDrawn()).toEqual([]);
    }
  });
  it('the test language holds no entry English lacks, and each entry names the same slots', () => {
    const slots = (v: string) => [...new Set(v.match(/\{\w+\}/g) ?? [])].sort();
    for (const p of readdirSync(join(TEST_DIR, 'zz'))) for (const f of readdirSync(join(TEST_DIR, 'zz', p))) {
      const zz = JSON.parse(readFileSync(join(TEST_DIR, 'zz', p, f), 'utf8')) as Record<string, Record<string, string>>;
      const en = JSON.parse(readFileSync(join(LANG_DIR, 'en', p, f), 'utf8')) as Record<string, Record<string, string>>;
      for (const sec of ['text', 'formats']) for (const [k, v] of Object.entries(zz[sec])) {
        expect(en[sec][k], `${p}/${f} ${sec}.${k}`).toBeDefined();
        expect(slots(v), `${p}/${f} ${sec}.${k}`).toEqual(slots(en[sec][k]));
      }
    }
  });
  it('fill() has no plural rule: an entry that needs one is worded to need none', () => {
    // the slots are named values and nothing else; a count is a slot, with no word of its own that agrees with it
    expect(fill('{n} item(s)', { n: 1 })).toBe('1 item(s)');
    expect(fill('{n:one|other}', { n: 1 })).toBe('{n:one|other}');
  });
  it('the test language is made by tests/make_test_lang.py', async () => {
    const { execFileSync } = await import('node:child_process');
    expect(() => execFileSync('python3', ['-I', join(__dirname, '..', 'tests', 'make_test_lang.py'), '--check'], { stdio: 'pipe' })).not.toThrow();
  });
});

describe('STE, the first shipped second language (#165)', () => {
  const ste = (g: string) => JSON.parse(readFileSync(join(LANG_DIR, 'ste', 'new', `${g}.json`), 'utf8')) as { text: Record<string, string>; formats: Record<string, string>; keys: Record<string, Record<string, { label?: string; help?: string }>> };
  const groups = readdirSync(join(LANG_DIR, 'ste', 'new')).map((f) => f.slice(0, -'.json'.length));
  it('the screen-profile row new:ste selects the new profile in STE', () => {
    expect(screenRow('new:ste')).toEqual({ profile: 'new', lang: 'ste', unknown: false });
    expect(languages()).toContain('ste');
    expect(applyScreenRow('new:ste')).toBe(true);
    expect([profile(), lang()]).toEqual(['new', 'ste']);
    clearFallback();
    expect(t('outbox-title')).toBe('Messages to send (OUTBOX)');
    expect(t('outbox-title')).not.toBe(SHEETS.new.text['outbox-title']);
    expect(fallbackDrawn()).toEqual([]);
    expect(applyScreenRow('new:en')).toBe(true);
    expect(t('outbox-title')).toBe(SHEETS.new.text['outbox-title']);
  });
  it('words every new text entry and every key label and help, so nothing falls back to English', () => {
    setProfile('new');
    setLang('ste');
    const have = { text: new Set<string>(), keys: new Set<string>() };
    for (const g of groups) {
      const f = ste(g);
      for (const k of Object.keys(f.text)) have.text.add(k);
      for (const [tb, acts] of Object.entries(f.keys)) for (const [a, e] of Object.entries(acts)) for (const w of Object.keys(e)) have.keys.add(`${tb}.${a}.${w}`);
    }
    const sheetKeys = new Set<string>();
    for (const [tb, acts] of Object.entries(SHEETS.new.keys)) for (const [a, e] of Object.entries(acts)) for (const w of ['label', 'help'] as const) if (e[w] !== undefined) sheetKeys.add(`${tb}.${a}.${w}`);
    expect(have.text).toEqual(new Set(Object.keys(SHEETS.new.text)));
    expect(have.keys).toEqual(sheetKeys);
    clearFallback();
    for (const k of Object.keys(SHEETS.new.text)) if (!SHEETS.new.text[k].includes('{')) t(k);
    expect(fallbackDrawn()).toEqual([]);
  });
  it('words the key, label and help of an action in STE and leaves the key to the profile', () => {
    setProfile('new');
    setLang('en');
    const en = keyWords('msg-outbox', 'sendAgain');
    setLang('ste');
    clearFallback();
    const w = keyWords('msg-outbox', 'sendAgain');
    expect(w.key).toBe(en.key);
    expect(w.label).toBe(en.label); // the label is the same word, the help is rewritten
    expect(w.help).not.toBe(en.help);
    expect(fallbackDrawn()).toEqual([]);
  });
  it('classic has no STE words: the row classic:ste draws classic in English and marks every entry', () => {
    expect(applyScreenRow('classic:ste')).toBe(true);
    clearFallback();
    expect(t('state-word', { word: 'IDLE' })).toBe('* IDLE');
    expect(fallbackDrawn()).toEqual(['state-word']);
  });
});

describe('classic is today (Task 4.2)', () => {
  it("classic's key tables and layout equal those of main before the language split and the new profile's key fixes", () => {
    const want = JSON.parse(readFileSync(join(__dirname, 'classic-keys.snapshot.json'), 'utf8')) as { keys: unknown; layout: unknown };
    // The entries Phase 7 added to every profile (the profiles hold the same keys), and what classic holds in them:
    // the values that reproduce today's behaviour, so the rest of the snapshot is compared as it was.
    const ADDED = {
      keys: { 'bar-end': { main: { help: 'The start screen (MAIN).', key: 'q', label: 'Start' } } },
      layout: { 'rail-screens': ['*'], 'bar-end': [], 'strip-link-source': ['status.link'], 'main-call': ['route', 'link'] },
    };
    // And the actions the follow-on channel (#154) added to the Radio settings screen, which classic holds in the new
    // profile's words (the profiles hold the same key paths).
    const ADDED_ACTIONS = {
      'follow-on-off': { help: 'Revoke automatic replies to AQC follow-on channel proposals.', key: 'f', label: 'ALE follow-on replies OFF' },
      'follow-on-on': { help: 'Grant automatic replies to AQC follow-on channel proposals, after confirmation.', key: 'f', label: 'ALE follow-on replies ON' },
    };
    // And the sound-card level keys (#122, #123) on RADIO.
    const ADDED_AUDIO = {
      'audio-next': { help: "Pick the next sound-card level: a radio's receive level or transmit drive.", key: 'a', label: 'Pick a level' },
      'audio-up': { help: 'Raise the picked sound-card level by {n}. Nothing transmits; the station keeps it across a restart.', key: ']', label: 'Level up' },
      'audio-down': { help: 'Lower the picked sound-card level by {n}. Nothing transmits; the station keeps it across a restart.', key: '[', label: 'Level down' },
    };
    // And GUIDE's Ask keys (#167): Enter back to the box, N a new conversation (the profiles hold the same key paths).
    const ADDED_GUIDE = {
      auxfog: { help: 'Read AUXFOG 1.1 on this station.', key: 'a', label: 'AUXFOG 1.1' },
      nifog: { help: 'Read NIFOG 2.02 on this station.', key: 'f', label: 'NIFOG 2.02' },
      'ask-next': { help: 'Go to the box to ask the next question.', key: 'Enter', label: 'Ask more' },
      'new-conversation': { help: 'Start a new conversation: forget the answers so far and ask a fresh question.', key: 'N', label: 'New conversation' },
    };
    const without = (o: object, added: object) => Object.fromEntries(Object.entries(o).filter(([k]) => !(k in added)));
    for (const sect of ['keys', 'layout'] as const) {
      const got = SHEETS.classic[sect] as Record<string, unknown>;
      const rest = sect === 'keys'
        ? { ...got, 'radio-SETTINGS': without(got['radio-SETTINGS'] as object, ADDED_ACTIONS), 'radio-RADIO': without(got['radio-RADIO'] as object, ADDED_AUDIO), guide: without(got.guide as object, ADDED_GUIDE) }
        : got;
      expect(without(rest, ADDED[sect])).toEqual(want[sect]);
      for (const [k, v] of Object.entries(ADDED[sect])) expect(got[k], `${sect}.${k}`).toEqual(v);
    }
    expect((SHEETS.classic.keys as Record<string, unknown>)['radio-SETTINGS']).toMatchObject(ADDED_ACTIONS);
    expect((SHEETS.classic.keys as Record<string, unknown>)['radio-RADIO']).toMatchObject(ADDED_AUDIO);
    expect((SHEETS.classic.keys as Record<string, unknown>).guide).toMatchObject(ADDED_GUIDE);
  });
});
