#!/usr/bin/env python3
"""
Step 2 On-Demand Single-Product Detail & Image Fetcher (`fetch_spu_details.py`)
Part of the `meituanjingdui` skill (Compliant Account-Safety Edition).

Principles:
- Uses only the user's open, logged-in regular Chrome store tab.
- Shares the exact same `AccountSafetyLedger` as `crawl_h5_store.py`:
  - Hard-blocks startup if F12 DevTools (`devtools://`) is open (exit 46).
  - Hard-blocks startup (0 requests) if account has an active post-418/403 cooldown lock (exit 45).
  - Enforces persistent rolling-24h `detail` quota (`<= 60` Day 1 / auto-tightened on consecutive days)
    and shared 125s / 30m / 62m rate windows (`>= 25~35s` delay).
- Pure time-based polite rate-limiting with ZERO synthetic touch/mouse spoofing and ZERO cookie/fingerprint modification.
- Immediate clean stop (recording cooldown & saving collected details) on verification challenge
  (`verify.meituan.com` / 418 -> exit 42) or HTTP 403/406 restriction (-> exit 43).
"""
import argparse
import asyncio
import json
import os
import random
import re
import sys
import time
import urllib.request
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
import websockets

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from export_competitor_excel import (
    clean_pic_url,
    extract_sku_pricing_and_promo,
    parse_monthly_sales,
)
from safety_guard import (
    ACCOUNT_TIER_PRESETS,
    AccountSafetyLedger,
    EXIT_COOLDOWN_ACTIVE,
    EXIT_DAILY_CAP,
    EXIT_ENV_UNSAFE,
    EXIT_FORBIDDEN_403,
    EXIT_VERIFY,
    detect_page_block_signal,
    inspect_browser_tabs_env,
    make_account_key,
)


