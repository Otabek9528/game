#!/usr/bin/env python3
"""
Migrate EVERYTHING from the old `products` table into `store_products`,
so that `products` can be removed later.

What happens to each `products` row
-----------------------------------
1. DUPLICATE — the barcode already exists in store_products (any store):
     * the store_products row(s) keep ALL their own data (flags, verdict,
       category, photo, user, dates) — nothing there is overwritten;
     * name / English name / ingredients / allergy info / reason are copied
       into the store row(s) ONLY where the store row has them empty
       (store_products had no such columns before; the barcode page used to
       borrow them from `products`, so without this they would disappear);
     * the `products` row is deleted.

2. NOT A DUPLICATE — becomes a new store_products row with store='Boshqa':
     * pork/alcohol/meat/seafood flags and verdict from the summary text,
       same_factory, ambiguous_ingredient;
     * category: kept if valid, otherwise mapped (see CATEGORY_MAP and
       _guess_category), otherwise 'Other';
     * photo: local files (scanner/photos/..., Frozen_Food_images\\...) are
       copied into store_products/photos/; Firebase URLs are downloaded there;
     * name / ingredients / etc. copied; user_id and dates kept;
     * the `products` row is deleted.
   If a Firebase photo can't be downloaded, the row is LEFT in `products`
   and reported, so a re-run can retry it (or use --allow-missing-photo).
   With --drop-missing-photo, rows whose photo does not exist at all (no
   image link, or the local file is missing) are DELETED instead of
   migrated. They stay recoverable in `products_archive` and the backup.
   Failed downloads are never dropped (could be a temporary network error).

Safety
------
* Default is a DRY RUN: nothing is written, nothing downloaded.
* --apply first writes a full DB backup file next to the DB, and copies
  every `products` row into a `products_archive` table inside the DB.
* `products` itself is emptied, NOT dropped. Drop it only after nothing
  reads it anymore (the Telegram bot included).
* Re-running is safe: migrated rows are gone from `products`.
* Photo downloads happen before the DB transaction, so the live API is
  only blocked for the short write phase.

Usage (on the API server, in the folder with places_api_protected.py):
  python3 migrate_products_table.py                 # dry run + report
  python3 migrate_products_table.py --apply
"""

import argparse
import collections
import os
import re
import shutil
import sqlite3
import sys
import urllib.request
import uuid
from datetime import datetime

import store_products_api as spa
from store_config import NO_STORE_KEY, ALLOWED_CATEGORIES, OTHER_CATEGORY

TEXT_COLUMNS = spa.DESCRIPTIVE_COLUMNS  # name_korean, name_english, ingredients, allergy_info, reason
PLACEHOLDER_NAMES = {'unnamed product'}

# ---------------------------------------------------------------------------
# Category mapping for legacy values (exact match, case-insensitive)
# ---------------------------------------------------------------------------
CATEGORY_MAP = {
    'squid': 'Dried Food',
    'dried shredded squid': 'Dried Food',
    'dried shrimp': 'Dried Food',
    'seaweeds': 'Dried Food',
    'tuna': 'Canned Food',
    'snack': 'Snacks',
    'snacks': 'Snacks',
    'korean traditional snacks': 'Snacks',
    'cookies': 'Snacks',
    'other ice creams': 'Ice Cream',
    'other ice cream': 'Ice Cream',
    'other dairy products': 'Dairy',
    'other sweets': 'Sweets',
    'sauce': 'Condiments/Sauces',
    'frozen shrimp/octopus/crab': 'Frozen Food',
    'frozen seafood/potato/vegetable tempura': 'Frozen Food',
    'assorted frozen packaged seafood': 'Frozen Food',
}

# Legacy image folders hint at the category.
IMAGE_FOLDER_MAP = {
    'frozen_food_images': 'Frozen Food',
    'sauce_spice_images': 'Condiments/Sauces',
    'canned_food_images': 'Canned Food',
}

# Romanized product names stored as "[...]" in the category column.
SAUCE_WORDS = re.compile(
    r'soseu|sauce|yangnyeom|deuresing|sikcho|heukcho|mayoneseu|kechap|'
    r'bibimjang|chogochujang|chillioil|paudeo', re.I)
DUMPLING_WORDS = re.compile(r'mandu|gyoja', re.I)


