"""
barcode_scanner_api.py — Flask Blueprints for Halal Product DB

Two blueprints in this file:

  1. barcode_scanner_bp   — USER-FACING read endpoints (no auth)
       GET /api/scanner/product/<barcode>
       GET /api/scanner/discover
       GET /api/scanner/photo/<path:filepath>

  2. admin_main_products_bp — ADMIN CRUD (session-auth via 'admin_authenticated')
       GET    /admin/products/                       → serve admin HTML
       GET    /admin/products/panel                  → same
       GET    /admin/products/api/stats              → overview counts
       GET    /admin/products/api/list               → paginated/filtered list
       GET    /admin/products/api/product/<id>       → single product
       PUT    /admin/products/api/product/<id>       → edit (regens summary)
       DELETE /admin/products/api/product/<id>       → delete
       POST   /admin/products/api/bulk-delete        → bulk delete by id list
       GET    /admin/products/api/categories         → distinct content_desc3 + counts
       POST   /admin/products/api/categories/merge   → bulk rename category values
       GET    /admin/products/api/audit              → recent audit entries
       GET    /admin/products/api/export.csv         → full CSV dump

Register in main app:
    from barcode_scanner_api import barcode_scanner_bp, admin_main_products_bp
    app.register_blueprint(barcode_scanner_bp)
    app.register_blueprint(admin_main_products_bp)

The OLD submissions workflow is DEAD. Run migrate_products_db.py once before
deploying this file.

Database: products.sqlite (table: products; audit: products_audit;
                           store admin lives in same DB under store_*).

Photos served via /api/scanner/photo/<path>:
  - Legacy paths: 'scanner/photos/<barcode>_<timestamp>.jpg'  (from old approve flow)
  - Local image_path: 'images/product_<n>.png'                (legacy import)
  - http(s)://... URLs are returned as-is, no proxying.
"""

import csv
import io
import os
import sqlite3
from datetime import datetime, timezone, timedelta
from functools import wraps
from flask import Blueprint, Response, jsonify, request, send_from_directory, session


# ════════════════════════════════════════════════════════════════════════════
# CONFIG
# ════════════════════════════════════════════════════════════════════════════

DB_PATH = '/home/ubuntu/vegukin_api/data/products.sqlite'
LOCAL_PHOTOS_DIR = '/home/ubuntu/vegukin_api/data'

KST = timezone(timedelta(hours=9))

# content_desc3 in the legacy data has 1.7k distinct values, many garbage.
# Admin can type any free-form category value — no closed enum enforced,
# because legacy data already violates any closed set.


# ════════════════════════════════════════════════════════════════════════════
# BLUEPRINTS
# ════════════════════════════════════════════════════════════════════════════

barcode_scanner_bp     = Blueprint('barcode_scanner', __name__)
admin_main_products_bp = Blueprint('admin_main_products', __name__,
                                   url_prefix='/admin/products')


# ════════════════════════════════════════════════════════════════════════════
# DB + AUTH HELPERS
# ════════════════════════════════════════════════════════════════════════════

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def check_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get('admin_authenticated'):
            return jsonify({'error': 'Unauthorized'}), 401
        return f(*args, **kwargs)
    return decorated


def _now_kst_iso():
    return datetime.now(KST).isoformat()


# ════════════════════════════════════════════════════════════════════════════
# DOMAIN HELPERS — summary parsing/generation, verdict logic
# ════════════════════════════════════════════════════════════════════════════

def _parse_summary(summary):
    """
    Parse summary text blob into flag booleans. Tolerates \\r\\n variants.

    Note: the meat check looks for the literal canonical phrase rather than
    just `'Other meat' in s and 'in it' in s`, which has a false-positive bug
    on legacy rows like 'No Other meat (Beef or Chicken)\\nSeafood in it' —
    'Other meat' appears (negated) and 'in it' appears (for seafood), so the
    weaker check returns True. Match the positive assertion only.
    """
    if not summary:
        return {'pork': False, 'alcohol': False, 'meat': False, 'seafood': False}
    s = summary.replace('\r\n', '\n')
    return {
        'pork':    'Pork in it' in s,
        'alcohol': 'Alcohol in it' in s,
        'meat':    'Other meat (Beef or Chicken) in it' in s,
        'seafood': 'Seafood in it' in s,
    }


def _determine_verdict(pork, alcohol, meat, seafood, same_factory, ambiguous=False):
    """
      harom    → any haram flag present
      shubhali → all clean but same_factory=1 OR ambiguous=1
      halol    → all clean and same_factory=0 and ambiguous=0
    """
    if pork or alcohol or meat or seafood:
        return 'harom'
    if same_factory or ambiguous:
        return 'shubhali'
    return 'halol'


def _make_summary_en(pork, alcohol, meat, seafood):
    """Generate canonical English summary string (matches read-API parser)."""
    return '\n'.join([
        'Pork in it'                              if pork    else 'No Pork',
        'Alcohol in it'                           if alcohol else 'No Alcohol',
        'Other meat (Beef or Chicken) in it'      if meat    else 'No Other meat (Beef or Chicken)',
        'Seafood in it'                           if seafood else 'No Seafood',
    ])


def _make_summary_uzb(pork, alcohol, meat, seafood):
    """Generate Uzbek display summary."""
    return '\n'.join([
        "❌ Cho'chqa mahsulotlari qo'shilgan"          if pork    else "✅ Cho'chqa mahsulotlari qo'shilmagan",
        "❌ Alkogol mavjud"                            if alcohol else "✅ Alkogol mavjud emas",
        "❌ Boshqa go'sht (mol, qo'y, tovuq) qo'shilgan" if meat    else "✅ Boshqa go'sht (mol, qo'y, tovuq) qo'shilmagan",
        "❌ Dengiz mahsulotlari qo'shilgan"            if seafood else "✅ Dengiz mahsulotlari qo'shilmagan",
    ])


