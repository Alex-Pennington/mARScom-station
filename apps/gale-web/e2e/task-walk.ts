// The task record of the screen walk (walk.spec.ts). The MARSCOMAP review brief asks the existing screen
// walk to walk each operator task and record the steps taken: the keys pressed, the screens visited and what
// was read on screen to confirm. A TaskWalk drives one page by trusted keyboard keys (page.keyboard.press,
// as walk.spec.ts does) and writes down each key, the screen and layer the frame shows once the key has
// acted, and each text read to confirm it. Text the member types (a call, a subject, a value) is recorded
// as typed and is not a keystroke, as in the section 8 count.
//
// The record is a measurement, not a pass or fail on the design: a task the UI cannot complete is recorded
// "stopped" with where it stopped, and one that needs a feature not built is "not available". The walk still
// asserts each text it records, so a screen that changes fails the run and the record is written again.
//
// Determinism: the stub's clock is the wall clock, so every time, date and age read off a screen is
// normalised (normalise) before it goes in the record. Two runs on the same tree write the same files.
import { expect, type Page } from '@playwright/test';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

/** A citation: the standard, its section and its page, printed and in the PDF on saga's library. */
export interface Cite {
  doc: string; section: string; page: string; why: string;
  /** A FOUO annex: cited by locator only, after the public source that backs the point. */
  locator?: boolean;
  /** The public source that backs the point this locator is cited for; written before the locator. */
  basis?: Cite;
}

/** The cites as recorded: each public basis first, FOUO locators last, the basis written out beside its locator. */
export function ordered(cs: Cite[]): Cite[] {
  const flat = cs.flatMap((c) => {
    const { basis, ...rest } = c;
    return basis ? [basis, rest] : [rest];
  });
  return [...flat.filter((c) => !c.locator), ...flat.filter((c) => c.locator)];
}

export interface Read { where: string; expected: string; shown: string }

export interface Step {
  n: number;
  /** A counted keystroke, as the frame names it ('F8', 'y', 'Control+Enter'). */
  key?: string;
  /** Text the member typed: recorded, never counted. */
  typed?: string;
  /** The screen id and layer in the title bar once the key had acted. */
  screen: string;
  layer: string;
  /** What was read on screen to confirm this step. */
  read: Read[];
  note?: string;
  standards?: Cite[];
}

export type TaskStatus = 'completed' | 'stopped' | 'not available';

export interface TaskRecord {
  id: string;
  task: string;
  /** How the stub was opened (the query beyond ?stub=1). */
  start: string;
  status: TaskStatus;
  keys: number;
  keyList: string[];
  typed: number;
  screens: string[];
  steps: Step[];
  stoppedAt?: string;
  notes: string[];
  notDeterminable: string[];
}

/** The eight tasks of the review brief, in its order and its words. */
export const TASKS: Record<string, string> = {
  a: 'read a received message',
  b: 'send a routine message to one station',
  c: 'confirm a sent message arrived',
  d: 'see whether the station is linked',
  e: 'turn radio silence (EMCON) on',
  f: 'find a station heard today',
  g: 'load or replace a key, and confirm on screen that it is the one in use',
  h: 'change a setting, and confirm on screen that it was saved and when it takes effect',
};

/** Times, dates and ages off the stub's wall clock, so two runs read the same. */
export function normalise(s: string): string {
  return s
    .replace(/\b\d{4}-\d{2}-\d{2}\b/g, 'YYYY-MM-DD')
    .replace(/\b\d{2}-\d{4}Z\b/g, 'DD-HHMMZ')
    .replace(/\b\d{2}:\d{2}:\d{2}Z\b/g, 'HH:MM:SSZ')
    .replace(/\b\d{2}:\d{2}Z\b/g, 'HH:MMZ')
    .replace(/\b\d+ (s|min|h|d) ago\b/g, 'N $1 ago')
    .replace(/\b(CHAT|PLAIN)-[0-9A-F]{8}\b/g, '$1-XXXXXXXX')
    .replace(/[ \t]+/g, ' ')
    .trim();
}

