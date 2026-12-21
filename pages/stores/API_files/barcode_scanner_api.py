"""
barcode_scanner_api.py — Flask Blueprints for Halal Product DB

Two blueprints in this file:

  1. barcode_scanner_bp   — USER-FACING read endpoints (no auth)
       GET /api/scanner/product/<barcode>
       GET /api/scanner/discover
       GET /api/scanner/photo/<path:filepath>

  2. admin_main_products_bp — RETIRED. Every /admin/products/* URL redirects
       to /admin/store/panel (products now live in store_products).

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

import os
import sqlite3
from datetime import datetime, timezone, timedelta
from flask import Blueprint, jsonify, redirect, request, send_from_directory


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
# USER-FACING WRITE: ADD PRODUCT (deprecated no-store path)
# ════════════════════════════════════════════════════════════════════════════
#
# Kept for old clients only; writes into store_products (store='Boshqa') and
# store_products/photos/ — see the docstring below. Nothing writes to
# `products` or data/scanner/photos/ anymore.

# Folder of photos uploaded by the old no-store flow (still read by the
# legacy delete endpoint below).
_SCANNER_PHOTOS_SUBDIR = 'scanner/photos'  # under LOCAL_PHOTOS_DIR


@barcode_scanner_bp.route('/api/scanner/product/add', methods=['POST'])
def add_product_public():
    """
    DEPRECATED compatibility endpoint for the old no-store ("+ Boshqa") flow.

    The current collector posts to /api/store/product/add with store='Boshqa'.
    This route only exists for old callers (cached copies of the collector,
    the old NO_STORE_OPTION page). Since the products -> store_products
    merge it no longer touches `products`: it writes a store_products row
    with store='Boshqa' and saves the photo in store_products/photos/,
    exactly like the store endpoint. Responses keep the old shape so old
    clients still render them.

    Request JSON (old shape):
      barcode, category, pork, alcohol, meat, seafood, sameFactory,
      ambiguousIngredient, photo (base64 data URL, required)
      optional: nameKorean, nameEnglish, ingredients, allergyInfo, reason, userId
    """
    import uuid
    import store_products_api as spa
    from store_config import NO_STORE_KEY, ALLOWED_CATEGORIES, OTHER_CATEGORY

    data = request.get_json(silent=True) or {}
    barcode = (data.get('barcode') or '').strip()
    if not barcode:
        return jsonify({'success': False, 'error': 'barcode required'}), 400
    photo = data.get('photo')
    if not photo:
        return jsonify({'success': False, 'error': 'photo required'}), 400

    category = (data.get('category') or '').strip()
    if category not in ALLOWED_CATEGORIES:
        category = OTHER_CATEGORY

    pork    = 1 if data.get('pork') else 0
    alcohol = 1 if data.get('alcohol') else 0
    meat    = 1 if data.get('meat') else 0
    seafood = 1 if data.get('seafood') else 0
    same_factory = 1 if data.get('sameFactory') else 0
    ambiguous = 1 if data.get('ambiguousIngredient') else 0
    # Old clients don't send allHalal: "nothing flagged" means all halal.
    all_halal = 0 if (pork or alcohol or meat or seafood or same_factory or ambiguous) else 1
    verdict = spa._determine_verdict(bool(pork), bool(alcohol), bool(meat), bool(seafood),
                                     bool(same_factory), bool(all_halal), bool(ambiguous))
    user_id = str(data.get('userId') or '').strip()
    texts = {
        'name_korean':  (data.get('nameKorean')  or '').strip() or None,
        'name_english': (data.get('nameEnglish') or '').strip() or None,
        'ingredients':  (data.get('ingredients') or '').strip() or None,
        'allergy_info': (data.get('allergyInfo') or '').strip() or None,
        'reason':       (data.get('reason')      or '').strip() or None,
    }

    conn = spa.get_db()   # also makes sure the descriptive columns exist
    try:
        # Same rule as the store endpoint for Boshqa: refuse if the barcode is
        # already at any store or still in the legacy products table.
        conflict = spa._nostore_conflict(conn, barcode)
        if conflict:
            existing = conflict['product']
            return jsonify({
                'success': False,
                'error': 'Already in database',
                'existsInStore': conflict['where'] == 'store',
                'existsInMain':  conflict['where'] == 'main',
                'existingProduct': _store_dict_to_old_shape(existing) if existing else None,
            }), 409

        try:
            photo_path = spa._save_photo(barcode, photo)   # -> store_products/photos/
        except Exception:
            return jsonify({'success': False, 'error': 'Invalid photo data'}), 400

        public_id = str(uuid.uuid4())
        now = spa._now_kst().isoformat()
        cols = ', '.join(texts)
        try:
            cur = conn.execute(f'''
                INSERT INTO store_products
                (public_id, barcode, store, category, photo_path,
                 pork, alcohol, meat, seafood, same_factory, all_halal,
                 ambiguous_ingredient, verdict, user_id, created_at, updated_at, {cols})
                VALUES ({', '.join('?' * (16 + len(texts)))})
            ''', (public_id, barcode, NO_STORE_KEY, category, photo_path,
                  pork, alcohol, meat, seafood, same_factory, all_halal,
                  ambiguous, verdict, user_id, now, now, *texts.values()))
            spa._audit(conn, 'add_legacy_endpoint', cur.lastrowid, public_id, user_id)
            conn.commit()
        except sqlite3.IntegrityError:
            spa._delete_photo_file(photo_path)
            return jsonify({'success': False, 'error': 'Already in database (race)',
                            'existsInStore': True, 'existsInMain': False,
                            'existingProduct': None}), 409

        row = conn.execute('SELECT * FROM store_products WHERE public_id = ?', (public_id,)).fetchone()
        return jsonify({'success': True, 'product': _store_dict_to_old_shape(spa._row_to_dict(row))}), 201
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


def _store_dict_to_old_shape(p):
    """store_products dict -> the old /api/scanner/product response shape
    (halol/harom/shubhali vocabulary) that old clients expect."""
    vmap = {'joiz': 'halol', 'nojoiz': 'harom', 'shubhali': 'shubhali'}
    return {
        'found':        True,
        'id':           p.get('publicId'),
        'name':         p.get('name') or '',
        'nameEnglish':  p.get('nameEnglish') or '',
        'barcode':      p.get('barcode') or '',
        'image':        p.get('image') or '',
        'pork':         p.get('pork'),
        'alcohol':      p.get('alcohol'),
        'meat':         p.get('meat'),
        'seafood':      p.get('seafood'),
        'sameFactory':  p.get('sameFactory'),
        'ambiguousIngredient': p.get('ambiguousIngredient'),
        'verdict':      vmap.get(p.get('verdict'), 'shubhali'),
        'ingredients':  p.get('ingredients') or '',
        'allergyInfo':  p.get('allergyInfo') or '',
        'category':     p.get('category') or '',
        'summaryUzb':   '',
        'userId':       p.get('userId') or None,
        'store':        p.get('store'),
    }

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
# ADMIN: RETIRED
# ════════════════════════════════════════════════════════════════════════════
# The `products` table was migrated into store_products (store='Boshqa'), so
# the separate products admin is gone. The blueprint object is kept only so
# places_api_protected.py can keep importing/registering it unchanged; every
# old URL now redirects to the single store admin panel.

@admin_main_products_bp.route('/')
@admin_main_products_bp.route('/panel')
@admin_main_products_bp.route('/<path:_rest>')
def panel(_rest=None):
    return redirect('/admin/store/panel', code=302)
