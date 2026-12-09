select
    cast(o.order_id as integer) as order_id,
    cast(o.customer_id as integer) as customer_id,
    cast(o.order_date as date) as order_date,
    cast(o.product as varchar) as product,
    cast(o.quantity as integer) as quantity,
    cast(o.amount_usd as double) as amount_usd,
    cast(o.status as varchar) as status,
    cast(p.payment_method as varchar) as payment_method
from {{ ref('raw_orders') }} as o
left join {{ ref('stg_payments') }} as p
    on o.order_id = p.order_id