// The citations the record carries. Page: the printed page, then the PDF page of the file in
// ~/msc-handoff/standards/ (pdftotext page breaks). ACP 127(G) is in the NISP Baseline 16 catalogue
// (NISP_Baseline_16_Catalogue_5SEP2024_enclosure_only.pdf, PDF pp. 77 and 185).
// Alex's authoritative set (munin ~/claude/references/, register authorized-publications.md) comes first:
// the Army MARS AM 6 Net Plan's Annex I before the generic ACPs. Annex J is FOUO: it is a locator only (title,
// annex, section and page), written after the public source that backs the point (ACP 127(G), ACP 131(F), the AM 6
// Net Plan of 4 Jan 2021). Each "why" below describes the walk's step, not the annex's text.
export const STD = {
  am6JSchematic: { doc: 'AM 6 Net Plan Annex J, Message Procedures (FOUO, MAR 2016; locator only)', locator: true, section: 'J.1.3 The ACP Schematic', page: 'J-3 (PDF 4)', why: 'the message as ACP format lines, as the view shows it' },
  am6JPlaindress: { doc: 'AM 6 Net Plan Annex J, Message Procedures (FOUO, MAR 2016; locator only)', locator: true, section: 'J.1.4.1 PLAINDRESS', page: 'J-4 (PDF 5)', why: 'the message type the station sends', basis: { doc: 'AM 6 Net Plan of 4 Jan 2021', section: 'section 3, messages are sent by text', page: '', why: '"Messages are sent by text using the HQs MARS provided MSC software"' } },
  am6JTable1: { doc: 'AM 6 Net Plan Annex J, Message Procedures (FOUO, MAR 2016; locator only)', locator: true, section: 'Table J-1, Contrast of ACP-125, ACP-126 and ACP-127 Schematic Diagrams', page: 'J-5 (PDF 6)', why: 'the precedence and DTG the screens show' },
  am6JAcp131: { doc: 'AM 6 Net Plan Annex J, Message Procedures (FOUO, MAR 2016; locator only)', locator: true, section: 'J.1.2.4 ACP-131; J.2 Common operating signals used in the handling of messages', page: 'J-3 (PDF 4); J-8 (PDF 9)', why: 'the operating signals the screens name' },
  am6IGenadmin: { doc: 'AM 6 Net Plan Annex I, Text Message Formats and Reports (SEP 2019)', section: 'GENADMIN Message, Table 1 GENADMIN Schematic', page: 'I-3 (PDF 3)', why: 'MSGID, SUBJ and GENTEXT, the sets the form fills and the view shows' },
  acp127Dtg: { doc: 'ACP 127(G)', section: 'para 113, Date-Time Group', page: '1-4 (PDF 14)', why: 'the DTG of the message: "six digits followed by a zone suffix and the month expressed by the first three letters"' },
  acp127Eom: { doc: 'ACP 127(G)', section: 'para 114, End-of-Message indicator', page: '1-4 (PDF 14)', why: 'NNNN ends the message' },
  acp127Format: { doc: 'ACP 127(G)', section: 'paras 142-144, schematic diagram and PLAINDRESS format lines', page: '1-15 (PDF 25)', why: 'the message as format lines (routing line, FM, TO, BT, text, BT, NNNN); lines 1, 2, 3, 11, 12, 13 and 16 mandatory; para 142b: "All format lines do not necessarily appear in every message."; Annex B: line 6 "Prosign FM; originator\'s designation", line 7 "Prosign TO", line 12 text' },
  acp127Prec: { doc: 'ACP 127(G)', section: 'paras 150-151, Precedence', page: '1-17 (PDF 27)', why: 'four degrees of precedence; routine is R, repeated in the routing line (RR); para 150b: FLASH Z, IMMEDIATE O, PRIORITY P, ROUTINE R; Annex B format line 5 is "Precedence; Date-Time Group"' },
  acp131Qsl: { doc: 'ACP 131(F)', section: 'operating signal QSL', page: '2-25 (PDF 35); also 3-54 (PDF 138)', why: 'QSL: "I am acknowledging receipt"' },
  s141bAck: { doc: 'MIL-STD-188-141B', section: 'Appendix A, A.5.5.3.4 Acknowledgment', page: '130 (PDF 135)', why: 'both stations enter the linked state and alert the operator' },
  s141bEnd: { doc: 'MIL-STD-188-141B', section: 'Appendix A, A.5.5.3.5 Link termination', page: '131 (PDF 136)', why: 'the link ends and the station returns to the available state' },
  acp167Emcon: { doc: 'ACP 167(I)', section: 'Emission Control (EMCON)', page: '2-65 (PDF 102)', why: 'the selective and controlled use of electromagnetic emissions' },
} satisfies Record<string, Cite>;