def map_category(raw, img_link):
    """Return (category, how) where how is 'kept' | 'mapped' | 'image' | 'name' | 'other'."""
    raw = (raw or '').strip()
    if raw in ALLOWED_CATEGORIES:
        return raw, 'kept'
    if raw.lower() in CATEGORY_MAP:
        return CATEGORY_MAP[raw.lower()], 'mapped'
    folder = (img_link or '').replace('\\', '/').split('/')[0].lower()
    if folder in IMAGE_FOLDER_MAP:
        return IMAGE_FOLDER_MAP[folder], 'image'
    if raw.startswith('['):
        if SAUCE_WORDS.search(raw):
            return 'Condiments/Sauces', 'name'
        if DUMPLING_WORDS.search(raw):
            return 'Frozen Food', 'name'
    return OTHER_CATEGORY, 'other'


# ---------------------------------------------------------------------------
# Row helpers
# ---------------------------------------------------------------------------
def col(row, key, default=None):
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def text(row, key):
    v = (col(row, key) or '').strip()
    if key in ('name_korean', 'name_english') and v.lower() in PLACEHOLDER_NAMES:
        return ''
    return v


def parse_flags(summary):
    s = (summary or '').replace('\r\n', '\n')
    return dict(
        pork='Pork in it' in s,
        alcohol='Alcohol in it' in s,
        meat='Other meat (Beef or Chicken) in it' in s,
        seafood='Seafood in it' in s,
    )


def legacy_verdict(row):
    f = parse_flags(row['summary'])
    same_factory = str(col(row, 'Same_factory')) == '1'
    ambiguous = bool(col(row, 'ambiguous_ingredient'))
    if any(f.values()):
        return 'nojoiz'
    if same_factory or ambiguous:
        return 'shubhali'
    return 'joiz'


# ---------------------------------------------------------------------------
# Photos
# ---------------------------------------------------------------------------
def plan_photo(img_link, data_dir):
    """('local', abs_path) | ('url', url) | ('none', reason)"""
    if not img_link:
        return 'none', 'no image'
    if img_link.startswith('http'):
        return 'url', img_link
    src = os.path.join(data_dir, img_link.replace('\\', '/'))
    if os.path.isfile(src):
        return 'local', src
    return 'none', f'file missing: {src}'


def _unique_dest(store_photo_dir, barcode, ext):
    safe = re.sub(r'[^0-9A-Za-z_-]', '_', barcode)[:60] or 'product'
    return os.path.join(store_photo_dir, f'{safe}_mig{uuid.uuid4().hex[:8]}{ext}')


