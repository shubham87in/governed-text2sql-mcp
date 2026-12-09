-- Private model: holds card data and is never exposed to AI tools.
select
    order_id,
    card_last4,
    payment_method
from {{ ref('raw_payments') }}
