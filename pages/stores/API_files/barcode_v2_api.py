"""
Barcode v2 API — Flask Blueprint
=================================
Unified barcode lookup + store browse endpoints.

Data sources (in precedence order):
    1. store_products  — user-submitted, store-tagged (primary)
    2. products        — legacy curated DB (fallback)

Vocabulary: all responses normalized to joiz / shubhali / nojoiz.

Import into your main Flask app:
    from barcode_v2_api import barcode_v2_bp
    app.register_blueprint(barcode_v2_bp)
"""

from flask import Blueprint, request, jsonify
import sqlite3

# ============================================
# CONFIG
# ============================================

DB_PATH = '/home/ubuntu/vegukin_api/data/products.sqlite'

from store_config import ALLOWED_STORES  # includes the 'Boshqa' no-store bucket
from store_config import ALLOWED_CATEGORIES  # shared list, includes 'Other'

MAX_PAGE_LIMIT = 50
DEFAULT_PAGE_LIMIT = 20

# ============================================
# BLUEPRINT
# ============================================

barcode_v2_bp = Blueprint('barcode_v2', __name__)


# ============================================
# DB HELPERS
# ============================================

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


# ============================================
# LEGACY-DB PARSING (mirrors barcode_scanner_api.py logic)
# ============================================

def _parse_legacy_summary(summary):
    if not summary:
        return {'pork': False, 'alcohol': False, 'meat': False, 'seafood': False}
    return {
        'pork':    'Pork in it' in summary,
        'alcohol': 'Alcohol in it' in summary,
        'meat':    'Other meat' in summary and 'in it' in summary,
        'seafood': 'Seafood in it' in summary,
    }


def _legacy_verdict(pork, alcohol, meat, seafood, same_factory):
    """Legacy logic → normalized vocabulary."""
    if pork or alcohol or meat or seafood:
        return 'nojoiz'
    if same_factory:
        return 'shubhali'
    return 'joiz'


def _normalize_verdict(v):
    """Map any legacy verdict to the canonical vocabulary."""
    if not v:
        return None
    v = v.lower()
    if v in ('halol', 'halal', 'joiz'):
        return 'joiz'
    if v in ('harom', 'haram', 'nojoiz'):
        return 'nojoiz'
    if v == 'shubhali':
        return 'shubhali'
    return None


# ============================================
# ROW SERIALIZERS
# ============================================

def _store_image_url(photo_path):
    if not photo_path:
        return ''
    return f'/api/store/photo/{photo_path}'


def _legacy_image_url(img_link):
    if not img_link:
        return ''
    if img_link.startswith('http'):
        return img_link
    return f'/api/scanner/photo/{img_link}'


def _store_row_to_product(row, legacy_enrich=None):
    """Serialize a store_products row. Optionally enrich with legacy descriptive fields."""
    try:
        all_halal = bool(row['all_halal'])
    except (IndexError, KeyError):
        all_halal = False
    try:
        ambiguous_ingredient = bool(row['ambiguous_ingredient'])
    except (IndexError, KeyError):
        ambiguous_ingredient = False

    def _own(key):
        try:
            return row[key] or ''
        except (IndexError, KeyError):
            return ''

    # Descriptive text now lives on store_products itself (migrated from the
    # old `products` table). Fall back to `products` while it still exists.
    name = _own('name_korean')
    name_english = _own('name_english')
    ingredients = _own('ingredients')
    allergy_info = _own('allergy_info')
    summary_uzb = ''

    if legacy_enrich:
        name = name or legacy_enrich['name_korean'] or ''
        name_english = name_english or legacy_enrich['name_english'] or ''
        ingredients = ingredients or legacy_enrich['ingredients'] or ''
        allergy_info = allergy_info or legacy_enrich['allergy_info'] or ''
        summary_uzb = legacy_enrich['summary_uzb'] or ''

    return {
        'found': True,
        'source': 'store_products',
        'publicId': row['public_id'],
        'barcode': row['barcode'],
        'store': row['store'],
        'category': row['category'],
        'image': _store_image_url(row['photo_path']),
        'photo': row['photo_path'] or '',
        'pork':        bool(row['pork']),
        'alcohol':     bool(row['alcohol']),
        'meat':        bool(row['meat']),
        'seafood':     bool(row['seafood']),
        'sameFactory': bool(row['same_factory']),
        'allHalal':    all_halal,
        'ambiguousIngredient': ambiguous_ingredient,
        'verdict':     _normalize_verdict(row['verdict']),
        'name':        name,
        'nameEnglish': name_english,
        'ingredients': ingredients,
        'allergyInfo': allergy_info,
        'summaryUzb':  summary_uzb,
        'createdAt':   row['created_at'],
        'updatedAt':   row['updated_at'],
    }


