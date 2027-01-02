"""Read-only prerequisites shared by the walk and the whole-plan runner."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess

import t1_inputs as inputs
import test_slot

ROOT = Path(inputs.REPO)
NO_WEB = {'path-map', 'jitc-coverage', 'harness-waits', 'guide-coverage', 'mode-table'}
BUILD_TOOLS = ('cmake', 'g++', 'make')


class Refusal(Exception):
    def __init__(self, tier, missing, action):
        super().__init__(f'REFUSED: {tier}: {missing}: {action}')


def slot(tier):
    if test_slot.inherited_slot() is None and not test_slot.lock_available(test_slot.slot_path(), queue=True):
        raise Refusal(tier, 'test slot or queue not writable', 'check permissions on the test slot directory')


def require_ref(tier, repo, ref):
    try:
        result = subprocess.run(['git', '-C', repo, 'rev-parse', '--verify', '--quiet', ref + '^{commit}'],
                                capture_output=True, text=True, timeout=5)
        if not result.returncode:
            return result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    raise Refusal(tier, f'phoenix_nest_mars lacks {ref}', f'check out phoenix_nest_mars and fetch {ref} in {repo}')


def local_core(tier):
    ci = inputs.Ops()._ci()
    return require_ref(tier, ci.CORE_REPO, ci.DEFAULT_CORE_REF)


def tools(tier, *programs):
    for program in programs:
        if not shutil.which(program):
            raise Refusal(tier, f'{program} missing from PATH', f'install {inputs.TOOL_PACKAGES.get(program, program)}')


def web(tier, browser=True):
    if browser and os.environ.get('GALE_CHROME') and not inputs._executable(os.environ['GALE_CHROME']):
        raise Refusal(tier, 'GALE_CHROME is not executable', 'set it to Chrome or unset it')
    tools(tier, 'node', 'npm', 'npx')
    root = Path(inputs.GALE_WEB)
    if not (root / 'package-lock.json').is_file():
        raise Refusal(tier, 'gale-web package-lock.json missing', 'restore the web checkout')
    if browser and (root / 'node_modules').is_dir() and not inputs._executable(root / 'node_modules/.bin/playwright'):
        raise Refusal(tier, 'incomplete gale-web dependencies', 'run npm ci in apps/gale-web')


def t0(only=None):
    local_core('T0')
    if not only or any(x.startswith('ui-audit') and 'vocab' not in x for x in only):
        from ui_audit import coreref
        for name in ('editable', 'keymap'):
            ref = coreref.default_ref(ROOT / 'docs/ui-review' / (name + '.json'))
            require_ref('T0', coreref.DEFAULT_REPO, ref)
    if not only or not set(only) <= NO_WEB:
        web('T0', not only or 'replay-e2e' in only)


def t1(case=None, core=None, services=None, modem=None, running=False, build=True):
    if case and case != 'rlsu' and os.environ.get('GALE_T1_RLSU') == '1':
        raise Refusal('T1', 'multiple T1 cases selected', 'unset GALE_T1_RLSU or run T1 without a case')
    if case in ('power', 'tuner'):
        return
    tables = case == 'station-tables'
    modem_only = case in ('appa-tx', 'wid0-poor', 'channel-gate', 'channel-full')
    core = core or os.environ.get('GALE_CORE_BIN')
    services = services or os.environ.get('GALE_CORE_SERVICES')
    modem = modem or os.environ.get('GALE_MODEM_BIN')
    if not running and not modem_only:
        if core and not inputs._executable(core):
            raise Refusal('T1', 'appliance-core not executable', 'fix --core or GALE_CORE_BIN')
        if services and not os.path.isdir(services):
            raise Refusal('T1', 'services directory missing', 'fix --services-from or GALE_CORE_SERVICES')
        if not core or not services:
            sha = local_core('T1')
            if not core and not inputs._executable(Path(inputs.CACHE) / 'core' / sha / inputs.CORE_NAME):
                tools('T1', *BUILD_TOOLS)
    if not running and not tables:
        if modem:
            programs = inputs.MODEM_PROGRAMS
            if case in (None, 'wid0-poor', 'channel-gate', 'channel-full'):
                programs += ('m110d_tx', 'm110d_chan', 'm110d_rx')
            if not inputs.modem_dir(modem, programs):
                raise Refusal('T1', 'incomplete modem programs', 'fix --modem-bin or GALE_MODEM_BIN')
        elif not all(shutil.which(t) for t in BUILD_TOOLS):
            # Only compute the cache key when the toolchain is unavailable.
            tools('T1', 'git')
            directory = Path(inputs.CACHE) / 'modem' / inputs.Ops().modem_key()
            if not inputs.modem_dir(directory, inputs.BUILT_MODEM_PROGRAMS):
                tools('T1', *BUILD_TOOLS)
    if not modem_only and not tables:
        if not build and not (Path(inputs.GALE_WEB) / 'dist/index.html').is_file():
            raise Refusal('T1', 'gale-web dist missing', 'run without --no-build')
        web('T1')


CHAIN_WEB = 'apps/gale-web/dist'  # what t0:build makes

def unit(tier, files):
    """Check unit inputs and return (tier, path, builder) for the plan's build and final check."""
    if tier.startswith('unit:m110-modem-'):
        tools(tier, *BUILD_TOOLS, 'ctest')
        for name in ('numpy', 'scipy'):
            if importlib.util.find_spec(name) is None:
                raise Refusal(tier, f'{name} missing', f'install python3-{name} for the harness interpreter')
    build = ROOT / 'build'
    test_build = Path(os.environ.get('GALE_TEST_BUILD') or build)
    sis = Path(os.environ.get('S5066_BUILD') or build)
    rehearsal = Path(os.environ.get('GALE_REHEARSE_BUILD') or Path.home() / '.cache/greybeard-ale/rehearse')
    modem = ROOT / 'local/modem-build/bin'
    gale = Path(os.environ.get('GALE_BUILD', build))

    def program(name, directory=build, override=None, builder='repo'):
        if override and os.environ.get(override):
            return Path(os.environ[override]), None
        if builder == 'repo' and directory != build:
            builder = None
        return directory / name, builder

    service_bins = [program('appliance-core', rehearsal, 'GALE_REHEARSE_CORE', 'rehearsal'),
                    program('m110a_tx_file', rehearsal, 'GALE_M110A_TX_FILE', 'rehearsal')]
    scan = program('ale-scan', test_build)
    required = {
        'test_controller_layers.py': [],  # Fake ALE link and keyer. The relay fixture only builds argv.
        'test_arq_ctl.py': [program('s5066-node', sis), program('s5066-channel', sis)],
        'test_s5066_node.py': [program('s5066-node', override='S5066_NODE'),
                               program('s5066-channel', override='S5066_CHANNEL')],
        'test_s5066_6a.py': [program('ale-rx', override='ALE_RX'), program('m110a_rx', modem, 'M110A_RX', 'modem')],
        'test_rehearse_sis.py': service_bins,
        'test_harness_services.py': service_bins,
        # Each of these starts the real core.
        'test_core_channels.py': service_bins[:1],
        'test_gale_msg.py': service_bins[:1],
        'test_setup_never_keys.py': service_bins[:1],  # the practice case runs the core
        'test_gale_ctl.py': [program('ale-scan', gale), program('ale-engine', gale)],  # its EndToEnd case; no core
        'test_m110d_stream.py': [program(n, modem, builder='modem') for n in ('m110d_rx', 'm110d_tx')],
        'test_reencode_serial.py': [*(program(n, test_build) for n in ('appc_rx', 'appc_tx')),
                                    *(program(n, modem, builder='modem') for n in ('m110d_rx', 'm110d_tx'))],
        'test_s5066_modem.py': [program('m110_lan', modem, 'M110_LAN', 'modem')],
        'test_ale_scan_source.py': [scan],
        'test_openale.py': [program('ale_stage1_test', test_build)],
        'test_ale_native.py': [program(n, test_build) for n in ('ale-rx', 'ale_goertzel_test', 'make_ale_wav')],
        'test_modem_native.py': [*(program(n, test_build) for n in ('appc_rx', 'appc_tx', 'appc_test')),
                                 *(program(n, modem, builder='modem')
                                   for n in ('m110_lan', 'm110a_rx', 'm110d_rx', 'm110d_tx', 'modem_tx_wav'))],
        'test_radio_walk.py': [scan],
        'test_cat_audio.py': [program('cat_audio_test', test_build), scan, program('ale-rx', test_build)],
        'test_amateur_world.py': [program('ale-scan'), program('ale-engine')],
        'test_content_check.py': [program('appc_rx', test_build), program('appc_tx', test_build)],
    }
    for name in ('test_ale_link.py', 'test_s5066_ale.py'):
        required[name] = [program('ale-link', override='ALE_LINK')]
    if tier == 'unit:keying-chain':
        # The chain's case skips without these, so a missing one refuses the run here.
        if not (ROOT / CHAIN_WEB / 'index.html').is_file():
            raise Refusal(tier, f'{CHAIN_WEB}/index.html missing', 'python3 -I tools/harness.py run t0:build')
        required['test_setup_never_keys.py'] = [*service_bins,
                                                *(program(n) for n in ('ale-link', 's5066-node', 's5066-channel')),
                                                program('m110_lan', modem, builder='modem')]
    programs = []
    # Check the ARQ pair first so a skipped remote SIS test cannot be hidden by another missing build.
    for path in sorted(files, key=lambda p: not p.endswith('/test_arq_ctl.py')):
        if not (ROOT / path).is_file():
            raise Refusal(tier, f'{path} missing', 'restore the test file')
        if Path(path).name == 'test_controller_layers.py':
            fixtures = ['test_gale_rx.py', 'test_gale_key.py', 'rt_stand.py', 'ft897_fake.py',
                        'fixtures/services/test-svc.json']
            fixtures.extend(f'fixtures/test-services/plans/{kind}/{service}.json'
                            for kind in ('services', 'channels') for service in ('afmars', 'amars', 'ars'))
            for fixture in fixtures:
                if not (ROOT / 'tests' / fixture).is_file():
                    raise Refusal(tier, f'tests/{fixture} missing', 'restore the controller fixture')
        for exe, group in required.get(Path(path).name, ()):
            if not group:
                binary(tier, exe)
            programs.append((tier, exe, group))
    return programs


def binary(tier, exe):
    if not inputs._executable(exe):
        raise Refusal(tier, f'{exe.name} missing or not executable', f'build or install {exe}')