def fetch_json(url, timeout=5.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def get_store_ws_url(port=9222):
    targets = fetch_json(f'http://127.0.0.1:{port}/json/list')
    env_info = inspect_browser_tabs_env(targets)
    if env_info['has_devtools']:
        print(
            "[STOP_ENV_UNSAFE] 检测到已打开 F12 开发者工具窗口（devtools://），已中止详情提取！请彻底关闭 F12 面板后再运行。",
            flush=True,
        )
        sys.exit(EXIT_ENV_UNSAFE)
    if env_info['has_bend_tabs']:
        print("[ENV_WARN] 检测到同窗打开了 B 端商家后台，建议为美团 H5 使用独立 --user-data-dir 隔离防 code=408 互踢。", flush=True)
    page_tabs = [t for t in targets if t.get('type') == 'page']
    for pattern in ('cactivityapi-sc.waimai.meituan.com', 'verify.meituan.com', 'wx-shangou.meituan.com', 'h5.waimai.meituan.com'):
        for t in page_tabs:
            u = t.get('url', '')
            if pattern in u:
                return t['webSocketDebuggerUrl'], u
    raise RuntimeError(f'No open Meituan H5 store tab found on port {port}')


class StoreDetailClient:
    def __init__(self, port=9222, min_delay=25.0, max_delay=35.0, account_tier='veteran'):
        self.port = port
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.account_tier = account_tier
        self.preset = ACCOUNT_TIER_PRESETS[account_tier]
        self.ws_url = None
        self.msg_id = 1
        self.req_timestamps = []
        self.account_ledger = None
        self.connect()

    def connect(self):
        v = fetch_json(f'http://127.0.0.1:{self.port}/json/version')
        if v.get('webSocketDebuggerUrl'):
            self._cdp_on(v['webSocketDebuggerUrl'], 'Browser.setDownloadBehavior', {'behavior': 'default'})
        self.ws_url, _ = get_store_ws_url(self.port)
        state = self.eval_js('''
        (() => {
            const c = String(document.cookie || '');
            const hasAuth = /(?:^|;\\s*)(?:token|oops|mt_c_token)=/.test(c);
            let rawUid = '';
            const m = c.match(/(?:^|;\\s*)userId=([^;]+)/);
            if (m && m[1]) rawUid = m[1];
            const txt = (document.body && document.body.innerText ? document.body.innerText : '').replace(/\\s+/g, ' ').slice(0, 300);
            return {url: location.href, hasAuth, rawUid, bodyText: txt};
        })()
        ''', await_promise=False) or {}
        acc_key = make_account_key(state.get('rawUid'), fallback_label=f"port_{self.port}")
        self.account_ledger = AccountSafetyLedger(acc_key)

        cd = self.account_ledger.active_cooldown()
        if cd:
            print(
                f"[COOLDOWN_LOCK_ACTIVE] 当前账号正处于第 {cd['level']} 阶梯冷却保护期，剩余 {cd['remaining_human']}（解封时间 {cd['unlock_at_human']}）。"
                f"冷却期内拒绝发送任何详情请求（退出码 {EXIT_COOLDOWN_ACTIVE}）。",
                flush=True,
            )
            sys.exit(EXIT_COOLDOWN_ACTIVE)

        bkind, breason = detect_page_block_signal(state.get('url', ''), state.get('bodyText', ''))
        if bkind == 'verify':
            self.account_ledger.record_restriction('verify', state.get('url', '')[:120])
            print(f"[STOP_ON_VERIFY] {breason}，已写入冷却锁并退出。", flush=True)
            sys.exit(EXIT_VERIFY)
        if bkind in ('page_403', 'account_locked'):
            self.account_ledger.record_restriction(bkind, breason)
            print(f"[STOP_ON_403] {breason}，已写入冷却锁并退出。", flush=True)
            sys.exit(EXIT_FORBIDDEN_403)
        if bkind == 'login_required' or not state.get('hasAuth'):
            print("[STOP_ENV_UNSAFE] 页面未登录美团账号，请先在窄屏常规 Chrome 手动登录（绝不按 F12，验证码逐字手打）。", flush=True)
            sys.exit(EXIT_ENV_UNSAFE)

    def _cdp_on(self, ws_url, method, params=None):
        self.msg_id += 1
        cur_id = self.msg_id

        async def _call():
            async with websockets.connect(ws_url, max_size=50 * 1024 * 1024) as ws:
                await ws.send(json.dumps({'id': cur_id, 'method': method, 'params': params or {}}))
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                    data = json.loads(raw)
                    if data.get('id') == cur_id:
                        return data

        return asyncio.run(_call())

    def cdp(self, method, params=None):
        return self._cdp_on(self.ws_url, method, params)

    def eval_js(self, expr, await_promise=True):
        res = self.cdp('Runtime.evaluate', {
            'expression': expr,
            'awaitPromise': await_promise,
            'returnByValue': True,
        })
        return res.get('result', {}).get('result', {}).get('value')

    def check_not_verify(self, on_stop=None):
        st = self.eval_js(
            "({url: location.href, bodyText: (document.body && document.body.innerText ? document.body.innerText : '').replace(/\\s+/g, ' ').slice(0, 300)})",
            await_promise=False,
        ) or {}
        bkind, breason = detect_page_block_signal(st.get('url', ''), st.get('bodyText', ''))
        if bkind == 'verify':
            cd = self.account_ledger.record_restriction('verify', st.get('url', '')[:120])
            print(f"[STOP_ON_VERIFY] {breason}，冷却锁至 {cd['unlock_at_human']}。保存已采详情并立即停机。", flush=True)
            if on_stop:
                on_stop()
            sys.exit(EXIT_VERIFY)
        if bkind in ('page_403', 'account_locked'):
            cd = self.account_ledger.record_restriction(bkind, breason)
            print(f"[STOP_ON_403] {breason}，第 {cd['level']} 阶梯冷却锁至 {cd['unlock_at_human']}。保存已采详情并立即停机。", flush=True)
            if on_stop:
                on_stop()
            sys.exit(EXIT_FORBIDDEN_403)

    def polite_sleep(self):
        target_delay = random.uniform(self.min_delay, self.max_delay)
        last_ts = max(
            self.req_timestamps[-1] if self.req_timestamps else 0.0,
            self.account_ledger.last_request_ts() if self.account_ledger else 0.0,
        )
        now = time.time()
        if last_ts <= 0 or (now - last_ts) >= target_delay:
            time.sleep(random.uniform(5.0, 10.0))
        else:
            rem = target_delay - (now - last_ts)
            if rem > 0:
                time.sleep(rem)

        while True:
            now = time.time()
            self.req_timestamps = [t for t in self.req_timestamps if now - t < 3720.0]
            all_2m = self.account_ledger.all_timestamps(window_sec=125.0, now=now) if self.account_ledger else [t for t in self.req_timestamps if now - t < 125.0]
            all_30m = self.account_ledger.all_timestamps(window_sec=1860.0, now=now) if self.account_ledger else [t for t in self.req_timestamps if now - t < 1860.0]
            all_62m = self.account_ledger.all_timestamps(window_sec=3720.0, now=now) if self.account_ledger else self.req_timestamps

            if len(all_2m) >= self.preset['window_2m_cap']:
                wait_s = 126.0 - (now - all_2m[0]) + random.uniform(4.0, 8.0)
                if wait_s > 0:
                    time.sleep(wait_s)
                    continue
            if len(all_30m) >= self.preset['window_30m_cap']:
                wait_30 = 1865.0 - (now - all_30m[0]) + random.uniform(15.0, 30.0)
                if wait_30 > 0:
                    print(f"  [30m Window Guard] {len(all_30m)} reqs in 31m (cap {self.preset['window_30m_cap']}), sleeping {wait_30/60:.1f}m...", flush=True)
                    time.sleep(wait_30)
                    continue
            if len(all_62m) >= self.preset['hourly_cap']:
                wait_h = 3725.0 - (now - all_62m[0]) + random.uniform(20.0, 40.0)
                if wait_h > 0:
                    print(f"  [60m Rate Guard] {len(all_62m)} reqs in 62m (cap {self.preset['hourly_cap']}), sleeping {wait_h/60:.1f}m...", flush=True)
                    time.sleep(wait_h)
                    continue
            break
        self.req_timestamps.append(time.time())

    def fetch_one_spu_detail(self, spu_id, spu_tag='', activity_tag='', on_stop=None):
        self.check_not_verify(on_stop=on_stop)
        self.polite_sleep()
        self.check_not_verify(on_stop=on_stop)
        if self.account_ledger:
            self.account_ledger.record_request('detail', wave_rest_sec=self.preset['wave_rest_sec'])
        js = f"""
        (async () => {{
            const p = getCurrentPages()[0];
            if (!p || !p.api || !p.api.productInfoV2) return {{code: -999, msg: 'no_page'}};
            try {{
                const res = await p.api.productInfoV2({{
                    wm_poi_id: p.data.poiId || -100,
                    poi_id_str: p.data.poi_id_str,
                    spu_id: {json.dumps(str(spu_id))},
                    sku_id: 0,
                    spu_tag: {json.dumps(str(spu_tag or ''))},
                    activity_tag: {json.dumps(str(activity_tag or ''))}
                }});
                return {{code: res.code, data: res.data || null, msg: res.msg || ''}};
            }} catch (e) {{
                return {{code: -500, msg: String(e.message || e)}};
            }}
        }})()
        """
        return self.eval_js(js, await_promise=True)


def extract_detail_fields(raw_detail, fallback_spu=None):
    d = raw_detail or {}
    fb = fallback_spu or {}

    raw_pics = d.get('pictures') or []
    if not raw_pics and d.get('picture'):
        raw_pics = [d.get('picture')]
    if not raw_pics and fb.get('picture'):
        raw_pics = [fb.get('picture')]
    carousel_pics = [clean_pic_url(u) for u in raw_pics if clean_pic_url(u)]

    pic_content = d.get('pic_content') or {}
    raw_detail_pics = pic_content.get('contents') or []
    detail_pics = [clean_pic_url(u) for u in raw_detail_pics if clean_pic_url(u)]

    std_props = d.get('standard_productinfo_list') or []
    props_dict = {}
    props_pairs = []
    for item in std_props:
        fname = str(item.get('fieldName') or '').strip()
        fval = str(item.get('value') or '').strip()
        if fname and fval:
            props_dict[fname] = fval
            props_pairs.append(f'{fname}:{fval}')

    skus = d.get('skus') or fb.get('skus') or []
    sku_pics = []
    for k in skus:
        sp = clean_pic_url(k.get('picture'))
        spec_name = str(k.get('spec') or k.get('combine_spec') or k.get('cspu_grouping_value') or '').strip()
        if sp:
            sku_pics.append(f'{spec_name}:{sp}' if spec_name else sp)

    return {
        'spu_id': str(d.get('id') or fb.get('id') or ''),
        'name': d.get('name') or fb.get('name') or '',
        'main_pic': carousel_pics[0] if carousel_pics else clean_pic_url(fb.get('picture')),
        'sub_pics': carousel_pics[1:] if len(carousel_pics) > 1 else [],
        'all_carousel_pics': carousel_pics,
        'detail_pics': detail_pics,
        'sku_pics': sku_pics,
        'props_dict': props_dict,
        'props_str': ' ; '.join(props_pairs),
        'description': str(d.get('description') or fb.get('description') or '').strip(),
        'unit': str(d.get('unit') or fb.get('unit') or '').strip(),
        'skus': skus,
        'merged_spu': d or fb,
    }


def download_spu_images(parsed, base_img_dir):
    safe_name = re.sub(r'[\\/:*?"<>|\s]+', '_', parsed['name'])[:40]
    spu_dir = os.path.join(base_img_dir, f"{parsed['spu_id']}_{safe_name}")
    os.makedirs(spu_dir, exist_ok=True)
    for idx, url in enumerate(parsed['all_carousel_pics'], 1):
        ext = os.path.splitext(url.split('?')[0])[1] or '.jpg'
        fname = f'01_主图_{idx}{ext}' if idx == 1 else f'02_副图_{idx-1}{ext}'
        fpath = os.path.join(spu_dir, fname)
        if not os.path.exists(fpath):
            try:
                urllib.request.urlretrieve(url, fpath)
            except Exception:
                pass
    for idx, url in enumerate(parsed['detail_pics'], 1):
        ext = os.path.splitext(url.split('?')[0])[1] or '.jpg'
        fname = f'03_详情图_{idx:02d}{ext}'
        fpath = os.path.join(spu_dir, fname)
        if not os.path.exists(fpath):
            try:
                urllib.request.urlretrieve(url, fpath)
            except Exception:
                pass


def export_details_excel(details_jsonl, out_xlsx):
    if not os.path.exists(details_jsonl):
        return
    records = [json.loads(line) for line in open(details_jsonl, 'r', encoding='utf-8') if line.strip()]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = '新品建品详情与图片组装表'

    header_fill = PatternFill(start_color='1F4E78', end_color='1F4E78', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True)

    headers = [
        'SPU_ID', 'SKU_ID', 'UPC条形码(69码)', '商品名称',
        '规格类型', '子规格名称(spec)', '单位',
        '原价(元)', '直接折扣价(元)', '实时库存',
        '品牌', '产地', '净含量/规格参数', '保质期', '完整商品属性参数表(standard_productinfo_list)',
        '图文卖点描述(description)',
        '高清无水印主图URL', '轮播副图URL列表(竖线分隔)', '商品详情长图URL列表(竖线分隔)', '子规格图片URL',
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center')

    for rec in records:
        fb = rec.get('spu') or {}
        parsed = extract_detail_fields(rec.get('detail'), fb)
        skus = parsed['skus'] or [{}]
        is_multi = len(skus) > 1
        spec_type = '多规格' if is_multi else '单规格'
        props = parsed['props_dict']
        brand = props.get('品牌', '')
        origin = props.get('产地', props.get('国产/进口', ''))
        net_wt = props.get('净含量', props.get('规格', ''))
        shelf_life = props.get('保质期', '')
        fb_skus_by_id = {str(x.get('id')): x for x in (fb.get('skus') or []) if isinstance(x, dict)}

        for k in skus:
            merged_k = dict(fb_skus_by_id.get(str(k.get('id')), {}))
            merged_k.update(k)
            k_orig, k_disc, _, _, _, _, _ = extract_sku_pricing_and_promo(parsed['merged_spu'], merged_k, is_multi)
            spec_str = str(merged_k.get('spec') or merged_k.get('combine_spec') or merged_k.get('cspu_grouping_value') or '').strip()
            upc_str = str(merged_k.get('upccode') or (merged_k.get('supply_poi_sku') or {}).get('upccode') or '').strip()
            raw_rs = merged_k.get('real_stock')
            real_stock_val = int(raw_rs) if (raw_rs is not None and int(raw_rs) >= 0) else int(merged_k.get('stock') or 0)

            ws.append([
                parsed['spu_id'],
                str(merged_k.get('id', '')),
                upc_str,
                parsed['name'],
                spec_type,
                spec_str,
                parsed['unit'],
                k_orig,
                k_disc,
                real_stock_val,
                brand,
                origin,
                net_wt,
                shelf_life,
                parsed['props_str'],
                parsed['description'],
                parsed['main_pic'],
                ' | '.join(parsed['sub_pics']),
                ' | '.join(parsed['detail_pics']),
                clean_pic_url(merged_k.get('picture')) or parsed['main_pic'],
            ])

    os.makedirs(os.path.dirname(os.path.abspath(out_xlsx)), exist_ok=True)
    wb.save(out_xlsx)
    print(f"[Details Excel Saved] {len(records)} SPUs exported to {out_xlsx}", flush=True)


def main():
    parser = argparse.ArgumentParser(description='Fetch Meituan H5 Single-Product Details (Compliant Account-Safety Edition)')
    parser.add_argument('--spu-ids', default='', help='Comma-separated SPU IDs to fetch')
    parser.add_argument('--spus-jsonl', default='', help='Optional path to existing spus.jsonl')
    parser.add_argument('--top-n-sales', type=int, default=0, help='Select top N SPUs by monthly sales from --spus-jsonl')
    parser.add_argument('--out-jsonl', required=True, help='Output JSONL path for fetched product details')
    parser.add_argument('--out-xlsx', required=True, help='Output Excel path for new-product assembly')
    parser.add_argument('--download-images-dir', default='', help='Optional directory to download images')
    parser.add_argument('--port', type=int, default=9222, help='Chrome remote debugging port')
    parser.add_argument('--account-tier', choices=('veteran', 'conservative'), default='veteran',
                        help='Account activity tier (veteran / conservative)')
    parser.add_argument('--min-delay', type=float, default=25.0, help='Minimum delay between requests in seconds (hard-clamped >= 25)')
    parser.add_argument('--max-delay', type=float, default=35.0, help='Maximum delay between requests in seconds (hard-clamped >= 35)')
    parser.add_argument('--max-details-daily', type=int, default=None, help='Rolling-24h cap for detail requests (clamped by tier & multi-day guard)')
    args = parser.parse_args()

    preset = ACCOUNT_TIER_PRESETS[args.account_tier]
    # Hard-lock mandatory slow-sleep bounds in code
    if args.min_delay < 25.0:
        print(f"[MANDATORY_PACING_CLAMP] Clamped min_delay {args.min_delay}s -> 25.0s", flush=True)
        args.min_delay = 25.0
    if args.max_delay < max(35.0, args.min_delay + 8.0):
        floor_m = max(35.0, args.min_delay + 8.0)
        print(f"[MANDATORY_PACING_CLAMP] Clamped max_delay {args.max_delay}s -> {floor_m}s", flush=True)
        args.max_delay = floor_m

    spu_lookup = {}
    if args.spus_jsonl and os.path.exists(args.spus_jsonl):
        for line in open(args.spus_jsonl, 'r', encoding='utf-8'):
            if line.strip():
                s = json.loads(line)
                spu_lookup[str(s.get('id'))] = s

    target_ids = [x.strip() for x in args.spu_ids.split(',') if x.strip()]
    if not target_ids and args.top_n_sales > 0 and spu_lookup:
        sorted_spus = sorted(
            spu_lookup.values(),
            key=lambda x: parse_monthly_sales(x.get('month_saled_content'), x.get('month_saled')),
            reverse=True,
        )
        target_ids = [str(s['id']) for s in sorted_spus[:args.top_n_sales]]

    if not target_ids:
        raise SystemExit('Please provide --spu-ids or (--spus-jsonl with --top-n-sales N)')

    done_ids = set()
    if os.path.exists(args.out_jsonl):
        for line in open(args.out_jsonl, 'r', encoding='utf-8'):
            if line.strip():
                done_ids.add(str(json.loads(line).get('spu_id')))

    save_cb = lambda: export_details_excel(args.out_jsonl, args.out_xlsx)
    client = StoreDetailClient(port=args.port, min_delay=args.min_delay, max_delay=args.max_delay, account_tier=args.account_tier)
    eff_caps = client.account_ledger.effective_daily_caps(args.account_tier)
    tier_detail_cap = eff_caps['detail']
    raw_cap = tier_detail_cap if args.max_details_daily is None else int(args.max_details_daily)
    effective_detail_cap = min(tier_detail_cap, max(1, raw_cap))
    if effective_detail_cap != raw_cap:
        print(f"[MANDATORY_PACING_CLAMP] Clamped max_details_daily {raw_cap} -> {effective_detail_cap} ({eff_caps['mode']})", flush=True)

    for idx, sid in enumerate(target_ids, 1):
        if sid in done_ids:
            print(f'[{idx}/{len(target_ids)}] SPU {sid} already fetched, skipping.', flush=True)
            continue
        used_detail_24h = client.account_ledger.count_24h('detail')
        if used_detail_24h >= effective_detail_cap:
            print(f'[DAILY_QUOTA_GUARD] Reached rolling-24h detail soft cap ({used_detail_24h}/{effective_detail_cap}). Saving and stopping cleanly.', flush=True)
            save_cb()
            sys.exit(EXIT_DAILY_CAP)
        fb = spu_lookup.get(sid) or {}
        res = client.fetch_one_spu_detail(sid, spu_tag=fb.get('tag', ''), activity_tag=fb.get('activity_tag', ''), on_stop=save_cb)
        err_msg = str((res or {}).get('msg') or '')
        if '418' in err_msg or 'verify' in err_msg.lower():
            cd = client.account_ledger.record_restriction('verify', f"productInfoV2 SPU {sid}: {err_msg}")
            print(f"[STOP_ON_VERIFY] productInfoV2 hit verification challenge ({err_msg}) on SPU {sid}. 冷却锁至 {cd['unlock_at_human']}。Saving and halting.", flush=True)
            save_cb()
            sys.exit(EXIT_VERIFY)
        if '403' in err_msg or '406' in err_msg:
            cd = client.account_ledger.record_restriction('403', f"productInfoV2 SPU {sid}: {err_msg}")
            print(f"[STOP_ON_403] productInfoV2 returned {err_msg} on SPU {sid}. 第 {cd['level']} 阶梯冷却锁至 {cd['unlock_at_human']}。Saving and halting.", flush=True)
            save_cb()
            sys.exit(EXIT_FORBIDDEN_403)
        if not res or res.get('code') != 0 or not res.get('data'):
            print(f'[{idx}/{len(target_ids)}] SPU {sid} returned code={res.get("code") if res else None} msg={err_msg}, stopping.', flush=True)
            save_cb()
            sys.exit(1)
        rec = {'spu_id': sid, 'detail': res['data'], 'spu': fb}
        os.makedirs(os.path.dirname(os.path.abspath(args.out_jsonl)), exist_ok=True)
        with open(args.out_jsonl, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
        parsed = extract_detail_fields(res['data'], fb)
        print(f"[{idx}/{len(target_ids)}] SPU {sid} ({parsed['name'][:20]}) -> 副图:{len(parsed['sub_pics'])}张, 详情长图:{len(parsed['detail_pics'])}张, 属性:{len(parsed['props_dict'])}项", flush=True)
        if args.download_images_dir:
            download_spu_images(parsed, args.download_images_dir)

    save_cb()


if __name__ == '__main__':
    main()
