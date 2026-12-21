"""
Shared store configuration — single source of truth for every API module.
Deploy this file next to store_products_api.py, admin_store_products.py and
barcode_v2_api.py (they import it by module name).
"""

# Real stores, in landing-page tie-break order.
REAL_STORES = ['No Brand', 'Emart24', '7-Eleven', 'GS25', 'CU', 'Daiso']

# Products added via the "+ Boshqa" button (no specific store).
# Stored in store_products like any other store.
NO_STORE_KEY = 'Boshqa'

# Ordered list (v2 uses order for sorting ties).
ALLOWED_STORES = REAL_STORES + [NO_STORE_KEY]

# Product categories (English keys; UIs translate them).
# 'Other' holds products migrated from the old `products` table whose
# category couldn't be mapped to one of the specific ones.
OTHER_CATEGORY = 'Other'
ALLOWED_CATEGORIES = {
    'Drinks', 'Snacks', 'Sweets', 'Ice Cream', 'Baked Goods',
    'Cup Noodles/Ramen', 'Lunchbox/Dosirak', 'Dairy', 'Canned Food',
    'Frozen Food', 'Condiments/Sauces', 'Fruits/Vegetables', 'Dried Food',
    OTHER_CATEGORY,
}
