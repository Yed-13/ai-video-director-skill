#!/usr/bin/env python3
"""jm.py — thin wrapper around the Dreamina canvas CLI (dreamina-canvas, tested with 1.4.0).

One shot = one folder:
    shots/s03/pack/
        prompt.txt      prompt; refer to assets as @图片1 @视频1 @音频1
        图片1.png ...   assets named by type + upload order (or a refs.txt: "图片1 = path")
        canvas_id.txt   optional; else --canvas, else ./canvas_id.txt

Subcommands (all print JSON-ish lines; state is kept in <pack>/jm_node.json):
    pack    <dir>  upload assets, create the video node, ask for a quote   (free)
    quote   <dir|node>                                                        (free)
    run     <dir|node> --ceiling N   confirm with ceiling N, then run        (SPENDS CREDITS)
    wait    <dir|node> [--out f.mp4] poll until success/failed, download     (free)
    upscale <dir|node> --res 2K --ceiling N [--wait]                          (SPENDS CREDITS)
    show    <dir|node>

Rules baked in:
  * run/upscale refuse without an explicit --ceiling, and refuse when the live quote exceeds it.
  * --max-per-sec (default 26 = 13 credits/s x 2) is a second brake on draft runs.
  * every spend is appended to ./jm_spend.tsv (date, node, title, ceiling, quote).
  * the submit id is stored before running, so a retry after an unclear failure reuses it
    instead of paying twice.
"""
import argparse, datetime, json, os, re, subprocess, sys, time, uuid

CLI = os.environ.get('DREAMINA_CLI', 'dreamina-canvas')


def cli(*args, check=True):
    r = subprocess.run([CLI, *args, '--format', 'json'], capture_output=True, text=True)
    try:
        d = json.loads(r.stdout or '{}')
    except json.JSONDecodeError:
        d = {}
    if check and not d.get('ok'):
        sys.exit(f'CLI FAIL: {" ".join(args[:3])}\n{r.stdout[:1500]}\n{r.stderr[:800]}')
    return d.get('data', {}), d


def canvas_for(dirpath, given):
    if given:
        return given
    for p in (os.path.join(dirpath or '.', 'canvas_id.txt'), 'canvas_id.txt'):
        if os.path.exists(p):
            return open(p).read().strip()
    sys.exit('no canvas: pass --canvas or put canvas_id.txt in the pack folder / cwd')


def state_path(target):
    return os.path.join(target, 'jm_node.json') if os.path.isdir(target) else None


def load(target, canvas):
    """target is a pack folder (with jm_node.json) or a bare node id."""
    sp = state_path(target)
    if sp:
        if not os.path.exists(sp):
            sys.exit(f'{sp} missing: run "jm.py pack {target}" first')
        st = json.load(open(sp))
        st['_path'] = sp
        st['canvas'] = canvas or st['canvas']
        return st
    return {'node': target, 'canvas': canvas_for(None, canvas), 'title': target}


def save(st):
    if st.get('_path'):
        json.dump({k: v for k, v in st.items() if k != '_path'}, open(st['_path'], 'w'), ensure_ascii=False, indent=1)


def quote_of(node, canvas):
    q, _ = cli('node', 'quote', '--node-id', node, '--project-id', canvas)
    return q.get('totalMaxCredits'), q


def node_info(node, canvas):
    d, _ = cli('node', 'show', '--node-id', node, '--project-id', canvas, check=False)
    try:
        return d['nodes'][0]['node']
    except (KeyError, IndexError, TypeError):
        return None