def _resolve_image_url(img_link):
    """
    User-facing image URL resolver.
      - http(s) → return as-is (Firebase legacy)
      - any other non-empty value → serve via /api/scanner/photo/ (local file)
      - empty/null → empty string
    """
    if not img_link:
        return ''
    if img_link.startswith('http'):
        return img_link
    # Normalize Windows-style separators in legacy paths
    return f'/api/scanner/photo/{img_link.replace(chr(92), "/")}'


def _row_get(row, key, default=None):
    """Safe row accessor — returns default if column missing (handles pre-migration rows in tests)."""
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _row_to_product_public(row):
    """Shape used by user-facing scanner. Backward-compatible with old fields."""
    flags = _parse_summary(row['summary'])
    same_factory = str(row['Same_factory']) == '1'
    ambiguous = bool(_row_get(row, 'ambiguous_ingredient', 0))
    verdict = _determine_verdict(
        flags['pork'], flags['alcohol'], flags['meat'], flags['seafood'],
        same_factory, ambiguous
    )
    return {
        'found':        True,
        'name':         row['name_korean']  or '',
        'nameEnglish':  row['name_english'] or '',
        'barcode':      row['bar_code']     or '',
        'image':        _resolve_image_url(row['img_link']),
        'pork':         flags['pork'],
        'alcohol':      flags['alcohol'],
        'meat':         flags['meat'],
        'seafood':      flags['seafood'],
        'sameFactory':  same_factory,
        'ambiguousIngredient': ambiguous,
        'verdict':      verdict,
        'ingredients':  row['ingredients']  or '',
        'allergyInfo':  row['allergy_info'] or '',
        'category':     row['content_desc3'] or '',
        'summaryUzb':   row['summary_uzb']  or '',
        'userId':       _row_get(row, 'user_id'),
    }


def _row_to_admin(row):
    """Shape used by admin UI. Returns ALL columns + parsed flags + computed verdict."""
    flags = _parse_summary(row['summary'])
    same_factory = str(row['Same_factory']) == '1'
    ambiguous = bool(_row_get(row, 'ambiguous_ingredient', 0))
    verdict = _determine_verdict(
        flags['pork'], flags['alcohol'], flags['meat'], flags['seafood'],
        same_factory, ambiguous
    )
    return {
        'id':           row['id'],
        'barcode':      row['bar_code']     or '',
        'nameKorean':   row['name_korean']  or '',
        'nameEnglish':  row['name_english'] or '',
        'category':     row['content_desc3'] or '',
        'ingredients': row['ingredients']  or '',
        'allergyInfo': row['allergy_info'] or '',
        'reason':       row['reason']       or '',
        'imgLink':      row['img_link']     or '',
        
        'image':        _resolve_image_url(row['img_link']),
        'pork':         flags['pork'],
        'alcohol':      flags['alcohol'],
        'meat':         flags['meat'],
        'seafood':      flags['seafood'],
        'sameFactory':  same_factory,
        'ambiguousIngredient': ambiguous,
        'verdict':      verdict,
        'summary':      row['summary']     or '',
        'summaryUzb':   row['summary_uzb'] or '',
        'isUserSubmittedLegacy': (row['name_korean'] or '').startswith('User submitted'),
        'userId':       _row_get(row, 'user_id'),
        'createdAt':    _row_get(row, 'created_at'),
        'updatedAt':    _row_get(row, 'updated_at'),
    }


