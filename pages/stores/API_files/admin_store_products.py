"""
admin_store_products.py — Flask Blueprint for Store Products Admin Panel

Mounted at /admin/store
Reuses Flask session auth via `admin_authenticated` flag set elsewhere
(by /admin/login). Same pattern as admin_parcels.py.

Endpoints:
    GET    /admin/store/                       → serve admin HTML
    GET    /admin/store/panel                  → same
    GET    /admin/store/api/stats              → overview counts & breakdowns
    GET    /admin/store/api/daily              → daily counts (last 30 days)
    GET    /admin/store/api/products           → paginated/filtered list
    GET    /admin/store/api/product/<pid>      → single product
    PUT    /admin/store/api/product/<pid>      → admin edit (no userId check)
    DELETE /admin/store/api/product/<pid>      → admin delete
    POST   /admin/store/api/bulk-delete        → bulk delete by publicId list
    GET    /admin/store/api/contributors       → top contributors leaderboard
    GET    /admin/store/api/audit              → recent audit log entries
    GET    /admin/store/api/export.csv         → CSV export of full DB
    GET    /admin/store/api/meta               → allowed stores / categories
    POST   /admin/store/api/bulk-category      → set one category on many rows

Since the old `products` table was merged into store_products (store='Boshqa'),
this is the ONLY product admin. /admin/products/* redirects here.
"""

import os
import csv
import io
import sqlite3
from functools import wraps
from datetime import datetime, timezone, timedelta
from flask import Blueprint, request, jsonify, session, Response

admin_store_bp = Blueprint('admin_store', __name__, url_prefix='/admin/store')

# ── CONFIG ────────────────────────────────────────────────────────────────────
DB_PATH = '/home/ubuntu/vegukin_api/data/products.sqlite'

# Korea time for daily bucketing
KST = timezone(timedelta(hours=9))

from store_config import ALLOWED_STORES as _STORE_LIST
from store_config import ALLOWED_CATEGORIES  # shared list, includes 'Other'
from store_config import NO_STORE_KEY, OTHER_CATEGORY
import store_products_api as spa  # schema setup + Boshqa conflict rule
ALLOWED_STORES = set(_STORE_LIST)  # includes the 'Boshqa' no-store bucket

# Free-text product info columns (camelCase API key → DB column, max length)
TEXT_FIELDS = (
    ('nameKorean',  'name_korean',  300),
    ('nameEnglish', 'name_english', 300),
    ('ingredients', 'ingredients',  5000),
    ('allergyInfo', 'allergy_info', 1000),
    ('reason',      'reason',       1000),
)
ALLOWED_VERDICTS = {'joiz', 'shubhali', 'nojoiz'}

# ── HELPERS ───────────────────────────────────────────────────────────────────
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    spa._ensure_tables(conn)  # guarantees the text columns exist
    return conn

def _col(row, key):
    try:
        return row[key] or ''
    except (IndexError, KeyError):
        return ''

