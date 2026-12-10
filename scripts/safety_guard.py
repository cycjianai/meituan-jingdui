#!/usr/bin/env python3
"""
Shared Account Safety, Cooldown Lock, Rolling Multi-Day Quota & Environment Gate
for the `meituanjingdui` skill.

100% Compliant Defensive Protection:
- Read-only session identity hashing (NEVER modifies cookies, fingerprints, or storage).
- Single-account self-protection across stores and days (NEVER rotates accounts or evades limits).
- Enforces:
  1. Hard mandatory slow-sleep bounds & multi-window rate guards (125s / 30m / 62m / wave rest).
  2. Rolling 24h quota + automatic consecutive-day tightening (Day-2: 75/75, Day-3+: 60/60) to
     prevent the Day-2 81st-call 403 cliff observed in production.
  3. Persistent escalating cooldown lock after 418 (2h -> 24h) or 403 (24h -> 48h -> 72h+)
     so zero probe requests can ever be sent during cooldown (exit code 45).
  4. Hard pre-flight environment gate blocking F12 DevTools (`devtools://`, exit code 46) and
     already-blocked store pages (`Error#403` / account anomaly lock, exit code 43).
"""
import hashlib
import json
import os
import re
import time
from datetime import datetime

EXIT_VERIFY = 42
EXIT_FORBIDDEN_403 = 43
EXIT_DAILY_CAP = 44
EXIT_COOLDOWN_ACTIVE = 45
EXIT_ENV_UNSAFE = 46

ACCOUNT_TIER_PRESETS = {
    'veteran': {
        'min_delay': 68.0,
        'max_delay': 88.0,
        'window_2m_cap': 3,
        'window_30m_cap': 24,
        'hourly_cap': 38,
        'wave_size': 30,
        'wave_rest_sec': 600.0,
        'max_sputag_24h': 92,
        'max_smooth_24h': 85,
        'max_detail_24h': 60,
        # Consecutive multi-day auto-tightening (prevents Day-2 81-call 403 cliff)
        'day2_sputag_24h': 75,
        'day2_smooth_24h': 75,
        'day2_detail_24h': 40,
        'day3_sputag_24h': 60,
        'day3_smooth_24h': 60,
        'day3_detail_24h': 30,
    },
    'conservative': {
        'min_delay': 75.0,
        'max_delay': 95.0,
        'window_2m_cap': 2,
        'window_30m_cap': 18,
        'hourly_cap': 32,
        'wave_size': 25,
        'wave_rest_sec': 660.0,
        'max_sputag_24h': 28,
        'max_smooth_24h': 35,
        'max_detail_24h': 25,
        'day2_sputag_24h': 22,
        'day2_smooth_24h': 28,
        'day2_detail_24h': 15,
        'day3_sputag_24h': 18,
        'day3_smooth_24h': 22,
        'day3_detail_24h': 12,
    },
}

HEAVY_DAY_THRESHOLD = 40  # >= 40 total requests in a prior 24h window counts as a heavy crawl day
STRIKE_RETENTION_SEC = 7 * 86400.0
EVENT_RETENTION_SEC = 72 * 3600.0

BEND_DOMAINS = (
    'shangoue.meituan.com',
    'waimaie.meituan.com',
    'qnh.meituan.com',
    'e.waimai.meituan.com',
)


def default_ledger_dir():
    return os.environ.get('MEITUAN_JINGDUI_LEDGER_DIR') or os.path.expanduser('~/.cache/meituanjingdui')


def make_account_key(raw_user_id=None, fallback_label='default'):
    uid = str(raw_user_id or '').strip()
    if uid and uid not in ('0', 'null', 'undefined', 'None'):
        digest = hashlib.sha256(f"mt_uid:{uid}".encode('utf-8')).hexdigest()[:12]
        return f"uid_{digest}"
    safe_fb = re.sub(r'[^a-zA-Z0-9_-]+', '_', str(fallback_label or 'default')).strip('_') or 'default'
    return f"ctx_{safe_fb[:24]}"


def fmt_local_time(ts):
    return datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')


def fmt_duration_cn(seconds):
    sec = max(0, int(round(seconds)))
    if sec >= 3600:
        h = sec // 3600
        m = (sec % 3600) // 60
        return f"{h} 小时 {m} 分钟" if m else f"{h} 小时"
    if sec >= 60:
        m = sec // 60
        s = sec % 60
        return f"{m} 分钟 {s} 秒" if s else f"{m} 分钟"
    return f"{sec} 秒"