def _audit(conn, action, product_id, barcode, diff=None):
    """Insert an audit row. Best-effort — never raises."""
    try:
        ip = request.headers.get('X-Forwarded-For', request.remote_addr) or ''
        ua = (request.headers.get('User-Agent') or '')[:500]
        conn.execute('''
            INSERT INTO products_audit
                (action, product_id, barcode, user_id, ip, user_agent, diff, at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (action, product_id, barcode, 'admin', ip, ua, diff, _now_kst_iso()))
    except Exception:
        pass


# ════════════════════════════════════════════════════════════════════════════
# USER-FACING READ ENDPOINTS  (barcode_scanner_bp)
# ════════════════════════════════════════════════════════════════════════════

@barcode_scanner_bp.route('/api/scanner/product/<barcode>', methods=['GET'])
def get_product_public(barcode):
    """Look up a product by barcode."""
    conn = get_db()
    try:
        row = conn.execute(
            'SELECT * FROM products WHERE bar_code = ?', (barcode,)
        ).fetchone()
        if row:
            return jsonify(_row_to_product_public(row))
        return jsonify({'found': False, 'barcode': barcode})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@barcode_scanner_bp.route('/api/scanner/discover', methods=['GET'])
def discover_products():
    """Return random products per verdict class. count param: 1..10 (default 3)."""
    try:
        count = min(max(int(request.args.get('count', 3)), 1), 10)
    except ValueError:
        count = 3

    conn = get_db()
    try:
        results = {'halol': [], 'shubhali': [], 'harom': []}

        rows = conn.execute('''
            SELECT * FROM products
            WHERE summary NOT LIKE '%in it%'
              AND Same_factory = '0'
              AND ambiguous_ingredient = 0
              AND img_link LIKE 'http%'
            ORDER BY RANDOM() LIMIT ?
        ''', (count,)).fetchall()
        results['halol'] = [_row_to_product_public(r) for r in rows]

        rows = conn.execute('''
            SELECT * FROM products
            WHERE summary NOT LIKE '%in it%'
              AND (Same_factory = '1' OR ambiguous_ingredient = 1)
              AND img_link LIKE 'http%'
            ORDER BY RANDOM() LIMIT ?
        ''', (count,)).fetchall()
        results['shubhali'] = [_row_to_product_public(r) for r in rows]

        rows = conn.execute('''
            SELECT * FROM products
            WHERE (summary LIKE '%Pork in it%'
                OR summary LIKE '%Alcohol in it%'
                OR summary LIKE '%Other meat (Beef or Chicken) in it%'
                OR summary LIKE '%Seafood in it%')
              AND img_link LIKE 'http%'
            ORDER BY RANDOM() LIMIT ?
        ''', (count,)).fetchall()
        results['harom'] = [_row_to_product_public(r) for r in rows]

        return jsonify(results)
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@barcode_scanner_bp.route('/api/scanner/photo/<path:filepath>', methods=['GET'])
def serve_photo(filepath):
    """Serve locally stored photos from /data/. Path-traversal safe."""
    try:
        # Normalize and reject anything escaping LOCAL_PHOTOS_DIR
        full_path = os.path.normpath(os.path.join(LOCAL_PHOTOS_DIR, filepath))
        if not full_path.startswith(os.path.abspath(LOCAL_PHOTOS_DIR)):
            return jsonify({'error': 'Invalid path'}), 400
        if not os.path.isfile(full_path):
            return jsonify({'error': 'Photo not found'}), 404
        return send_from_directory(
            os.path.dirname(full_path),
            os.path.basename(full_path)
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ════════════════════════════════════════════════════════════════════════════
# USER-FACING WRITE: ADD PRODUCT (no-store path)
# ════════════════════════════════════════════════════════════════════════════
#
# Used by the new "Add without store" flow in the collector mini-app.
# Inserts directly into the `products` table (auto-approve).
#
# Duplicate-check rule (per user spec):
#   1. Check store_products.barcode — if found, reject with existsInStore=true
#   2. Check products.bar_code — if found, reject with existsInMain=true
#   3. Else INSERT and return the new product
#
# Photo handling:
#   - Accepts base64 dataURL in `photo` field
#   - Decoded and saved to data/scanner/photos/<barcode>_<unix-ts>.jpg
#   - The saved path goes into image_path (without "data/" prefix), so the
#     existing /api/scanner/photo/ serve endpoint finds it.

import base64
import re as _re

_SCANNER_PHOTOS_SUBDIR = 'scanner/photos'  # under LOCAL_PHOTOS_DIR


def _save_dataurl_photo(data_url, barcode):
    """
    Decode a base64 data URL and save under data/scanner/photos/.
    Returns the relative path stored in image_path (e.g. 'scanner/photos/xxx.jpg').
    Returns None if input invalid.
    """
    if not data_url or not isinstance(data_url, str):
        return None
    # data:image/jpeg;base64,XXXX
    m = _re.match(r'^data:image/(\w+);base64,(.+)$', data_url)
    if not m:
        return None
    ext = m.group(1).lower()
    if ext not in ('jpeg', 'jpg', 'png', 'webp'):
        return None
    if ext == 'jpeg':
        ext = 'jpg'
    try:
        raw = base64.b64decode(m.group(2))
    except Exception:
        return None
    if not raw or len(raw) > 10 * 1024 * 1024:  # 10MB cap
        return None

    out_dir = os.path.join(LOCAL_PHOTOS_DIR, _SCANNER_PHOTOS_SUBDIR)
    os.makedirs(out_dir, exist_ok=True)

    # Sanitize barcode for filename
    safe_bc = _re.sub(r'[^A-Za-z0-9_-]', '_', barcode or 'noscan')[:32]
    ts = int(datetime.now(KST).timestamp())
    filename = f'{safe_bc}_{ts}.{ext}'
    full = os.path.join(out_dir, filename)
    with open(full, 'wb') as f:
        f.write(raw)

    return f'{_SCANNER_PHOTOS_SUBDIR}/{filename}'


@barcode_scanner_bp.route('/api/scanner/product/add', methods=['POST'])
def add_product_public():
    """
    DEPRECATED — the "+ Boshqa" button now posts to /api/store/product/add
    with store='Boshqa' (see store_config.py). Kept only so stale cached
    clients don't break; anything it writes is picked up by
    migrate_nostore_to_store_products.py. Remove once nothing calls it.

    Public add endpoint for the no-store path. Auto-approves into `products`.

    Required JSON fields:
      barcode               (string)
      category              (string) — content_desc3
      pork, alcohol, meat, seafood, sameFactory, ambiguousIngredient  (bools)
      photo                 (base64 data URL) — required
    Optional:
      nameKorean, nameEnglish, ingredients, allergyInfo, reason, userId

    Returns 201 on success: {success: true, product: {...}}
    Returns 409 on duplicate:
      {success: false, error: '...', existsInStore: bool, existsInMain: bool,
       existingProduct: {...}}  (existingProduct only present if existsInMain)
    """
    data = request.get_json() or {}
    barcode = (data.get('barcode') or '').strip()
    if not barcode:
        return jsonify({'success': False, 'error': 'barcode required'}), 400

    photo = data.get('photo')
    if not photo:
        return jsonify({'success': False, 'error': 'photo required'}), 400

    conn = get_db()
    try:
        # 1. Check store_products (all stores, all rows)
        store_hit = conn.execute(
            'SELECT 1 FROM store_products WHERE barcode = ? LIMIT 1', (barcode,)
        ).fetchone()
        if store_hit:
            return jsonify({
                'success': False,
                'error': 'Already in store_products',
                'existsInStore': True,
                'existsInMain': False,
            }), 409

        # 2. Check products (main DB)
        main_hit = conn.execute(
            'SELECT * FROM products WHERE bar_code = ? LIMIT 1', (barcode,)
        ).fetchone()
        if main_hit:
            return jsonify({
                'success': False,
                'error': 'Already in main products',
                'existsInStore': False,
                'existsInMain': True,
                'existingProduct': _row_to_product_public(main_hit),
            }), 409

        # 3. Save photo before insert (cheap, reversible if insert fails)
        image_path = _save_dataurl_photo(photo, barcode)
        if not image_path:
            return jsonify({'success': False, 'error': 'Invalid photo data'}), 400

        # 4. Build row
        pork    = 1 if data.get('pork') else 0
        alcohol = 1 if data.get('alcohol') else 0
        meat    = 1 if data.get('meat') else 0
        seafood = 1 if data.get('seafood') else 0
        same_factory_str = '1' if data.get('sameFactory') else '0'
        ambiguous_int = 1 if data.get('ambiguousIngredient') else 0

        summary_en  = _make_summary_en(pork, alcohol, meat, seafood)
        summary_uzb = _make_summary_uzb(pork, alcohol, meat, seafood)

        name_korean  = (data.get('nameKorean')  or '').strip() or None
        name_english = (data.get('nameEnglish') or '').strip() or None
        category     = (data.get('category')    or '').strip() or None
        ingredients  = (data.get('ingredients') or '').strip() or None
        allergy_info = (data.get('allergyInfo') or '').strip() or None
        reason       = (data.get('reason')      or '').strip() or None

        user_id = (data.get('userId') or '').strip() or None
        now = _now_kst_iso()

        try:
            cur = conn.execute('''
                INSERT INTO products (
                    bar_code, name_korean, name_english, content_desc3,
                    summary, summary_uzb, ingredients, allergy_info, reason,
                    img_link, Same_factory, ambiguous_ingredient,
                    user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                barcode, name_korean, name_english, category,
                summary_en, summary_uzb, ingredients, allergy_info, reason,
                image_path, same_factory_str, ambiguous_int,
                user_id, now, now,
            ))
            new_id = cur.lastrowid
        except sqlite3.IntegrityError:
            # Race: someone inserted same barcode between our check and our insert
            # Clean up the photo we wrote and report duplicate
            try:
                os.remove(os.path.join(LOCAL_PHOTOS_DIR, image_path))
            except Exception:
                pass
            existing = conn.execute(
                'SELECT * FROM products WHERE bar_code = ? LIMIT 1', (barcode,)
            ).fetchone()
            return jsonify({
                'success': False,
                'error': 'Already in main products (race)',
                'existsInStore': False,
                'existsInMain': True,
                'existingProduct': _row_to_product_public(existing) if existing else None,
            }), 409

        # 5. Audit (use the products_audit table)
        try:
            ip = request.headers.get('X-Forwarded-For', request.remote_addr) or ''
            ua = (request.headers.get('User-Agent') or '')[:500]
            conn.execute('''
                INSERT INTO products_audit
                    (action, product_id, barcode, user_id, ip, user_agent, diff, at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', ('public_add', new_id, barcode, str(user_id or 'public-add'), ip, ua,
                  f'no-store add: cat={category!r} flags=p{pork}a{alcohol}m{meat}s{seafood} sf={same_factory_str} amb={ambiguous_int}',
                  now))
        except Exception:
            pass

        conn.commit()

        new_row = conn.execute('SELECT * FROM products WHERE id = ?', (new_id,)).fetchone()
        return jsonify({
            'success': True,
            'product': _row_to_product_public(new_row),
        }), 201
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# USER-FACING: MINE — list main-DB products owned by a user
# ════════════════════════════════════════════════════════════════════════════
#
# This is the data source for the Mine tab's *main-DB* half. The frontend
# combines this with /api/store/mine results.
#
# Verdict vocabulary on the wire is normalized to the existing store-side
# vocabulary (joiz/shubhali/nojoiz) so the frontend can render with a single
# label map. The mapping:
#   halol     → joiz
#   shubhali  → shubhali
#   harom     → nojoiz
#
# Output shape mirrors store_products Mine rows as closely as practical:
#   { publicId, barcode, store, category, verdict, image, createdAt,
#     userId, source: 'main',
#     pork, alcohol, meat, seafood, sameFactory, ambiguousIngredient,
#     allHalal (derived), name }
#
# `publicId` is the products.id stringified — the frontend uses this for
# delete routing and for the React key. The `source` field tells the frontend
# which delete endpoint to hit.

_VERDICT_TO_STORE_VOCAB = {
    'halol':    'joiz',
    'shubhali': 'shubhali',
    'harom':    'nojoiz',
}


def _row_to_mine_shape(row):
    """Reshape a products row into the Mine-tab card schema (normalized vocab)."""
    flags = _parse_summary(row['summary'])
    same_factory = str(row['Same_factory']) == '1'
    ambiguous = bool(_row_get(row, 'ambiguous_ingredient', 0))
    main_verdict = _determine_verdict(
        flags['pork'], flags['alcohol'], flags['meat'], flags['seafood'],
        same_factory, ambiguous,
    )
    store_verdict = _VERDICT_TO_STORE_VOCAB.get(main_verdict, 'joiz')
    all_halal = (not flags['pork'] and not flags['alcohol']
                 and not flags['meat'] and not flags['seafood']
                 and not same_factory and not ambiguous)
    return {
        'publicId':    str(row['id']),       # main-DB id as string
        'barcode':     row['bar_code'] or '',
        'store':       '🌐 Asosiy',           # surfaced in the store-name slot
        'category':    row['content_desc3'] or '',
        'verdict':     store_verdict,
        'image':       _resolve_image_url(row['img_link']),
        'createdAt':   _row_get(row, 'created_at'),
        'userId':      _row_get(row, 'user_id'),
        'source':      'main',
        'pork':        flags['pork'],
        'alcohol':     flags['alcohol'],
        'meat':        flags['meat'],
        'seafood':     flags['seafood'],
        'sameFactory': same_factory,
        'ambiguousIngredient': ambiguous,
        'allHalal':    all_halal,
        'name':        row['name_korean'] or row['name_english'] or '',
    }


@barcode_scanner_bp.route('/api/scanner/mine', methods=['GET'])
def list_my_main_products():
    """
    Returns main-DB products where user_id = ?.
    Frontend Mine tab merges this with /api/store/mine.
    """
    user_id = (request.args.get('userId') or '').strip()
    if not user_id:
        return jsonify({'products': []})

    conn = get_db()
    try:
        rows = conn.execute('''
            SELECT * FROM products
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
        ''', (user_id,)).fetchall()

        return jsonify({
            'count': len(rows),
            'products': [_row_to_mine_shape(r) for r in rows],
        })
    except Exception as e:
        return jsonify({'error': str(e), 'products': []}), 500
    finally:
        conn.close()


@barcode_scanner_bp.route('/api/scanner/product/<int:pid>', methods=['DELETE'])
def delete_my_main_product(pid):
    """
    Delete a main-DB product. Only the user who added it can delete it via
    this endpoint. Admin can still delete via the admin panel.
    """
    user_id = (request.args.get('userId') or '').strip()
    if not user_id:
        return jsonify({'success': False, 'error': 'userId required'}), 400

    conn = get_db()
    try:
        row = conn.execute(
            'SELECT id, bar_code, user_id, img_link FROM products WHERE id = ?',
            (pid,)
        ).fetchone()    
        if not row:
            return jsonify({'success': False, 'error': 'Not found'}), 404

        if (row['user_id'] or '') != user_id:
            return jsonify({'success': False, 'error': 'Forbidden'}), 403

        conn.execute('DELETE FROM products WHERE id = ?', (pid,))

        # Audit
        try:
            ip = request.headers.get('X-Forwarded-For', request.remote_addr) or ''
            ua = (request.headers.get('User-Agent') or '')[:500]
            conn.execute('''
                INSERT INTO products_audit
                    (action, product_id, barcode, user_id, ip, user_agent, diff, at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''', ('public_delete', pid, row['bar_code'], user_id, ip, ua,
                  'user-initiated delete from Mine', _now_kst_iso()))
        except Exception:
            pass

        # Best-effort photo cleanup (only if path is under scanner/photos/)
        ipath = row['img_link'] or ''
        if ipath.startswith(_SCANNER_PHOTOS_SUBDIR + '/'):
            try:
                os.remove(os.path.join(LOCAL_PHOTOS_DIR, ipath))
            except Exception:
                pass
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: PANEL PAGE
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/')
@admin_main_products_bp.route('/panel')
def panel():
    html_path = os.path.join(os.path.dirname(__file__), 'templates', 'admin_main_products.html')
    if os.path.exists(html_path):
        with open(html_path, 'r', encoding='utf-8') as f:
            return f.read()
    return "Place admin_main_products.html in the templates/ folder.", 404


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: STATS
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/api/stats')
@check_auth
def stats():
    conn = get_db()
    try:
        total = conn.execute('SELECT COUNT(*) FROM products').fetchone()[0]

        # Verdict breakdown is computed by parsing summary on each row.
        # 10k rows is small enough to do this in Python; SQL string matching
        # would lose accuracy on edge cases.
        rows = conn.execute(
            'SELECT summary, Same_factory, ambiguous_ingredient FROM products'
        ).fetchall()
        by_verdict = {'halol': 0, 'harom': 0, 'shubhali': 0}
        for r in rows:
            f = _parse_summary(r['summary'])
            sf = str(r['Same_factory']) == '1'
            amb = bool(r['ambiguous_ingredient'])
            v = _determine_verdict(f['pork'], f['alcohol'], f['meat'], f['seafood'], sf, amb)
            by_verdict[v] = by_verdict.get(v, 0) + 1

        by_same_factory = {
            '0': conn.execute("SELECT COUNT(*) FROM products WHERE Same_factory = '0'").fetchone()[0],
            '1': conn.execute("SELECT COUNT(*) FROM products WHERE Same_factory = '1'").fetchone()[0],
        }

        ambiguous_count = conn.execute(
            "SELECT COUNT(*) FROM products WHERE ambiguous_ingredient = 1"
        ).fetchone()[0]

        with_photo = conn.execute("""
                    SELECT COUNT(*) FROM products
                    WHERE img_link IS NOT NULL AND img_link != ''
                """).fetchone()[0]

        user_submitted_legacy = conn.execute(
            "SELECT COUNT(*) FROM products WHERE name_korean LIKE 'User submitted%'"
        ).fetchone()[0]

        no_category = conn.execute(
            "SELECT COUNT(*) FROM products WHERE content_desc3 IS NULL OR content_desc3 = ''"
        ).fetchone()[0]

        distinct_categories = conn.execute(
            "SELECT COUNT(DISTINCT content_desc3) FROM products WHERE content_desc3 IS NOT NULL AND content_desc3 != ''"
        ).fetchone()[0]

        return jsonify({
            'total': total,
            'by_verdict': by_verdict,
            'by_same_factory': by_same_factory,
            'ambiguous': ambiguous_count,
            'with_photo': with_photo,
            'without_photo': total - with_photo,
            'user_submitted_legacy': user_submitted_legacy,
            'no_category': no_category,
            'distinct_categories': distinct_categories,
        })
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: LIST WITH FILTERS + PAGINATION
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/api/list')
@check_auth
def list_products():
    """
    Filters (query params):
      q                — search across barcode / name_korean / name_english / ingredients
      verdict          — halol | harom | shubhali
      same_factory     — 0 | 1
      has_flag         — pork | alcohol | meat | seafood  (uses SQL LIKE on summary)
      photo            — yes | no | none  (default none)
      category         — exact match on content_desc3
      no_category      — '1' to filter rows with null/empty content_desc3
      user_submitted   — '1' to filter rows where name_korean LIKE 'User submitted%'
      from, to         — created_at YYYY-MM-DD (only matches rows with created_at set)
      sort             — newest | oldest | id_asc | id_desc  (default id_desc)
      page, per        — pagination (per max 200)
    """
    conn = get_db()
    try:
        q              = request.args.get('q', '').strip()
        verdict        = request.args.get('verdict', '').strip()
        same_factory   = request.args.get('same_factory', '').strip()
        has_flag       = request.args.get('has_flag', '').strip()
        photo          = request.args.get('photo', '').strip()
        category       = request.args.get('category', '').strip()
        no_category    = request.args.get('no_category') == '1'
        user_submitted = request.args.get('user_submitted') == '1'
        f_from         = request.args.get('from', '').strip()
        f_to           = request.args.get('to', '').strip()
        sort           = request.args.get('sort', 'id_desc')

        try:
            page = max(1, int(request.args.get('page', '1')))
        except ValueError:
            page = 1
        try:
            per  = min(200, max(1, int(request.args.get('per', '50'))))
        except ValueError:
            per = 50

        where, params = [], []

        if q:
            where.append("""(
                bar_code     LIKE ? OR
                name_korean  LIKE ? OR
                name_english LIKE ? OR
                ingredients  LIKE ?
            )""")
            like = f'%{q}%'
            params.extend([like, like, like, like])

        if same_factory in ('0', '1'):
            where.append("Same_factory = ?")
            params.append(same_factory)

        # verdict is computed; we push down a coarse SQL filter to cut row count first.
        # New rule: halol = no haram + same_factory=0 + ambiguous=0
        #          shubhali = no haram + (same_factory=1 OR ambiguous=1)
        if verdict == 'harom':
            where.append("summary LIKE '%in it%'")
        elif verdict == 'halol':
            where.append("summary NOT LIKE '%in it%'")
            where.append("Same_factory = '0'")
            where.append("ambiguous_ingredient = 0")
        elif verdict == 'shubhali':
            where.append("summary NOT LIKE '%in it%'")
            where.append("(Same_factory = '1' OR ambiguous_ingredient = 1)")

        if has_flag == 'pork':
            where.append("summary LIKE '%Pork in it%'")
        elif has_flag == 'alcohol':
            where.append("summary LIKE '%Alcohol in it%'")
        elif has_flag == 'meat':
            where.append("summary LIKE '%Other meat (Beef or Chicken) in it%'")
        elif has_flag == 'seafood':
            where.append("summary LIKE '%Seafood in it%'")
        elif has_flag == 'ambiguous':
            where.append("ambiguous_ingredient = 1")

        if photo == 'yes':
            where.append("img_link IS NOT NULL AND img_link != ''")
        elif photo == 'no':
            where.append("(img_link IS NULL OR img_link = '')")

        if category:
            where.append("content_desc3 = ?")
            params.append(category)

        if no_category:
            where.append("(content_desc3 IS NULL OR content_desc3 = '')")

        if user_submitted:
            where.append("name_korean LIKE 'User submitted%'")

        if f_from:
            where.append("substr(created_at,1,10) >= ?")
            params.append(f_from)
        if f_to:
            where.append("substr(created_at,1,10) <= ?")
            params.append(f_to)

        where_sql = (' WHERE ' + ' AND '.join(where)) if where else ''

        order_map = {
            'newest':  'created_at DESC NULLS LAST, id DESC',
            'oldest':  'created_at ASC  NULLS LAST, id ASC',
            'id_asc':  'id ASC',
            'id_desc': 'id DESC',
        }
        # SQLite supports NULLS LAST since 3.30
        order_sql = ' ORDER BY ' + order_map.get(sort, 'id DESC')

        total = conn.execute(
            f'SELECT COUNT(*) FROM products{where_sql}', params
        ).fetchone()[0]

        rows = conn.execute(
            f'SELECT * FROM products{where_sql}{order_sql} LIMIT ? OFFSET ?',
            params + [per, (page - 1) * per]
        ).fetchall()

        return jsonify({
            'total': total,
            'page':  page,
            'per':   per,
            'pages': max(1, (total + per - 1) // per),
            'products': [_row_to_admin(r) for r in rows],
        })
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: GET / EDIT / DELETE single product
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/api/product/<int:pid>', methods=['GET'])
@check_auth
def get_product_admin(pid):
    conn = get_db()
    try:
        row = conn.execute('SELECT * FROM products WHERE id = ?', (pid,)).fetchone()
        if not row:
            return jsonify({'error': 'Not found'}), 404
        return jsonify(_row_to_admin(row))
    finally:
        conn.close()


@admin_main_products_bp.route('/api/product/<int:pid>', methods=['PUT'])
@check_auth
def edit_product(pid):
    """
    Edit a product. Accepts:
      barcode, nameKorean, nameEnglish, category, ingredients, allergyInfo,
      reason, imgLink, imagePath, pork, alcohol, meat, seafood, sameFactory,
      ambiguousIngredient

    Side effects:
      - summary and summaryUzb are REGENERATED from flags
      - verdict is computed (not stored — derived on read)
      - updated_at set to now KST
      - audit row written
    """
    data = request.get_json() or {}
    conn = get_db()
    try:
        old = conn.execute('SELECT * FROM products WHERE id = ?', (pid,)).fetchone()
        if not old:
            return jsonify({'error': 'Not found'}), 404

        # Strings — fall back to existing value if not provided
        barcode      = (data.get('barcode')      if 'barcode'      in data else old['bar_code'])
        name_korean  = (data.get('nameKorean')   if 'nameKorean'   in data else old['name_korean'])
        name_english = (data.get('nameEnglish')  if 'nameEnglish'  in data else old['name_english'])
        category     = (data.get('category')     if 'category'     in data else old['content_desc3'])
        ingredients  = (data.get('ingredients')  if 'ingredients'  in data else old['ingredients'])
        allergy_info = (data.get('allergyInfo')  if 'allergyInfo'  in data else old['allergy_info'])
        reason       = (data.get('reason')       if 'reason'       in data else old['reason'])
        img_link     = (data.get('imgLink')      if 'imgLink'      in data else old['img_link'])
        
        # Normalize
        barcode = (barcode or '').strip()
        if not barcode:
            return jsonify({'error': 'barcode is required'}), 400

        # Flags — must always be present, but accept either form
        def flag(name, fallback_summary_key):
            if name in data:
                return 1 if data.get(name) else 0
            return 1 if _parse_summary(old['summary']).get(fallback_summary_key) else 0

        pork    = flag('pork',    'pork')
        alcohol = flag('alcohol', 'alcohol')
        meat    = flag('meat',    'meat')
        seafood = flag('seafood', 'seafood')

        if 'sameFactory' in data:
            same_factory_str = '1' if data.get('sameFactory') else '0'
        else:
            same_factory_str = str(old['Same_factory']) if old['Same_factory'] in ('0', '1') else '0'

        if 'ambiguousIngredient' in data:
            ambiguous_int = 1 if data.get('ambiguousIngredient') else 0
        else:
            ambiguous_int = int(_row_get(old, 'ambiguous_ingredient', 0) or 0)

        # Regenerate canonical summary blobs
        summary_en  = _make_summary_en(pork, alcohol, meat, seafood)
        summary_uzb = _make_summary_uzb(pork, alcohol, meat, seafood)

        # Compute the diff string for audit
        def diff_field(label, before, after):
            if (before or '') != (after or ''):
                b = (before or '')[:60]
                a = (after  or '')[:60]
                return f'{label}: {b!r} → {a!r}'
            return None

        diffs = []
        for label, b, a in [
            ('bar_code',     old['bar_code'],     barcode),
            ('name_korean',  old['name_korean'],  name_korean),
            ('name_english', old['name_english'], name_english),
            ('content_desc3', old['content_desc3'], category),
            ('ingredients',  old['ingredients'],  ingredients),
            ('allergy_info', old['allergy_info'], allergy_info),
            ('reason',       old['reason'],       reason),
            ('img_link',     old['img_link'],     img_link),
            
            ('Same_factory', str(old['Same_factory'] or ''), same_factory_str),
            ('ambiguous_ingredient', str(_row_get(old, 'ambiguous_ingredient', 0) or 0), str(ambiguous_int)),
            ('summary',      old['summary'],      summary_en),
        ]:
            d = diff_field(label, b, a)
            if d:
                diffs.append(d)
        diff_str = '\n'.join(diffs) if diffs else 'no field changes'

        try:
            conn.execute('''
                UPDATE products SET
                    bar_code      = ?,
                    name_korean   = ?,
                    name_english  = ?,
                    content_desc3 = ?,
                    ingredients   = ?,
                    allergy_info  = ?,
                    reason        = ?,
                    img_link      = ?,
                    
                    Same_factory  = ?,
                    ambiguous_ingredient = ?,
                    summary       = ?,
                    summary_uzb   = ?,
                    updated_at    = ?
                WHERE id = ?
            ''', (
                barcode, name_korean, name_english, category,
                ingredients, allergy_info, reason,
                img_link,
                same_factory_str,
                ambiguous_int,
                summary_en, summary_uzb,
                _now_kst_iso(),
                pid,
            ))
        except sqlite3.IntegrityError as e:
            # UNIQUE constraint on bar_code
            return jsonify({
                'error': f'Barcode already used by another product: {barcode}',
                'code': 'DUPLICATE_BARCODE',
            }), 409

        _audit(conn, 'edit', pid, barcode, diff_str)
        conn.commit()

        updated = conn.execute('SELECT * FROM products WHERE id = ?', (pid,)).fetchone()
        return jsonify({'success': True, 'product': _row_to_admin(updated)})
    finally:
        conn.close()


@admin_main_products_bp.route('/api/product/<int:pid>', methods=['DELETE'])
@check_auth
def delete_product(pid):
    conn = get_db()
    try:
        row = conn.execute('SELECT id, bar_code FROM products WHERE id = ?', (pid,)).fetchone()
        if not row:
            return jsonify({'error': 'Not found'}), 404

        conn.execute('DELETE FROM products WHERE id = ?', (pid,))
        _audit(conn, 'delete', pid, row['bar_code'])
        conn.commit()
        return jsonify({'success': True})
    finally:
        conn.close()


@admin_main_products_bp.route('/api/bulk-delete', methods=['POST'])
@check_auth
def bulk_delete():
    data = request.get_json() or {}
    ids = data.get('ids') or []
    if not isinstance(ids, list) or not ids:
        return jsonify({'error': 'ids list required'}), 400
    if len(ids) > 500:
        return jsonify({'error': 'Max 500 per request'}), 400

    # Sanitize: only ints
    try:
        ids = [int(x) for x in ids]
    except (ValueError, TypeError):
        return jsonify({'error': 'ids must be integers'}), 400

    conn = get_db()
    try:
        placeholders = ','.join('?' * len(ids))
        rows = conn.execute(
            f'SELECT id, bar_code FROM products WHERE id IN ({placeholders})',
            ids
        ).fetchall()
        if not rows:
            return jsonify({'success': True, 'deleted': 0})

        conn.execute(
            f'DELETE FROM products WHERE id IN ({placeholders})', ids
        )
        for r in rows:
            _audit(conn, 'delete', r['id'], r['bar_code'])
        conn.commit()
        return jsonify({'success': True, 'deleted': len(rows)})
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: CATEGORIES — cleanup tool for the 1.7k dirty content_desc3 values
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/api/categories')
@check_auth
def list_categories():
    """All distinct content_desc3 values with row counts. Sorted by count desc."""
    conn = get_db()
    try:
        rows = conn.execute('''
            SELECT
                COALESCE(content_desc3, '') AS value,
                COUNT(*) AS n
            FROM products
            GROUP BY content_desc3
            ORDER BY n DESC
        ''').fetchall()
        return jsonify({
            'categories': [{'value': r['value'], 'count': r['n']} for r in rows]
        })
    finally:
        conn.close()


@admin_main_products_bp.route('/api/categories/merge', methods=['POST'])
@check_auth
def merge_categories():
    """
    Bulk-rename category values.
    Payload: { from: [str, str, ...], to: "Canonical Name" }
    Sets content_desc3 = to where content_desc3 IN (from).
    """
    data = request.get_json() or {}
    src   = data.get('from') or []
    dest  = data.get('to')

    if not isinstance(src, list) or not src:
        return jsonify({'error': 'from list required'}), 400
    if dest is None:
        return jsonify({'error': 'to required'}), 400

    dest = str(dest).strip()
    # Allow empty string as a way to clear category — but require explicit confirmation
    if not dest and not data.get('allowEmpty'):
        return jsonify({
            'error': 'Empty target. Pass allowEmpty:true to clear.',
            'code': 'EMPTY_TARGET'
        }), 400

    src = [str(s) for s in src]
    if len(src) > 500:
        return jsonify({'error': 'Max 500 source values per request'}), 400

    conn = get_db()
    try:
        placeholders = ','.join('?' * len(src))

        # Affected rows BEFORE update — for audit count
        affected_rows = conn.execute(
            f'SELECT id, bar_code FROM products WHERE content_desc3 IN ({placeholders})',
            src
        ).fetchall()

        if not affected_rows:
            return jsonify({'success': True, 'updated': 0})

        conn.execute(
            f'UPDATE products SET content_desc3 = ?, updated_at = ? '
            f'WHERE content_desc3 IN ({placeholders})',
            [dest, _now_kst_iso()] + src
        )

        # Audit once per affected row — but with a shared diff string so it's traceable
        diff = f'category merge: {src!r} → {dest!r}'
        for r in affected_rows:
            _audit(conn, 'category_merge', r['id'], r['bar_code'], diff)
        conn.commit()

        return jsonify({'success': True, 'updated': len(affected_rows)})
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: AUDIT LOG
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/api/audit')
@check_auth
def audit_log():
    conn = get_db()
    try:
        try:
            limit = min(500, max(1, int(request.args.get('limit', '100'))))
        except ValueError:
            limit = 100

        rows = conn.execute('''
            SELECT id, action, product_id, barcode, user_id, ip, user_agent, diff, at
            FROM products_audit
            ORDER BY id DESC
            LIMIT ?
        ''', (limit,)).fetchall()

        return jsonify({
            'entries': [{
                'id':        r['id'],
                'action':    r['action'],
                'productId': r['product_id'],
                'barcode':   r['barcode'],
                'userId':    r['user_id'],
                'ip':        r['ip'],
                'ua':        (r['user_agent'] or '')[:80],
                'diff':      r['diff'] or '',
                'at':        r['at'],
            } for r in rows]
        })
    except sqlite3.OperationalError:
        return jsonify({'entries': []})
    finally:
        conn.close()


# ════════════════════════════════════════════════════════════════════════════
# ADMIN: CSV EXPORT
# ════════════════════════════════════════════════════════════════════════════

@admin_main_products_bp.route('/api/export.csv')
@check_auth
def export_csv():
    conn = get_db()
    try:
        rows = conn.execute('SELECT * FROM products ORDER BY id ASC').fetchall()

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([
            'id', 'bar_code', 'name_korean', 'name_english', 'content_desc3',
            'verdict', 'pork', 'alcohol', 'meat', 'seafood', 'Same_factory',
            'ambiguous_ingredient',
            'summary', 'summary_uzb', 'ingredients', 'allergy_info', 'reason',
            'img_link', 'created_at', 'updated_at',
        ])
        for r in rows:
            flags = _parse_summary(r['summary'])
            sf = str(r['Same_factory']) == '1'
            amb = bool(_row_get(r, 'ambiguous_ingredient', 0))
            v = _determine_verdict(flags['pork'], flags['alcohol'],
                                   flags['meat'], flags['seafood'], sf, amb)
            w.writerow([
                r['id'], r['bar_code'] or '', r['name_korean'] or '',
                r['name_english'] or '', r['content_desc3'] or '',
                v,
                1 if flags['pork'] else 0,
                1 if flags['alcohol'] else 0,
                1 if flags['meat'] else 0,
                1 if flags['seafood'] else 0,
                r['Same_factory'] or '',
                1 if amb else 0,
                r['summary'] or '', r['summary_uzb'] or '',
                r['ingredients'] or '', r['allergy_info'] or '',
                r['reason'] or '',
                r['img_link'] or '',
                _row_get(r, 'created_at') or '',
                _row_get(r, 'updated_at') or '',
            ])

        ts = datetime.now(KST).strftime('%Y%m%d_%H%M')
        return Response(
            buf.getvalue(),
            mimetype='text/csv',
            headers={'Content-Disposition': f'attachment; filename=products_{ts}.csv'},
        )
    finally:
        conn.close()