const records = new Map<string, TaskRecord>();
/** The walk of the test now running (null between tests) and the tasks whose test failed. */
let current: TaskWalk | null = null;
const failed = new Set<string>();

/** Called after each test (walk.spec.ts afterEach): a message when it failed, else null. */
export function walkFailed(error: string | null): void {
  if (current && error !== null) {
    failed.add(current.rec.id);
    current.rec.notes.push(`THE WALK FAILED HERE: ${normalise(error)}`);
  }
  current = null;
}

export class TaskWalk {
  readonly rec: TaskRecord;
  private open: Step | null = null;

  constructor(private page: Page, id: string, start: string) {
    this.rec = { id, task: TASKS[id], start, status: 'completed', keys: 0, keyList: [], typed: 0, screens: [], steps: [], notes: [], notDeterminable: [] };
    records.set(id, this.rec);
    current = this;
  }

  private async frame(): Promise<{ screen: string; layer: string }> {
    return { screen: (await this.page.getByTestId('screen-id').innerText()).trim(), layer: (await this.page.getByTestId('layer').innerText()).trim() };
  }

  /** Close the open step: the screen and layer it left the member on. */
  private async close(): Promise<void> {
    if (!this.open) return;
    const f = await this.frame();
    this.open.screen = f.screen;
    this.open.layer = f.layer;
    if (this.rec.screens.at(-1) !== f.screen) this.rec.screens.push(f.screen);
    this.open = null;
  }

  private async step(s: Partial<Step>): Promise<Step> {
    await this.close();
    const st: Step = { n: this.rec.steps.length + 1, screen: '', layer: '', read: [], ...s };
    this.rec.steps.push(st);
    this.open = st;
    return st;
  }

  /** Where the walk starts: the screen as opened, before any key. */
  async begin(note = 'power-on: the start screen'): Promise<void> {
    await this.step({ note });
  }

  /** One counted keystroke. */
  async press(key: string, o: { note?: string; standards?: Cite[] } = {}): Promise<void> {
    await this.step({ key, ...o });
    this.rec.keys += 1;
    this.rec.keyList.push(key);
    await this.page.keyboard.press(key);
  }

  /** Text typed into the focused field: recorded, not counted. */
  async type(text: string, o: { note?: string; standards?: Cite[] } = {}): Promise<void> {
    await this.step({ typed: text, ...o });
    this.rec.typed += 1;
    await this.page.keyboard.type(text);
  }

  /**
   * Read a text on screen to confirm the step: asserted (the walk fails if it is not there), then
   * recorded as the normalised line of the element that holds it.
   */
  async read(testid: string, expected: string | RegExp, o: { standards?: Cite[]; note?: string } = {}): Promise<string> {
    const loc = this.page.getByTestId(testid);
    await expect(loc).toContainText(expected, { timeout: 10_000 });
    const all = await loc.innerText();
    const re = typeof expected === 'string' ? null : expected;
    const line = all.split('\n').find((l) => (re ? re.test(l) : l.includes(expected as string))) ?? all.split('\n')[0];
    const shown = normalise(line);
    const st = this.open ?? (await this.step({}));
    st.read.push({ where: testid, expected: String(expected), shown });
    if (o.standards) st.standards = ordered([...(st.standards ?? []), ...o.standards]);
    if (o.note) st.note = st.note ? `${st.note}; ${o.note}` : o.note;
    return all;
  }