def check_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_authenticated'):
            return jsonify({'error': 'Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated

def _now_kst_iso():
    return datetime.now(KST).isoformat()

def _today_kst_date():
    return datetime.now(KST).date()

def _determine_verdict(pork, alcohol, meat, seafood, same_factory, all_halal, ambiguous_ingredient):
    if pork or alcohol or meat or seafood:
        return 'nojoiz'
    if same_factory or ambiguous_ingredient:
        return 'shubhali'
    if all_halal:
        return 'joiz'
    return None

def _row_to_dict(row):
    if not row:
        return None
    photo = row['photo_path'] or ''
    image_url = f'/api/store/photo/{photo}' if photo else ''
    try:
        all_halal = bool(row['all_halal'])
    except (IndexError, KeyError):
        all_halal = False
    try:
        ambiguous_ingredient = bool(row['ambiguous_ingredient'])
    except (IndexError, KeyError):
        ambiguous_ingredient = False
    return {
        'id': row['id'],
        'publicId': row['public_id'],
        'barcode': row['barcode'],
        'store': row['store'],
        'category': row['category'],
        'photo': photo,
        'image': image_url,
        'pork': bool(row['pork']),
        'alcohol': bool(row['alcohol']),
        'meat': bool(row['meat']),
        'seafood': bool(row['seafood']),
        'sameFactory': bool(row['same_factory']),
        'allHalal': all_halal,
        'ambiguousIngredient': ambiguous_ingredient,
        'verdict': row['verdict'],
        'userId': row['user_id'] or '',
        'createdAt': row['created_at'],
        'updatedAt': row['updated_at'],
        'nameKorean':  _col(row, 'name_korean'),
        'nameEnglish': _col(row, 'name_english'),
        'ingredients': _col(row, 'ingredients'),
        'allergyInfo': _col(row, 'allergy_info'),
        'reason':      _col(row, 'reason'),
    }

def _audit_admin(conn, action, product_id, public_id):
    """Audit-log an admin write. user_id prefixed with 'admin:' to distinguish."""
    try:
        ip = request.headers.get('X-Forwarded-For', request.remote_addr) or ''
        ua = request.headers.get('User-Agent', '')[:500]
        conn.execute('''
            INSERT INTO store_audit
            (action, product_id, public_id, user_id, ip, user_agent, at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (action, product_id, public_id, 'admin', ip, ua, _now_kst_iso()))
    except Exception:
        pass

def _photo_refcount(conn, rel_path):
    if not rel_path:
        return 0
    row = conn.execute(
        'SELECT COUNT(*) FROM store_products WHERE photo_path = ?', (rel_path,)
    ).fetchone()
    return row[0] if row else 0

def _delete_photo_file(rel_path):
    if not rel_path:
        return
    try:
        full = os.path.join('/home/ubuntu/vegukin_api/data', rel_path)
        if os.path.isfile(full):
            os.remove(full)
    except Exception:
        pass


# ══════════════════════════════════════════════════════════════════════════════
# PANEL PAGE
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/')
@admin_store_bp.route('/panel')
def panel():
    html_path = os.path.join(os.path.dirname(__file__), 'templates', 'admin_store.html')
    if os.path.exists(html_path):
        with open(html_path, 'r', encoding='utf-8') as f:
            return f.read()
    return "Place admin_store.html in the templates/ folder.", 404


@admin_store_bp.route('/api/meta')
@check_auth
def meta():
    """Stores/categories for dropdowns, so the HTML never hard-codes them."""
    cats = sorted(c for c in ALLOWED_CATEGORIES if c != OTHER_CATEGORY) + [OTHER_CATEGORY]
    return jsonify({
        'stores': list(_STORE_LIST),
        'noStoreKey': NO_STORE_KEY,
        'categories': cats,
    })


# ══════════════════════════════════════════════════════════════════════════════
# STATS — overview tab
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/stats')
@check_auth
def stats():
    conn = get_db()
    try:
        total = conn.execute('SELECT COUNT(*) FROM store_products').fetchone()[0]

        by_verdict = {r['verdict']: r['n'] for r in conn.execute(
            'SELECT verdict, COUNT(*) AS n FROM store_products GROUP BY verdict'
        ).fetchall()}

        by_store = {r['store']: r['n'] for r in conn.execute(
            'SELECT store, COUNT(*) AS n FROM store_products GROUP BY store'
        ).fetchall()}

        by_category = {r['category']: r['n'] for r in conn.execute(
            'SELECT category, COUNT(*) AS n FROM store_products GROUP BY category ORDER BY n DESC'
        ).fetchall()}

        # Time buckets — compare on KST date prefix of created_at ISO string.
        today_str   = _today_kst_date().isoformat()
        d7_str      = (_today_kst_date() - timedelta(days=6)).isoformat()
        d30_str     = (_today_kst_date() - timedelta(days=29)).isoformat()

        today_n = conn.execute(
            "SELECT COUNT(*) FROM store_products WHERE substr(created_at,1,10) = ?",
            (today_str,)
        ).fetchone()[0]
        d7_n = conn.execute(
            "SELECT COUNT(*) FROM store_products WHERE substr(created_at,1,10) >= ?",
            (d7_str,)
        ).fetchone()[0]
        d30_n = conn.execute(
            "SELECT COUNT(*) FROM store_products WHERE substr(created_at,1,10) >= ?",
            (d30_str,)
        ).fetchone()[0]

        contributors_n = conn.execute(
            "SELECT COUNT(DISTINCT user_id) FROM store_products WHERE user_id != ''"
        ).fetchone()[0]

        with_photo = conn.execute(
            "SELECT COUNT(*) FROM store_products WHERE photo_path != '' AND photo_path IS NOT NULL"
        ).fetchone()[0]

        return jsonify({
            'total': total,
            'by_verdict': by_verdict,
            'by_store': by_store,
            'by_category': by_category,
            'today': today_n,
            'last_7d': d7_n,
            'last_30d': d30_n,
            'contributors': contributors_n,
            'with_photo': with_photo,
            'without_photo': total - with_photo,
        })
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# DAILY counts — for chart, last 30 days
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/daily')
@check_auth
def daily():
    conn = get_db()
    try:
        rows = conn.execute('''
            SELECT substr(created_at,1,10) AS day, COUNT(*) AS n
            FROM store_products
            WHERE substr(created_at,1,10) >= ?
            GROUP BY day
            ORDER BY day ASC
        ''', ((_today_kst_date() - timedelta(days=29)).isoformat(),)).fetchall()

        bucket = {r['day']: r['n'] for r in rows}
        out = []
        for i in range(29, -1, -1):
            d = (_today_kst_date() - timedelta(days=i)).isoformat()
            out.append({'day': d, 'count': bucket.get(d, 0)})
        return jsonify({'days': out})
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# PRODUCTS — list with filters + pagination
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/products')
@check_auth
def list_products():
    conn = get_db()
    try:
        # Filters
        f_store    = request.args.get('store', '').strip()
        f_category = request.args.get('category', '').strip()
        f_verdict  = request.args.get('verdict', '').strip()
        f_user     = request.args.get('userId', '').strip()
        f_search   = request.args.get('q', '').strip()
        f_no_photo = request.args.get('no_photo') == '1'
        f_from     = request.args.get('from', '').strip()   # YYYY-MM-DD
        f_to       = request.args.get('to', '').strip()     # YYYY-MM-DD

        sort = request.args.get('sort', 'newest')           # newest | oldest
        try:
            page  = max(1, int(request.args.get('page', '1')))
        except ValueError:
            page = 1
        try:
            per   = min(200, max(1, int(request.args.get('per', '50'))))
        except ValueError:
            per = 50

        where = []
        params = []

        if f_store and f_store in ALLOWED_STORES:
            where.append('store = ?')
            params.append(f_store)
        if f_category and f_category in ALLOWED_CATEGORIES:
            where.append('category = ?')
            params.append(f_category)
        if f_verdict and f_verdict in ALLOWED_VERDICTS:
            where.append('verdict = ?')
            params.append(f_verdict)
        if f_user:
            where.append('user_id = ?')
            params.append(f_user)
        if f_search:
            like = f'%{f_search}%'
            where.append('(barcode LIKE ? OR name_korean LIKE ? OR name_english LIKE ?)')
            params.extend([like, like, like])
        if f_no_photo:
            where.append("(photo_path IS NULL OR photo_path = '')")
        if f_from:
            where.append('substr(created_at,1,10) >= ?')
            params.append(f_from)
        if f_to:
            where.append('substr(created_at,1,10) <= ?')
            params.append(f_to)

        where_sql = (' WHERE ' + ' AND '.join(where)) if where else ''
        order_sql = ' ORDER BY created_at ' + ('ASC' if sort == 'oldest' else 'DESC')
        limit_sql = ' LIMIT ? OFFSET ?'

        total = conn.execute(
            f'SELECT COUNT(*) FROM store_products{where_sql}', params
        ).fetchone()[0]

        rows = conn.execute(
            f'SELECT * FROM store_products{where_sql}{order_sql}{limit_sql}',
            params + [per, (page - 1) * per]
        ).fetchall()

        return jsonify({
            'total': total,
            'page': page,
            'per': per,
            'pages': max(1, (total + per - 1) // per),
            'products': [_row_to_dict(r) for r in rows],
        })
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# PRODUCT — get / edit / delete
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/product/<public_id>', methods=['GET'])
@check_auth
def get_product(public_id):
    conn = get_db()
    try:
        row = conn.execute(
            'SELECT * FROM store_products WHERE public_id = ?', (public_id,)
        ).fetchone()
        if not row:
            return jsonify({'error': 'Not found'}), 404
        return jsonify(_row_to_dict(row))
    finally:
        conn.close()


@admin_store_bp.route('/api/product/<public_id>', methods=['PUT'])
@check_auth
def edit_product(public_id):
    """Admin edit — no ownership check. Can move between stores, fix typos, etc."""
    data = request.get_json() or {}
    conn = get_db()
    try:
        row = conn.execute(
            'SELECT * FROM store_products WHERE public_id = ?', (public_id,)
        ).fetchone()
        if not row:
            return jsonify({'error': 'Not found'}), 404

        barcode  = (data.get('barcode')  or row['barcode']).strip()
        store    = (data.get('store')    or row['store']).strip()
        category = (data.get('category') or row['category']).strip()

        if not barcode:
            return jsonify({'error': 'barcode required'}), 400
        if store not in ALLOWED_STORES:
            return jsonify({'error': f'Invalid store: {store}'}), 400
        if category not in ALLOWED_CATEGORIES:
            return jsonify({'error': f'Invalid category: {category}'}), 400

        pork         = 1 if data.get('pork')        else 0
        alcohol      = 1 if data.get('alcohol')     else 0
        meat         = 1 if data.get('meat')        else 0
        seafood      = 1 if data.get('seafood')     else 0
        same_factory = 1 if data.get('sameFactory') else 0
        all_halal    = 1 if data.get('allHalal')    else 0
        ambiguous_ingredient = 1 if data.get('ambiguousIngredient') else 0

        verdict = _determine_verdict(
            bool(pork), bool(alcohol), bool(meat), bool(seafood),
            bool(same_factory), bool(all_halal), bool(ambiguous_ingredient)
        )
        if verdict is None:
            return jsonify({'error': 'At least one flag required', 'code': 'NO_FLAG'}), 400

        # 'Boshqa' = "not known at any store": refuse it when the barcode
        # already exists at another store (same rule as the public API).
        if store == NO_STORE_KEY:
            conflict = spa._nostore_conflict(conn, barcode, exclude_public_id=public_id)
            if conflict:
                return jsonify({
                    'error': 'This barcode already exists at another store; '
                             "it can't also be 'Boshqa'.",
                    'code': 'EXISTS_ELSEWHERE',
                    'where': conflict['where'],
                }), 409

        # Text fields: only the keys sent are changed; others keep their value.
        texts = {}
        for key, col, maxlen in TEXT_FIELDS:
            if key in data:
                texts[col] = str(data.get(key) or '').strip()[:maxlen]
        text_sql = ''.join(f', {col} = ?' for col in texts)

        try:
            conn.execute(f'''
                UPDATE store_products
                SET barcode = ?, store = ?, category = ?,
                    pork = ?, alcohol = ?, meat = ?, seafood = ?,
                    same_factory = ?, all_halal = ?, ambiguous_ingredient = ?,
                    verdict = ?, updated_at = ?{text_sql}
                WHERE public_id = ?
            ''', (barcode, store, category,
                  pork, alcohol, meat, seafood, same_factory, all_halal,
                  ambiguous_ingredient, verdict, _now_kst_iso(),
                  *texts.values(), public_id))
            _audit_admin(conn, 'admin_edit', row['id'], public_id)
            conn.commit()
        except sqlite3.IntegrityError:
            return jsonify({
                'error': 'Another entry already exists for this (barcode, store).',
                'code': 'DUPLICATE'
            }), 409

        updated = conn.execute(
            'SELECT * FROM store_products WHERE public_id = ?', (public_id,)
        ).fetchone()
        return jsonify({'success': True, 'product': _row_to_dict(updated)})
    finally:
        conn.close()


@admin_store_bp.route('/api/product/<public_id>', methods=['DELETE'])
@check_auth
def delete_product(public_id):
    conn = get_db()
    try:
        row = conn.execute(
            'SELECT * FROM store_products WHERE public_id = ?', (public_id,)
        ).fetchone()
        if not row:
            return jsonify({'error': 'Not found'}), 404

        photo_path = row['photo_path']
        conn.execute('DELETE FROM store_products WHERE public_id = ?', (public_id,))
        _audit_admin(conn, 'admin_delete', row['id'], public_id)
        conn.commit()

        still_referenced = _photo_refcount(conn, photo_path) > 0
        if photo_path and not still_referenced:
            _delete_photo_file(photo_path)

        return jsonify({'success': True})
    finally:
        conn.close()


@admin_store_bp.route('/api/bulk-delete', methods=['POST'])
@check_auth
def bulk_delete():
    data = request.get_json() or {}
    public_ids = data.get('publicIds') or []
    if not isinstance(public_ids, list) or not public_ids:
        return jsonify({'error': 'publicIds list required'}), 400
    if len(public_ids) > 500:
        return jsonify({'error': 'Max 500 per request'}), 400

    conn = get_db()
    try:
        placeholders = ','.join('?' * len(public_ids))
        rows = conn.execute(
            f'SELECT id, public_id, photo_path FROM store_products WHERE public_id IN ({placeholders})',
            public_ids
        ).fetchall()
        if not rows:
            return jsonify({'success': True, 'deleted': 0})

        photo_paths = list({r['photo_path'] for r in rows if r['photo_path']})

        conn.execute(
            f'DELETE FROM store_products WHERE public_id IN ({placeholders})',
            public_ids
        )
        for r in rows:
            _audit_admin(conn, 'admin_delete', r['id'], r['public_id'])
        conn.commit()

        # Photo cleanup — only delete files with zero remaining refs
        for path in photo_paths:
            if _photo_refcount(conn, path) == 0:
                _delete_photo_file(path)

        return jsonify({'success': True, 'deleted': len(rows)})
    finally:
        conn.close()


@admin_store_bp.route('/api/bulk-category', methods=['POST'])
@check_auth
def bulk_category():
    """Set one category on many rows (e.g. sorting the 'Other' pile)."""
    data = request.get_json() or {}
    public_ids = data.get('publicIds') or []
    category = (data.get('category') or '').strip()
    if not isinstance(public_ids, list) or not public_ids:
        return jsonify({'error': 'publicIds list required'}), 400
    if len(public_ids) > 500:
        return jsonify({'error': 'Max 500 per request'}), 400
    if category not in ALLOWED_CATEGORIES:
        return jsonify({'error': f'Invalid category: {category}'}), 400

    conn = get_db()
    try:
        placeholders = ','.join('?' * len(public_ids))
        rows = conn.execute(
            f'SELECT id, public_id FROM store_products '
            f'WHERE public_id IN ({placeholders}) AND category != ?',
            public_ids + [category]
        ).fetchall()
        if rows:
            ids = [r['public_id'] for r in rows]
            ph = ','.join('?' * len(ids))
            conn.execute(
                f'UPDATE store_products SET category = ?, updated_at = ? '
                f'WHERE public_id IN ({ph})',
                [category, _now_kst_iso()] + ids
            )
            for r in rows:
                _audit_admin(conn, 'admin_edit', r['id'], r['public_id'])
            conn.commit()
        return jsonify({'success': True, 'updated': len(rows)})
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# CONTRIBUTORS leaderboard
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/contributors')
@check_auth
def contributors():
    conn = get_db()
    try:
        rows = conn.execute('''
            SELECT
                user_id,
                COUNT(*) AS total,
                MAX(created_at) AS last_at,
                MIN(created_at) AS first_at,
                SUM(CASE WHEN verdict = 'joiz'     THEN 1 ELSE 0 END) AS joiz_n,
                SUM(CASE WHEN verdict = 'shubhali' THEN 1 ELSE 0 END) AS shubhali_n,
                SUM(CASE WHEN verdict = 'nojoiz'   THEN 1 ELSE 0 END) AS nojoiz_n
            FROM store_products
            WHERE user_id IS NOT NULL AND user_id != ''
            GROUP BY user_id
            ORDER BY total DESC
            LIMIT 200
        ''').fetchall()

        return jsonify({
            'contributors': [{
                'userId':    r['user_id'],
                'total':     r['total'],
                'lastAt':    r['last_at'],
                'firstAt':   r['first_at'],
                'joiz':      r['joiz_n'],
                'shubhali':  r['shubhali_n'],
                'nojoiz':    r['nojoiz_n'],
            } for r in rows]
        })
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# AUDIT log
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/audit')
@check_auth
def audit():
    conn = get_db()
    try:
        try:
            limit = min(500, max(1, int(request.args.get('limit', '100'))))
        except ValueError:
            limit = 100

        rows = conn.execute('''
            SELECT id, action, product_id, public_id, user_id, ip, user_agent, at
            FROM store_audit
            ORDER BY id DESC
            LIMIT ?
        ''', (limit,)).fetchall()

        return jsonify({
            'entries': [{
                'id':        r['id'],
                'action':    r['action'],
                'productId': r['product_id'],
                'publicId':  r['public_id'],
                'userId':    r['user_id'],
                'ip':        r['ip'],
                'ua':        (r['user_agent'] or '')[:80],
                'at':        r['at'],
            } for r in rows]
        })
    except sqlite3.OperationalError:
        # store_audit may not exist on older deployments
        return jsonify({'entries': []})
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# CSV export
# ══════════════════════════════════════════════════════════════════════════════
@admin_store_bp.route('/api/export.csv')
@check_auth
def export_csv():
    conn = get_db()
    try:
        rows = conn.execute(
            'SELECT * FROM store_products ORDER BY created_at DESC'
        ).fetchall()

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            'id', 'public_id', 'barcode', 'store', 'category',
            'verdict', 'pork', 'alcohol', 'meat', 'seafood',
            'same_factory', 'all_halal', 'ambiguous_ingredient', 'photo_path',
            'user_id', 'created_at', 'updated_at',
            'name_korean', 'name_english', 'ingredients', 'allergy_info', 'reason',
        ])
        for r in rows:
            try:
                all_halal = r['all_halal']
            except (IndexError, KeyError):
                all_halal = 0
            try:
                ambiguous_ingredient = r['ambiguous_ingredient']
            except (IndexError, KeyError):
                ambiguous_ingredient = 0
            w.writerow([
                r['id'], r['public_id'], r['barcode'], r['store'], r['category'],
                r['verdict'], r['pork'], r['alcohol'], r['meat'], r['seafood'],
                r['same_factory'], all_halal, ambiguous_ingredient, r['photo_path'] or '',
                r['user_id'] or '', r['created_at'], r['updated_at'],
                _col(r, 'name_korean'), _col(r, 'name_english'),
                _col(r, 'ingredients'), _col(r, 'allergy_info'), _col(r, 'reason'),
            ])

        csv_data = buf.getvalue()
        ts = datetime.now(KST).strftime('%Y%m%d_%H%M')
        return Response(
            csv_data,
            mimetype='text/csv',
            headers={'Content-Disposition': f'attachment; filename=store_products_{ts}.csv'}
        )
    finally:
        conn.close()