def assets(d):
    """[(kind, n, path)] from 图片N/视频N/音频N files or refs.txt."""
    kinds = {'图片': 'image', '视频': 'video', '音频': 'audio'}
    out = []
    rf = os.path.join(d, 'refs.txt')
    if os.path.exists(rf):
        for zh, n, path in re.findall(r'(图片|视频|音频)(\d+)\s*=\s*([^\s（(]+)', open(rf).read()):
            p = path if os.path.isabs(path) else os.path.join(d, path)
            out.append((zh, int(n), p))
    else:
        for f in sorted(os.listdir(d)):
            m = re.match(r'(图片|视频|音频)(\d+)\.', f)
            if m:
                out.append((m.group(1), int(m.group(2)), os.path.join(d, f)))
    for zh, n, p in out:
        if not os.path.exists(p):
            sys.exit(f'missing asset {zh}{n}: {p}')
    return [(zh, kinds[zh], n, p) for zh, n, p in sorted(out, key=lambda x: ('图片视频音频'.index(x[0]), x[1]))]


def cmd_pack(a):
    d = a.target
    canvas = canvas_for(d, a.canvas)
    prompt = open(os.path.join(d, 'prompt.txt')).read().strip()
    dur = a.duration
    if not dur:
        m = re.search(r'整段 ?(\d+) ?秒', prompt)
        if not m:
            sys.exit('give --duration (or write "整段 N 秒" in the prompt)')
        dur = int(m.group(1))
    title = a.title or os.path.basename(os.path.abspath(d))
    ids = {}
    for zh, kind, n, path in assets(d):
        up, _ = cli('resource', 'upload', '--file', path, '--project-id', canvas)
        rid = up.get('resourceId') or up.get('resource', {}).get('resourceId')
        nd, _ = cli('node', 'create', kind, '--project-id', canvas, '--resource-id', rid,
                    '--import-kind', 'local_upload', '--title', f'{title}_{zh}{n}')
        ids[f'{zh}{n}'] = nd['node']['nodeId']
        print(f'uploaded {zh}{n} -> {ids[f"{zh}{n}"]}', flush=True)
    missing = set(re.findall(r'@((?:图片|视频|音频)\d+)', prompt)) - set(ids)
    if missing:
        sys.exit(f'prompt refers to assets not in the pack: {sorted(missing)}')
    p2 = re.sub(r'@((?:图片|视频|音频)\d+)', lambda m: '{{node:%s}}' % ids[m.group(1)], prompt)
    args = ['node', 'create', 'video', '--project-id', canvas, '--mode', a.mode, '--model', a.model,
            '--ratio', a.ratio, '--resolution', a.res, '--duration', str(dur), '--prompt', p2, '--title', title]
    for k in ids.values():
        args += ['--ref', f'node:{k}']
    nd, _ = cli(*args)
    node = nd['node']['nodeId']
    total, _ = quote_of(node, canvas)
    st = {'node': node, 'canvas': canvas, 'title': title, 'duration': dur, 'model': a.model,
          'refs': ids, 'quote': total, 'submit_id': None, '_path': os.path.join(d, 'jm_node.json')}
    save(st)
    print(json.dumps({'node': node, 'title': title, 'duration': dur, 'quote': total,
                      'per_sec': round(total / dur, 1) if total else None}, ensure_ascii=False))


def log_spend(st, ceiling, quote, what):
    new = not os.path.exists('jm_spend.tsv')
    with open('jm_spend.tsv', 'a') as f:
        if new:
            f.write('time\twhat\tnode\ttitle\tceiling\tquote\n')
        f.write(f'{datetime.datetime.now():%Y-%m-%d %H:%M}\t{what}\t{st["node"]}\t{st.get("title","")}\t{ceiling}\t{quote}\n')


def cmd_quote(a):
    st = load(a.target, a.canvas)
    total, q = quote_of(st['node'], st['canvas'])
    print(json.dumps({'node': st['node'], 'quote': total, 'raw': q}, ensure_ascii=False)[:1500])