def detect_page_block_signal(url='', body_text=''):
    """Pure read-only text/URL check for verification, 403 block, login gate, or account lock."""
    u = str(url or '').lower()
    txt = str(body_text or '')
    if 'verify.meituan.com' in u:
        return ('verify', '页面已跳转至美团安全验证（verify.meituan.com）')
    if any(k in txt for k in ('账号存在异常', '已将账号锁定', 'user_err_user_locked', '账号已被锁定')):
        return ('account_locked', '页面提示账号存在异常或已被锁定')
    if any(k in txt for k in ('Error#403', 'error#403', '403 Forbidden', '访问受限', '请求过于频繁')):
        return ('page_403', '门店页面直接返回 403 访问限制')
    if '啊哦，出错了' in txt and ('403' in txt or '刷新重试' in txt):
        return ('page_403', '门店页面异常拦截（啊哦，出错了）')
    if '/login' in u or 'passport.meituan.com' in u:
        return ('login_required', '当前停留在美团登录页，尚未完成登录')
    return (None, '')


def inspect_browser_tabs_env(tabs):
    """Inspect Chrome /json/list tabs for F12 DevTools and B-end merchant tab conflicts."""
    page_tabs = [t for t in (tabs or []) if t.get('type') == 'page']
    has_devtools = any('devtools://' in str(t.get('url') or '').lower() for t in (tabs or []))
    bend_urls = [
        str(t.get('url') or '')
        for t in page_tabs
        if any(dom in str(t.get('url') or '').lower() for dom in BEND_DOMAINS)
    ]
    return {
        'has_devtools': has_devtools,
        'has_bend_tabs': bool(bend_urls),
        'bend_tab_count': len(bend_urls),
    }


def check_store_url_coords(url=''):
    """Verify whether a direct Meituan restaurant URL carries required coordinate parameters."""
    u = str(url or '')
    if 'cactivityapi-sc.waimai.meituan.com' not in u:
        return {'is_store_url': False, 'has_poi_id_str': False, 'has_coords': False}
    has_poi = 'poi_id_str=' in u
    has_init = ('initialLng=' in u and 'initialLat=' in u)
    return {
        'is_store_url': True,
        'has_poi_id_str': has_poi,
        'has_coords': has_init,
    }