def _legacy_row_to_product(row):
    """Serialize a legacy products row into the unified shape."""
    flags = _parse_legacy_summary(row['summary'])
    same_factory = str(row['Same_factory']) == '1'
    verdict = _legacy_verdict(
        flags['pork'], flags['alcohol'], flags['meat'],
        flags['seafood'], same_factory
    )
    # allHalal synthesized: true only when verdict is joiz AND no flags raised
    all_halal = (verdict == 'joiz')

    return {
        'found': True,
        'source': 'general',
        'publicId': None,
        'barcode': row['bar_code'] or '',
        'store': None,
        'category': row['content_desc3'] or None,
        'image': _legacy_image_url(row['img_link']),
        'photo': '',
        'pork':        flags['pork'],
        'alcohol':     flags['alcohol'],
        'meat':        flags['meat'],
        'seafood':     flags['seafood'],
        'sameFactory': same_factory,
        'allHalal':    all_halal,
        'ambiguousIngredient': False,
        'verdict':     verdict,
        'name':        row['name_korean'] or '',
        'nameEnglish': row['name_english'] or '',
        'ingredients': row['ingredients'] or '',
        'allergyInfo': row['allergy_info'] or '',
        'summaryUzb':  row['summary_uzb'] or '',
        'createdAt':   None,
        'updatedAt':   None,
    }


def _other_stores_summary(row):
    """Compact entry for the otherStores array."""
    return {
        'publicId': row['public_id'],
        'store':    row['store'],
        'category': row['category'],
        'verdict':  _normalize_verdict(row['verdict']),
        'image':    _store_image_url(row['photo_path']),
    }


# ============================================
# ENDPOINT: UNIFIED PRODUCT LOOKUP
# ============================================

@barcode_v2_bp.route('/api/v2/product/<barcode>', methods=['GET'])
def get_product(barcode):
    """
    Unified barcode lookup.
    Precedence: store_products → legacy products → not found.
    Optional ?store=<X> scopes the exact-match behavior.
    """
    try:
        barcode = (barcode or '').strip()
        if not barcode:
            return jsonify({'error': 'barcode is required'}), 400

        store_param = (request.args.get('store') or '').strip()
        if store_param and store_param not in ALLOWED_STORES:
            return jsonify({'error': f'Invalid store: {store_param}'}), 400

        conn = get_db()

        # --- 1. Try store_products ---
        sp_rows = conn.execute(
            'SELECT * FROM store_products WHERE barcode = ? ORDER BY created_at DESC',
            (barcode,)
        ).fetchall()

        if sp_rows:
            main_row = None
            other_rows = []
            exact_store_match = False

            if store_param:
                for r in sp_rows:
                    if r['store'] == store_param:
                        main_row = r
                        exact_store_match = True
                    else:
                        other_rows.append(r)
                if main_row is None:
                    # No exact match; promote first other row as the main one
                    main_row = sp_rows[0]
                    other_rows = list(sp_rows[1:])
            else:
                main_row = sp_rows[0]
                other_rows = list(sp_rows[1:])

            # --- Enrich with legacy descriptive fields if the barcode also exists there ---
            legacy_row = conn.execute(
                'SELECT name_korean, name_english, ingredients, allergy_info, summary_uzb '
                'FROM products WHERE bar_code = ? LIMIT 1',
                (barcode,)
            ).fetchone()

            product = _store_row_to_product(main_row, legacy_enrich=legacy_row)
            product['exactStoreMatch'] = exact_store_match if store_param else None
            product['otherStores'] = [_other_stores_summary(r) for r in other_rows]

            conn.close()
            return jsonify(product)

        # --- 2. Fallback to legacy products ---
        legacy_row = conn.execute(
            'SELECT * FROM products WHERE bar_code = ? LIMIT 1',
            (barcode,)
        ).fetchone()
        conn.close()

        if legacy_row:
            product = _legacy_row_to_product(legacy_row)
            product['exactStoreMatch'] = False if store_param else None
            product['otherStores'] = []
            return jsonify(product)

        # --- 3. Not found ---
        return jsonify({'found': False, 'barcode': barcode})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ============================================
# ENDPOINT: ALL STORES (landing page)
# ============================================

@barcode_v2_bp.route('/api/v2/stores', methods=['GET'])
def list_stores():
    """All stores + product count, sorted count DESC, zero-count stores last."""
    try:
        conn = get_db()
        rows = conn.execute('''
            SELECT store, COUNT(*) AS cnt, MAX(updated_at) AS last_updated
            FROM store_products
            GROUP BY store
        ''').fetchall()
        conn.close()

        counts = {r['store']: (r['cnt'], r['last_updated']) for r in rows}

        stores = []
        for s in ALLOWED_STORES:
            cnt, last = counts.get(s, (0, None))
            stores.append({
                'store':       s,
                'count':       cnt,
                'lastUpdated': last,
            })

        # Sort: count desc, stable by ALLOWED_STORES index for ties
        order_index = {s: i for i, s in enumerate(ALLOWED_STORES)}
        stores.sort(key=lambda x: (-x['count'], order_index[x['store']]))

        return jsonify({'stores': stores})

    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ============================================
