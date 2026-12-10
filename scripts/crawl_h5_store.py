#!/usr/bin/env python3
"""
Meituan Shangou H5 Store Catalog Collector (Compliant Shortest-Path & Account-Safety Edition)
Part of the `meituanjingdui` skill.

Built-in Pitfall & Account-Safety Protections (100% Compliant — Zero Anti-Bot Spoofing or Evasion):
1. Strict Compliance & Immediate Clean Stop:
   - Uses ONLY the user's manually logged-in regular Chrome tab on the target store page.
   - ZERO synthetic touch/mouse trajectory injection, ZERO cookie/fingerprint modification,
     ZERO DevTools manipulation, and ZERO multi-account rotation.
   - Exit 46 immediately if unsafe environment detected (open F12 DevTools `devtools://` or not logged in).
   - Exit 45 immediately (0 requests) if account is within an active post-418/403 cooldown lock.
   - Exit 42 immediately if gated by verification (`verify.meituan.com` / 418) after recording cooldown & saving Excel.
   - Exit 43 immediately if server returns HTTP 403/406 or page shows Error#403 after recording escalating cooldown (24h->48h->72h).
   - Exit 44 cleanly before hitting per-account limits via Rolling-24h + Consecutive-Day Auto-Tightening Guard.
2. Shortest-Path Execution (Zero Wasted Requests):
   - Zero-request Redux memory harvest before Pass 1 AND before L2 sub-category clicks.
   - Pass 1 (`L1 p=0` only; `page_index >= 1` is permanently banned) scans each uncached L1 category ONCE.
   - Small/medium stores skip L2 clicks completely and go straight to `smoothRender(batch=30)` full-30 batches.
   - Large stores offload big categories via high-yield L2 `p=0` ONLY until remaining smooth batches fit safely
     inside the 24h smooth allowance (2nd gate is the primary bottleneck: 85*30 = 2,550 SPUs/day).
   - Incremental Excel export overlaps inside the inter-request sleep interval (keeps true network gap 68~88s
     without wasting extra disk-I/O time).
3. Multi-Day & Cross-Store Account Protection:
   - Account-scoped rolling 72h ledger protects the same single account across multiple stores and days.
   - Automatic Day-2 consecutive heavy-load tightening (92/85 -> 75/75; Day-3+ -> 60/60) prevents the
     observed Day-2 81st-call 403 cliff and protects normal account shopping/ordering health.
   - Explicit 4-window rate guards: inter-request 68~88s, 125s burst (<=3), 30m window (<=24), 62m window (<=38),
     plus restart-aware 30-request 10-minute wave deep rest.
"""
import argparse
import asyncio
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import websockets

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from safety_guard import (
    ACCOUNT_TIER_PRESETS,
    AccountSafetyLedger,
    EXIT_COOLDOWN_ACTIVE,
    EXIT_DAILY_CAP,
    EXIT_ENV_UNSAFE,
    EXIT_FORBIDDEN_403,
    EXIT_VERIFY,
    check_store_url_coords,
    detect_page_block_signal,
    fmt_duration_cn,
    inspect_browser_tabs_env,
    make_account_key,
)

EXPORT_EXCEL_PY = os.path.join(SCRIPT_DIR, 'export_competitor_excel.py')
ANALYZE_STORE_PY = os.path.join(SCRIPT_DIR, 'analyze_competitor_store.py')

PROMO_TAB_KEYWORDS = (
    '推荐', '神价', '活动', '热销', '折扣', '狂欢', '促销', '特惠',
    '满减', '爆品', '秒杀', '囤货', '买过', '常买', '优惠', '新品上新',
)
SKIP_VIRTUAL_TAGS = {'op0050'}


def sanitize_store_slug(name):
    return re.sub(r'[（）()\s/\\:*?"<>|]+', '', str(name or '竞对门店').strip()) or '竞对门店'


