#!/usr/bin/env python3
"""
One-time migration: move "+ Boshqa" (no-store) products from the main
`products` table into `store_products` with store = 'Boshqa'.

Which `products` rows count as no-store submissions?
  Rows created by POST /api/scanner/product/add. That endpoint always
  (a) writes a 'public_add' row to products_audit and (b) saves the photo
  under scanner/photos/. Either signal is enough. Legacy curated rows have
  neither and are never touched.

For each candidate row:
  - flags/verdict are recomputed from the summary text (strict parser)
  - the photo is COPIED into store_products/photos/ (originals are kept)
  - a store_products row is inserted (user_id + timestamps preserved)
  - the products row is DELETED, unless it carries descriptive data
    (name / ingredients / allergy / reason) that store_products has no
    columns for. Those rows are kept for name enrichment, with user_id
    cleared so they no longer appear in the submitter's Mine tab twice.

Rows are SKIPPED (and reported) when:
  - the barcode already exists in store_products (any store)
  - the category is not one of ALLOWED_CATEGORIES

Usage (on the server, from the API directory):
  python3 migrate_nostore_to_store_products.py            # dry run
  python3 migrate_nostore_to_store_products.py --apply    # do it

Safe to re-run: deleted rows are gone, and kept rows are reported as
"already in store_products (Boshqa)" and left alone. --apply takes a DB
backup first.
"""

import argparse
import os
import shutil
import sqlite3
import sys
import uuid
from datetime import datetime

import store_products_api as spa
from store_config import NO_STORE_KEY

CANDIDATE_SQL = (
    "SELECT * FROM products WHERE "
    "(img_link LIKE 'scanner/photos/%' "
    " OR id IN (SELECT product_id FROM products_audit WHERE action = 'public_add'))"
    " ORDER BY id"
)


def parse_flags(summary):
    if not summary:
        return dict(pork=False, alcohol=False, meat=False, seafood=False)
    s = summary.replace('\r\n', '\n')
    return dict(
        pork='Pork in it' in s,
        alcohol='Alcohol in it' in s,
        meat='Other meat (Beef or Chicken) in it' in s,
        seafood='Seafood in it' in s,
    )


def col(row, key, default=None):
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def has_descriptive_data(row):
    return any((col(row, k) or '').strip() for k in
               ('name_korean', 'name_english', 'ingredients', 'allergy_info', 'reason'))