def fetch_photo(kind, src, barcode, store_photo_dir):
    """Copy/download into store_photo_dir. Returns absolute dest path or raises."""
    os.makedirs(store_photo_dir, exist_ok=True)
    if kind == 'local':
        ext = os.path.splitext(src)[1] or '.jpg'
        dst = _unique_dest(store_photo_dir, barcode, ext)
        shutil.copy2(src, dst)
        return dst
    ext = '.png' if '.png' in src.lower() else '.jpg'
    dst = _unique_dest(store_photo_dir, barcode, ext)
    req = urllib.request.Request(src, headers={'User-Agent': 'products-migration'})
    with urllib.request.urlopen(req, timeout=30) as resp, open(dst, 'wb') as out:
        data = resp.read()
        if not data:
            raise ValueError('empty download')
        out.write(data)
    return dst


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--apply', action='store_true', help='write changes (default: dry run)')
    ap.add_argument('--db', default=spa.DB_PATH)
    ap.add_argument('--data-dir', default=spa.LOCAL_PHOTOS_DIR,
                    help='root that img_link / photo_path are relative to')
    ap.add_argument('--allow-missing-photo', action='store_true',
                    help='migrate rows even if their photo cannot be copied/downloaded')
    ap.add_argument('--drop-missing-photo', action='store_true',
                    help='delete (not migrate) rows whose photo does not exist at all; '
                         'they remain in products_archive and the backup')
    ap.add_argument('--verbose', action='store_true', help='list every category decision')
    args = ap.parse_args()
    if args.allow_missing_photo and args.drop_missing_photo:
        ap.error('--allow-missing-photo and --drop-missing-photo cannot be combined')

    data_dir = args.data_dir
    store_photo_dir = os.path.join(
        data_dir, os.path.relpath(spa.STORE_PHOTO_DIR, spa.LOCAL_PHOTOS_DIR))

    conn = sqlite3.connect(args.db, timeout=30)
    conn.row_factory = sqlite3.Row
    if args.apply:
        spa._ensure_tables(conn)  # adds the descriptive columns if missing
    else:
        cols = {r[1] for r in conn.execute('PRAGMA table_info(store_products)')}
        missing = [c for c in TEXT_COLUMNS if c not in cols]
        if missing:
            print(f'(dry run) store_products will get new columns: {", ".join(missing)}')

    rows = conn.execute('SELECT * FROM products ORDER BY id').fetchall()
    store_rows = collections.defaultdict(list)
    for r in conn.execute('SELECT * FROM store_products'):
        store_rows[r['barcode']].append(r)

    dups, news = [], []
    for r in rows:
        bc = (r['bar_code'] or '').strip()
        (dups if bc in store_rows else news).append(r)

    print(f'products rows: {len(rows)}')
    print(f'  duplicates (barcode already in store_products): {len(dups)}')
    print(f'  new -> store_products as {NO_STORE_KEY!r}:            {len(news)}')

    # ---------------- duplicates: what text gets filled into store rows
    fill_counts = collections.Counter()
    verdict_mismatch = []
    for r in dups:
        for s in store_rows[r['bar_code'].strip()]:
            for c in TEXT_COLUMNS:
                if text(r, c) and not (col(s, c) or '').strip():
                    fill_counts[c] += 1
            if (s['verdict'] or '') != legacy_verdict(r):
                verdict_mismatch.append((r['bar_code'], s['store'], s['verdict'], legacy_verdict(r)))

    # ---------------- new rows: category + photo plans
    cat_how = collections.Counter()
    cat_result = collections.Counter()
    cat_detail = []
    photo_plans = {}
    for r in news:
        cat, how = map_category(r['content_desc3'], r['img_link'])
        cat_how[how] += 1
        cat_result[cat] += 1
        if how != 'kept':
            cat_detail.append((r['id'], r['content_desc3'], cat, how))
        photo_plans[r['id']] = plan_photo(r['img_link'], data_dir)
    photo_kinds = collections.Counter(k for k, _ in photo_plans.values())

    # ---------------- phase 1: photos (outside the DB transaction)
    photo_dest = {}       # products.id -> relative path
    photo_failed = []     # (id, barcode, reason)
    if args.apply:
        for r in news:
            kind, src = photo_plans[r['id']]
            if kind == 'none':
                photo_failed.append((r['id'], r['bar_code'], src))
                continue
            try:
                dst = fetch_photo(kind, src, r['bar_code'].strip(), store_photo_dir)
                photo_dest[r['id']] = os.path.relpath(dst, data_dir)
            except Exception as e:
                photo_failed.append((r['id'], r['bar_code'], f'{kind} failed: {e}'))
    else:
        for r in news:
            kind, src = photo_plans[r['id']]
            if kind == 'none':
                photo_failed.append((r['id'], r['bar_code'], src))

    failed_ids = {pid for pid, _, _ in photo_failed}
    # Photo definitely doesn't exist (not a failed download).
    absent_ids = {r['id'] for r in news if photo_plans[r['id']][0] == 'none'}
    drop_ids = absent_ids if args.drop_missing_photo else set()
    held_back = set() if args.allow_missing_photo else (failed_ids - drop_ids)

    # Category stats only for rows that will actually become Boshqa rows.
    skip = drop_ids | held_back
    cat_how, cat_result = collections.Counter(), collections.Counter()
    for r in news:
        if r['id'] not in skip:
            cat, how = map_category(r['content_desc3'], r['img_link'])
            cat_how[how] += 1
            cat_result[cat] += 1

    # ---------------- phase 2: DB writes
    moved = merged = 0
    if args.apply:
        backup = f"{args.db}.bak-{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        if os.path.exists(backup):
            sys.exit(f'Backup path already exists, aborting: {backup}')
        bconn = sqlite3.connect(backup)
        conn.backup(bconn)
        bconn.close()
        print(f'\nBackup written: {backup}')

        now = spa._now_kst().isoformat()
        conn.isolation_level = None  # explicit BEGIN/COMMIT: archive + moves are one transaction
        try:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('CREATE TABLE IF NOT EXISTS products_archive AS SELECT * FROM products WHERE 0')
            conn.execute('INSERT INTO products_archive SELECT * FROM products '
                         'WHERE id NOT IN (SELECT id FROM products_archive)')

            for r in dups:
                bc = r['bar_code'].strip()
                for c in TEXT_COLUMNS:
                    v = text(r, c)
                    if v:
                        conn.execute(
                            f"UPDATE store_products SET {c} = ? "
                            f"WHERE barcode = ? AND TRIM(COALESCE({c}, '')) = ''",
                            (v, bc))
                conn.execute('DELETE FROM products WHERE id = ?', (r['id'],))
                merged += 1

            for r in news:
                if r['id'] in held_back:
                    continue
                if r['id'] in drop_ids:
                    conn.execute('DELETE FROM products WHERE id = ?', (r['id'],))
                    continue
                f = parse_flags(r['summary'])
                same_factory = 1 if str(col(r, 'Same_factory')) == '1' else 0
                ambiguous = 1 if col(r, 'ambiguous_ingredient') else 0
                haram = any(f.values())
                all_halal = 0 if (haram or same_factory or ambiguous) else 1
                verdict = spa._determine_verdict(
                    f['pork'], f['alcohol'], f['meat'], f['seafood'],
                    bool(same_factory), bool(all_halal), bool(ambiguous))
                cat, _ = map_category(r['content_desc3'], r['img_link'])
                public_id = str(uuid.uuid4())
                user_id = str(col(r, 'user_id') or '')
                cur = conn.execute(f'''
                    INSERT INTO store_products
                    (public_id, barcode, store, category, photo_path,
                     pork, alcohol, meat, seafood, same_factory, all_halal,
                     ambiguous_ingredient, verdict, user_id, created_at, updated_at,
                     {", ".join(TEXT_COLUMNS)})
                    VALUES ({", ".join("?" * (16 + len(TEXT_COLUMNS)))})
                ''', (public_id, r['bar_code'].strip(), NO_STORE_KEY, cat,
                      photo_dest.get(r['id'], ''),
                      int(f['pork']), int(f['alcohol']), int(f['meat']), int(f['seafood']),
                      same_factory, all_halal, ambiguous, verdict, user_id,
                      col(r, 'created_at') or now, col(r, 'updated_at') or now,
                      *[text(r, c) or None for c in TEXT_COLUMNS]))
                conn.execute('''
                    INSERT INTO store_audit (action, product_id, public_id, user_id, ip, user_agent, at)
                    VALUES ('migrate_from_products', ?, ?, ?, 'migration', ?, ?)
                ''', (cur.lastrowid, public_id, user_id, f"products.id={r['id']}", now))
                conn.execute('DELETE FROM products WHERE id = ?', (r['id'],))
                moved += 1
            conn.execute('COMMIT')
        except Exception:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            # Undo photo files written in phase 1; the DB is untouched.
            for rel in photo_dest.values():
                try:
                    os.remove(os.path.join(data_dir, rel))
                except OSError:
                    pass
            raise
        finally:
            conn.close()
    else:
        conn.close()
        merged = len(dups)
        moved = len(news) - len(held_back) - len(drop_ids)

    # ---------------- report
    print(f"\n== {'APPLIED' if args.apply else 'DRY RUN (nothing written, nothing downloaded)'} ==")
    print(f'Duplicates: products row deleted, store row kept: {merged}')
    print('  text copied into store rows that had it empty:')
    for c in TEXT_COLUMNS:
        print(f'    {c:13} {fill_counts[c]}')
    print(f'  verdict differs (store verdict kept): {len(verdict_mismatch)}')
    for bc, st, sv, pv in verdict_mismatch[:30]:
        print(f'    {bc} @ {st}: store={sv} products={pv}')
    if len(verdict_mismatch) > 30:
        print(f'    ... {len(verdict_mismatch) - 30} more')

    print(f'\nNew {NO_STORE_KEY!r} rows: {moved}')
    print('  category decisions: ' + ', '.join(f'{k}={v}' for k, v in cat_how.most_common()))
    print('  resulting categories: ' + ', '.join(f'{k}={v}' for k, v in cat_result.most_common()))
    if args.verbose:
        for pid, raw, cat, how in cat_detail:
            print(f'    products.id={pid}: {raw!r} -> {cat} ({how})')
    print('  photos: ' + ', '.join(f'{k}={v}' for k, v in photo_kinds.items())
          + ('' if args.apply else '  (url = will be downloaded on --apply)'))
    if drop_ids:
        print(f'\nDELETED without migrating (photo does not exist; kept in products_archive): {len(drop_ids)}')
        for pid, bc, why in photo_failed:
            if pid in drop_ids:
                print(f'    products.id={pid} barcode={bc}: {why}')
    rest = [x for x in photo_failed if x[0] not in drop_ids]
    if rest:
        verb = 'migrated WITHOUT photo' if args.allow_missing_photo else 'LEFT in products (re-run to retry, or --allow-missing-photo / --drop-missing-photo)'
        print(f'  photo problems: {len(rest)} -> {verb}')
        for pid, bc, why in rest[:60]:
            print(f'    products.id={pid} barcode={bc}: {why}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