  /** Read the text of a list row found by its text (a row testid prefix), as read() does. */
  async readRow(prefix: string, has: string, expected: string | RegExp, o: { standards?: Cite[]; note?: string } = {}): Promise<void> {
    const row = this.page.locator(`[data-testid^="${prefix}-row-"]`, { hasText: has }).first();
    await expect(row).toContainText(expected, { timeout: 10_000 });
    const st = this.open ?? (await this.step({}));
    st.read.push({ where: `${prefix}-row (${has})`, expected: String(expected), shown: normalise((await row.innerText()).replace(/\n/g, ' ')) });
    if (o.standards) st.standards = ordered([...(st.standards ?? []), ...o.standards]);
    if (o.note) st.note = st.note ? `${st.note}; ${o.note}` : o.note;
  }

  /**
   * Move the list's selection down, one counted ArrowDown at a time, until the selected row of the list
   * (rows `<prefix>-row-N`) holds `has`. Refuses after `max` keys, so a list that never gets there fails.
   */
  async seekRow(prefix: string, has: string, max = 40): Promise<void> {
    const sel = this.page.locator(`[data-testid^="${prefix}-row-"][aria-selected="true"]`);
    for (let i = 0; i < max; i++) {
      if ((await sel.count()) && (await sel.first().innerText()).includes(has)) return;
      await this.press('ArrowDown');
    }
    await expect(sel.first()).toContainText(has);
  }

  note(text: string): void {
    this.rec.notes.push(text);
  }

  notDeterminable(text: string): void {
    this.rec.notDeterminable.push(text);
  }

  /** The task stopped here: the UI offers no further step toward it. */
  async stop(where: string): Promise<void> {
    await this.close();
    this.rec.status = 'stopped';
    this.rec.stoppedAt = where;
  }

  async notAvailable(why: string): Promise<void> {
    await this.close();
    this.rec.status = 'not available';
    this.rec.stoppedAt = why;
  }

  async end(): Promise<void> {
    await this.close();
  }
}

const here = dirname(fileURLToPath(import.meta.url));
/** docs/ui-review at the repo root; GALE_TASK_WALK_OUT puts the record somewhere else. */
export const OUT_DIR = process.env.GALE_TASK_WALK_OUT ?? resolve(here, '../docs/ui-review');
/** The checked-in record, and where a check run writes its own (local/ is untracked). */
const RECORD_DIR = resolve(here, '../docs/ui-review');
const CHECK_DIR = resolve(here, '../test-results/ui-audit/walk');
/** GALE_TASK_WALK_CHECK=1: write the record under local/ui-audit/walk/ and compare it byte for byte with the checked-in one. */
const CHECK = process.env.GALE_TASK_WALK_CHECK === '1';