# ENDPOINT: SINGLE STORE METADATA (detail page header + chips)
# ============================================

@barcode_v2_bp.route('/api/v2/store/<store>', methods=['GET'])
def store_metadata(store):
    """Counts for one store: total, per verdict, per category (per verdict)."""
    try:
        if store not in ALLOWED_STORES:
            return jsonify({'error': f'Invalid store: {store}'}), 400

        conn = get_db()

        total = conn.execute(
            'SELECT COUNT(*) FROM store_products WHERE store = ?', (store,)
        ).fetchone()[0]

        by_verdict_rows = conn.execute('''
            SELECT verdict, COUNT(*) AS cnt
            FROM store_products
            WHERE store = ?
            GROUP BY verdict
        ''', (store,)).fetchall()

        by_verdict = {'joiz': 0, 'shubhali': 0, 'nojoiz': 0}
        for r in by_verdict_rows:
            v = _normalize_verdict(r['verdict'])
            if v:
                by_verdict[v] = r['cnt']

        cat_rows = conn.execute('''
            SELECT category, verdict, COUNT(*) AS cnt
            FROM store_products
            WHERE store = ?
            GROUP BY category, verdict
        ''', (store,)).fetchall()

        conn.close()

        cat_map = {}
        for r in cat_rows:
            cat = r['category']
            v = _normalize_verdict(r['verdict'])
            if cat not in cat_map:
                cat_map[cat] = {
                    'category': cat,
                    'count':    0,
                    'byVerdict': {'joiz': 0, 'shubhali': 0, 'nojoiz': 0},
                }
            cat_map[cat]['count'] += r['cnt']
            if v:
                cat_map[cat]['byVerdict'][v] += r['cnt']

        by_category = sorted(cat_map.values(), key=lambda x: -x['count'])

        return jsonify({
            'store':      store,
            'total':      total,
            'byVerdict':  by_verdict,
            'byCategory': by_category,
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ============================================
# ENDPOINT: PAGINATED PRODUCTS FOR A STORE
# ============================================

@barcode_v2_bp.route('/api/v2/store/<store>/products', methods=['GET'])
def store_products(store):
    """
    Paginated products for a store.
    Filters: ?verdict=joiz|shubhali|nojoiz , ?category=<name>
    Pagination: ?offset= , ?limit= (max 50, default 20)
    """
    try:
        if store not in ALLOWED_STORES:
            return jsonify({'error': f'Invalid store: {store}'}), 400

        verdict  = (request.args.get('verdict') or '').strip().lower()
        category = (request.args.get('category') or '').strip()

        if verdict and verdict not in ('joiz', 'shubhali', 'nojoiz'):
            return jsonify({'error': f'Invalid verdict: {verdict}'}), 400
        if category and category not in ALLOWED_CATEGORIES:
            return jsonify({'error': f'Invalid category: {category}'}), 400

        try:
            offset = max(0, int(request.args.get('offset', 0)))
        except ValueError:
            offset = 0
        try:
            limit = int(request.args.get('limit', DEFAULT_PAGE_LIMIT))
        except ValueError:
            limit = DEFAULT_PAGE_LIMIT
        limit = max(1, min(MAX_PAGE_LIMIT, limit))

        where_clauses = ['store = ?']
        params = [store]
        if verdict:
            where_clauses.append('verdict = ?')
            params.append(verdict)
        if category:
            where_clauses.append('category = ?')
            params.append(category)
        where_sql = ' AND '.join(where_clauses)

        conn = get_db()

        total = conn.execute(
            f'SELECT COUNT(*) FROM store_products WHERE {where_sql}',
            tuple(params)
        ).fetchone()[0]

        rows = conn.execute(
            f'SELECT * FROM store_products WHERE {where_sql} '
            f'ORDER BY created_at DESC LIMIT ? OFFSET ?',
            tuple(params) + (limit, offset)
        ).fetchall()

        # Bulk legacy enrichment in one query
        barcodes = [r['barcode'] for r in rows]
        legacy_map = {}
        if barcodes:
            placeholders = ','.join('?' * len(barcodes))
            legacy_rows = conn.execute(
                f'SELECT bar_code, name_korean, name_english, ingredients, '
                f'allergy_info, summary_uzb FROM products '
                f'WHERE bar_code IN ({placeholders})',
                tuple(barcodes)
            ).fetchall()
            legacy_map = {r['bar_code']: r for r in legacy_rows}

        conn.close()

        products = [
            _store_row_to_product(r, legacy_enrich=legacy_map.get(r['barcode']))
            for r in rows
        ]

        return jsonify({
            'store':    store,
            'verdict':  verdict or None,
            'category': category or None,
            'total':    total,
            'offset':   offset,
            'limit':    limit,
            'hasMore':  (offset + len(products)) < total,
            'products': products,
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500