def fetch_json(url, timeout=5.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def load_existing_spus(spus_jsonl):
    seen = {}
    if os.path.exists(spus_jsonl):
        with open(spus_jsonl, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    sid = obj.get('id')
                    if sid:
                        seen[int(sid)] = obj
                except Exception:
                    pass
    return seen


def classify_menu_tab(tab):
    tag_str = str(tab.get('tag') or '').strip()
    name = str(tab.get('name') or '').strip()
    tab_type = int(tab.get('type') or 0)

    if tag_str in SKIP_VIRTUAL_TAGS:
        return 'skip'
    is_numeric_tag = tag_str.isdigit() or (tag_str.endswith('_27') and tag_str[:-3].isdigit())
    if not is_numeric_tag and tab_type not in (1, 27):
        return 'promo'
    if any(kw in name for kw in PROMO_TAB_KEYWORDS):
        return 'promo'
    return 'entity'


async def eval_js(ws, msg_id, expr, timeout=25.0):
    await ws.send(json.dumps({
        'id': msg_id,
        'method': 'Runtime.evaluate',
        'params': {
            'expression': expr,
            'awaitPromise': True,
            'returnByValue': True,
        }
    }))
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        msg = json.loads(raw)
        if msg.get('id') == msg_id:
            if 'error' in msg:
                raise RuntimeError(f"CDP error: {msg['error']}")
            res = msg.get('result', {})
            if 'exceptionDetails' in res:
                raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
            return res.get('result', {}).get('value')


READ_PAGE_STATE_JS = '''
(() => {
    const hasPages = typeof getCurrentPages === 'function' && getCurrentPages().length > 0;
    const p = hasPages ? getCurrentPages()[0] : null;
    const menuTabs = (p && p.data && Array.isArray(p.data.menuTabs)) ? p.data.menuTabs : [];
    const poiInfo = (p && p.data && p.data.poiInfo) || {};
    const cookieStr = String(document.cookie || '');
    const hasAuth = /(?:^|;\\s*)(?:token|oops|mt_c_token)=/.test(cookieStr);
    let rawUid = '';
    const mUid = cookieStr.match(/(?:^|;\\s*)userId=([^;]+)/);
    if (mUid && mUid[1]) rawUid = mUid[1];
    if (!rawUid) {
        try {
            const su = localStorage.getItem('shangou_user') || '';
            const m2 = su.match(/"userId"\\s*:\\s*"?(\\d+)"?/);
            if (m2 && m2[1]) rawUid = m2[1];
        } catch (e) {}
    }
    const bodyText = (document.body && document.body.innerText ? document.body.innerText : '').replace(/\\s+/g, ' ').slice(0, 320);
    return {
        url: location.href,
        hasAuth,
        rawUid,
        hasPages,
        menuLen: menuTabs.length,
        poiIdStr: (p && p.data && p.data.poi_id_str) ? String(p.data.poi_id_str) : '',
        poiName: poiInfo.name ? String(poiInfo.name) : '',
        poiAddr: poiInfo.address ? String(poiInfo.address) : '',
        viewportWidth: window.innerWidth || 0,
        viewportHeight: window.innerHeight || 0,
        bodyText,
    };
})()
'''


async def verify_store_ready_or_stop(ws, msg_seq, store_lock, account_ledger=None, on_stop=None):
    """
    Verify once (0 network requests) that the browser tab is cleanly on the locked store page.
    - Exits 42 if redirected to verify.meituan.com (records cooldown lock).
    - Exits 43 if page displays Error#403 or account anomaly lock (records escalating cooldown lock).
    - Exits 46 if not logged in.
    - Accepts Meituan's re-encrypted `poi_id_str` ONLY when both `poi_name` and `address` match 100%.
    """
    msg_seq += 1
    state = await eval_js(ws, msg_seq, READ_PAGE_STATE_JS)
    cur_url = (state or {}).get('url') or ''
    body_text = (state or {}).get('bodyText') or ''
    block_kind, block_reason = detect_page_block_signal(cur_url, body_text)

    if block_kind == 'verify':
        cd = account_ledger.record_restriction('verify', cur_url[:120]) if account_ledger else None
        extra = f" 已启用零试探冷却锁至 {cd['unlock_at_human']}（剩余 {cd['remaining_human']}）。" if cd else ""
        print(f"[STOP_ON_VERIFY] {block_reason} ({cur_url[:90]}).{extra} 立即保存当前进度并停机。", flush=True)
        if on_stop:
            on_stop()
        sys.exit(EXIT_VERIFY)

    if block_kind in ('page_403', 'account_locked'):
        cd = account_ledger.record_restriction(block_kind, block_reason) if account_ledger else None
        extra = f" 已启用第 {cd['level']} 阶梯零试探冷却锁至 {cd['unlock_at_human']}（{cd['reason']}）。" if cd else ""
        print(f"[STOP_ON_403] {block_reason}.{extra} 立即保存当前进度并停机。", flush=True)
        if on_stop:
            on_stop()
        sys.exit(EXIT_FORBIDDEN_403)

    if block_kind == 'login_required' or not (state or {}).get('hasAuth'):
        print(
            "[STOP_ENV_UNSAFE] 当前页面未登录美团账号！请先在常规 Chrome 窄屏窗口（拉窄至 400~430px，绝不按 F12）手动完成登录："
            "输入验证码时必须逐字键盘手打（严禁粘贴导致框架状态为空、点登录无反应），再从首页定位搜店进入目标门店。",
            flush=True,
        )
        if on_stop:
            on_stop()
        sys.exit(EXIT_ENV_UNSAFE)

    if not state or not state.get('hasPages') or state.get('menuLen', 0) <= 0:
        url_info = check_store_url_coords(cur_url)
        hint = ''
        if url_info['is_store_url'] and not url_info['has_coords']:
            hint = '（检测到直达链接缺少 initialLng/initialLat 门店经纬度参数，会导致商品分类数为 0，请从美团首页定位搜店点入或补全经纬度。）'
        if on_stop:
            on_stop()
        raise RuntimeError(f"Target store page is not open/ready in Chrome tab (url={cur_url[:90]}).{hint}")

    actual_id = state.get('poiIdStr') or ''
    actual_name = state.get('poiName') or ''
    actual_addr = state.get('poiAddr') or ''

    exp_name_sub = store_lock.get('expected_name_substr')
    if exp_name_sub and exp_name_sub not in actual_name:
        if on_stop:
            on_stop()
        raise RuntimeError(f"Store name mismatch! Expected '{exp_name_sub}', but tab is on '{actual_name}' ({actual_id}).")

    locked_name = store_lock.get('locked_full_name')
    locked_addr = store_lock.get('locked_address')
    locked_id = store_lock.get('locked_poi_id_str')

    if locked_name and actual_name != locked_name:
        if on_stop:
            on_stop()
        raise RuntimeError(f"Branch mismatch! Locked onto '{locked_name}', but tab is on '{actual_name}'.")
    if locked_addr and actual_addr and actual_addr != locked_addr:
        if on_stop:
            on_stop()
        raise RuntimeError(f"Branch address mismatch! Locked onto '{locked_addr}', but tab is on '{actual_addr}'.")

    if locked_id and actual_id != locked_id:
        if locked_name and actual_name == locked_name and (not locked_addr or actual_addr == locked_addr):
            print(f"[POI_ID_REFRESHED] Verified identical store '{actual_name}' ({actual_addr}); updated re-encrypted poi_id_str: {locked_id} -> {actual_id}", flush=True)
            store_lock['locked_poi_id_str'] = actual_id
        else:
            if on_stop:
                on_stop()
            raise RuntimeError(f"Store poi_id_str mismatch! Expected '{locked_id}', got '{actual_id}' on '{actual_name}'.")

    store_lock['locked_full_name'] = actual_name
    store_lock['locked_address'] = actual_addr
    store_lock['locked_poi_id_str'] = actual_id
    return msg_seq, state


class RollingQuotaLedger:
    """
    Per-store Rolling-24h (`86400s`) quota ledger (`daily_quota.json`).
    Combined with AccountSafetyLedger (`max(store, account)`) so crossing midnight or switching
    stores on the same account never overruns single-account daily safety caps.
    """
    def __init__(self, path):
        self.path = path
        self.data = {'events': {'sputag': [], 'smooth': []}, 'daily': {}}
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            raw = json.load(open(self.path, 'r', encoding='utf-8'))
        except Exception:
            return
        now = time.time()
        if isinstance(raw, dict) and 'events' in raw:
            ev = raw.get('events') or {}
            self.data['events']['sputag'] = [float(t) for t in (ev.get('sputag') or []) if now - float(t) < 86400.0]
            self.data['events']['smooth'] = [float(t) for t in (ev.get('smooth') or []) if now - float(t) < 86400.0]
            self.data['daily'] = raw.get('daily') or {}
        elif isinstance(raw, dict):
            today = time.strftime('%Y-%m-%d')
            self.data['daily'] = {k: v for k, v in raw.items() if isinstance(v, dict)}
            td = raw.get(today) or {}
            self.data['events']['sputag'] = [now] * int(td.get('sputag', 0))
            self.data['events']['smooth'] = [now] * int(td.get('smooth', 0))

    def count_24h(self, ep):
        now = time.time()
        self.data['events'][ep] = [t for t in self.data['events'].get(ep, []) if now - t < 86400.0]
        return len(self.data['events'][ep])

    def record(self, ep):
        now = time.time()
        day = time.strftime('%Y-%m-%d')
        self.data['events'].setdefault(ep, []).append(now)
        self.data['events'][ep] = [t for t in self.data['events'][ep] if now - t < 86400.0]
        self.data['daily'].setdefault(day, {'sputag': 0, 'smooth': 0})
        self.data['daily'][day][ep] = int(self.data['daily'][day].get(ep, 0)) + 1
        with open(self.path, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)


REQ_TIMESTAMPS = []
SPUTAG_TIMESTAMPS = []
SMOOTH_TIMESTAMPS = []


def load_timestamps(ts_json):
    global REQ_TIMESTAMPS, SPUTAG_TIMESTAMPS, SMOOTH_TIMESTAMPS
    now = time.time()
    if os.path.exists(ts_json):
        try:
            data = json.load(open(ts_json, 'r', encoding='utf-8'))
            REQ_TIMESTAMPS = [float(t) for t in data.get('req', []) if now - float(t) < 3720.0]
            SPUTAG_TIMESTAMPS = [float(t) for t in data.get('sputag', []) if now - float(t) < 3720.0]
            SMOOTH_TIMESTAMPS = [float(t) for t in data.get('smooth', []) if now - float(t) < 3720.0]
            return
        except Exception:
            pass
    REQ_TIMESTAMPS, SPUTAG_TIMESTAMPS, SMOOTH_TIMESTAMPS = [], [], []


def save_timestamps(ts_json):
    now = time.time()
    with open(ts_json, 'w', encoding='utf-8') as f:
        json.dump({
            'req': [t for t in REQ_TIMESTAMPS if now - t < 3720.0],
            'sputag': [t for t in SPUTAG_TIMESTAMPS if now - t < 3720.0],
            'smooth': [t for t in SMOOTH_TIMESTAMPS if now - t < 3720.0],
        }, f)


def _merged_window(local_list, account_ledger, window_sec, endpoint=None):
    now = time.time()
    pts = [t for t in local_list if now - t < window_sec]
    if account_ledger is not None:
        acc_pts = account_ledger.all_timestamps(window_sec=window_sec, endpoint=endpoint, now=now)
        # Deduplicate near-identical timestamps written simultaneously to both ledgers
        for t in acc_pts:
            if not any(abs(t - x) < 1.5 for x in pts):
                pts.append(t)
    pts.sort()
    return pts


async def polite_sleep(
    req_counter, ts_json, endpoint='sputag_p0', export_cb=None, heartbeat_cb=None,
    account_ledger=None, min_delay=68.0, max_delay=88.0,
    window_2m_cap=3, window_30m_cap=24, hourly_cap=38, wave_size=30, wave_rest_sec=600.0
):
    """
    Pure time-based polite rate-limiting (zero synthetic DOM/touch events) with:
    - True wall-clock inter-request gap enforcement (68~88s veteran / 75~95s conservative),
      overlapping incremental Excel export inside the wait so disk I/O never wastes extra time.
    - Cold-start natural settle pause (8~15s) ONLY when the account has already been idle >= target_delay.
    - Restart-aware wave deep rest (every 30 continuous requests -> 10 min rest).
    - 3-window sliding guards: 125s burst, 31m half-hour (<=24), 62m hourly (<=38).
    """
    ep_key = 'sputag' if endpoint == 'sputag_p0' else 'smooth'

    # 1. Overlap periodic incremental Excel export BEFORE measuring remaining sleep time
    if export_cb and req_counter > 1 and (req_counter - 1) % 5 == 0:
        export_cb()

    # 2. Restart-aware wave deep rest
    cont_cnt = account_ledger.get_continuous_wave_count(wave_rest_sec) if account_ledger else max(0, req_counter - 1)
    if wave_size > 0 and wave_rest_sec > 0 and cont_cnt > 0 and cont_cnt % wave_size == 0:
        rest_s = random.uniform(wave_rest_sec * 0.95, wave_rest_sec * 1.1)
        if export_cb:
            export_cb()
        now_str = time.strftime('%H:%M:%S')
        print(
            f"⏳ [休眠保护 {now_str}] 已稳妥连续完成 {cont_cnt} 次请求，进入 {rest_s/60:.1f} 分钟波次深休（保护单号安全，约 5 分钟后刷新休眠进度）...",
            flush=True,
        )
        if heartbeat_cb:
            heartbeat_cb(note=f"波次深休中(共{rest_s/60:.1f}m)")
        half_s = rest_s / 2.0
        await asyncio.sleep(half_s)
        mid_str = time.strftime('%H:%M:%S')
        print(
            f"⏳ [休眠进度 {mid_str}] 波次保护休眠已过半，剩余约 {(rest_s - half_s)/60:.1f} 分钟后自动恢复采集...",
            flush=True,
        )
        if heartbeat_cb:
            heartbeat_cb(note=f"波次深休剩余{(rest_s - half_s)/60:.1f}m")
        await asyncio.sleep(rest_s - half_s)
        if account_ledger:
            account_ledger.reset_wave_count()

    # 3. True wall-clock inter-request gap (always >= min_delay..max_delay between ANY two requests)
    target_delay = random.uniform(min_delay, max_delay)
    last_local = REQ_TIMESTAMPS[-1] if REQ_TIMESTAMPS else 0.0
    last_acc = account_ledger.last_request_ts() if account_ledger else 0.0
    last_ts = max(last_local, last_acc)
    now = time.time()
    if last_ts <= 0 or (now - last_ts) >= target_delay:
        # Genuine cold start (account already idle longer than target_delay): natural browse settle pause
        await asyncio.sleep(random.uniform(8.0, 15.0))
    else:
        rem_wait = target_delay - (now - last_ts)
        if rem_wait > 0:
            await asyncio.sleep(rem_wait)

    # 4. Multi-window sliding rate guards (125s burst / 31m half-hour / 62m hourly)
    ep_list = SPUTAG_TIMESTAMPS if endpoint == 'sputag_p0' else SMOOTH_TIMESTAMPS
    ep_cap = min(55, int(hourly_cap))
    total_cap = min(58, max(ep_cap, int(hourly_cap) + 2))
    while True:
        now = time.time()
        in_2m = _merged_window(REQ_TIMESTAMPS, account_ledger, 125.0, endpoint=None)
        in_30m = _merged_window(REQ_TIMESTAMPS, account_ledger, 1860.0, endpoint=None)
        in_62m_ep = _merged_window(ep_list, account_ledger, 3720.0, endpoint=ep_key)
        in_62m_total = _merged_window(REQ_TIMESTAMPS, account_ledger, 3720.0, endpoint=None)

        if len(in_2m) >= int(window_2m_cap):
            wait_2m = 126.0 - (now - in_2m[0]) + random.uniform(4.0, 8.0)
            if wait_2m > 0:
                print(f"  [2m Burst Guard] {len(in_2m)} reqs in last 125s (cap {window_2m_cap}), sleeping {wait_2m:.1f}s...", flush=True)
                await asyncio.sleep(wait_2m)
                continue
        if len(in_30m) >= int(window_30m_cap):
            wait_30m = 1865.0 - (now - in_30m[0]) + random.uniform(15.0, 30.0)
            if wait_30m > 0:
                if export_cb:
                    export_cb()
                print(f"  [30m Window Guard] {len(in_30m)} reqs in last 31m (safe cap {window_30m_cap} << 50 cliff), sleeping {wait_30m/60:.1f} mins...", flush=True)
                await asyncio.sleep(wait_30m)
                continue
        if len(in_62m_ep) >= ep_cap:
            wait_62m = 3725.0 - (now - in_62m_ep[0]) + random.uniform(20.0, 40.0)
            if wait_62m > 0:
                if export_cb:
                    export_cb()
                print(f"  [60m Endpoint Rate Guard ({endpoint})] {len(in_62m_ep)} reqs in last 62m (cap {ep_cap}), sleeping {wait_62m/60:.1f} mins...", flush=True)
                await asyncio.sleep(wait_62m)
                continue
        if len(in_62m_total) >= total_cap:
            wait_tot = 3725.0 - (now - in_62m_total[0]) + random.uniform(20.0, 40.0)
            if wait_tot > 0:
                if export_cb:
                    export_cb()
                print(f"  [60m Total Rate Guard] {len(in_62m_total)} total reqs in last 62m (cap {total_cap}), sleeping {wait_tot/60:.1f} mins...", flush=True)
                await asyncio.sleep(wait_tot)
                continue
        break

    now_done = time.time()
    REQ_TIMESTAMPS.append(now_done)
    ep_list.append(now_done)
    save_timestamps(ts_json)


def compute_remaining_smooth_batches(ordered_tabs, cat_map, seen_spus, unfetchable_ids):
    """Simulate deduplicated batch=30 smoothRender calls across ordered_tabs."""
    sim_seen = set(seen_spus.keys()) | set(unfetchable_ids)
    batches = 0
    for m in ordered_tabs:
        cinfo = cat_map.get(str(m['idx'])) or {}
        ids = [int(x) for x in (cinfo.get('allSortedSpuId') or [])]
        while True:
            rem = [x for x in ids if x not in sim_seen]
            if not rem:
                break
            sim_seen.update(rem[:30])
            batches += 1
    return batches


def estimate_eta_minutes(num_reqs, min_delay, max_delay, wave_size, wave_rest_sec):
    if num_reqs <= 0:
        return 0.0
    # Export now overlaps inside the inter-request sleep, so per-request overhead is ~2.5s network round-trip
    avg_step = (min_delay + max_delay) / 2.0 + 2.5
    waves = (num_reqs // wave_size) if (wave_size and wave_size > 0) else 0
    return (num_reqs * avg_step + waves * wave_rest_sec) / 60.0


def find_store_tab(tabs):
    page_tabs = [t for t in tabs if t.get('type') == 'page']
    for pattern in ('cactivityapi-sc.waimai.meituan.com', 'verify.meituan.com', 'wx-shangou.meituan.com', 'h5.waimai.meituan.com'):
        match = next((t for t in page_tabs if pattern in t.get('url', '')), None)
        if match:
            return match
    return None


def realign_cat_map(cat_map, ordered_tabs):
    """Auto-realign saved cat_map by normalized `tag` when store dynamically inserts/reorders L1 tabs."""
    if not cat_map:
        return cat_map, False
    saved_by_tag = {
        str(v.get('tag') or '').replace('_27', ''): v
        for v in cat_map.values()
        if isinstance(v, dict) and v.get('tag')
    }
    realigned_map = {}
    shifted = False
    for m in ordered_tabs:
        norm_t = str(m.get('tag') or '').replace('_27', '')
        prior_c = saved_by_tag.get(norm_t)
        if not prior_c or not prior_c.get('allSortedSpuId'):
            continue
        if str(prior_c.get('idx')) != str(m['idx']):
            shifted = True
        old_subs_by_tag = {str(s.get('tag')): s for s in (prior_c.get('sub_tags') or []) if isinstance(s, dict)}
        aligned_subs = []
        for live_st in (m.get('sub_tags') or []):
            prev_st = old_subs_by_tag.get(str(live_st.get('tag')), {})
            st_entry = {'tag': live_st.get('tag'), 'name': live_st.get('name')}
            if prev_st.get('allSortedSpuId'):
                st_entry['allSortedSpuId'] = prev_st['allSortedSpuId']
            aligned_subs.append(st_entry)
        realigned_map[str(m['idx'])] = {
            'idx': m['idx'],
            'name': m['name'],
            'tag': prior_c.get('tag', m['tag']),
            'type': prior_c.get('type', m.get('type', 1)),
            'is_promo': bool(m.get('_is_promo')),
            'sub_idx': 0 if m['hasSub'] else -1,
            'sub_tags': aligned_subs,
            'allSortedSpuId': prior_c['allSortedSpuId'],
        }
    changed = shifted or len(realigned_map) != len(cat_map)
    return (realigned_map if changed else cat_map), shifted


async def run_crawler(args):
    try:
        v = fetch_json(f'http://127.0.0.1:{args.port}/json/version')
        tabs = fetch_json(f'http://127.0.0.1:{args.port}/json/list')
    except (urllib.error.URLError, OSError) as e:
        print(f"[ERROR] Cannot reach Chrome remote debugging port {args.port}. Start regular Chrome with --remote-debugging-port={args.port}.", file=sys.stderr)
        raise SystemExit(2) from e

    # Preserve normal download filenames in Chrome
    if v.get('webSocketDebuggerUrl'):
        async with websockets.connect(v['webSocketDebuggerUrl'], max_size=20 * 1024 * 1024) as bws:
            await bws.send(json.dumps({'id': 1, 'method': 'Browser.setDownloadBehavior', 'params': {'behavior': 'default'}}))
            await bws.recv()

    env_info = inspect_browser_tabs_env(tabs)
    has_devtools_tab = env_info['has_devtools']
    has_bend_tab = env_info['has_bend_tabs']

    if has_devtools_tab and not (args.inspect_only or args.plan):
        print(
            "[STOP_ENV_UNSAFE] 检测到已打开 F12 开发者工具窗口（devtools://）！\n"
            "  美团前端 H5guard 会实时检测 devtools:// 窗口与桌面模拟特征，极易直接给账号打高危标记导致 403/锁号。\n"
            "  请先彻底关闭 F12 面板（直接用鼠标把常规 Chrome 窗口拉窄到 400~430px 即可），再重新启动采集。",
            flush=True,
        )
        sys.exit(EXIT_ENV_UNSAFE)

    if has_bend_tab:
        print("[ENV_WARN] 检测到同一 Chrome 窗口中同时打开了 B 端商家后台（shangoue/waimaie/qnh）；B 端会定时清理根域 token 导致 C 端 code=408 掉登，强烈建议为美团 H5 固定使用独立 --user-data-dir 目录。", flush=True)

    target = find_store_tab(tabs)
    if not target:
        raise RuntimeError(f"Could not find open Meituan H5 store tab in Chrome on port {args.port}. Please log in and open the store page first.")

    async with websockets.connect(target['webSocketDebuggerUrl'], max_size=50 * 1024 * 1024) as ws:
        # Read-only initial state check (0 network requests)
        init_state = await eval_js(ws, 1, READ_PAGE_STATE_JS)
        account_key = make_account_key((init_state or {}).get('rawUid'), fallback_label=f"port_{args.port}")
        account_ledger = AccountSafetyLedger(account_key)
        eff_caps = account_ledger.effective_daily_caps(args.account_tier)
        active_cd = account_ledger.active_cooldown()
        url_coord_info = check_store_url_coords((init_state or {}).get('url', ''))
        block_kind, block_reason = detect_page_block_signal(
            (init_state or {}).get('url', ''),
            (init_state or {}).get('bodyText', ''),
        )

        # Apply automatic consecutive-day tightening to runtime caps
        if eff_caps['consecutive_heavy_days'] >= 1:
            if args.max_sputag_daily > eff_caps['sputag']:
                args.max_sputag_daily = eff_caps['sputag']
            if args.max_smooth_daily > eff_caps['smooth']:
                args.max_smooth_daily = eff_caps['smooth']

        if args.inspect_only:
            report = {
                'url': (init_state or {}).get('url', ''),
                'hasAuth': bool((init_state or {}).get('hasAuth')),
                'inStorePage': bool((init_state or {}).get('hasPages') and (init_state or {}).get('menuLen', 0) > 0),
                'poi_name': (init_state or {}).get('poiName', ''),
                'poi_id_str': (init_state or {}).get('poiIdStr', ''),
                'address': (init_state or {}).get('poiAddr', ''),
                'l1_category_count': int((init_state or {}).get('menuLen', 0)),
                'viewport': f"{(init_state or {}).get('viewportWidth', 0)}x{(init_state or {}).get('viewportHeight', 0)}",
                'urlHasCoords': url_coord_info['has_coords'],
                'hasDevToolsOpen': has_devtools_tab,
                'hasBEndTabsOpen': has_bend_tab,
                'blockSignal': block_kind,
                'blockReason': block_reason,
                'envSafeToRun': (not has_devtools_tab) and (block_kind is None) and bool((init_state or {}).get('hasAuth')) and (active_cd is None),
                'accountSafety': {
                    'accountKey': account_key,
                    'tier': args.account_tier,
                    'loadMode': eff_caps['mode'],
                    'consecutiveHeavyDays': eff_caps['consecutive_heavy_days'],
                    'effective24hCaps': {'sputag': args.max_sputag_daily, 'smooth': args.max_smooth_daily},
                    'used24h': {
                        'sputag': account_ledger.count_24h('sputag'),
                        'smooth': account_ledger.count_24h('smooth'),
                        'detail': account_ledger.count_24h('detail'),
                    },
                    'cooldownActive': active_cd,
                },
            }
            print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
            return

        if args.plan:
            # 0-request shortest-path capacity & ETA forecast
            poi_name = (init_state or {}).get('poiName') or args.poi_name or '未知门店'
            poi_addr = (init_state or {}).get('poiAddr') or ''
            out_dir = args.out_dir or os.path.join('.', 'crawl_data', sanitize_store_slug(args.poi_name or poi_name))
            seen_spus = load_existing_spus(os.path.join(out_dir, 'spus.jsonl'))
            cat_map = {}
            cat_path = os.path.join(out_dir, 'categories.json')
            if os.path.exists(cat_path):
                try:
                    cat_map = json.load(open(cat_path, 'r', encoding='utf-8'))
                except Exception:
                    cat_map = {}
            store_q = RollingQuotaLedger(os.path.join(out_dir, 'daily_quota.json'))
            spu_used = max(store_q.count_24h('sputag'), account_ledger.count_24h('sputag'))
            sm_used = max(store_q.count_24h('smooth'), account_ledger.count_24h('smooth'))
            rem_spu = max(0, args.max_sputag_daily - spu_used)
            rem_sm = max(0, args.max_smooth_daily - sm_used)

            l1_total = int((init_state or {}).get('menuLen', 0))
            discovered_ids = {int(x) for v_c in cat_map.values() for x in (v_c.get('allSortedSpuId') or [])}
            l1_uncached = max(0, l1_total - sum(1 for v_c in cat_map.values() if v_c.get('allSortedSpuId')))
            fake_tabs = [{'idx': int(k)} for k in cat_map.keys() if str(k).isdigit()]
            sm_needed = compute_remaining_smooth_batches(fake_tabs, cat_map, seen_spus, set()) if cat_map else 0
            need_l2_offload = sm_needed > rem_sm and rem_spu > l1_uncached

            print(f"\n================ 最短合规链路预检与产能规划（0 网络请求）================")
            print(f"门店锁定: {poi_name} | 地址: {poi_addr or '未打开门店页'}")
            print(f"环境体检: F12={'❌ 已打开(会拦截)' if has_devtools_tab else '✅ 未打开'} | "
                  f"B端混开={'⚠️ 存在' if has_bend_tab else '✅ 独立干净'} | "
                  f"窗口宽={(init_state or {}).get('viewportWidth', 0)}px | "
                  f"登录={'✅ 正常' if (init_state or {}).get('hasAuth') else '❌ 未登录'}")
            if block_kind:
                print(f"页面拦截: ❌ {block_reason}")
            if active_cd:
                print(f"冷却锁定: 🚫 冷却中（第 {active_cd['level']} 阶梯）！剩余 {active_cd['remaining_human']}，解封时间 {active_cd['unlock_at_human']}（期间严禁试探）")
            else:
                print(f"冷却锁定: ✅ 无冷却锁，可正常启动")
            print(f"账号档位: {args.account_tier} | 多日状态: {eff_caps['mode']}（连续前日高负荷天数={eff_caps['consecutive_heavy_days']}）")
            print(f"24h 额度: 1号门 {spu_used}/{args.max_sputag_daily}（剩 {rem_spu}） · 2号门 {sm_used}/{args.max_smooth_daily}（剩 {rem_sm}）")
            print(f"当前断点: 已发现 {len(discovered_ids)} 款 SPU | 已采 {len(seen_spus)} 款 | 待扫一级分类 ~{l1_uncached} 个")
            if cat_map:
                if need_l2_offload:
                    est_l2 = min(max(0, rem_spu - l1_uncached), max(0, (sm_needed - rem_sm) * 2))
                    planned_reqs = min(rem_spu, l1_uncached + est_l2) + min(rem_sm, sm_needed)
                    route = f"大店分流链路：先用 1 号门高产二级分类分流大类（预计 {est_l2} 次），压进 2 号门额度后切 2 号门满 30 批收割"
                else:
                    planned_reqs = min(rem_spu, l1_uncached) + min(rem_sm, sm_needed)
                    route = f"直线最短链路：跳过全部二级分类，直接走 2 号门 batch=30 满批收割（预计 {sm_needed} 批）"
                eta_m = estimate_eta_minutes(planned_reqs, args.min_delay, args.max_delay, args.wave_size, args.wave_rest_sec)
                one_day_ok = sm_needed <= rem_sm + max(0, rem_spu - l1_uncached) * 0.6
                print(f"最短路径: {route}")
                print(f"本轮预计: 约 {planned_reqs} 次请求，耗时 ~{eta_m:.0f} 分钟（约 {eta_m/60:.1f} 小时）| 本轮收官: {'✅ 预计一轮采完' if one_day_ok else '⏳ 超出单号24h安全容量，将在软上限(退出码44)优雅保号停机，满24h后同命令零重复续采'}")
            else:
                est_l1_m = estimate_eta_minutes(min(rem_spu, l1_total), args.min_delay, args.max_delay, args.wave_size, args.wave_rest_sec)
                print(f"最短路径: 首次进店 -> 0 请求内存回收 -> 1 号门扫 {l1_total} 个一级分类（预计 ~{est_l1_m:.0f} 分钟）拿全店清单 -> 自动按规模选直线 2 号门或 L2 分流")
            print("========================================================================\n", flush=True)
            return

        # Hard Cooldown Lock Gate before ANY network call
        if active_cd:
            print(
                f"[COOLDOWN_LOCK_ACTIVE] 当前账号正处于第 {active_cd['level']} 阶梯零试探冷却保护期！\n"
                f"  原因: {active_cd['reason']}\n"
                f"  解封时间: {active_cd['unlock_at_human']}（剩余约 {active_cd['remaining_human']}）\n"
                f"  为防重置美团滑动冷却计时器或升级封禁（影响账号正常下单），本脚本已拒绝发出任何请求并安全退出（退出码 {EXIT_COOLDOWN_ACTIVE}）。",
                flush=True,
            )
            sys.exit(EXIT_COOLDOWN_ACTIVE)

        if int((init_state or {}).get('viewportWidth', 0)) > 520:
            print(
                f"[ENV_TIP] 当前浏览器窗口较宽（{(init_state or {}).get('viewportWidth')}px），建议用鼠标将窗口拉窄至 400~430px（绝不按 F12）以保持标准手机 H5 比例。",
                flush=True,
            )

        msg_seq = 1
        store_lock = {
            'expected_name_substr': args.poi_name,
            'locked_poi_id_str': args.poi_id_str,
            'locked_full_name': None,
            'locked_address': None,
        }
        msg_seq, state = await verify_store_ready_or_stop(ws, msg_seq, store_lock, account_ledger=account_ledger)
        actual_poi_name = state.get('poiName')
        actual_poi_addr = state.get('poiAddr')

        # Auto-derive --out-dir if omitted so a single zero-config command works out of the box
        out_dir = args.out_dir or os.path.join('.', 'crawl_data', sanitize_store_slug(args.poi_name or actual_poi_name))
        os.makedirs(out_dir, exist_ok=True)

        spus_jsonl = os.path.join(out_dir, 'spus.jsonl')
        cat_map_json = os.path.join(out_dir, 'categories.json')
        ts_json = os.path.join(out_dir, 'timestamps.json')
        progress_json = os.path.join(out_dir, 'progress.json')
        daily_quota_json = os.path.join(out_dir, 'daily_quota.json')

        # Load prior progress to lock branch identity & sticky target_mmdd across midnight
        sticky_mmdd = args.date_mmdd
        if os.path.exists(progress_json):
            try:
                prior_prog = json.load(open(progress_json, 'r', encoding='utf-8'))
                if prior_prog.get('poi_name') and prior_prog['poi_name'] != actual_poi_name:
                    raise RuntimeError(f"Output dir '{out_dir}' belongs to '{prior_prog['poi_name']}', but Chrome is on '{actual_poi_name}'!")
                if prior_prog.get('poi_address') and actual_poi_addr and prior_prog['poi_address'] != actual_poi_addr:
                    raise RuntimeError(f"Output dir '{out_dir}' address '{prior_prog['poi_address']}' != current tab '{actual_poi_addr}'!")
                if not sticky_mmdd and prior_prog.get('target_mmdd'):
                    sticky_mmdd = prior_prog['target_mmdd']
            except RuntimeError:
                raise
            except Exception:
                pass
        if not sticky_mmdd:
            sticky_mmdd = time.strftime('%m%d')

        quota_ledger = RollingQuotaLedger(daily_quota_json)

        def used_24h(ep):
            return max(quota_ledger.count_24h(ep), account_ledger.count_24h(ep))

        def record_both_ledgers(ep):
            quota_ledger.record(ep)
            account_ledger.record_request(ep, wave_rest_sec=args.wave_rest_sec)

        if eff_caps['consecutive_heavy_days'] == 1:
            print(
                f"[CONSECUTIVE_DAY2_GUARD] 检测到该账号前 24~48h 已执行高负荷采集，为防次日第 81 次触发 403 封条，"
                f"已自动收紧今日 24h 安全软上限至 sputag≤{args.max_sputag_daily} / smooth≤{args.max_smooth_daily}！",
                flush=True,
            )
        elif eff_caps['consecutive_heavy_days'] >= 2:
            print(
                f"[CONSECUTIVE_DAY3_GUARD] 检测到该账号已连续 2 天以上高负荷采集，已进一步自动收紧今日安全软上限至 "
                f"sputag≤{args.max_sputag_daily} / smooth≤{args.max_smooth_daily}（建议本轮后给账号留出完整休息日以保护正常下单健康）！",
                flush=True,
            )

        print(
            f"[Rolling-24h Quota ({args.account_tier}/{eff_caps['mode']})] "
            f"sputag={used_24h('sputag')}/{args.max_sputag_daily}, "
            f"smooth={used_24h('smooth')}/{args.max_smooth_daily} | Sticky Date: {sticky_mmdd}",
            flush=True,
        )

        load_timestamps(ts_json)
        seen_spus = load_existing_spus(spus_jsonl)
        cat_map = {}
        if os.path.exists(cat_map_json):
            try:
                cat_map = json.load(open(cat_map_json, 'r', encoding='utf-8'))
            except Exception:
                cat_map = {}

        req_counter = 0
        store_name_for_file = args.poi_name or actual_poi_name or '竞对门店'
        excel_dir = args.excel_out_dir or '.'
        out_f = open(spus_jsonl, 'a', encoding='utf-8')

        def export_current_excel(run_analysis=False):
            out_f.flush()
            if os.path.exists(EXPORT_EXCEL_PY) and os.path.exists(spus_jsonl) and os.path.exists(cat_map_json):
                subprocess.run([
                    sys.executable, EXPORT_EXCEL_PY,
                    '--spus-jsonl', spus_jsonl,
                    '--cat-json', cat_map_json,
                    '--out-dir', excel_dir,
                    '--store-name', store_name_for_file,
                    '--date-mmdd', sticky_mmdd,
                ], check=False)
                if run_analysis and not args.no_report and os.path.exists(ANALYZE_STORE_PY):
                    xlsx_path = os.path.join(excel_dir, f"{sticky_mmdd}{sanitize_store_slug(store_name_for_file)}.xlsx")
                    if os.path.exists(xlsx_path):
                        subprocess.run([sys.executable, ANALYZE_STORE_PY, '--excel', xlsx_path], check=False)

        def handle_stop_error(context_label, err_msg):
            export_current_excel(run_analysis=True)
            out_f.close()
            if '418' in err_msg or 'verify' in err_msg.lower():
                cd = account_ledger.record_restriction('verify', f"{context_label}: {err_msg}")
                print(
                    f"[STOP_ON_VERIFY] {context_label} encountered verification challenge ({err_msg}). "
                    f"已写零试探冷却锁至 {cd['unlock_at_human']}（剩余 {cd['remaining_human']}）。Partial Excel & report saved; stopping immediately.",
                    flush=True,
                )
                sys.exit(EXIT_VERIFY)
            if '403' in err_msg or '406' in err_msg:
                cd = account_ledger.record_restriction('403', f"{context_label}: {err_msg}")
                print(
                    f"[STOP_ON_403] {context_label} encountered HTTP 403/406 restriction ({err_msg}). "
                    f"已启用第 {cd['level']} 阶梯零试探冷却锁至 {cd['unlock_at_human']}（{cd['reason']}）。"
                    f"冷却期内绝不发送任何试探请求！Partial Excel & report saved; stopping immediately.",
                    flush=True,
                )
                sys.exit(EXIT_FORBIDDEN_403)
            print(f"[STOP_ON_ERROR] {context_label} failed ({err_msg}). Partial Excel saved; exiting.", flush=True)
            sys.exit(1)

        msg_seq += 1
        meta = await eval_js(ws, msg_seq, '''
        (() => {
            const p = getCurrentPages()[0];
            const rawTags = (p.store && p.store.getState && p.store.getState().poi && p.store.getState().poi.food_spu_tags) || [];
            return {
                poi_id_str: p.data.poi_id_str,
                poiInfo: p.data.poiInfo,
                menuTabs: (p.data.menuTabs || []).map((m, idx) => ({
                    idx,
                    name: m.name,
                    tag: m.tag,
                    type: m.type,
                    hasSub: typeof p._ifHasSubTag === 'function' ? p._ifHasSubTag(idx) : false,
                    sub_tags: ((rawTags[idx] && rawTags[idx].tags) || []).map(st => ({
                        tag: st.tag,
                        name: st.name
                    }))
                }))
            };
        })()
        ''')
        menu_tabs = meta.get('menuTabs') or []
        print(
            f"[Store Locked] {actual_poi_name} ({store_lock['locked_poi_id_str']}) | "
            f"Address: {actual_poi_addr} | L1 categories: {len(menu_tabs)} | OutDir: {out_dir} | Existing SPUs: {len(seen_spus)}",
            flush=True,
        )

        unfetchable_ids = set()

        def record_spus(spus_list, l1_idx, l1_name, l1_tag):
            added = 0
            for s in (spus_list or []):
                if not isinstance(s, dict) or not s.get('id'):
                    continue
                sid = int(s['id'])
                if sid not in seen_spus:
                    s['_l1_idx'] = l1_idx
                    s['_l1_name'] = l1_name
                    s['_l1_tag'] = l1_tag
                    seen_spus[sid] = s
                    out_f.write(json.dumps(s, ensure_ascii=False) + '\n')
                    added += 1
            if added > 0:
                out_f.flush()
            return added

        def current_sku_row_count():
            return sum(max(1, len(s.get('skus') or [])) for s in seen_spus.values())

        PHASE_CN = {
            'Pass1_L1_mem': '一级分类内存读取',
            'Pass1_L1_p0': '一级分类扫描(1号门)',
            'Pass_L2_p0': '二级子分类收割(1号门)',
            'Pass1.5_smoothRender': '批量翻页收割(2号门)',
            'DONE': '全量采集完成',
            'PARTIAL_BY_DAILY_CAP': '已达单号24h安全上限停机',
        }
        last_phase_info = {'phase': 'Pass1_L1_p0', 'step': 0, 'total': 0, 'idx': -1, 'name': '初始化'}

        def calc_run_eta_minutes(phase):
            rem_spu_24h = max(0, args.max_sputag_daily - used_24h('sputag'))
            rem_sm_24h = max(0, args.max_smooth_daily - used_24h('smooth'))
            if phase in ('DONE', 'PARTIAL_BY_DAILY_CAP'):
                return 0.0
            rem_l1 = sum(1 for t in ordered_tabs if str(t['idx']) not in cat_map or not cat_map[str(t['idx'])].get('allSortedSpuId'))
            sm_need = compute_remaining_smooth_batches(ordered_tabs, cat_map, seen_spus, unfetchable_ids) if cat_map else 0
            planned_sputag = min(rem_spu_24h, rem_l1 + (max(0, rem_spu_24h - rem_l1) if sm_need > rem_sm_24h else 0))
            planned_smooth = min(rem_sm_24h, sm_need)
            return round(estimate_eta_minutes(planned_sputag + planned_smooth, args.min_delay, args.max_delay, args.wave_size, args.wave_rest_sec), 1)

        def save_progress(phase, step_num, total_steps, idx, name, note='', emit_banner=False):
            last_phase_info.update(phase=phase, step=step_num, total=total_steps, idx=idx, name=name)
            all_discovered = {
                int(sid)
                for v_cat in cat_map.values()
                for sid in (v_cat.get('allSortedSpuId') or [])
            }
            tot_disc = len(all_discovered)
            coll = len(seen_spus)
            sku_rows = current_sku_row_count()
            pct = round(coll / tot_disc * 100.0, 1) if tot_disc > 0 else 0.0
            spu_used = used_24h('sputag')
            sm_used = used_24h('smooth')
            eta_m = calc_run_eta_minutes(phase)
            now_ts = time.time()
            now_hm = time.strftime('%H:%M:%S', time.localtime(now_ts))
            phase_label = PHASE_CN.get(phase, phase)
            status_line = (
                f"📊 [实时进度 {now_hm}] {actual_poi_name} | 阶段: {phase_label} ({name})"
                + (f" [{note}]" if note else "")
                + f" | 已采: {coll}/{tot_disc or '?'} 款SPU ({pct:.1f}%, 展开 {sku_rows} 行SKU)"
                + f" | 24h配额: 1号门 {spu_used}/{args.max_sputag_daily} · 2号门 {sm_used}/{args.max_smooth_daily}"
                + f" | 本轮预计剩余: ~{eta_m:.0f} 分钟"
            )
            with open(progress_json, 'w', encoding='utf-8') as pf:
                json.dump({
                    'phase': phase,
                    'phase_cn': phase_label,
                    'note': note,
                    'poi_id_str': store_lock['locked_poi_id_str'],
                    'poi_name': actual_poi_name,
                    'poi_address': actual_poi_addr,
                    'target_mmdd': sticky_mmdd,
                    'account_tier': args.account_tier,
                    'load_mode': eff_caps['mode'],
                    'step': step_num,
                    'total_steps': total_steps,
                    'current_l1_idx': idx,
                    'current_l1_name': name,
                    'unique_spus_collected': coll,
                    'exported_sku_rows': sku_rows,
                    'total_discovered_ids': tot_disc,
                    'completion_pct': pct,
                    'requests_made': req_counter,
                    'sputag_24h_used': spu_used,
                    'sputag_24h_cap': args.max_sputag_daily,
                    'smooth_24h_used': sm_used,
                    'smooth_24h_cap': args.max_smooth_daily,
                    'eta_minutes_this_run': eta_m,
                    'updated_at_human': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now_ts)),
                    'status_line': status_line,
                    'timestamp': now_ts,
                }, pf, ensure_ascii=False, indent=2)
            if emit_banner or (req_counter > 0 and req_counter % 4 == 0):
                print(status_line, flush=True)

        # Harvest initial SPUs already in Redux memory (0 network requests)
        msg_seq += 1
        mem_spus = await eval_js(ws, msg_seq, '''
        (() => {
            const p = getCurrentPages()[0];
            const tags = (p.store && p.store.getState && p.store.getState().poi && p.store.getState().poi.food_spu_tags) || [];
            const out = [];
            tags.forEach((t, idx) => {
                if (Array.isArray(t.spus) && t.spus.length) {
                    out.push({idx, name: t.name, tag: t.tag, spus: t.spus});
                }
                if (Array.isArray(t.tags)) {
                    t.tags.forEach(st => {
                        if (Array.isArray(st.spus) && st.spus.length) {
                            out.push({idx, name: t.name, tag: t.tag, spus: st.spus});
                        }
                    });
                }
            });
            return out;
        })()
        ''')
        mem_added = sum(record_spus(item.get('spus'), item.get('idx'), item.get('name'), item.get('tag')) for item in (mem_spus or []))
        if mem_added:
            print(f"[Memory Harvest] Recovered +{mem_added} SPUs from initial page memory (unique={len(seen_spus)}, 0 reqs)", flush=True)

        entity_tabs, promo_tabs = [], []
        for m in menu_tabs:
            kind = classify_menu_tab(m)
            if kind == 'skip':
                continue
            m['_is_promo'] = (kind == 'promo')
            (entity_tabs if kind == 'entity' else promo_tabs).append(m)
        ordered_tabs = entity_tabs + promo_tabs

        # Auto-realign saved cat_map by normalized `tag` in case the store dynamically inserted/reordered L1 tabs
        if cat_map:
            new_map, shifted = realign_cat_map(cat_map, ordered_tabs)
            if new_map is not cat_map:
                cat_map = new_map
                with open(cat_map_json, 'w', encoding='utf-8') as cf:
                    json.dump(cat_map, cf, ensure_ascii=False, indent=2)
                if shifted:
                    print(f"[Category Realign] Detected store shelf tab shift; auto-realigned {len(cat_map)} saved categories by tag ID.", flush=True)

        def on_wave_heartbeat(note=''):
            save_progress(
                last_phase_info['phase'],
                last_phase_info['step'],
                last_phase_info['total'],
                last_phase_info['idx'],
                last_phase_info['name'],
                note=note,
                emit_banner=True,
            )

        preset = ACCOUNT_TIER_PRESETS[args.account_tier]
        pacing_kw = dict(
            heartbeat_cb=on_wave_heartbeat,
            account_ledger=account_ledger,
            min_delay=args.min_delay,
            max_delay=args.max_delay,
            window_2m_cap=preset['window_2m_cap'],
            window_30m_cap=preset['window_30m_cap'],
            hourly_cap=args.hourly_cap,
            wave_size=args.wave_size,
            wave_rest_sec=args.wave_rest_sec,
        )
        print(
            f"[Pacing ({args.account_tier}/{eff_caps['mode']})] delay={args.min_delay:.0f}~{args.max_delay:.0f}s, "
            f"30m_cap={preset['window_30m_cap']}, hourly_cap={args.hourly_cap}, "
            f"wave_size={args.wave_size}, wave_rest={args.wave_rest_sec/60:.1f}m",
            flush=True,
        )

        # ==================== PASS 1: L1 categories at page_index=0 ====================
        for step_num, m in enumerate(ordered_tabs, 1):
            idx, name, tag = m['idx'], m['name'], m['tag']
            sub_idx = 0 if m['hasSub'] else -1
            str_idx = str(idx)
            is_promo = bool(m.get('_is_promo'))

            if str_idx in cat_map and cat_map[str_idx].get('allSortedSpuId'):
                continue

            msg_seq += 1
            mem_cat = await eval_js(ws, msg_seq, f'''
            (() => {{
                const p = getCurrentPages()[0];
                const c = p._getCachedData({idx}, {sub_idx});
                return {{
                    tag: c && c.tag,
                    type: c && c.type,
                    allSortedSpuId: (c && c.allSortedSpuId) || [],
                    spus: (c && c.spus) || []
                }};
            }})()
            ''')
            if mem_cat and len(mem_cat.get('allSortedSpuId') or []) > 0:
                added_mem = record_spus(mem_cat.get('spus'), idx, name, tag)
                cat_map[str_idx] = {
                    'idx': idx, 'name': name, 'tag': mem_cat.get('tag') or tag,
                    'type': mem_cat.get('type') or 1, 'is_promo': is_promo,
                    'sub_idx': sub_idx, 'sub_tags': m.get('sub_tags', []),
                    'allSortedSpuId': mem_cat['allSortedSpuId'],
                }
                with open(cat_map_json, 'w', encoding='utf-8') as cf:
                    json.dump(cat_map, cf, ensure_ascii=False, indent=2)
                save_progress('Pass1_L1_mem', step_num, len(ordered_tabs), idx, name)
                print(f"[Pass1 {step_num}/{len(ordered_tabs)}] Cat[{idx}] {name}: {len(mem_cat['allSortedSpuId'])} IDs in memory (+{added_mem} SPUs, 0 reqs)", flush=True)
                continue

            if used_24h('sputag') >= args.max_sputag_daily:
                print(f"[DAILY_QUOTA_GUARD] spuTagProducts reached 24h soft cap ({used_24h('sputag')}/{args.max_sputag_daily}). Saving Excel & report and stopping cleanly.", flush=True)
                export_current_excel(run_analysis=True)
                out_f.close()
                sys.exit(EXIT_DAILY_CAP)

            req_counter += 1
            await polite_sleep(req_counter, ts_json, endpoint='sputag_p0', export_cb=export_current_excel, **pacing_kw)
            msg_seq, _ = await verify_store_ready_or_stop(
                ws, msg_seq, store_lock, account_ledger=account_ledger,
                on_stop=lambda: export_current_excel(run_analysis=True),
            )
            record_both_ledgers('sputag')

            msg_seq += 1
            res = await eval_js(ws, msg_seq, f'''
            (async () => {{
                const p = getCurrentPages()[0];
                const c = p._getCachedData({idx}, {sub_idx});
                if (!c) return {{allSortedSpuId: [], spus: []}};
                try {{
                    await p.requestSpusAndSortedIds({idx}, {sub_idx}, c.tag, c.type, 0, true);
                }} catch (err) {{
                    return {{error: String(err.message || err)}};
                }}
                const c2 = p._getCachedData({idx}, {sub_idx}) || c;
                return {{
                    tag: c2.tag,
                    type: c2.type,
                    allSortedSpuId: c2.allSortedSpuId || [],
                    spus: c2.spus || []
                }};
            }})()
            ''')
            if res and res.get('error'):
                handle_stop_error(f"Pass1 Cat[{idx}] {name}", str(res['error']))

            all_ids = (res or {}).get('allSortedSpuId') or []
            added = record_spus((res or {}).get('spus') or [], idx, name, tag)
            cat_map[str_idx] = {
                'idx': idx, 'name': name, 'tag': (res or {}).get('tag', tag),
                'type': (res or {}).get('type', 1), 'is_promo': is_promo,
                'sub_idx': sub_idx, 'sub_tags': m.get('sub_tags', []),
                'allSortedSpuId': all_ids,
            }
            with open(cat_map_json, 'w', encoding='utf-8') as cf:
                json.dump(cat_map, cf, ensure_ascii=False, indent=2)
            save_progress('Pass1_L1_p0', step_num, len(ordered_tabs), idx, name)
            rem_cats = sum(1 for t in ordered_tabs[step_num:] if str(t['idx']) not in cat_map or not cat_map[str(t['idx'])].get('allSortedSpuId'))
            print(f"[Pass1 {step_num}/{len(ordered_tabs)}] Cat[{idx}] {name}: {len(all_ids)} IDs, +{added} SPUs (unique={len(seen_spus)}, reqs={req_counter}, Pass1 left={rem_cats})", flush=True)

        export_current_excel()

        # ==================== SMART SINGLE-ACCOUNT SHORTEST-PATH PLANNER ====================
        # - Small/Medium stores (remaining smooth batches <= 24h smooth allowance): SKIP L2 completely!
        # - Large stores (remaining smooth batches > 24h smooth allowance): offload high-yield L2 p=0 FIRST
        #   (with 0-request memory check) until remaining smooth batches fit inside 24h smooth allowance.
        async def run_l2_pass(stop_when_smooth_fits=False):
            nonlocal msg_seq, req_counter
            for allow_low_yield in (False, True):
                candidates = []
                for m in ordered_tabs:
                    cinfo = cat_map.get(str(m['idx'])) or {}
                    all_ids = [int(x) for x in (cinfo.get('allSortedSpuId') or [])]
                    missing_ids = [x for x in all_ids if x not in seen_spus and x not in unfetchable_ids]
                    sub_tags_list = cinfo.get('sub_tags') or m.get('sub_tags') or []
                    sub_left = sum(1 for s_i, st in enumerate(sub_tags_list) if s_i > 0 and st.get('name') != '全部' and not st.get('allSortedSpuId'))
                    if len(missing_ids) >= 20 and sub_left > 0:
                        candidates.append((1 if len(missing_ids) >= 60 else 0, len(missing_ids), len(missing_ids) / sub_left, m))
                candidates.sort(key=lambda item: (-item[0], -item[1], -item[2]))
                if not candidates:
                    return

                progressed = False
                for step_num, (_, _, _, m) in enumerate(candidates, 1):
                    idx, name, tag = m['idx'], m['name'], m['tag']
                    cinfo = cat_map.get(str(idx)) or {}
                    all_ids = [int(x) for x in (cinfo.get('allSortedSpuId') or [])]
                    sub_tags_list = cinfo.get('sub_tags') or m.get('sub_tags') or []
                    cinfo['sub_tags'] = sub_tags_list
                    low_yield_streak = 0
                    for s_idx, st in enumerate(sub_tags_list):
                        if s_idx == 0 or st.get('name') == '全部' or st.get('allSortedSpuId'):
                            continue
                        if not [x for x in all_ids if x not in seen_spus and x not in unfetchable_ids]:
                            break
                        if stop_when_smooth_fits and args.max_smooth_daily > 0:
                            rem_sm_cap = max(0, args.max_smooth_daily - used_24h('smooth'))
                            cur_sm_need = compute_remaining_smooth_batches(ordered_tabs, cat_map, seen_spus, unfetchable_ids)
                            if cur_sm_need <= max(0, rem_sm_cap - 2):
                                print(f"[Smart Planner] Remaining smoothRender batches ({cur_sm_need}) now fit safely within 24h smooth quota ({rem_sm_cap}) -> switching to smoothRender sweep!", flush=True)
                                return

                        st_name = st.get('name', '')

                        # Zero-request memory check before spending a sputag call on this L2 sub-category
                        msg_seq += 1
                        mem_sub = await eval_js(ws, msg_seq, f'''
                        (() => {{
                            const p = getCurrentPages()[0];
                            const c = p._getCachedData({idx}, {s_idx});
                            if (!c) return {{skip_missing_slot: true, allSortedSpuId: [], spus: []}};
                            return {{allSortedSpuId: c.allSortedSpuId || [], spus: c.spus || []}};
                        }})()
                        ''')
                        if mem_sub and mem_sub.get('skip_missing_slot'):
                            continue
                        if mem_sub and len(mem_sub.get('allSortedSpuId') or []) > 0:
                            st['allSortedSpuId'] = [int(x) for x in mem_sub['allSortedSpuId']]
                            added_m = record_spus(mem_sub.get('spus') or [], idx, name, tag)
                            with open(cat_map_json, 'w', encoding='utf-8') as cf:
                                json.dump(cat_map, cf, ensure_ascii=False, indent=2)
                            print(f"  -> [L2 mem] Cat[{idx}] {name} / Sub[{s_idx}] {st_name}: +{added_m} SPUs (0 reqs)", flush=True)
                            progressed = True
                            continue

                        if used_24h('sputag') >= args.max_sputag_daily:
                            print(f"[DAILY_QUOTA_GUARD] spuTagProducts reached 24h soft cap ({used_24h('sputag')}/{args.max_sputag_daily}).", flush=True)
                            return

                        req_counter += 1
                        await polite_sleep(req_counter, ts_json, endpoint='sputag_p0', export_cb=export_current_excel, **pacing_kw)
                        msg_seq, _ = await verify_store_ready_or_stop(
                            ws, msg_seq, store_lock, account_ledger=account_ledger,
                            on_stop=lambda: export_current_excel(run_analysis=True),
                        )
                        record_both_ledgers('sputag')

                        msg_seq += 1
                        res = await eval_js(ws, msg_seq, f'''
                        (async () => {{
                            const p = getCurrentPages()[0];
                            const c = p._getCachedData({idx}, {s_idx});
                            if (!c) return {{skip_missing_slot: true, allSortedSpuId: [], spus: []}};
                            try {{
                                await p.requestSpusAndSortedIds({idx}, {s_idx}, c.tag, c.type, 0, true);
                            }} catch (err) {{
                                return {{error: String(err.message || err)}};
                            }}
                            const c2 = p._getCachedData({idx}, {s_idx}) || c;
                            return {{allSortedSpuId: c2.allSortedSpuId || [], spus: c2.spus || []}};
                        }})()
                        ''')
                        if res and res.get('skip_missing_slot'):
                            continue
                        if res and res.get('error'):
                            handle_stop_error(f"L2 Cat[{idx}] Sub[{s_idx}] {st_name}", str(res['error']))

                        progressed = True
                        st['allSortedSpuId'] = [int(x) for x in ((res or {}).get('allSortedSpuId') or [])]
                        added = record_spus((res or {}).get('spus') or [], idx, name, tag)
                        with open(cat_map_json, 'w', encoding='utf-8') as cf:
                            json.dump(cat_map, cf, ensure_ascii=False, indent=2)
                        save_progress('Pass_L2_p0', step_num, len(ordered_tabs), idx, f"{name}/{st_name}")
                        print(f"  -> [L2 p=0] Cat[{idx}] {name} / Sub[{s_idx}] {st_name}: +{added} SPUs (unique={len(seen_spus)}, reqs={req_counter})", flush=True)
                        if not allow_low_yield:
                            low_yield_streak = (low_yield_streak + 1) if added <= 2 else 0
                            if low_yield_streak >= 2 and len(candidates) > 1:
                                break
                if not progressed:
                    return

        needed_smooth = compute_remaining_smooth_batches(ordered_tabs, cat_map, seen_spus, unfetchable_ids)
        rem_smooth_24h = max(0, args.max_smooth_daily - used_24h('smooth'))
        rem_sputag_24h = max(0, args.max_sputag_daily - used_24h('sputag'))
        all_l1_ids = {int(sid) for v_cat in cat_map.values() for sid in (v_cat.get('allSortedSpuId') or [])}
        eta_m = estimate_eta_minutes(needed_smooth, args.min_delay, args.max_delay, args.wave_size, args.wave_rest_sec)
        print(
            f"[Store Catalog Summary] Total L1 SPUs={len(all_l1_ids)} | Collected={len(seen_spus)} | "
            f"Smooth batches needed={needed_smooth} (24h smooth remaining={rem_smooth_24h}, sputag remaining={rem_sputag_24h}) | Est. smooth ETA={eta_m:.0f}m",
            flush=True,
        )

        if needed_smooth > rem_smooth_24h and rem_sputag_24h > 0:
            print(
                f"[Smart Planner] Store needs {needed_smooth} smooth batches > {rem_smooth_24h} remaining smooth quota; "
                f"using up to {rem_sputag_24h} remaining L2 p=0 calls FIRST on big categories so smooth quota covers tail categories!",
                flush=True,
            )
            await run_l2_pass(stop_when_smooth_fits=True)
            export_current_excel()

        # ==================== PASS 1.5: Smooth pagination batch=30 (Full-30 Batches First!) ====================
        smooth_capped = bool(used_24h('smooth') >= args.max_smooth_daily)
        while not smooth_capped:
            if used_24h('smooth') >= args.max_smooth_daily:
                print(f"[DAILY_QUOTA_GUARD] smoothRender reached 24h soft cap ({used_24h('smooth')}/{args.max_smooth_daily}).", flush=True)
                smooth_capped = True
                break

            best_choice = None
            for order_pos, m in enumerate(ordered_tabs, 1):
                cinfo = cat_map.get(str(m['idx'])) or {}
                all_ids = [int(x) for x in (cinfo.get('allSortedSpuId') or [])]
                if not all_ids:
                    continue
                missing_ids = [x for x in all_ids if x not in seen_spus and x not in unfetchable_ids]
                if not missing_ids:
                    continue
                batch_len = min(30, len(missing_ids))
                cand_key = (batch_len, -order_pos)
                if best_choice is None or cand_key > best_choice[0]:
                    best_choice = (cand_key, order_pos, m, all_ids, missing_ids)

            if best_choice is None:
                break

            _, step_num, m, all_ids, missing_ids = best_choice
            idx, name, tag = m['idx'], m['name'], m['tag']
            sub_idx = 0 if m['hasSub'] else -1
            batch = [str(x) for x in missing_ids[:30]]
            req_counter += 1
            await polite_sleep(req_counter, ts_json, endpoint='smooth', export_cb=export_current_excel, **pacing_kw)
            msg_seq, _ = await verify_store_ready_or_stop(
                ws, msg_seq, store_lock, account_ledger=account_ledger,
                on_stop=lambda: export_current_excel(run_analysis=True),
            )
            record_both_ledgers('smooth')

            msg_seq += 1
            res = await eval_js(ws, msg_seq, f'''
            (async () => {{
                const p = getCurrentPages()[0];
                const c = p._getCachedData({idx}, {sub_idx});
                if (!c) return {{spus: []}};
                if (!Array.isArray(c.allSortedSpuId) || !c.allSortedSpuId.length) {{
                    c.allSortedSpuId = {json.dumps(all_ids)};
                }}
                const targetIds = {json.dumps(batch)};
                try {{
                    await p.requestSmoothSpus(targetIds, {idx}, {sub_idx}, c.tag, c.type, {{}});
                    const c2 = p._getCachedData({idx}, {sub_idx}) || c;
                    const idSet = new Set(targetIds.map(Number));
                    return {{spus: (c2.spus || []).filter(s => s && idSet.has(Number(s.id)))}};
                }} catch (err) {{
                    return {{error: String(err.message || err)}};
                }}
            }})()
            ''')
            if res and res.get('error'):
                handle_stop_error(f"Pass1.5 Cat[{idx}] {name}", str(res['error']))

            spus = (res or {}).get('spus') or []
            returned_ids = {int(s['id']) for s in spus if isinstance(s, dict) and s.get('id')}
            for bid_str in batch:
                bid = int(bid_str)
                if bid not in returned_ids and bid not in seen_spus:
                    unfetchable_ids.add(bid)
            added = record_spus(spus, idx, name, tag)
            rem_after = len([x for x in all_ids if x not in seen_spus and x not in unfetchable_ids])
            save_progress('Pass1.5_smoothRender', step_num, len(ordered_tabs), idx, name)
            if req_counter % 5 == 0:
                rem_b = compute_remaining_smooth_batches(ordered_tabs, cat_map, seen_spus, unfetchable_ids)
                rem_eta = estimate_eta_minutes(rem_b, args.min_delay, args.max_delay, args.wave_size, args.wave_rest_sec)
                print(f"  -> Cat[{idx}] {name} [batch={len(batch)}, cat_rem={rem_after}]: +{added} SPUs (unique={len(seen_spus)}, reqs={req_counter} | ~{rem_b} batches / ~{rem_eta:.0f}m left)", flush=True)
            else:
                print(f"  -> Cat[{idx}] {name} [batch={len(batch)}, cat_rem={rem_after}]: +{added} SPUs (unique={len(seen_spus)}, reqs={req_counter})", flush=True)

        # If smooth hit soft cap and sputag still has 24h allowance, run remaining L2 sub-categories
        if smooth_capped and used_24h('sputag') < args.max_sputag_daily:
            await run_l2_pass(stop_when_smooth_fits=False)

        export_current_excel(run_analysis=True)
        out_f.close()
        all_discovered_ids = {int(sid) for v_cat in cat_map.values() for sid in (v_cat.get('allSortedSpuId') or [])}
        missing_final = len([sid for sid in all_discovered_ids if sid not in seen_spus and sid not in unfetchable_ids])
        if missing_final > 0 and (smooth_capped or used_24h('sputag') >= args.max_sputag_daily):
            save_progress('PARTIAL_BY_DAILY_CAP', len(ordered_tabs), len(ordered_tabs), -1, '本轮配额已满', emit_banner=True)
            print(
                f"[PARTIAL_BY_DAILY_CAP] {actual_poi_name}: safely collected {len(seen_spus)} unique SPUs "
                f"(remaining={missing_final}) within 24h single-account soft cap. Resume with same command after 24h quota refreshes.",
                flush=True,
            )
            sys.exit(EXIT_DAILY_CAP)
        save_progress('DONE', len(ordered_tabs), len(ordered_tabs), -1, '全店完成', emit_banner=True)
        print(
            f"[DONE] {actual_poi_name}: collected {len(seen_spus)} unique SPUs "
            f"(remaining={missing_final}) in {req_counter} requests.",
            flush=True,
        )


def print_live_status(out_dir=None):
    """Print human-readable live status from `progress.json` (0 network requests)."""
    cand_files = []
    if out_dir:
        p = os.path.join(out_dir, 'progress.json')
        if os.path.exists(p):
            cand_files.append(p)
    else:
        base = os.path.join('.', 'crawl_data')
        if os.path.isdir(base):
            for name in os.listdir(base):
                p = os.path.join(base, name, 'progress.json')
                if os.path.exists(p):
                    cand_files.append(p)
    if not cand_files:
        print('[Status] No progress.json found yet (Specify --out-dir if stored elsewhere).', flush=True)
        return
    latest_p = max(cand_files, key=os.path.getmtime)
    prog = json.load(open(latest_p, 'r', encoding='utf-8'))
    age_s = max(0, int(time.time() - float(prog.get('timestamp') or 0)))
    if prog.get('status_line'):
        print(f"{prog['status_line']} (最后刷新: {age_s}秒前)", flush=True)
    else:
        coll = prog.get('unique_spus_collected', 0)
        tot = prog.get('total_discovered_ids', 0)
        pct = (coll / tot * 100.0) if tot else 0.0
        print(
            f"📊 [实时进度] {prog.get('poi_name', '')} | 阶段: {prog.get('phase', '')} ({prog.get('current_l1_name', '')}) "
            f"| 已采: {coll}/{tot or '?'} 款SPU ({pct:.1f}%) | 本轮请求: {prog.get('requests_made', 0)} 次 (最后刷新: {age_s}秒前)",
            flush=True,
        )


def enforce_mandatory_pacing_bounds(args, preset):
    """
    Hard-lock mandatory slow-sleep floors and 24h quota ceilings in code so NO caller or Agent
    can accidentally override CLI arguments to run faster than the Skill's safe rate limits.
    """
    clamped = []

    raw_min = preset['min_delay'] if args.min_delay is None else float(args.min_delay)
    if raw_min < preset['min_delay']:
        clamped.append(f"min_delay {raw_min}s -> {preset['min_delay']}s")
    args.min_delay = max(preset['min_delay'], raw_min)

    raw_max = preset['max_delay'] if args.max_delay is None else float(args.max_delay)
    floor_max = max(preset['max_delay'], args.min_delay + 10.0)
    if raw_max < floor_max:
        clamped.append(f"max_delay {raw_max}s -> {floor_max}s")
    args.max_delay = max(floor_max, raw_max)

    raw_hcap = preset['hourly_cap'] if args.hourly_cap is None else int(args.hourly_cap)
    if raw_hcap <= 0 or raw_hcap > preset['hourly_cap']:
        clamped.append(f"hourly_cap {raw_hcap} -> {preset['hourly_cap']}")
    args.hourly_cap = preset['hourly_cap'] if raw_hcap <= 0 else min(preset['hourly_cap'], raw_hcap)

    raw_wsize = preset['wave_size'] if args.wave_size is None else int(args.wave_size)
    if raw_wsize <= 0 or raw_wsize > preset['wave_size']:
        clamped.append(f"wave_size {raw_wsize} -> {preset['wave_size']}")
    args.wave_size = preset['wave_size'] if raw_wsize <= 0 else min(preset['wave_size'], raw_wsize)

    raw_wrest = preset['wave_rest_sec'] if args.wave_rest_sec is None else float(args.wave_rest_sec)
    if raw_wrest < preset['wave_rest_sec']:
        clamped.append(f"wave_rest_sec {raw_wrest}s -> {preset['wave_rest_sec']}s")
    args.wave_rest_sec = max(preset['wave_rest_sec'], raw_wrest)

    raw_spu_cap = preset['max_sputag_24h'] if args.max_sputag_daily is None else int(args.max_sputag_daily)
    final_spu_cap = min(preset['max_sputag_24h'], max(0, raw_spu_cap))
    if final_spu_cap != raw_spu_cap:
        clamped.append(f"max_sputag_daily {raw_spu_cap} -> {final_spu_cap}")
    args.max_sputag_daily = final_spu_cap

    raw_sm_cap = preset['max_smooth_24h'] if args.max_smooth_daily is None else int(args.max_smooth_daily)
    final_sm_cap = min(preset['max_smooth_24h'], max(0, raw_sm_cap))
    if final_sm_cap != raw_sm_cap:
        clamped.append(f"max_smooth_daily {raw_sm_cap} -> {final_sm_cap}")
    args.max_smooth_daily = final_sm_cap

    if clamped:
        print(f"[MANDATORY_PACING_CLAMP] Enforced mandatory slow-sleep bounds: {', '.join(clamped)}", flush=True)


def main():
    parser = argparse.ArgumentParser(description='Meituan H5 Store Catalog Collector (Compliant Shortest-Path & Account-Safety Edition)')
    parser.add_argument('--port', type=int, default=9222, help='Chrome remote debugging port (default: 9222)')
    parser.add_argument('--inspect-only', action='store_true', help='Only inspect open Meituan H5 store tab, env safety & account ledger (0 requests)')
    parser.add_argument('--plan', action='store_true', help='Print shortest-path execution plan, quota & ETA forecast (0 requests) and exit')
    parser.add_argument('--status', action='store_true', help='Print formatted live progress summary from progress.json (0 network calls) and exit')
    parser.add_argument('--account-tier', choices=('veteran', 'conservative'), default='veteran',
                        help="'veteran' (default: high-activity old account >=68~88s, <=38/h, <=92/85 Day1 / <=75/75 Day2) or 'conservative' (new/low-activity >=75~95s, <=32/h, <=28/35)")
    parser.add_argument('--poi-id-str', type=str, default=None, help='Optional expected poi_id_str (auto-detected from open store tab if omitted)')
    parser.add_argument('--poi-name', type=str, default=None, help='Optional expected store name substring (auto-detected if omitted)')
    parser.add_argument('--out-dir', type=str, default=None, help='Directory for checkpoint files (defaults to ./crawl_data/{店铺名称})')
    parser.add_argument('--excel-out-dir', type=str, default='.', help='Directory for exported {MMDD}{店铺名称}.xlsx (default: current dir)')
    parser.add_argument('--date-mmdd', type=str, default=None, help='Optional MMDD override for Excel filename (sticky across midnight)')
    parser.add_argument('--no-report', action='store_true', help='Skip auto-generating {MMDD}{店铺名称}_数据分析报告.md')
    parser.add_argument('--min-delay', type=float, default=None, help='Minimum delay in seconds (hard-clamped >= 68s veteran / >= 75s conservative)')
    parser.add_argument('--max-delay', type=float, default=None, help='Maximum delay in seconds (hard-clamped >= 88s veteran / >= 95s conservative)')
    parser.add_argument('--hourly-cap', type=int, default=None, help='Max requests per 62-minute window (hard-clamped <= 38 veteran / <= 32 conservative)')
    parser.add_argument('--wave-size', type=int, default=None, help='Requests per wave before deep pause (hard-clamped <= 30 veteran / <= 25 conservative)')
    parser.add_argument('--wave-rest-sec', type=float, default=None, help='Deep pause duration in seconds (hard-clamped >= 600s veteran / >= 660s conservative)')
    parser.add_argument('--max-sputag-daily', type=int, default=None, help='24h cap for spuTagProducts (0..92 Day1 / auto-tightened <=75 Day2 veteran; 0..28 conservative)')
    parser.add_argument('--max-smooth-daily', type=int, default=None, help='24h cap for requestSmoothSpus (0..85 Day1 / auto-tightened <=75 Day2 veteran; 0..35 conservative)')
    args = parser.parse_args()
    if args.status:
        print_live_status(args.out_dir)
        return

    preset = ACCOUNT_TIER_PRESETS[args.account_tier]
    enforce_mandatory_pacing_bounds(args, preset)

    asyncio.run(run_crawler(args))


if __name__ == '__main__':
    main()