function md(list: TaskRecord[]): string {
  const out: string[] = [
    '# Task walk: the screen walk\'s record of the review tasks',
    '',
    'Generated by `apps/gale-web/e2e/walk.spec.ts` (with `e2e/task-walk.ts`) against the stub core. Do not edit by hand:',
    'run the walk again (`npm run test:e2e -- e2e/walk.spec.ts` in apps/gale-web). Times, dates and ages read off the',
    'screen are written as HH:MMZ, YYYY-MM-DD and "N s ago". A counted key is one keystroke; typed text is not counted,',
    'as in the section 8 walk. Every text under "read" was asserted on screen by the run that wrote this file.',
    '',
    'The record is a measurement. "stopped" says where the screens gave no further step; it is not a test failure.',
    'Standards: document, section, printed page (PDF page). The Army MARS AM 6 Net Plan annexes are cited first, from',
    'Alex\'s reference set (munin `~/claude/references/`); the FOUO ones by locator only (title, annex, section and page), after the public source. The',
    'ACPs and MIL-STD-188-141B are from the library in `~/msc-handoff/standards/` on saga.',
    '',
    '| Task | Status | Keys | Typed | Screens |',
    '|---|---|---|---|---|',
    ...list.map((r) => `| ${r.id}. ${r.task} | ${r.status} | ${r.keys} | ${r.typed} | ${r.screens.join(' > ')} |`),
    '',
  ];
  for (const r of list) {
    out.push(`## ${r.id}. ${r.task}`, '', `- Status: **${r.status}**${r.stoppedAt ? `: ${r.stoppedAt}` : ''}`);
    out.push(`- Start: \`?stub=1${r.start}\``, `- Keys (${r.keys}): ${r.keyList.length ? r.keyList.map((k) => `\`${k}\``).join(' ') : 'none'}`);
    out.push(`- Screens: ${r.screens.join(' > ')}`, '');
    out.push('| # | Key or typed | Screen (layer) | Read on screen | Standard |', '|---|---|---|---|---|');
    for (const s of r.steps) {
      const act = s.key ? `\`${s.key}\`` : s.typed !== undefined ? `typed "${s.typed.replace(/\n/g, '\\n')}"` : '(no key)';
      const reads = s.read.map((x) => `${x.where}: "${x.shown.replace(/\|/g, '\\|')}"`).join('<br>');
      const std = (s.standards ?? []).map((c) => `${c.doc} ${c.section}${c.page ? `, p. ${c.page}` : ''}: ${c.why}`).join('<br>');
      out.push(`| ${s.n} | ${act}${s.note ? `<br>${s.note.replace(/\|/g, '\\|')}` : ''} | ${s.screen} (${s.layer}) | ${reads} | ${std} |`);
    }
    out.push('');
    if (r.notes.length) out.push('Notes:', '', ...r.notes.map((n) => `- ${n}`), '');
    if (r.notDeterminable.length) out.push('NOT DETERMINABLE:', '', ...r.notDeterminable.map((n) => `- ${n}`), '');
  }
  return out.join('\n');
}

/**
 * Write one profile's record: docs/ui-review/walk-tasks.<profile>.json and .md, only when every task was
 * walked in this run on that profile and passed (a run of part of the file, or one with a failed task, writes
 * test-results/walk-tasks.<profile>.partial.json instead, so it never leaves the checked-in record
 * half-written or wrong). The walk's state is then cleared for the next profile.
 */
export function writeRecord(profile: string, lang: string | null = null): string {
  const list = Object.keys(TASKS).map((id) => records.get(id)).filter((r): r is TaskRecord => !!r);
  const json = `${JSON.stringify({ generatedBy: 'apps/gale-web/e2e/walk.spec.ts', tasks: list }, null, 2)}\n`;
  // A record in a test language is never the checked-in one: it goes under test-results.
  const partial = list.length !== Object.keys(TASKS).length || failed.size > 0 || lang !== null;
  records.clear();
  failed.clear();
  if (partial) {
    const p = join('test-results', `walk-tasks.${profile}${lang ? `.${lang}` : ''}.partial.json`);
    mkdirSync(dirname(p), { recursive: true });
    writeFileSync(p, json);
    return p;
  }
  const dir = CHECK ? CHECK_DIR : OUT_DIR;
  const files = [
    [`walk-tasks.${profile}.json`, json],
    [`walk-tasks.${profile}.md`, `${md(list)}\n`],
  ] as const;
  mkdirSync(dir, { recursive: true });
  for (const [name, text] of files) writeFileSync(join(dir, name), text);
  if (CHECK) {
    const differ = files.filter(([name, text]) => !existsSync(join(RECORD_DIR, name)) || readFileSync(join(RECORD_DIR, name), 'utf8') !== text).map(([name]) => name);
    if (differ.length) {
      throw new Error(`the walk record differs from docs/ui-review: ${differ.join(', ')} (this run's: ${CHECK_DIR}); read the diff, then run the walk without GALE_TASK_WALK_CHECK and commit it`);
    }
  }
  return dir;
}
