"""Private, read-only view of saved channel orders and collected observations."""

import base64
import binascii
from datetime import datetime
import json
import re

from flask import Blueprint, render_template_string, request, url_for
from psycopg import OperationalError
from psycopg.errors import UndefinedTable

from cafe24 import database, protected


bp = Blueprint('channel_inbox', __name__)
PAGE_SIZE = 25
HISTORY_SIZE = 3
HISTORY_PAGE_SIZE = 25
ORDER_ID = re.compile(r'[A-Za-z0-9_-]{1,80}\Z')
SOURCES = {'cafe24': '카페24', 'coupang': '쿠팡'}


class ChannelInboxUnavailable(Exception):
    """The persisted notice table does not yet exist."""

PAGE = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>채널 주문 기록 | 우리술</title>
<style>body{max-width:960px;margin:0 auto;padding:24px 18px;background:#f6f2e9;
color:#24221e;font:16px/1.6 system-ui,sans-serif}h1{line-height:1.3}
table{width:100%;min-width:700px;border-collapse:collapse}th,td{text-align:left;padding:9px;
border-bottom:1px solid #c9c0b1;overflow-wrap:anywhere}a{color:inherit}
.scroll{overflow-x:auto}a:focus-visible{outline:3px solid #7b421f;outline-offset:3px}
</style></head><body><main><h1>채널 주문 기록</h1>
<p>관리자 전용 저장 기록입니다. 최근 수집 상태는 마지막으로 저장된 관측값이며, 지금 채널의 최신 상태를 보장하지 않습니다.
수집 기록은 상태 변화가 저장된 순서입니다. 결제·출고·배송의 실제 진행이나 완료를 증명하지 않습니다.</p>
<form method="get" action="{{url_for('channel_inbox.inbox')}}">
<label for="source">채널</label><select id="source" name="source" required>
<option value="cafe24"{% if lookup_source == 'cafe24' %} selected{% endif %}>카페24</option>
<option value="coupang"{% if lookup_source == 'coupang' %} selected{% endif %}>쿠팡</option></select>
<label for="order_id">저장된 주문 ID</label><input id="order_id" name="order_id" required maxlength="80"
pattern="[A-Za-z0-9_-]{1,80}" value="{{lookup_id or ''}}" autocomplete="off">
<button>저장 기록 찾기</button></form>
{% if lookup_id %}<p>선택한 채널과 정확히 일치하는 저장 기록만 표시합니다. 채널의 현재 주문 정보는 조회하지 않습니다.</p>{% endif %}
<nav aria-label="저장 기록 채널 필터">채널별 기록:
<a href="{{url_for('channel_inbox.inbox', changed='1' if changed else none, pending='1' if pending else none, ready='1' if ready else none)}}" {% if not list_source %}aria-current="page"{% endif %}>전체</a>
{% for key, label in sources.items() %} · <a href="{{url_for('channel_inbox.inbox', source=key, changed='1' if changed else none, pending='1' if pending else none, ready='1' if ready else none)}}" {% if list_source == key %}aria-current="page"{% endif %}>{{label}}</a>{% endfor %}</nav>
<nav aria-label="저장된 상태 변화 필터">상태 기록:
<a href="{{url_for('channel_inbox.inbox', source=list_source, pending='1' if pending else none, ready='1' if ready else none)}}" {% if not changed %}aria-current="page"{% endif %}>모든 주문</a> ·
<a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1', pending='1' if pending else none, ready='1' if ready else none)}}" {% if changed %}aria-current="page"{% endif %}>저장된 상태가 바뀐 주문만</a></nav>
<nav aria-label="저장된 알림 전달 필터">알림 전달 기록:
<a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1' if changed else none, ready='1' if ready else none)}}" {% if not pending %}aria-current="page"{% endif %}>전체</a> ·
<a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1' if changed else none, pending='1', ready='1' if ready else none)}}" {% if pending %}aria-current="page"{% endif %}>전달 성공 기록 없음</a></nav>
<nav aria-label="내부 재시도 준비 필터">내부 재시도: <a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1' if changed else none, pending='1' if pending else none)}}" {% if not ready %}aria-current="page"{% endif %}>전체</a> ·
<a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1' if changed else none, pending='1' if pending else none, ready='1')}}" {% if ready %}aria-current="page"{% endif %}>현재 재시도 대상</a></nav>
{% if changed %}<p>서로 다른 상태가 두 가지 이상 저장된 주문만 표시합니다. 저장 이력의 변화이며 채널의 현재 상태를 뜻하지 않습니다.</p>{% endif %}
{% if pending %}<p>저장된 알림 전달 성공 시각이 없는 주문만 표시합니다. 실제 알림 미수신 여부나 주문 처리 상태를 뜻하지 않습니다.</p>{% endif %}
{% if ready %}<p>처음 조회 시점을 기준으로 전달 성공 기록이 없고 다음 시도 시각이 지났으며 유효한 작업 잠금이 없는 저장 기록만 표시합니다. 이후 알림 작업으로 저장값이 바뀌면 다음 페이지 결과도 달라질 수 있습니다. 실제 Slack 미수신이나 다음 발송 성공을 보장하지 않습니다. 이 화면은 재시도를 실행하지 않습니다.</p>{% endif %}
{% if rows and lookup_id %}<p><a href="{{url_for('channel_inbox.history', source=lookup_source, order_id=lookup_id)}}">이 주문의 이전 수집 기록 보기</a></p>{% endif %}
{% if rows and lookup_id %}<p><a href="{{url_for('channel_inbox.notice', source=lookup_source, order_id=lookup_id)}}">이 주문의 알림 기록 보기</a></p>{% endif %}
{% if rows %}<div class="scroll" role="region" aria-label="저장된 주문 요약" tabindex="0"><table><caption>저장된 주문 요약 (최대 25건)</caption>
<thead><tr><th scope="col">채널</th><th scope="col">주문 ID</th><th scope="col">최초 수집 당시 상태</th>
<th scope="col">최근 수집 상태</th><th scope="col">최근 상태 변화 기록</th>
<th scope="col">채널 주문 시각</th><th scope="col">저장 시각</th></tr></thead><tbody>
{% for row in rows %}<tr><td>{{row.source}}</td><td><a href="{{url_for('channel_inbox.history', source=row.source, order_id=row.order_id)}}" aria-label="{{row.source}} 주문 {{row.order_id}} 수집 기록 보기">{{row.order_id}}</a></td><td>{{row.status}}</td>
<td>{% if row.observed_status is not none %}{{row.observed_status}}<br><small>저장 시각: <time datetime="{{row.observed_at}}">{{row.observed_at}}</time></small>{% elif row.ledger_unavailable %}수집 기록 저장소를 확인할 수 없음{% else %}수집 이력 없음{% endif %}</td>
<td>{% if row.events %}<ol>{% for event in row.events %}<li>{{event.status}} <time datetime="{{event.observed_at}}">{{event.observed_at}}</time></li>{% endfor %}</ol>
<small>최근 최대 {{history_size}}건 · 새 기록부터</small>{% elif row.ledger_unavailable %}수집 기록 저장소를 확인할 수 없음{% else %}수집 이력 없음{% endif %}</td>
<td>{{row.ordered_at}}</td><td><time datetime="{{row.created_at}}">{{row.created_at}}</time><br><a href="{{url_for('channel_inbox.notice', source=row.source, order_id=row.order_id)}}" aria-label="{{row.source}} 주문 {{row.order_id}} 알림 기록 보기">알림 기록 보기</a></td></tr>{% endfor %}
</tbody></table></div>{% elif lookup_id %}<p>일치하는 저장 기록이 없습니다. 이 결과는 채널의 주문 존재 여부를 뜻하지 않습니다.</p>{% elif ready %}<p>현재 재시도 조건에 맞는 저장된 알림 기록이 없습니다. 다른 저장 주문이나 알림이 없다는 뜻은 아닙니다.</p>{% elif changed and not pending %}<p>이 조건에 맞는 저장된 상태 변화 주문이 없습니다. 채널의 현재 상태를 뜻하지 않습니다.</p>{% elif changed or pending %}<p>이 조건에 맞는 저장된 주문 기록이 없습니다. 저장된 알림·상태 기록 기준이며 채널의 현재 상태를 뜻하지 않습니다.</p>{% elif list_source %}<p>이 채널에 저장된 주문 기록이 없습니다.</p>{% else %}<p>저장된 채널 주문 기록이 없습니다.</p>{% endif %}
{% if not rows and ready %}<p><a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1' if changed else none, pending='1' if pending else none)}}">재시도 조건을 빼고 다시 보기</a></p>{% endif %}
{% if next_cursor %}<p><a href="{{url_for('channel_inbox.inbox', cursor=next_cursor, source=list_source, changed='1' if changed else none, pending='1' if pending else none, ready='1' if ready else none)}}">이전 기록 보기 →</a></p>{% endif %}
{% if cursor_used or lookup_id %}<p><a href="{{url_for('channel_inbox.inbox', source=list_source, changed='1' if changed else none, pending='1' if pending else none, ready='1' if ready else none)}}">처음 기록으로 돌아가기</a></p>{% endif %}
</main></body></html>'''

DB_RECOVERY = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>채널 주문 기록을 불러올 수 없음 | 우리술</title>
</head><body><main><h1>채널 주문 기록을 불러올 수 없습니다</h1>
<p>저장소 연결에 문제가 있어 기록을 확인하지 못했습니다. 주문 기록이 없다는 뜻은 아닙니다.</p>
<p><a href="{{retry_url}}">이 페이지 다시 시도</a></p>
<p><a href="{{url_for('channel_inbox.inbox')}}">처음 기록으로 돌아가기</a></p>
</main></body></html>'''

HISTORY_PAGE = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>주문 수집 기록 | 우리술</title>
<style>body{max-width:760px;margin:0 auto;padding:24px 18px;background:#f6f2e9;
color:#24221e;font:16px/1.6 system-ui,sans-serif}li{padding:8px 0;overflow-wrap:anywhere}
a{color:inherit}a:focus-visible{outline:3px solid #7b421f;outline-offset:3px}</style>
</head><body><main><h1>주문 수집 기록</h1>
<p>채널: {{channel_source}} · 주문 ID: {{order_id}}</p>
<p>저장된 상태 변화만 보여 줍니다. 채널의 현재 상태나 결제·출고·배송 완료를 증명하지 않습니다.</p>
{% if events %}<ol>{% for event in events %}<li>{{event.status}} ·
<time datetime="{{event.observed_at}}">{{event.observed_at}}</time></li>{% endfor %}</ol>
<p>한 번에 최대 {{page_size}}건 · 새 기록부터</p>
{% else %}<p>이 주문의 저장된 상태 변화 기록이 없습니다.</p>{% endif %}
{% if next_cursor %}<p><a href="{{url_for('channel_inbox.history', source=channel_source, order_id=order_id, before=next_cursor)}}">이전 수집 기록 보기 →</a></p>{% endif %}
<p><a href="{{url_for('channel_inbox.inbox', source=channel_source, order_id=order_id)}}">주문 요약으로 돌아가기</a></p>
</main></body></html>'''

HISTORY_RECOVERY = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>수집 기록을 불러올 수 없음 | 우리술</title>
</head><body><main><h1>수집 기록을 불러올 수 없습니다</h1>
<p>저장소 연결에 문제가 있어 기록을 확인하지 못했습니다. 기록이 없다는 뜻은 아닙니다.</p>
<p><a href="{{retry_url}}">이 페이지 다시 시도</a></p>
</main></body></html>'''

NOTICE_PAGE = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>저장된 알림 기록 | 우리술</title>
<style>body{max-width:760px;margin:0 auto;padding:24px 18px;background:#f6f2e9;
color:#24221e;font:16px/1.6 system-ui,sans-serif}dt{font-weight:700;margin-top:12px}
dd{margin-left:0;overflow-wrap:anywhere}a{color:inherit}
a:focus-visible{outline:3px solid #7b421f;outline-offset:3px}</style>
</head><body><main><h1>저장된 알림 기록</h1>
<p>채널: {{record.source}} · 주문 ID: {{record.order_id}}</p>
<p>내부 저장 기록만 표시합니다. 전달 성공 기록이 없더라도 실제 Slack 미수신을 증명하지 않으며,
주문의 결제·출고·배송 또는 채널의 현재 상태를 뜻하지 않습니다.</p>
<dl><dt>전달 성공 기록</dt><dd>{% if record.delivered_at %}<time datetime="{{record.delivered_at}}">{{record.delivered_at}}</time>{% else %}없음{% endif %}</dd>
<dt>저장된 시도 횟수</dt><dd>{{record.attempts}}회</dd>
{% if not record.delivered_at %}<dt>저장된 다음 시도 예정 시각</dt><dd><time datetime="{{record.next_attempt_at}}">{{record.next_attempt_at}}</time></dd>
<dt>내부 작업 잠금 만료 시각</dt><dd>{% if record.lease_until %}<time datetime="{{record.lease_until}}">{{record.lease_until}}</time>{% else %}잠금 기록 없음{% endif %}</dd>{% endif %}</dl>
<p>예정 시각과 잠금은 내부 처리 기록이며 실제 재시도나 외부 수신을 보장하지 않습니다.</p>
<p><a href="{{url_for('channel_inbox.inbox', source=record.source, order_id=record.order_id)}}">주문 요약으로 돌아가기</a></p>
</main></body></html>'''

NOTICE_RECOVERY = '''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>알림 기록을 불러올 수 없음 | 우리술</title>
</head><body><main><h1>알림 기록을 불러올 수 없습니다</h1>
<p>저장소 연결에 문제가 있어 알림 기록을 확인하지 못했습니다. 기록이 없다는 뜻은 아닙니다.</p>
<p><a href="{{retry_url}}">이 페이지 다시 시도</a></p>
</main></body></html>'''


def decode_cursor(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,512}', value):
        raise ValueError('Invalid cursor')
    try:
        raw = base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
        values = json.loads(raw)
        if len(values) == 3:
            stamp, source, order_id = values
            filter_source, changed, pending, ready = None, False, False, False
        elif len(values) == 5:
            stamp, source, order_id, filter_source, changed = values
            pending, ready = False, False
        elif len(values) == 6:
            stamp, source, order_id, filter_source, changed, pending = values
            ready = False
        elif len(values) == 7:
            stamp, source, order_id, filter_source, changed, pending, ready = values
            as_of = None
        elif len(values) == 8:
            stamp, source, order_id, filter_source, changed, pending, ready, as_of = values
        else:
            raise ValueError('Invalid cursor')
        if len(values) < 7:
            as_of = None
        parsed = datetime.fromisoformat(stamp)
        parsed_as_of = datetime.fromisoformat(as_of) if as_of is not None else None
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValueError('Invalid cursor') from exc
    if (not isinstance(stamp, str) or parsed.tzinfo is None or
            source not in ('cafe24', 'coupang') or not isinstance(order_id, str) or
            not ORDER_ID.fullmatch(order_id) or filter_source not in (None, 'cafe24', 'coupang')
            or type(changed) is not bool or type(pending) is not bool or type(ready) is not bool
            or (parsed_as_of is not None and parsed_as_of.tzinfo is None)
            or (ready and parsed_as_of is None) or (not ready and parsed_as_of is not None)):
        raise ValueError('Invalid cursor')
    return parsed, source, order_id, filter_source, changed, pending, len(values) == 3, ready, parsed_as_of


def encode_cursor(row, source=None, changed=False, pending=False, ready=False, as_of=None):
    raw = json.dumps([row[4].isoformat(), row[0], row[1], source, changed, pending,
                      ready, as_of.isoformat() if as_of else None], separators=(',', ':')).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def saved_orders(cursor=None, connect=database, exact=None, source=None, changed=False,
                 pending=False, ready=False):
    """One bounded page; no schema initialization or provider access on reads."""
    if exact is not None and cursor is not None:
        raise ValueError('Cursor and exact lookup cannot be combined')
    if source is not None and (source not in SOURCES or exact is not None):
        raise ValueError('Invalid source filter')
    if type(changed) is not bool or (changed and exact is not None):
        raise ValueError('Invalid status filter')
    if type(pending) is not bool or (pending and exact is not None):
        raise ValueError('Invalid delivery filter')
    if type(ready) is not bool or (ready and exact is not None):
        raise ValueError('Invalid retry filter')
    decoded = None if cursor is None else decode_cursor(cursor)
    if decoded and ((decoded[6] and (changed or pending or ready or (source and decoded[1] != source))) or
                    (not decoded[6] and (decoded[3] != source or decoded[4] != changed
                                         or decoded[5] != pending or decoded[7] != ready))):
        raise ValueError('Cursor filter mismatch')
    params = () if decoded is None else decoded[:3]
    where = '' if cursor is None else 'AND (created_at, source, order_id) < (%s, %s, %s)'
    if source:
        where = 'AND source = %s ' + where
        params = (source,) + params
    if pending:
        where += ' AND delivered_at IS NULL'
    if ready:
        # Same eligibility predicate as the channel worker claim, without a lock or UPDATE.
        where += ''' AND delivered_at IS NULL AND next_attempt_at <= %s
            AND (lease_until IS NULL OR lease_until < %s)'''
    if changed:
        where += ''' AND EXISTS (SELECT 1 FROM ourisul_channel_order_event changes
            WHERE changes.source = ourisul_order_notice.source
              AND changes.order_id = ourisul_order_notice.order_id
            GROUP BY changes.source, changes.order_id
            HAVING COUNT(DISTINCT changes.status) >= 2)'''
    if exact is not None:
        source, order_id = exact
        if source not in ('cafe24', 'coupang') or not isinstance(order_id, str) or not ORDER_ID.fullmatch(order_id):
            raise ValueError('Invalid exact lookup')
        where = 'AND source = %s AND order_id = %s'
        params = (source, order_id)
    try:
        with connect() as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            as_of = decoded[8] if decoded else None
            if ready:
                as_of = as_of or conn.execute('SELECT now()').fetchone()[0]
                params += (as_of, as_of)
            ledger_ready = all(conn.execute('SELECT to_regclass(%s)', (name,)).fetchone()[0]
                               is not None for name in ('ourisul_channel_order_state',
                                                     'ourisul_channel_order_event'))
            if changed and not ledger_ready:
                raise ChannelInboxUnavailable
            # The notice page is selected before joining history. Every visible
            # order gets at most HISTORY_SIZE events, ordered by durable event ID.
            page = '''WITH page AS (SELECT source, order_id, status, ordered_at, created_at
                FROM ourisul_order_notice WHERE source IN ('cafe24', 'coupang') ''' + where + '''
                ORDER BY created_at DESC, source DESC, order_id DESC LIMIT %s)
                SELECT page.source, page.order_id, page.status, page.ordered_at,
                    page.created_at'''
            if ledger_ready:
                query = page + ''', state.status, state.observed_at,
                    event.status, event.observed_at, event.id
                    FROM page LEFT JOIN ourisul_channel_order_state state
                      ON state.source = page.source AND state.order_id = page.order_id
                    LEFT JOIN LATERAL (SELECT id, status, observed_at
                        FROM ourisul_channel_order_event
                        WHERE source = page.source AND order_id = page.order_id
                        ORDER BY id DESC LIMIT %s) event ON true
                    ORDER BY page.created_at DESC, page.source DESC, page.order_id DESC,
                        event.id DESC'''
                records = conn.execute(query, (*params, PAGE_SIZE + 1, HISTORY_SIZE)).fetchall()
            else:
                records = conn.execute(page + ''' FROM page ORDER BY created_at DESC,
                    source DESC, order_id DESC''', (*params, PAGE_SIZE + 1)).fetchall()
    except UndefinedTable as exc:
        raise ChannelInboxUnavailable from exc
    rows = []
    keys = set()
    for record in records:
        key = (record[0], record[1])
        if key not in keys:
            keys.add(key)
            if len(rows) == PAGE_SIZE:
                break
            rows.append(dict(source=record[0], order_id=record[1], status=record[2],
                             ordered_at=record[3], created_at=record[4].isoformat(),
                             observed_status=record[5] if ledger_ready else None,
                             observed_at=record[6].isoformat() if ledger_ready and record[6] else None,
                             ledger_unavailable=not ledger_ready, events=[]))
        if ledger_ready and record[7] is not None and len(rows) <= PAGE_SIZE:
            rows[-1]['events'].append(dict(status=record[7], observed_at=record[8].isoformat()))
    if not rows:
        return [], None
    last = rows[-1]
    next_cursor = encode_cursor((last['source'], last['order_id'], None, None,
                                 datetime.fromisoformat(last['created_at'])), source, changed, pending,
                                ready, as_of) if len(keys) > PAGE_SIZE else None
    return rows, next_cursor


def saved_history(source, order_id, before=None, connect=database):
    """One read-only page for one saved order, newest event ID first."""
    if source not in ('cafe24', 'coupang') or not ORDER_ID.fullmatch(order_id):
        raise ValueError('Invalid order identity')
    cursor_id = None
    if before is not None:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,256}', before):
            raise ValueError('Invalid history cursor')
        try:
            cursor_source, cursor_order, cursor_id = json.loads(
                base64.urlsafe_b64decode(before + '=' * (-len(before) % 4)))
        except (ValueError, TypeError, UnicodeDecodeError, binascii.Error) as exc:
            raise ValueError('Invalid history cursor') from exc
        if (cursor_source != source or cursor_order != order_id or type(cursor_id) is not int
                or not 0 < cursor_id <= 9223372036854775807):
            raise ValueError('Invalid history cursor')
    with connect() as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        exists = conn.execute('''SELECT EXISTS (SELECT 1 FROM ourisul_order_notice
            WHERE source = %s AND order_id = %s)''', (source, order_id)).fetchone()[0]
        if not exists:
            return None, None
        rows = conn.execute('''SELECT event.id, event.status, event.observed_at
            FROM ourisul_channel_order_event event
            WHERE event.source = %s AND event.order_id = %s
              AND EXISTS (SELECT 1 FROM ourisul_order_notice notice
                  WHERE notice.source = event.source AND notice.order_id = event.order_id)
              AND (%s::bigint IS NULL OR event.id < %s::bigint)
            ORDER BY event.id DESC LIMIT %s''',
            (source, order_id, cursor_id, cursor_id, HISTORY_PAGE_SIZE + 1)).fetchall()
    visible = rows[:HISTORY_PAGE_SIZE]
    events = [dict(status=row[1], observed_at=row[2].isoformat()) for row in visible]
    next_cursor = None
    if len(rows) > HISTORY_PAGE_SIZE:
        raw = json.dumps([source, order_id, visible[-1][0]], separators=(',', ':')).encode()
        next_cursor = base64.urlsafe_b64encode(raw).decode().rstrip('=')
    return events, next_cursor


def saved_notice(source, order_id, connect=database):
    """Read one persisted notification summary without claiming external receipt."""
    if source not in SOURCES or not isinstance(order_id, str) or not ORDER_ID.fullmatch(order_id):
        raise ValueError('Invalid order identity')
    with connect() as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        row = conn.execute('''SELECT source, order_id, delivered_at, attempts,
                next_attempt_at, lease_until FROM ourisul_order_notice
                WHERE source = %s AND order_id = %s''', (source, order_id)).fetchone()
    if row is None:
        return None
    return dict(source=row[0], order_id=row[1],
                delivered_at=row[2].isoformat() if row[2] else None,
                attempts=row[3], next_attempt_at=row[4].isoformat(),
                lease_until=row[5].isoformat() if row[5] else None)


@bp.get('/admin/orders/channels/notice')
@protected
def notice():
    if (set(request.args) != {'source', 'order_id'} or
            any(len(request.args.getlist(key)) != 1 for key in request.args)):
        return '잘못된 알림 기록 주소입니다.', 400, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    source, order_id = request.args['source'], request.args['order_id']
    try:
        record = saved_notice(source, order_id)
    except ValueError:
        return '잘못된 알림 기록 주소입니다.', 400, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    except (OperationalError, UndefinedTable):
        return render_template_string(NOTICE_RECOVERY, retry_url=url_for(
            'channel_inbox.notice', source=source, order_id=order_id)), 503, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    if record is None:
        return '일치하는 저장 알림 기록이 없습니다. 채널의 주문 존재 여부를 뜻하지 않습니다.', 404, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    return render_template_string(NOTICE_PAGE, record=record), 200, {
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}


@bp.get('/admin/orders/channels/history')
@protected
def history():
    if (set(request.args) not in ({'source', 'order_id'}, {'source', 'order_id', 'before'})
            or any(len(request.args.getlist(key)) != 1 for key in request.args)):
        return '잘못된 기록 주소입니다.', 400, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    source = request.args['source']
    order_id = request.args['order_id']
    before = request.args.get('before')
    try:
        events, next_cursor = saved_history(source, order_id, before)
    except ValueError:
        return '잘못된 기록 주소입니다.', 400, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    except (OperationalError, UndefinedTable):
        return render_template_string(HISTORY_RECOVERY, retry_url=url_for(
            'channel_inbox.history', source=source, order_id=order_id, **(
                {'before': before} if before is not None else {}))), 503, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    if events is None:
        return '일치하는 저장 주문이 없습니다. 채널의 주문 존재 여부를 뜻하지 않습니다.', 404, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    return render_template_string(HISTORY_PAGE, channel_source=source, order_id=order_id,
                                  events=events, next_cursor=next_cursor,
                                  page_size=HISTORY_PAGE_SIZE), 200, {
        'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}


@bp.get('/admin/orders/channels')
@protected
def inbox():
    values = request.args.getlist('cursor')
    lookup_source = request.args.getlist('source')
    lookup_id = request.args.getlist('order_id')
    lookup = bool(lookup_id)
    list_source = lookup_source[0] if lookup_source and not lookup else None
    changed_values = request.args.getlist('changed')
    changed = changed_values == ['1']
    pending_values = request.args.getlist('pending')
    pending = pending_values == ['1']
    ready_values = request.args.getlist('ready')
    ready = ready_values == ['1']
    invalid_lookup = (lookup and (values or set(request.args) != {'source', 'order_id'}
                      or len(lookup_source) != 1 or len(lookup_id) != 1
                      or lookup_source[0] not in ('cafe24', 'coupang')
                      or not ORDER_ID.fullmatch(lookup_id[0])))
    if (invalid_lookup or (not lookup and set(request.args) - {'cursor', 'source', 'changed', 'pending', 'ready'})
            or (changed_values and not changed) or (pending_values and not pending)
            or (ready_values and not ready)
            or len(values) > 1 or (values and not values[0])
            or (not lookup and lookup_source and
                (len(lookup_source) != 1 or list_source not in SOURCES))):
        return '잘못된 페이지 주소입니다. /admin/orders/channels에서 다시 시작하세요.', 400, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    try:
        if lookup:
            rows, next_cursor = saved_orders(exact=(lookup_source[0], lookup_id[0]))
        else:
            rows, next_cursor = saved_orders(values[0] if values else None, source=list_source,
                                             changed=changed, pending=pending, ready=ready)
    except ValueError:
        return '잘못된 페이지 주소입니다. /admin/orders/channels에서 다시 시작하세요.', 400, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    except ChannelInboxUnavailable:
        if changed or ready:
            return render_template_string(DB_RECOVERY, retry_url=url_for(
                'channel_inbox.inbox', **({**({'cursor': values[0]} if values else {}),
                                          **({'source': list_source} if list_source else {}),
                                          **({'changed': '1'} if changed else {}),
                                          **({'pending': '1'} if pending else {}),
                                          **({'ready': '1'} if ready else {})}))), 503, {
                'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
        return '주문 기록을 불러올 수 없습니다.', 503, {
            'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    except OperationalError:
        return render_template_string(
            DB_RECOVERY,
            retry_url=url_for('channel_inbox.inbox', **(
                {'source': lookup_source[0], 'order_id': lookup_id[0]} if lookup else
                {**({'cursor': values[0]} if values else {}),
                 **({'source': list_source} if list_source else {}),
                 **({'changed': '1'} if changed else {}),
                 **({'pending': '1'} if pending else {}),
                 **({'ready': '1'} if ready else {})}))
        ), 503, {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
    response = render_template_string(PAGE, rows=rows, next_cursor=next_cursor,
                                      cursor_used=bool(values), history_size=HISTORY_SIZE,
                                      lookup_source=lookup_source[0] if lookup else None,
                                      lookup_id=lookup_id[0] if lookup else None,
                                      list_source=list_source, sources=SOURCES, changed=changed,
                                      pending=pending, ready=ready)
    return response, 200, {'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
