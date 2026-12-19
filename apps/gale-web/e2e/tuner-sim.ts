// The real LDG tuner simulator for the tests (W3): tools/ldg_tuner.py serve --simulate in a
// process of its own, as gale-term's tests run it (tests/test_gale_term.py TunerSim). No port is
// opened and nothing keys. The socket sits on a short path under the worktree's .tmp/ (AF_UNIX
// paths are at most 107 bytes; docs/ldg-tuner.md section 5.1). Node only: Vitest and Playwright.
import { spawn, type ChildProcess } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import net from 'node:net';
import { join, resolve } from 'node:path';

const REPO = resolve(import.meta.dirname, '..');
const assembled = resolve(REPO, '../..');
const station = process.env.MARSCOM_STATION ??
  (existsSync(join(assembled, 'tools', 'ldg_tuner.py')) && REPO === join(assembled, 'apps', 'gale-web')
    ? assembled : resolve(REPO, '../mARScom-station'));
const LDG_TUNER = join(station, 'tools', 'ldg_tuner.py');
const SCRATCH = join(REPO, '.tmp');

export interface SimOptions {
  /** The configuration's tx-unlocked (rule 3): no by default. */
  txUnlocked?: boolean;
  /** --sim-keyed: what the simulated keyed probe answers. */
  keyed?: boolean;
  /** --sim KEY=VALUE behaviours (tools/ldg_tuner_sim.py BEHAVIOURS). */
  sims?: string[];
}

export class TunerSim {
  readonly dir: string;
  readonly sock: string;
  private p: ChildProcess | null = null;
  /** Every request sent to the simulator, as it went. */
  readonly forwarded: Record<string, unknown>[] = [];

  constructor(private readonly o: SimOptions = {}) {
    mkdirSync(SCRATCH, { recursive: true });
    this.dir = mkdtempSync(join(SCRATCH, 't-'));
    this.sock = join(this.dir, 's.sock');
    if (Buffer.byteLength(this.sock) >= 108) throw new Error(`socket path too long for AF_UNIX: ${this.sock}`);
  }

  async start(): Promise<this> {
    const conf = join(this.dir, 'ldg-tuner.conf');
    writeFileSync(conf, `tx-unlocked = ${this.o.txUnlocked ? 'yes' : 'no'}\nlog = ${this.dir}/log.jsonl\nmemories = ${this.dir}/memories.json\npoll-s = 0.5\nsocket = ${this.sock}\n`);
    const args = ['-I', LDG_TUNER, '--conf', conf, 'serve', '--simulate', '--sim-keyed', this.o.keyed ? 'yes' : 'no', '--socket', this.sock];
    for (const s of this.o.sims ?? []) args.push('--sim', s);
    this.p = spawn('python3', args, { stdio: ['ignore', 'ignore', 'ignore'], env: { ...process.env, TMPDIR: SCRATCH } });
    const t0 = Date.now();
    while (Date.now() - t0 < 20_000) {
      if (this.p.exitCode !== null) throw new Error(`ldg_tuner.py serve exited ${this.p.exitCode}`);
      if (existsSync(this.sock)) {
        try {
          await this.raw({ cmd: 'tuner_status' });
          return this;
        } catch {
          // not listening yet
        }
      }
      await new Promise((r) => setTimeout(r, 50));
    }
    throw new Error('ldg_tuner.py serve never answered');
  }

  /** One request line, one reply line (section 5.2), on a connection of its own. */
  private raw(req: Record<string, unknown>): Promise<Record<string, unknown>> {
    return new Promise((res, rej) => {
      const c = net.createConnection(this.sock);
      let buf = '';
      const t = setTimeout(() => { c.destroy(); rej(new Error('no reply in 40 s')); }, 40_000);
      c.on('connect', () => c.write(`${JSON.stringify(req)}\n`));
      c.on('data', (d) => {
        buf += d.toString('utf8');
        const n = buf.indexOf('\n');
        if (n >= 0) {
          clearTimeout(t);
          c.end();
          res(JSON.parse(buf.slice(0, n)) as Record<string, unknown>);
        }
      });
      c.on('error', (e) => { clearTimeout(t); rej(e); });
    });
  }

  /** What the core does with a tuner call: forward it as it came. */
  request = async (req: unknown): Promise<Record<string, unknown>> => {
    this.forwarded.push(JSON.parse(JSON.stringify(req)) as Record<string, unknown>);
    return this.raw(req as Record<string, unknown>);
  };

  cmds(...names: string[]): Record<string, unknown>[] {
    return this.forwarded.filter((r) => names.includes(String(r.cmd)));
  }

  async close(): Promise<void> {
    const p = this.p;
    if (p && p.exitCode === null) {
      await new Promise<void>((r) => {
        p.once('exit', () => r());
        p.kill('SIGTERM');
        setTimeout(() => { if (p.exitCode === null) p.kill('SIGKILL'); }, 5000);
      });
    }
    rmSync(this.dir, { recursive: true, force: true });
  }
}
