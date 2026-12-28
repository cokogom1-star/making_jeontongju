"""Session-owned, fictional customer order rehearsal; never a purchase."""

import os
import re
import secrets
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg.conninfo import conninfo_to_dict
from flask import Blueprint, abort, redirect, render_template_string, request, session, url_for

from test_orders import SCENARIO_ITEMS, TRACKING_STYLE, order_snapshot, record_test_order

bp = Blueprint('customer_order', __name__)
ID = re.compile(r'TEST-[0-9a-f]{32}\Z')
MAX_OWNED = 8
MAX_RECENT_DISPLAY = 8
STATUS_GUIDANCE = {
    'TEST_CREATED': '가상 주문이 기록되었습니다. 아직 준비 단계로 바뀌지 않았습니다.',
    'TEST_PREPARED': '관리자가 가상 준비 완료를 기록했습니다. 실제 상품 준비는 아닙니다.',
    'TEST_SHIPPED': '관리자가 가상 발송 처리를 기록했습니다. 실제 택배 발송은 아닙니다.',
    'TEST_DELIVERED': '관리자가 가상 배송 완료를 기록했습니다. 실제 수령 확인은 아닙니다.',
}
HISTORY_GUIDANCE = {
    'TEST_CREATED': '가상 주문을 기록했습니다. 실제 주문은 아닙니다.',
    'TEST_PREPARED': '가상 준비 완료를 기록했습니다. 실제 상품 준비는 아닙니다.',
    'TEST_SHIPPED': '가상 발송 처리를 기록했습니다. 실제 택배 발송은 아닙니다.',
    'TEST_DELIVERED': '가상 배송 완료를 기록했습니다. 실제 수령 확인은 아닙니다.',
}
KST = timezone(timedelta(hours=9))


def enabled():
    if (os.getenv('CUSTOMER_ORDER_REHEARSAL_ENABLED') != 'true'
            or os.getenv('SYNTHETIC_ORDER_TEST_ENABLED') != 'true'
            or os.getenv('STORE_LIVE', '').lower() == 'true'
            or not os.getenv('FLASK_SECRET_KEY')):
        return False
    sandbox, production = os.getenv('CUSTOMER_REHEARSAL_DATABASE_URL'), os.getenv('DATABASE_URL')
    if not sandbox or not production:
        return False
    try:
        test = conninfo_to_dict(sandbox)
        live = conninfo_to_dict(production)
        db = (test.get('dbname') or '').lower()
        # A separate database is required. A different schema on the same DB
        # would still grant the public flow access to production credentials.
        return (bool(re.search(r'(?:sandbox|verify|test)', db))
                and bool(test.get('host') and test.get('user'))
                and not test.get('service') and not live.get('service')
                and db != (live.get('dbname') or '').lower())
    except (ValueError, TypeError, AttributeError, psycopg.Error):
        return False


def sandbox_database():
    if not enabled():
        abort(404)
    return psycopg.connect(os.environ['CUSTOMER_REHEARSAL_DATABASE_URL'], connect_timeout=10)


@bp.before_request
def require_rehearsal():
    if not enabled():
        abort(404)