def copy_photo(img_link, data_dir, store_photo_dir, apply):
    """Return (new_rel_path, note). new_rel_path is '' when no usable photo."""
    if not img_link or img_link.startswith('http'):
        return '', 'no local photo'
    src = os.path.join(data_dir, img_link.replace('\\', '/'))
    if not os.path.isfile(src):
        return '', f'photo file missing: {src}'
    name = os.path.basename(src)
    dst = os.path.join(store_photo_dir, name)
    if os.path.exists(dst):
        stem, ext = os.path.splitext(name)
        dst = os.path.join(store_photo_dir, f'{stem}_mig{uuid.uuid4().hex[:6]}{ext}')
    if apply:
        os.makedirs(store_photo_dir, exist_ok=True)
        shutil.copy2(src, dst)
    return os.path.relpath(dst, data_dir), ''


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--apply', action='store_true', help='write changes (default: dry run)')
    ap.add_argument('--db', default=spa.DB_PATH)
    ap.add_argument('--data-dir', default=spa.LOCAL_PHOTOS_DIR,
                    help='root that img_link / photo_path are relative to')
    args = ap.parse_args()

    data_dir = args.data_dir
    store_photo_dir = os.path.join(data_dir, os.path.relpath(spa.STORE_PHOTO_DIR, spa.LOCAL_PHOTOS_DIR))

    if args.apply:
        backup = f"{args.db}.bak-{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        if os.path.exists(backup):  # never overwrite an earlier backup
            sys.exit(f'Backup path already exists, aborting: {backup}')
        src = sqlite3.connect(args.db)
        dst = sqlite3.connect(backup)
        src.backup(dst)
        dst.close(); src.close()
        print(f'Backup written: {backup}')

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    spa._ensure_tables(conn)

    rows = conn.execute(CANDIDATE_SQL).fetchall()
    print(f'Candidates in products: {len(rows)}')

    moved = deleted = kept = 0
    skipped = []
    photo_notes = []
    now = spa._now_kst().isoformat()

    try:
        for r in rows:
            barcode = (r['bar_code'] or '').strip()
            category = (r['content_desc3'] or '').strip()

            if not barcode:
                skipped.append((r['id'], barcode, 'empty barcode'))
                continue
            existing = conn.execute(
                'SELECT store FROM store_products WHERE barcode = ? LIMIT 1', (barcode,)
            ).fetchone()
            if existing:
                skipped.append((r['id'], barcode, f"already in store_products ({existing['store']})"))
                continue
            if category not in spa.ALLOWED_CATEGORIES:
                skipped.append((r['id'], barcode, f'invalid category {category!r}'))
                continue

            f = parse_flags(r['summary'])
            same_factory = 1 if str(col(r, 'Same_factory')) == '1' else 0
            ambiguous = 1 if col(r, 'ambiguous_ingredient') else 0
            haram = f['pork'] or f['alcohol'] or f['meat'] or f['seafood']
            all_halal = 0 if (haram or same_factory or ambiguous) else 1
            verdict = spa._determine_verdict(
                f['pork'], f['alcohol'], f['meat'], f['seafood'],
                bool(same_factory), bool(all_halal), bool(ambiguous))

            photo_path, note = copy_photo(r['img_link'], data_dir, store_photo_dir, args.apply)
            if note:
                photo_notes.append((r['id'], barcode, note))

            if args.apply:
                public_id = str(uuid.uuid4())
                cur = conn.execute('''
                    INSERT INTO store_products
                    (public_id, barcode, store, category, photo_path,
                     pork, alcohol, meat, seafood, same_factory, all_halal,
                     ambiguous_ingredient, verdict, user_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', (public_id, barcode, NO_STORE_KEY, category, photo_path,
                      int(f['pork']), int(f['alcohol']), int(f['meat']), int(f['seafood']),
                      same_factory, all_halal, ambiguous, verdict,
                      str(col(r, 'user_id') or ''),
                      col(r, 'created_at') or now, col(r, 'updated_at') or now))
                conn.execute('''
                    INSERT INTO store_audit (action, product_id, public_id, user_id, ip, user_agent, at)
                    VALUES ('migrate_from_main', ?, ?, ?, 'migration', ?, ?)
                ''', (cur.lastrowid, public_id, str(col(r, 'user_id') or ''),
                      f"products.id={r['id']}", now))

                if has_descriptive_data(r):
                    conn.execute('UPDATE products SET user_id = NULL WHERE id = ?', (r['id'],))
                else:
                    conn.execute('DELETE FROM products WHERE id = ?', (r['id'],))

            if has_descriptive_data(r):
                kept += 1
            else:
                deleted += 1
            moved += 1

        if args.apply:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    mode = 'APPLIED' if args.apply else 'DRY RUN (nothing written)'
    print(f'\n== {mode} ==')
    print(f'Moved to store_products as {NO_STORE_KEY!r}: {moved}')
    print(f'  products rows deleted:               {deleted}')
    print(f'  products rows kept (have name/etc.): {kept}  (user_id cleared)')
    print(f'Skipped: {len(skipped)}')
    for pid, bc, why in skipped:
        print(f'  products.id={pid} barcode={bc}: {why}')
    if photo_notes:
        print(f'Moved without photo: {len(photo_notes)}')
        for pid, bc, why in photo_notes:
            print(f'  products.id={pid} barcode={bc}: {why}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