class AccountSafetyLedger:
    """
    Account-scoped persistent safety ledger (`~/.cache/meituanjingdui/account_<hash>.json`).

    Tracks across ALL stores visited by the same single account:
    - Rolling 72h request timestamps per endpoint (`sputag`, `smooth`, `detail`)
    - Multi-day consecutive heavy-load detection (auto-tightens Day-2 / Day-3+ caps)
    - Continuous wave counter (survives restarts; resets after >= wave_rest_sec natural gap)
    - Escalating cooldown lock after 418/403 (blocks all network calls until lock expires)
    """
    def __init__(self, account_key='ctx_default', ledger_dir=None):
        self.account_key = account_key
        self.ledger_dir = ledger_dir or default_ledger_dir()
        self.path = os.path.join(self.ledger_dir, f"account_{account_key}.json")
        self.data = {
            'account_key': account_key,
            'events': {'sputag': [], 'smooth': [], 'detail': []},
            'strikes': [],
            'cooldown': None,
            'wave_state': {'continuous_count': 0, 'last_req_ts': 0.0},
            'updated_at': 0.0,
        }
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            raw = json.load(open(self.path, 'r', encoding='utf-8'))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        now = time.time()
        ev = raw.get('events') or {}
        for ep in ('sputag', 'smooth', 'detail'):
            self.data['events'][ep] = sorted(
                float(t) for t in (ev.get(ep) or [])
                if now - float(t) < EVENT_RETENTION_SEC
            )
        self.data['strikes'] = [
            s for s in (raw.get('strikes') or [])
            if isinstance(s, dict) and now - float(s.get('ts', 0)) < STRIKE_RETENTION_SEC
        ]
        cd = raw.get('cooldown')
        if isinstance(cd, dict) and float(cd.get('locked_until', 0)) > 0:
            self.data['cooldown'] = cd
        ws = raw.get('wave_state') or {}
        self.data['wave_state'] = {
            'continuous_count': int(ws.get('continuous_count', 0)),
            'last_req_ts': float(ws.get('last_req_ts', 0.0)),
        }
        self.data['updated_at'] = float(raw.get('updated_at', 0.0))

    def _save(self):
        os.makedirs(self.ledger_dir, exist_ok=True)
        self.data['updated_at'] = time.time()
        tmp = self.path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def _prune(self, now=None):
        now = time.time() if now is None else float(now)
        for ep in ('sputag', 'smooth', 'detail'):
            self.data['events'][ep] = [
                t for t in self.data['events'].get(ep, [])
                if now - t < EVENT_RETENTION_SEC
            ]
        self.data['strikes'] = [
            s for s in self.data.get('strikes', [])
            if now - float(s.get('ts', 0)) < STRIKE_RETENTION_SEC
        ]

    def all_timestamps(self, window_sec=3720.0, endpoint=None, now=None):
        now = time.time() if now is None else float(now)
        self._prune(now)
        if endpoint:
            arr = self.data['events'].get(endpoint, [])
            return sorted(t for t in arr if now - t < window_sec)
        merged = []
        for ep in ('sputag', 'smooth', 'detail'):
            merged.extend(t for t in self.data['events'].get(ep, []) if now - t < window_sec)
        return sorted(merged)

    def count_24h(self, ep, now=None):
        return len(self.all_timestamps(window_sec=86400.0, endpoint=ep, now=now))

    def count_window_band(self, min_age_sec, max_age_sec, now=None):
        """Count total requests across all endpoints whose age falls in [min_age_sec, max_age_sec)."""
        now = time.time() if now is None else float(now)
        self._prune(now)
        total = 0
        for ep in ('sputag', 'smooth', 'detail'):
            for t in self.data['events'].get(ep, []):
                age = now - t
                if min_age_sec <= age < max_age_sec:
                    total += 1
        return total

    def consecutive_heavy_days(self, now=None):
        """
        Detect consecutive prior heavy crawl days (0 = fresh/rested, 1 = yesterday was heavy -> today is Day 2,
        2 = both yesterday and 2 days ago were heavy -> today is Day 3+).
        """
        now = time.time() if now is None else float(now)
        prev_day1 = self.count_window_band(86400.0, 2 * 86400.0, now=now)
        prev_day2 = self.count_window_band(2 * 86400.0, 3 * 86400.0, now=now)
        if prev_day1 >= HEAVY_DAY_THRESHOLD:
            if prev_day2 >= HEAVY_DAY_THRESHOLD:
                return 2
            return 1
        return 0

    def effective_daily_caps(self, tier='veteran', now=None):
        """
        Return effective 24h caps incorporating automatic consecutive-day tightening.
        """
        preset = ACCOUNT_TIER_PRESETS[tier]
        heavy_days = self.consecutive_heavy_days(now=now)
        if heavy_days >= 2:
            return {
                'sputag': preset['day3_sputag_24h'],
                'smooth': preset['day3_smooth_24h'],
                'detail': preset['day3_detail_24h'],
                'consecutive_heavy_days': heavy_days,
                'mode': 'consecutive_day3_plus',
            }
        if heavy_days == 1:
            return {
                'sputag': preset['day2_sputag_24h'],
                'smooth': preset['day2_smooth_24h'],
                'detail': preset['day2_detail_24h'],
                'consecutive_heavy_days': heavy_days,
                'mode': 'consecutive_day2',
            }
        return {
            'sputag': preset['max_sputag_24h'],
            'smooth': preset['max_smooth_24h'],
            'detail': preset['max_detail_24h'],
            'consecutive_heavy_days': 0,
            'mode': 'standard_day1',
        }

    def last_request_ts(self, now=None):
        all_ts = self.all_timestamps(window_sec=EVENT_RETENTION_SEC, now=now)
        ws_ts = float((self.data.get('wave_state') or {}).get('last_req_ts', 0.0))
        return max([ws_ts] + all_ts) if all_ts else ws_ts

    def get_continuous_wave_count(self, wave_rest_sec=600.0, now=None):
        now = time.time() if now is None else float(now)
        ws = self.data.get('wave_state') or {}
        last_ts = float(ws.get('last_req_ts', 0.0))
        cnt = int(ws.get('continuous_count', 0))
        if last_ts > 0 and (now - last_ts) >= max(300.0, float(wave_rest_sec) * 0.9):
            return 0
        return cnt

    def reset_wave_count(self):
        self.data.setdefault('wave_state', {})['continuous_count'] = 0
        self._save()

    def record_request(self, ep, wave_rest_sec=600.0, now=None):
        now = time.time() if now is None else float(now)
        self._prune(now)
        if ep not in ('sputag', 'smooth', 'detail'):
            ep = 'sputag'
        prev_cnt = self.get_continuous_wave_count(wave_rest_sec=wave_rest_sec, now=now)
        self.data['events'].setdefault(ep, []).append(now)
        self.data['wave_state'] = {
            'continuous_count': prev_cnt + 1,
            'last_req_ts': now,
        }
        self._save()

    def active_cooldown(self, now=None):
        now = time.time() if now is None else float(now)
        cd = self.data.get('cooldown')
        if not isinstance(cd, dict):
            return None
        locked_until = float(cd.get('locked_until', 0.0))
        if locked_until > now:
            return {
                'locked_until': locked_until,
                'remaining_sec': locked_until - now,
                'remaining_human': fmt_duration_cn(locked_until - now),
                'unlock_at_human': fmt_local_time(locked_until),
                'level': int(cd.get('level', 1)),
                'reason': str(cd.get('reason', '')),
                'kind': str(cd.get('kind', '')),
            }
        return None

    def record_restriction(self, kind, detail='', now=None):
        """
        Record a 418/403/page_403/account_locked event and set an escalating zero-probe cooldown lock.

        Escalation (backed by multi-store field evidence):
        - verify / 418: 1st in 24h -> 2h; 2nd+ in 24h -> 24h
        - 403 / 406: 1st in 7d -> 24h (Level 1); 2nd in 7d -> 48h (Level 2); 3rd+ in 7d -> 72h (Level 3)
        - page_403 (store page itself shows Error#403): at least Level 2 (48h), escalates to 72h on repeat
        - account_locked: immediately Level 3 (72h)
        """
        now = time.time() if now is None else float(now)
        self._prune(now)
        self.data['strikes'].append({
            'ts': now,
            'kind': kind,
            'detail': str(detail or '')[:240],
        })

        if kind == 'verify':
            recent_verify = [
                s for s in self.data['strikes']
                if s.get('kind') == 'verify' and now - float(s.get('ts', 0)) < 86400.0
            ]
            if len(recent_verify) >= 2:
                dur = 24 * 3600.0
                level = 2
                reason = '24小时内多次触发安全验证(418/verify)，强制冷却 24 小时并禁止试探'
            else:
                dur = 2 * 3600.0
                level = 1
                reason = '触发安全验证(418/verify)，立即停机并强制静默至少 2 小时'
        elif kind == 'account_locked':
            dur = 72 * 3600.0
            level = 3
            reason = '页面提示账号异常/锁定，强制冷却 72 小时以上（建议停采 3~7 天正常养号）'
        else:
            # 403 / page_403
            recent_403 = [
                s for s in self.data['strikes']
                if s.get('kind') in ('403', 'page_403', 'account_locked')
                and now - float(s.get('ts', 0)) < STRIKE_RETENTION_SEC
            ]
            count = len(recent_403)
            if kind == 'page_403':
                count = max(count, 2)
            if count >= 3:
                dur = 72 * 3600.0
                level = 3
                reason = '7日内第 3 次及以上触发 403 限制（第3阶梯），强制零试探静置 72 小时以上'
            elif count == 2:
                dur = 48 * 3600.0
                level = 2
                reason = '7日内第 2 次触发 403 或门店整页受限（第2阶梯），强制零试探静置 48 小时（建议 48~72 小时）'
            else:
                dur = 24 * 3600.0
                level = 1
                reason = '首次触发 403 访问限制（第1阶梯），强制零试探静置 24 小时待滚动配额自然释放'

        locked_until = max(
            now + dur,
            float((self.data.get('cooldown') or {}).get('locked_until', 0.0)),
        )
        self.data['cooldown'] = {
            'locked_until': locked_until,
            'recorded_at': now,
            'level': level,
            'kind': kind,
            'reason': reason,
            'detail': str(detail or '')[:240],
        }
        self._save()
        return self.active_cooldown(now=now)