@bp.after_request
def private(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


PAGE = ('''<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>{{title}} | 우리술</title>'''
        + TRACKING_STYLE + '''</head><body><main><h1>{{title}}</h1>
<p>가상 주문 연습입니다. 실제 상품·가격·재고·결제·배송과 연결되지 않으며 개인 정보를 입력하지 않습니다.</p>
{% if stage == 'choose' %}
<form method="post" action="{{url_for('customer_order.review')}}">
<input type="hidden" name="csrf" value="{{draft.csrf}}">
<input type="hidden" name="order_id" value="{{draft.id}}">
<p id="quantity-help">각 가상 품목은 0~10개, 적어도 한 품목은 1개 이상 선택하세요.</p>
{% if quantity_error %}<p id="quantity-error" role="alert">{{quantity_error}}</p>{% endif %}
<label>가상 청주 <input type="number" name="SYNTHETIC-CHEONGJU" min="0" max="10" step="1" value="{{quantities['SYNTHETIC-CHEONGJU']}}" required aria-describedby="quantity-help{% if quantity_error %} quantity-error{% endif %}"{% if quantity_error and not quantities['SYNTHETIC-CHEONGJU'] %} aria-invalid="true"{% endif %}></label>
<label>가상 탁주 <input type="number" name="SYNTHETIC-TAKJU" min="0" max="10" step="1" value="{{quantities['SYNTHETIC-TAKJU']}}" required aria-describedby="quantity-help{% if quantity_error %} quantity-error{% endif %}"{% if quantity_error and not quantities['SYNTHETIC-TAKJU'] %} aria-invalid="true"{% endif %}></label>
<button>선택한 가상 수량 확인</button></form>
{% elif stage == 'review' %}
{% if draft_confirmed %}
<p>이 ID의 가상 주문이 기록되었습니다. 저장된 상태는 기록 화면에서 확인하세요.</p>
<p><a href="{{url_for('customer_order.receipt', order_id=draft.id)}}">이 ID의 기록 확인</a></p>
{% else %}<p>확인한 가상 수량입니다. 저장 여부가 불확실하다면 이 ID의 기록을 먼저 조회한 뒤 같은 요청을 다시 시도하세요.</p>{% endif %}
<ul>{% for item in items %}<li>{{item.name}} · {{item.quantity}}개</li>{% endfor %}</ul>
{% if not draft_confirmed %}
<p>이 브라우저에서는 최근 기록한 가상 주문 ID 8개만 조회할 수 있습니다. 9개 이상 기록하면 가장 오래된 ID를 직접 입력하거나 기록 주소를 열어도 조회할 수 없습니다. 저장된 가상 기록은 삭제되지 않습니다.</p>
{% if retention_at_capacity %}<p role="alert">이번 가상 주문을 기록하면 가장 오래된 ID의 조회 권한이 사라집니다.</p>{% endif %}
<form method="post" action="{{url_for('customer_order.confirm')}}">
<input type="hidden" name="csrf" value="{{draft.csrf}}"><input type="hidden" name="order_id" value="{{draft.id}}">
<button>이 가상 주문 기록</button></form>{% endif %}
{% elif stage == 'receipt' %}
<p>가상 기록 ID: <strong>{{snapshot.order_id}}</strong></p>
<ul>{% for item in snapshot['items'] %}<li>{{item.name}} · {{item.quantity}}개</li>{% endfor %}</ul>
<p>시연 상태: <strong>{{snapshot.status}}</strong></p>
<p>{{status_guidance}}</p>
<p>상태 조회 시각: <time datetime="{{checked_at.isoformat(timespec='seconds')}}">{{checked_at.strftime('%Y-%m-%d %H:%M:%S')}} KST (한국 표준시)</time></p>
<p>이 화면은 자동으로 갱신되지 않습니다. 상태가 달라졌을 수 있으니 다시 확인해 주세요.</p>
<p><a href="{{url_for('customer_order.receipt', order_id=snapshot.order_id)}}">이 ID의 최신 가상 상태 다시 확인</a></p>
<h2>가상 상태 이력</h2><ol>{% for event in history_events %}
<li>{{event.to_status}}<small>버전 {{event.version}} · 기록 시각: <time datetime="{{event.recorded_at.isoformat()}}">{{event.recorded_at.strftime('%Y-%m-%d %H:%M:%S')}} KST (한국 표준시)</time></small><p>{{event.guidance}}</p></li>
{% endfor %}</ol>
<p>이 상태는 관리자 시뮬레이션 기록이며 실제 발송 또는 수령을 의미하지 않습니다.</p>
{% elif stage == 'recent' %}
<p>이 브라우저에서 최근 기록한 가상 주문 ID 최대 8개의 저장된 상태입니다. 실제 주문이나 배송 상태가 아닙니다.</p>
{% if recent_orders %}<ul>{% for row in recent_orders %}<li>
<a href="{{url_for('customer_order.receipt', order_id=row.id)}}">{{row.id}} 기록 보기</a> ·
{% if row.status %}<strong>{{row.status}}</strong> — {{row.guidance}}
{% else %}저장된 상태를 찾을 수 없습니다. 기록 화면에서 다시 확인해 주세요.{% endif %}
</li>{% endfor %}</ul>
<p>상태는 이 화면을 열 때 읽었습니다. 변경되었을 수 있으니 <a href="{{url_for('customer_order.recent')}}">최신 가상 상태 다시 확인</a>해 주세요.</p>
{% else %}<p>이 브라우저에서 조회할 최근 가상 주문이 없습니다. 새 연습을 기록하면 여기에서 상태를 볼 수 있습니다.</p>{% endif %}
<p><a href="{{url_for('customer_order.start')}}">가상 주문 연습으로 돌아가기</a></p>
{% elif stage == 'recent_error' %}
<p role="alert">{{guidance}}</p>
<p><a href="{{url_for('customer_order.recent')}}">최근 가상 상태 다시 확인</a></p>
<p><a href="{{url_for('customer_order.start')}}">가상 주문 연습으로 돌아가기</a></p>
{% else %}
<p>{{guidance}}</p>{% if order_id %}<p>가상 기록 ID: <strong>{{order_id}}</strong></p>
<p><a href="{{url_for('customer_order.receipt', order_id=order_id)}}">이 ID의 기록 다시 확인</a></p>{% endif %}
{% if retry_draft %}<form method="post" action="{{url_for('customer_order.confirm')}}">
<p>이 브라우저에서는 최근 기록한 가상 주문 ID 8개만 조회할 수 있습니다. 9개 이상 기록하면 가장 오래된 ID는 직접 입력하거나 기록 주소를 열어도 조회할 수 없습니다. 저장된 가상 기록은 삭제되지 않습니다.</p>
{% if retention_at_capacity %}<p role="alert">재시도가 완료되어 이 ID를 조회할 수 있게 되면 가장 오래된 ID의 조회 권한이 사라집니다.</p>{% endif %}
<input type="hidden" name="csrf" value="{{retry_draft.csrf}}"><input type="hidden" name="order_id" value="{{retry_draft.id}}">
<button>같은 가상 기록 요청 다시 시도</button></form>{% endif %}
{% endif %}
{% if stage in ('choose', 'review') %}<form method="get" action="{{url_for('customer_order.lookup')}}">
<label for="order_id">이 브라우저에서 기록한 가상 주문 ID 조회</label>
<input id="order_id" name="order_id" pattern="TEST-[0-9a-f]{32}" required autocomplete="off" placeholder="TEST-…">
<button>기록 조회</button></form>{% endif %}
{% if stage in ('choose', 'review') and recent_ids %}<section aria-labelledby="recent-orders-heading">
<h2 id="recent-orders-heading">이 브라우저의 최근 가상 주문</h2>
<p>이 브라우저에서 최근 기록한 ID 8개만 표시하며 조회할 수 있습니다. 각 링크에서 최신 가상 상태를 확인할 수 있습니다.</p>
<p><a href="{{url_for('customer_order.recent')}}">최근 가상 주문 상태 한눈에 보기</a></p>
<ul>{% for order_id in recent_ids %}<li><a href="{{url_for('customer_order.receipt', order_id=order_id)}}">{{order_id}}</a></li>{% endfor %}</ul>
</section>{% endif %}
{% if stage == 'receipt' %}<p><a href="{{url_for('customer_order.recent')}}">최근 가상 주문 상태 한눈에 보기</a></p>{% endif %}
{% if fresh_csrf %}<form method="post" action="{{url_for('customer_order.new')}}">
<input type="hidden" name="csrf" value="{{fresh_csrf}}">
<p>새 연습을 시작하면 현재 선택한 가상 수량과 ID가 바뀝니다. 최근 기록한 가상 주문 ID 8개만 이 브라우저에서 계속 조회할 수 있습니다.</p>
<button>새 가상 주문 연습 시작</button></form>
{% else %}<p><a href="{{url_for('customer_order.start')}}">새 연습 시작</a></p>{% endif %}
</main></body></html>''')


def show(title, stage, status=200, **values):
    draft = current_draft()
    return render_template_string(PAGE, title=title, stage=stage,
                                  fresh_csrf=draft['csrf'] if draft else None,
                                  retention_at_capacity=retention_at_capacity(draft), **values), status


def current_draft():
    draft = session.get('customer_draft')
    if not isinstance(draft, dict) or not isinstance(draft.get('id'), str) or not ID.fullmatch(draft['id']):
        return None
    csrf = draft.get('csrf')
    if not isinstance(csrf, str) or not csrf.isascii() or not csrf:
        return None
    scenario = draft.get('scenario')
    if scenario is not None and (not isinstance(scenario, dict) or not scenario
                                 or any(key not in SCENARIO_ITEMS or type(quantity) is not int
                                        or not 1 <= quantity <= 10 for key, quantity in scenario.items())):
        return None
    return draft


def error(status, guidance, order_id=None, retry_confirm=False):
    owned = session.get('customer_order_ids', [])
    draft = current_draft() or {}
    return show('가상 주문을 확인해 주세요', 'error', status, guidance=guidance,
                order_id=order_id if order_id in owned or order_id == draft.get('id') else None,
                retry_draft=draft if retry_confirm and order_id == draft.get('id')
                and draft.get('csrf') and draft.get('scenario') else None)


def valid_csrf(draft):
    provided = request.form.get('csrf', '')
    try:
        return secrets.compare_digest(draft['csrf'].encode('ascii'), provided.encode('ascii'))
    except (UnicodeEncodeError, KeyError, AttributeError):
        return False


def parse_quantities():
    if set(request.form) != {'csrf', 'order_id', *SCENARIO_ITEMS}:
        raise ValueError('Unexpected fields')
    if any(len(request.form.getlist(key)) != 1 for key in request.form):
        raise ValueError('Duplicate fields')
    values = {}
    for key in SCENARIO_ITEMS:
        raw = request.form[key]
        if not re.fullmatch(r'(?:0|[1-9]|10)', raw):
            raise ValueError('Invalid quantity')
        if int(raw):
            values[key] = int(raw)
    if not values:
        raise ValueError('Empty basket')
    return values


def safe_quantities():
    """Retain only one canonical, allowlisted value per expected field."""
    values = {}
    for key in SCENARIO_ITEMS:
        submitted = request.form.getlist(key)
        values[key] = submitted[0] if len(submitted) == 1 and re.fullmatch(
            r'(?:0|[1-9]|10)', submitted[0]) else ''
    return values


def items_for(scenario):
    return [{'name': SCENARIO_ITEMS[key], 'quantity': quantity} for key, quantity in scenario.items()]


def history_events_for(snapshot):
    """Present the saved event times separately from this page's read time."""
    return [{**event,
             'recorded_at': datetime.fromisoformat(event['created_at']).astimezone(KST),
             'guidance': HISTORY_GUIDANCE.get(event['to_status'], '가상 상태 기록을 확인해 주세요.')}
            for event in snapshot['events']]


def recent_order_ids():
    owned = session.get('customer_order_ids', [])
    if not isinstance(owned, list):
        return []
    recent = []
    for order_id in reversed(owned):
        if isinstance(order_id, str) and ID.fullmatch(order_id) and order_id not in recent:
            recent.append(order_id)
            if len(recent) == MAX_RECENT_DISPLAY:
                break
    return recent


def recent_order_statuses(order_ids, connect=sandbox_database):
    """Read at most eight session-owned fictional stages in one read-only query."""
    if len(order_ids) > MAX_RECENT_DISPLAY or any(not ID.fullmatch(order_id) for order_id in order_ids):
        raise ValueError('Invalid recent order IDs')
    if not order_ids:
        return {}
    with connect() as conn:
        conn.execute('SET TRANSACTION READ ONLY')
        rows = conn.execute('''SELECT order_id, status FROM ourisul_test_order_state
            WHERE order_id = ANY(%s) LIMIT 8''', (order_ids,)).fetchall()
    return dict(rows)


def retention_at_capacity(draft):
    owned = session.get('customer_order_ids', [])
    if not draft or not isinstance(owned, list):
        return False
    valid = {order_id for order_id in owned if isinstance(order_id, str) and ID.fullmatch(order_id)}
    return draft['id'] not in valid and len(valid) >= MAX_OWNED


def draft_confirmed(draft):
    owned = session.get('customer_order_ids', [])
    return isinstance(owned, list) and draft['id'] in owned


@bp.get('/order-rehearsal')
def start():
    draft = current_draft()
    if draft is None:
        draft = {'id': 'TEST-' + secrets.token_hex(16), 'csrf': secrets.token_urlsafe(32)}
        session['customer_draft'] = draft
    if draft.get('scenario'):
        return show('가상 수량 확인', 'review', draft=draft, items=items_for(draft['scenario']),
                    recent_ids=recent_order_ids(), draft_confirmed=draft_confirmed(draft))
    return show('가상 주문 연습', 'choose', draft=draft, recent_ids=recent_order_ids(),
                quantities={'SYNTHETIC-CHEONGJU': '1', 'SYNTHETIC-TAKJU': '0'},
                quantity_error=None)


@bp.get('/order-rehearsal/recent')
def recent():
    order_ids = recent_order_ids()
    try:
        statuses = recent_order_statuses(order_ids)
    except (psycopg.Error, ValueError):
        return show('최근 가상 주문 상태 조회 오류', 'recent_error', 503,
                    guidance='지금 최근 가상 상태를 읽을 수 없습니다. 잠시 후 다시 확인해 주세요.')
    rows = [{'id': order_id, 'status': statuses.get(order_id),
             'guidance': STATUS_GUIDANCE.get(statuses.get(order_id), '가상 상태 기록을 확인해 주세요.')}
            for order_id in order_ids]
    return show('최근 가상 주문 상태', 'recent', recent_orders=rows)


@bp.post('/order-rehearsal/new')
def new():
    draft = current_draft()
    if (draft is None or set(request.form) != {'csrf'}
            or len(request.form.getlist('csrf')) != 1 or not valid_csrf(draft)):
        return error(403, '이 브라우저의 연습 화면을 다시 열어 주세요.')
    session['customer_draft'] = {'id': 'TEST-' + secrets.token_hex(16), 'csrf': secrets.token_urlsafe(32)}
    return redirect(url_for('.start'), code=303)


@bp.post('/order-rehearsal/review')
def review():
    draft = session.get('customer_draft') or {}
    if not valid_csrf(draft) or request.form.get('order_id') != draft.get('id'):
        return error(403, '이 브라우저의 선택 화면을 다시 열어 주세요.')
    try:
        scenario = parse_quantities()
    except ValueError:
        if draft.get('scenario') is not None:
            return error(409, '이미 확인한 수량이 있습니다. 같은 ID의 확인 화면을 다시 열어 주세요.')
        return show('가상 수량을 확인해 주세요', 'choose', 400, draft=draft,
                    recent_ids=recent_order_ids(), quantities=safe_quantities(),
                    quantity_error='가상 품목 수량을 확인해 주세요. 각 품목은 0~10개이며 적어도 한 품목은 1개 이상이어야 합니다.')
    if draft.get('scenario') is not None and draft['scenario'] != scenario:
        return error(409, '이미 확인한 수량과 다릅니다. 새 연습 화면에서 다시 선택해 주세요.')
    draft['scenario'] = scenario
    session['customer_draft'] = draft
    return show('가상 수량 확인', 'review', draft=draft, items=items_for(scenario),
                recent_ids=recent_order_ids(), draft_confirmed=draft_confirmed(draft))


@bp.post('/order-rehearsal/confirm')
def confirm():
    draft = session.get('customer_draft') or {}
    if (set(request.form) != {'csrf', 'order_id'}
            or any(len(request.form.getlist(key)) != 1 for key in request.form)
            or not valid_csrf(draft) or request.form.get('order_id') != draft.get('id')
            or not draft.get('scenario')):
        return error(403, '확인한 가상 수량이 없습니다. 선택 화면을 다시 열어 주세요.')
    order_id = draft['id']
    try:
        record_test_order(order_id, connect=sandbox_database, scenario=draft['scenario'])
    except psycopg.Error:
        # Commit may have succeeded. Retain exactly the same ID and basket.
        return error(503, '저장 여부를 확인할 수 없습니다. 이 ID의 기록을 먼저 확인한 뒤 같은 요청을 다시 제출하세요.',
                     order_id, retry_confirm=True)
    except ValueError:
        return error(409, '저장된 가상 수량이 다릅니다. 새 연습을 시작해 주세요.')
    owned = session.get('customer_order_ids', [])
    session['customer_order_ids'] = ([old for old in owned if old != order_id] + [order_id])[-MAX_OWNED:]
    return redirect(url_for('.receipt', order_id=order_id), code=303)


@bp.get('/order-rehearsal/lookup')
def lookup():
    order_id = request.args.get('order_id', '')
    if len(request.args.getlist('order_id')) != 1 or not ID.fullmatch(order_id):
        return error(400, '가상 기록 ID 형식을 확인해 주세요.')
    if order_id not in session.get('customer_order_ids', []) and order_id != (session.get('customer_draft') or {}).get('id'):
        return error(404, '이 브라우저에서 만든 가상 기록만 조회할 수 있습니다.')
    return redirect(url_for('.receipt', order_id=order_id), code=303)


@bp.get('/order-rehearsal/<order_id>/receipt')
def receipt(order_id):
    if (not ID.fullmatch(order_id)
            or (order_id not in session.get('customer_order_ids', [])
                and order_id != (session.get('customer_draft') or {}).get('id'))):
        return error(404, '이 브라우저에서 만든 가상 기록만 조회할 수 있습니다.')
    try:
        snapshot = order_snapshot(order_id, connect=sandbox_database)
    except (psycopg.Error, ValueError):
        return error(503, '지금 기록을 조회할 수 없습니다. 잠시 후 같은 ID로 다시 확인해 주세요.', order_id)
    if snapshot is None:
        return error(404, '기록이 확인되지 않습니다. 저장을 시도했다면 같은 요청을 다시 제출해 주세요.',
                     order_id, retry_confirm=True)
    return show('가상 주문 기록', 'receipt', snapshot=snapshot,
                checked_at=datetime.now(timezone.utc).astimezone(KST),
                history_events=history_events_for(snapshot),
                status_guidance=STATUS_GUIDANCE.get(snapshot['status'], '가상 상태 기록을 확인해 주세요.'))
