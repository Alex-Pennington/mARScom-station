#!/usr/bin/env node
// The core's guide pages, in gale-web. src/core/core-guide/*.page are copies of appliance-core's
// guide/*.page (phoenix_nest_mars); the dev stub serves them, so the prose has one source, the core.
//
//   node scripts/core-guide.mjs check [CORE_DIR] given the core's checkout (or GALE_CORE_DIR),
//                                                fail when a copy differs from the core's page, or
//                                                when either side has a page the other lacks
//   node scripts/core-guide.mjs sync CORE_DIR    replace the copies with the core's pages
import { readFileSync, writeFileSync, existsSync, readdirSync, mkdirSync, unlinkSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(dirname(fileURLToPath(import.meta.url)));
const COPY_DIR = join(here, 'src/core/core-guide');
const CORE_REL = 'src/appliance-core/guide';
function source(root) {
  const child = join(root, 'guide');
  return existsSync(child) ? child : join(root, CORE_REL);
}

const pages = (dir) => (existsSync(dir) ? readdirSync(dir).filter((f) => f.endsWith('.page')).sort() : []);

const [, , cmd, arg] = process.argv;
if (cmd === 'sync') {
  if (!arg) throw new Error('sync needs mARScom-apps or the assembled Phoenix tree');
  const theirs = source(arg);
  const want = pages(theirs);
  if (!want.length) throw new Error(`no ${CORE_REL}/*.page under ${arg}`);
  mkdirSync(COPY_DIR, { recursive: true });
  for (const f of pages(COPY_DIR)) if (!want.includes(f)) unlinkSync(join(COPY_DIR, f));
  for (const f of want) writeFileSync(join(COPY_DIR, f), readFileSync(join(theirs, f), 'utf8'));
  console.log(`copied the core's ${want.length} guide pages`);
} else if (cmd === 'check') {
  let bad = 0;
  if (!pages(COPY_DIR).length) {
    console.log('src/core/core-guide holds no pages: node scripts/core-guide.mjs sync CORE_DIR');
    bad++;
  }
  const core = arg ?? process.env.GALE_CORE_DIR;
  if (core) {
    const theirs = source(core);
    const want = pages(theirs);
    const have = pages(COPY_DIR);
    if (!want.length) {
      console.log(`no ${CORE_REL}/*.page under ${core}`);
      bad++;
    }
    for (const f of want) {
      if (!have.includes(f)) console.log(`src/core/core-guide has no ${f}`);
      else if (readFileSync(join(theirs, f), 'utf8') !== readFileSync(join(COPY_DIR, f), 'utf8')) console.log(`src/core/core-guide/${f} differs from ${join(theirs, f)}`);
      else continue;
      bad++;
    }
    for (const f of have) if (!want.includes(f)) { console.log(`src/core/core-guide/${f} is not in ${theirs}`); bad++; }
    if (bad) console.log(`node scripts/core-guide.mjs sync ${core}`);
  } else {
    console.log('core checkout not given (GALE_CORE_DIR): the copies are not compared with the core\'s pages');
  }
  if (!bad) console.log('core-guide: ok');
  process.exit(bad ? 1 : 0);
} else {
  console.error('usage: core-guide.mjs check [CORE_DIR] | sync CORE_DIR');
  process.exit(2);
}
