def total_cents(items):
    """Return a cart total in cents."""
    return round(sum(float(item['price']) * int(item['quantity']) for item in items) * 100)
