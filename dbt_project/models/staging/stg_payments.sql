-- Protected model with card data: usable inside the project, never exposed to AI tools.
select
    order_id,
    card_last4,
    payment_method
from {{ ref('raw_payments') }}