def cmd_run(a):
    st = load(a.target, a.canvas)
    total, _ = quote_of(st['node'], st['canvas'])
    if total is None:
        sys.exit('no quote returned; not running')
    dur = st.get('duration')
    if total > a.ceiling:
        sys.exit(f'STOP: quote {total} > ceiling {a.ceiling}')
    if dur and a.max_per_sec and total > a.max_per_sec * dur:
        sys.exit(f'STOP: quote {total} > {a.max_per_sec}/s x {dur}s; check model/resolution/video refs')
    c, _ = cli('node', 'confirm', '--node-id', st['node'], '--project-id', st['canvas'],
               '--credit-ceiling', str(a.ceiling))
    tok = c['creditConfirmationToken']
    st['submit_id'] = st.get('submit_id') or str(uuid.uuid4())
    save(st)  # store before running: a retry reuses it and cannot double-charge
    log_spend(st, a.ceiling, total, 'run')
    r, _ = cli('node', 'run', '--node-id', st['node'], '--project-id', st['canvas'],
               '--credit-token', tok, '--submit-id', st['submit_id'])
    print(json.dumps({'node': st['node'], 'quote': total, 'submit_id': st['submit_id'], 'run': r}, ensure_ascii=False)[:1200])


def cmd_wait(a):
    st = load(a.target, a.canvas)
    out = a.out or (os.path.join(a.target, '..', 'takes', f'{st["title"]}.mp4') if os.path.isdir(a.target) else f'{st["node"]}.mp4')
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    t0 = time.time()
    while True:
        n = node_info(st['node'], st['canvas'])
        s = n and n.get('status')
        if s == 'success':
            res = [r for r in n.get('resources', []) if r.get('status') == 'success']
            rid = res[-1]['resourceId']
            cli('resource', 'download', rid, '--project-id', st['canvas'], '--output', out)
            print(f'{datetime.datetime.now():%H:%M} success -> {out} (credits {res[-1].get("creditsAmount")})')
            return
        if s == 'failed':
            sys.exit(f'FAILED: {json.dumps(n, ensure_ascii=False)[:1500]}')
        # anything else (running, queued, CLI hiccup) means keep waiting
        if a.timeout and time.time() - t0 > a.timeout * 60:
            sys.exit(f'timeout after {a.timeout} min, last status {s}')
        time.sleep(a.interval)


def cmd_upscale(a):
    st = load(a.target, a.canvas)
    args = ['node', 'upscale', 'video', '--node-id', st['node'], '--project-id', st['canvas'],
            '--resolution', a.res, '--credit-ceiling', str(a.ceiling)]
    if a.wait:
        args += ['--wait', '--timeout', '30m']
    log_spend(st, a.ceiling, f'upscale {a.res}', 'upscale')
    r, _ = cli(*args)
    print(json.dumps(r, ensure_ascii=False)[:1500])


def cmd_show(a):
    st = load(a.target, a.canvas)
    n = node_info(st['node'], st['canvas'])
    print(json.dumps(n, ensure_ascii=False, indent=1)[:4000])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--canvas', help='canvas (project) UUID')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('pack'); p.add_argument('target')
    p.add_argument('--model', default='seedance_2.5_draft'); p.add_argument('--mode', default='m2v')
    p.add_argument('--ratio', default='9:16'); p.add_argument('--res', default='480p')
    p.add_argument('--duration', type=int); p.add_argument('--title')
    p = sub.add_parser('quote'); p.add_argument('target')
    p = sub.add_parser('run'); p.add_argument('target'); p.add_argument('--ceiling', type=int, required=True)
    p.add_argument('--max-per-sec', type=float, default=26)
    p = sub.add_parser('wait'); p.add_argument('target'); p.add_argument('--out')
    p.add_argument('--interval', type=int, default=30); p.add_argument('--timeout', type=int, default=0, help='minutes, 0 = forever')
    p = sub.add_parser('upscale'); p.add_argument('target'); p.add_argument('--res', default='2K', choices=['2K', '4K'])
    p.add_argument('--ceiling', type=int, required=True); p.add_argument('--wait', action='store_true')
    p = sub.add_parser('show'); p.add_argument('target')
    a = ap.parse_args()
    globals()['cmd_' + a.cmd](a)


if __name__ == '__main__':
    main()
