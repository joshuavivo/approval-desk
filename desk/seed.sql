-- Fictional sample data. Marrowbrook Supply, its customers and its orders do not exist.
insert into customers (email, name) values
  ('ana@example.test', 'Ana R.'),
  ('bo@example.test',  'Bo L.'),
  ('cy@example.test',  'Cy O.');

insert into orders (id, customer_id, item, amount_cents, status, delivered_at) values
  ('ORD-1001', 1, 'Trail lantern', 4500,  'delivered',  current_date - 10),
  ('ORD-1002', 1, 'Camp stove',    12900, 'delivered',  current_date - 45),
  ('ORD-1003', 2, 'Rain shell',    8900,  'shipped',    null),
  ('ORD-1004', 2, 'Water filter',  3200,  'delivered',  current_date - 5),
  ('ORD-1005', 3, 'Sleeping pad',  6400,  'processing', null),
  ('ORD-1006', 3, 'Headlamp',      2800,  'delivered',  current_date - 50);

insert into policy_passages (doc, section, body) values
  ('Refunds',  'Refund window',    'Items can be returned for a full refund within 30 days of delivery. The refund goes back to the original payment method.'),
  ('Refunds',  'After the window', 'After 30 days from delivery we cannot refund to the payment method. We can offer store credit for unused items up to 90 days from delivery.'),
  ('Refunds',  'Damaged items',    'If an item arrives damaged or broken, send a photo within 60 days of delivery. We refund it in full or replace it, your choice.'),
  ('Shipping', 'Delivery times',   'Standard shipping takes 3 to 5 business days after an order ships. A tracking link is emailed when the order ships.'),
  ('Shipping', 'Processing',       'Orders are processed within 2 business days. An order can be cancelled free of charge any time before it ships.'),
  ('Support',  'Hours',            'Support answers email Monday to Friday, 9 am to 5 pm Eastern.');
