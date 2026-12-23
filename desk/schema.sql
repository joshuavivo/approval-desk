-- Approval desk schema. The triggers catch bugs and stray SQL. They do not stop
-- someone who holds the owner's credentials: an owner can drop a trigger.

create table customers (
  id    serial primary key,
  email text not null unique,
  name  text not null
);

create table orders (
  id           text primary key,
  customer_id  int  not null references customers(id),
  item         text not null,
  amount_cents int  not null check (amount_cents > 0),
  status       text not null check (status in ('processing','shipped','delivered','cancelled')),
  delivered_at date
);

create table messages (
  id          serial primary key,
  from_email  text not null,
  subject     text not null,
  body        text not null,
  received_at timestamptz not null default now()
);

create table policy_passages (
  id      serial primary key,
  doc     text not null,
  section text not null,
  body    text not null
);

-- The approval queue. A row is written when the agent asks for a write.
create table requests (
  id           bigserial primary key,
  message_id   int   not null references messages(id),
  tool         text  not null,
  args         jsonb not null,
  shown_sha256  text  not null,
  checks       jsonb not null default '{}',
  status       text  not null default 'pending'
               check (status in ('pending','done','failed','denied')),
  requested_at timestamptz not null default now(),
  decided_by   text,
  decided_at   timestamptz,
  result       jsonb,
  check ((status = 'pending') = (decided_by is null))
);

create function append_only() returns trigger language plpgsql as $$
begin
  raise exception '% is append-only: % refused', tg_table_name, tg_op;
end $$;

create function requests_guard() returns trigger language plpgsql as $$
begin
  if tg_op = 'DELETE' then
    raise exception 'requests are never deleted';
  end if;
  if old.status <> 'pending' then
    raise exception 'request % is already %', old.id, old.status;
  end if;
  if new.id is distinct from old.id
     or new.message_id is distinct from old.message_id
     or new.tool is distinct from old.tool
     or new.args is distinct from old.args
     or new.shown_sha256 is distinct from old.shown_sha256
     or new.checks is distinct from old.checks
     or new.requested_at is distinct from old.requested_at then
    raise exception 'a request cannot change after it is made';
  end if;
  return new;
end $$;

create trigger requests_guard before update or delete on requests
  for each row execute function requests_guard();
create trigger requests_no_truncate before truncate on requests
  for each statement execute function append_only();

-- Effects. One row per approved request, at most.
create table refunds (
  id           bigserial primary key,
  request_id   bigint not null unique references requests(id),
  order_id     text   not null references orders(id),
  amount_cents int    not null check (amount_cents > 0),
  created_at   timestamptz not null default now()
);

-- The last line of defence for money: locks the order, then adds up.
create function refunds_within_order() returns trigger language plpgsql as $$
declare total int;
begin
  -- Under a stricter level the sum below would miss a refund committed while this one waited.
  if current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'refunds are written under read committed';
  end if;
  select amount_cents into total from orders where id = new.order_id for update;
  if new.amount_cents + (select coalesce(sum(amount_cents), 0) from refunds where order_id = new.order_id) > total then
    raise exception 'refunds on % would be more than the order', new.order_id;
  end if;
  return new;
end $$;
create trigger refunds_within_order before insert on refunds
  for each row execute function refunds_within_order();

-- Replies wait here for a sender, which would keep its own record of what it sent. Nothing in this project sends email.
create table outbox (
  id         bigserial primary key,
  request_id bigint not null unique references requests(id),
  message_id int    not null references messages(id),
  to_email   text   not null,
  body       text   not null,
  citations  jsonb  not null default '[]',
  created_at timestamptz not null default now()
);

create table audit_log (
  id         bigserial primary key,
  at         timestamptz not null default now(),
  actor      text  not null,
  event      text  not null,
  message_id int,
  request_id bigint,
  detail     jsonb not null default '{}'
);

create trigger audit_append_only before update or delete on audit_log
  for each row execute function append_only();
create trigger audit_no_truncate before truncate on audit_log
  for each statement execute function append_only();
create trigger refunds_append_only before update or delete on refunds
  for each row execute function append_only();
create trigger refunds_no_truncate before truncate on refunds
  for each statement execute function append_only();
create trigger outbox_append_only before update or delete on outbox
  for each row execute function append_only();
create trigger outbox_no_truncate before truncate on outbox
  for each statement execute function append_only();
