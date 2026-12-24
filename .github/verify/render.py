"""A 90 s synthetic run through `t6_video.py build`, and three stills. Every word in it is invented."""
import json
import os
import shutil
import subprocess
import sys

from PIL import Image, ImageDraw, ImageFont

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO, 'tools'))
import capture_events  # noqa: E402

run, out = sys.argv[1], sys.argv[2]
os.makedirs(os.path.join(run, 'frames'), exist_ok=True)
os.makedirs(out, exist_ok=True)
start = 1_800_000_000
font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', 48)
rows = []
# Gangleri: live to 20 s, the same screen to 45 s, no capture to 75 s, live to the end.
# Har: live to 20 s, the same screen to 75 s, live to the end.
for st, size in (('gangleri', (1280, 1024)), ('har', (1920, 1080))):
    os.makedirs(os.path.join(run, 'frames', st), exist_ok=True)
    for t in range(0, 91):
        if st == 'gangleri' and 45 < t < 75:
            continue
        n = min(t, 20) if t < 75 else t
        im = Image.new('RGB', size, (20, 40, 60))
        d = ImageDraw.Draw(im)
        d.text((20, 0), 'SYNTHETIC MAIN', font=font, fill=(255, 255, 255))
        d.text((size[0] - 260, 0), f'12:{t // 60:02d}:{t % 60:02d}', font=font, fill=(255, 255, 0))
        d.text((60, 200), f'invented kiosk screen, step {n}', font=font, fill=(255, 255, 255))
        d.rectangle((60 + 30 * (n % 30), 400, 360 + 30 * (n % 30), 600), fill=(200, 200, 200))
        rel = f'{st}/{(start + t) * 1000}.jpg'
        im.save(os.path.join(run, 'frames', rel))
        rows.append({'station': st, 'at': (start + t) * 1000, 'file': rel})
rows.sort(key=lambda r: r['at'])
with open(os.path.join(run, 'frames', 'frames.jsonl'), 'w') as f:
    f.writelines(json.dumps(r) + '\n' for r in rows)
log = capture_events.EventLog(os.path.join(run, 'frames', 'capture-events.jsonl'))
for st in ('gangleri', 'har'):
    c = capture_events.Continuity(log, f'frames:{st}', start, 5)
    for r in rows:
        if r['station'] == st:
            if st == 'gangleri' and r['at'] == (start + 75) * 1000:
                c.note('synthetic reason: the relay was busy')
            c.captured(r['at'] / 1000)
    c.finish(start + 90)
leg = [(0.5, '== T2 on both stations'), (2, 'synthetic output'),
       (30, 'synthetic step: exit 0'), (40, '== gangleri: the bench key, synthetic'), (40, '== har: the bench key, synthetic'),
       (40, 'synthetic output'), (80, '== the ALE leg: har calls gangleri, walked on both kiosks'), (80, 'synthetic output')]
with open(os.path.join(run, 'leg.log'), 'w') as f:
    f.writelines(f'{start + t:.3f} {x}\n' for t, x in leg)
with open(os.path.join(run, 'meta.json'), 'w') as f:
    json.dump({'start': start, 'end': start + 87, 'clock_before': {}, 'clock_after': {}}, f)
for st in ('gangleri', 'har'):
    open(os.path.join(run, f'audio-{st}.rtp'), 'wb').close()
    with open(os.path.join(run, f'state-{st}.jsonl'), 'w') as f:
        for t, s in ((5, 'calling'), (12, 'linked')):
            f.write(json.dumps({'t': start + t, 'src': 'ale_call', 'state': s}) + '\n')
work = os.path.join(run, 'out')
subprocess.run([sys.executable, '-I', os.path.join(REPO, 'tools', 't6_video.py'), 'build', run, work], check=True)
for name, t in (('live', 10.5), ('held', 38.5), ('no-capture', 62.5)):
    subprocess.run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-ss', str(t), '-i',
                    os.path.join(work, 't6-gangleri-har.mp4'), '-frames:v', '1', os.path.join(out, f'still-{name}.png')], check=True)
for name in ('t6-gangleri-har.mp4', 't6-transcript.vtt', 'video.ass', 't6-capture-notices.jsonl', 'flip-report.json'):
    shutil.copy(os.path.join(work, name), out)
